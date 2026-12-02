"""Operator command (stage S4, ND-4): give every eligible existing account its first data key.

Usage (from candidate/, with the application's settings and KALILLAC_ACCOUNT_KEYS on):
    python tools/provision_account_keys.py --checkpoint PATH [--batch N] [--limit N] [--apply]

"Existing-account provisioning": before any later stage converts an account's rows, the account gets its first key
through the same short, atomic, idempotent, lifecycle-checked `ensure_account_key` transaction a new account uses.
Nothing is converted or encrypted here, and provisioning is separate from activation.

This process encrypts (each first key is one counted wrap), so it follows the launcher contract: it activates its own
cryptographic authority before the first key, in a fresh process started from outside, and refuses on a platform where
the boundary cannot be established. It starts no helper, so it starts no broker. The keyring, the database target and
the catalog pass the same startup checks the service runs (deployment, database instance, key check values), so the
tool is bound to the keyring's own database and deployment before it writes anything.

Every account is visited in id order and decided by the database inside its own transaction (the gate, then the
account row): an existing key, or one a concurrent caller provisioned first, is authenticated and reused, never
replaced. The answer for each account is one of:

* **provisioned** or **already present** (authenticated): finished;
* **refused by policy** (not found, deletion pending, suspended, inactive): a decision about the account, finished;
* **temporary failure** (a known rollback, the deadline, a governed refusal) or a **definitive non-policy refusal**:
  NOT finished. The run stops; the checkpoint stays before this account; a rerun visits it again;
* **unknown** (COMMIT not acknowledged): NOT finished. The run stops; a rerun resolves it from the database.

The checkpoint advances only past finished accounts and is bound to its target: the database instance, the
deployment and the keyring's active KEK version and check value. A checkpoint for another target is refused.

Without --apply nothing is activated, wrapped or written: the accounts after the checkpoint are counted. Only counts
are printed, never an account id or a key. Exit codes: 0 finished (or dry run); 1 stopped on a temporary failure or
a non-policy refusal (rerun); 2 refused before any work; 3 stopped on an unknown outcome (rerun to resolve).
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

LIST = ("SELECT u.id FROM kalillac.users u WHERE (CAST(:after AS uuid) IS NULL OR u.id > CAST(:after AS uuid))"
        " ORDER BY u.id LIMIT :n")
COUNT = "SELECT count(*) FROM kalillac.users u WHERE (CAST(:after AS uuid) IS NULL OR u.id > CAST(:after AS uuid))"
FORMAT_VERSION = 2


class Refused(Exception):
    pass


class Stopped(Exception):
    """The run stopped before an unfinished account; `kind` is 'temporary', 'refused' or 'unknown'."""

    def __init__(self, kind: str, code: str, counts: dict) -> None:
        super().__init__(kind)
        self.kind, self.code, self.counts = kind, code, counts


def target_of(keyring) -> dict:
    """The provisioning authority a checkpoint is bound to (identifiers only, never key material)."""
    from kalillac_keys.service import keyring_check_values
    return {"database_instance_id": str(keyring.database_instance_id), "deployment_id": str(keyring.deployment_id),
            "kek_version": keyring.active_kek,
            "kcv": keyring_check_values(keyring)[keyring.active_kek].hex()}


def read_checkpoint(path, target):
    """The last finished account for `target`, or None for a fresh start. Refuses a checkpoint of another target."""
    if path is None or not path.exists():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if (type(document) is not dict or set(document) != {"format_version", "target", "after"}
                or document["format_version"] != FORMAT_VERSION):
            raise ValueError
        after = None if document["after"] is None else uuid.UUID(document["after"])
    except (ValueError, TypeError, KeyError):
        raise Refused("checkpoint_invalid") from None
    if document["target"] != target:
        raise Refused("checkpoint_target_mismatch")
    return after


def write_checkpoint(path, target, after) -> None:
    if path is None:
        return
    temporary = path.with_name(path.name + ".tmp")
    # Never through a link left at the temporary name; durable before and after the rename.
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, json.dumps({"format_version": FORMAT_VERSION, "target": target,
                                 "after": None if after is None else str(after)}).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _accounts(engine, after, n):
    from sqlalchemy import text
    from kalillac_keys.owned import deadline_after, run
    return run(engine, lambda session: [row[0] for row in session.execute(
        text(LIST), {"after": None if after is None else str(after), "n": n}).all()],
        deadline=deadline_after(10.0), read_only=True)


def provision(service, engine, *, target: dict, checkpoint=None, batch=100, limit=None, stop_after=None):
    """Visit accounts in id order from the checkpoint. Returns the counts; raises Stopped (the checkpoint stays before
    the unfinished account) or Refused (a checkpoint of another target)."""
    from kalillac_keys import KeyOutcomeUnknown, KeyUnavailable
    counts = {"provisioned": 0, "already_present": 0, "refused_by_policy": 0}
    after, visited = read_checkpoint(checkpoint, target), 0
    while limit is None or visited < limit:
        accounts = _accounts(engine, after, batch if limit is None else min(batch, limit - visited))
        if not accounts:
            break
        for account in accounts:
            try:
                outcome, _state = service.provision(account)
            except KeyOutcomeUnknown as unknown:
                raise Stopped("unknown", unknown.code, counts) from None
            except KeyUnavailable as refused:
                if not refused.terminal:
                    raise Stopped("temporary" if refused.retryable else "refused", refused.code, counts) from None
                counts["refused_by_policy"] += 1           # a decision about the account: finished
            else:
                counts["provisioned" if outcome == "provisioned" else "already_present"] += 1
            after, visited = account, visited + 1
            write_checkpoint(checkpoint, target, after)    # only past a finished account
            if stop_after is not None and visited >= stop_after:
                return counts
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Kalillac existing-account key provisioning (ND-4)")
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--batch", type=int, default=100)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args(argv)
    if not 1 <= arguments.batch <= 1000 or (arguments.limit is not None and arguments.limit < 1):
        print("REFUSED: --batch must be 1 to 1000 and --limit positive")
        return 2
    from kalillac_keys import KeyStartupRefused, account_keys_enabled
    if not account_keys_enabled(os.environ):
        print("REFUSED: KALILLAC_ACCOUNT_KEYS is off")
        return 2
    try:
        from kalillac_keys.keyring import load_keyring
        from kalillac_keys.launcher import key_engine
        keyring, _synthetic = load_keyring(os.environ)
        target = target_of(keyring)
        if not arguments.apply:
            engine, _login = key_engine(os.environ)
            try:
                from sqlalchemy import text
                from kalillac_keys.owned import deadline_after, run
                after = read_checkpoint(arguments.checkpoint, target)
                remaining = run(engine, lambda session: session.execute(
                    text(COUNT), {"after": None if after is None else str(after)}).scalar_one(),
                    deadline=deadline_after(10.0), read_only=True)
            finally:
                engine.close()
            print(f"DRY_RUN accounts_to_visit={remaining} (nothing was activated, wrapped or written)")
            return 0
        from kalillac_keys.launcher import prepare
        started = prepare(os.environ, application=None, helpers=False)
    except (KeyStartupRefused, Refused) as refused:
        print("REFUSED: " + str(getattr(refused, "code", refused)))
        return 2
    except Exception as error:
        print("REFUSED: " + type(error).__name__)
        return 2
    try:
        counts = provision(started.service, started.engine, target=target, checkpoint=arguments.checkpoint,
                           batch=arguments.batch, limit=arguments.limit)
    except Refused as refused:
        print("REFUSED: " + str(refused))
        return 2
    except Stopped as stopped:
        done = " ".join(f"{name}={value}" for name, value in stopped.counts.items())
        if stopped.kind == "unknown":
            print(f"STOPPED_UNKNOWN code={stopped.code} {done}: rerun to resolve it from the database")
            return 3
        print(f"STOPPED code={stopped.code} {done}: the checkpoint is before the unfinished account; rerun")
        return 1
    finally:
        started.close()
    print("DONE " + " ".join(f"{name}={value}" for name, value in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
