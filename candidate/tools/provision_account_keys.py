"""Operator command (stage S4, ND-4): give every eligible existing account its first data key.

Usage (from candidate/, with the application's settings and KALILLAC_ACCOUNT_KEYS on):
    python tools/provision_account_keys.py [--checkpoint PATH] [--batch N] [--limit N] [--apply]

"Existing-account provisioning": before any later stage converts an account's rows, the account gets its first key
through the same short, atomic, idempotent `ensure_account_key` transaction a new account uses. Nothing is converted
or encrypted here, and provisioning is separate from activation.

This process encrypts (each first key is one counted wrap), so it follows the launcher contract: it activates its
own cryptographic authority before the first key, in a fresh process started from outside, and refuses on a platform
where the boundary cannot be established. It starts no helper, so it starts no broker. The keyring and the key
schema pass the same startup checks the service runs.

Eligible: an account with no key state whose deletion is not pending. Eligibility is decided again by the database
inside each account's own transaction (the gate, then the account row), so an account whose deletion is requested
meanwhile is refused there and nothing is provisioned for it. A key that already exists, or that a concurrent caller
provisions first, is verified and reused, never replaced.

Retryable: accounts are visited in id order and the last finished id is written to the checkpoint file after every
batch (atomically). A rerun continues after it; without a checkpoint it simply starts again, which is safe because
every step is idempotent. An unknown COMMIT outcome stops the run without guessing: the next run resolves that
account from what the database holds.

Without --apply nothing is activated, wrapped or written: the eligible accounts are counted. Only counts are
printed, never an account id or a key. Exit codes: 0 finished (or dry run); 1 stopped on a failure or an unknown
outcome (rerun); 2 refused before any work.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

ELIGIBLE = ("SELECT u.id FROM kalillac.users u WHERE u.deletion_requested_at IS NULL"
            " AND NOT EXISTS (SELECT 1 FROM kalillac.account_key_state s WHERE s.user_id = u.id)"
            " AND (CAST(:after AS uuid) IS NULL OR u.id > CAST(:after AS uuid)) ORDER BY u.id LIMIT :n")
COUNT = ("SELECT count(*) FROM kalillac.users u WHERE u.deletion_requested_at IS NULL"
         " AND NOT EXISTS (SELECT 1 FROM kalillac.account_key_state s WHERE s.user_id = u.id)")


def read_checkpoint(path):
    if path is None or not path.exists():
        return None
    document = json.loads(path.read_text(encoding="utf-8"))
    if set(document) != {"format_version", "last_account"} or document["format_version"] != 1:
        raise ValueError("checkpoint")
    return uuid.UUID(document["last_account"])


def write_checkpoint(path, last) -> None:
    if path is None:
        return
    temporary = path.with_name(path.name + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, json.dumps({"format_version": 1, "last_account": str(last)}).encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)


def provision(service, session_factory, *, checkpoint=None, batch=100, limit=None, stop_after=None):
    """Visit eligible accounts in id order. Returns the counts; raises KeyOutcomeUnknown on an unknown COMMIT."""
    from sqlalchemy import text
    from kalillac_keys import KeyUnavailable
    counts = {"provisioned": 0, "already_present": 0, "refused": 0}
    after, visited = read_checkpoint(checkpoint), 0
    while limit is None or visited < limit:
        with session_factory() as session, session.begin():
            accounts = [row[0] for row in session.execute(text(ELIGIBLE), {
                "after": None if after is None else str(after),
                "n": batch if limit is None else min(batch, limit - visited)}).all()]
        if not accounts:
            break
        for account in accounts:
            before = service.state(account)
            try:
                state = service.ensure(account)
            except KeyUnavailable:
                counts["refused"] += 1                 # for example a deletion requested meanwhile: nothing written
            else:
                counts["provisioned" if before is None and state is not None else "already_present"] += 1
            after, visited = account, visited + 1
            if stop_after is not None and visited >= stop_after:
                write_checkpoint(checkpoint, after)
                return counts
        write_checkpoint(checkpoint, after)
    return counts


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Kalillac existing-account key provisioning (ND-4)")
    parser.add_argument("--checkpoint", type=Path)
    parser.add_argument("--batch", type=int, default=100)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--apply", action="store_true")
    arguments = parser.parse_args(argv)
    if not 1 <= arguments.batch <= 1000 or (arguments.limit is not None and arguments.limit < 1):
        print("REFUSED: --batch must be 1 to 1000 and --limit positive")
        return 2
    from kalillac_keys import KeyOutcomeUnknown, KeyStartupRefused, account_keys_enabled
    if not account_keys_enabled(os.environ):
        print("REFUSED: KALILLAC_ACCOUNT_KEYS is off")
        return 2
    try:
        from kalillac_db.engine import get_session_factory
        factory = get_session_factory()
        if factory is None:
            print("REFUSED: the database is not enabled")
            return 2
        if not arguments.apply:
            from sqlalchemy import text
            with factory() as session, session.begin():
                eligible = session.execute(text(COUNT)).scalar_one()
            print(f"DRY_RUN eligible={eligible} (nothing was activated, wrapped or written)")
            return 0
        from kalillac_keys.launcher import prepare
        started = prepare(os.environ, application=None, session_factory=factory, helpers=False)
    except KeyStartupRefused as refused:
        print("REFUSED: " + str(refused.code))
        return 2
    except Exception as error:
        print("REFUSED: " + type(error).__name__)
        return 2
    try:
        counts = provision(started.service, factory, checkpoint=arguments.checkpoint, batch=arguments.batch,
                           limit=arguments.limit)
    except KeyOutcomeUnknown:
        print("STOPPED: a COMMIT outcome is unknown; rerun to resolve it from the database")
        return 1
    except Exception as error:
        print("STOPPED: " + type(error).__name__)
        return 1
    finally:
        started.close()
    print("DONE " + " ".join(f"{name}={value}" for name, value in counts.items()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
