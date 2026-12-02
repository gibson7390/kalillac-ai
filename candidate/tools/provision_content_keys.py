"""Operator command (stage S4): a synthetic development keyring, and registering a keyring's deployment and KEKs.

Usage (from candidate/, with the application's settings):
    python tools/provision_content_keys.py synthetic-keyring --out PATH --deployment-id UUID --database-instance-id UUID
    python tools/provision_content_keys.py register --admin-url-file PATH [--apply]

synthetic-keyring writes a keyring of fresh random keys (one KEK, kek-v1) to PATH, which must not exist, with mode
0600. It is a development keyring: it has no custody, no escrow and no recovery copy, so it must never protect real
customer data. Production key provisioning (escrow before use, custodians, the unlock tool) is a later stage.

register reads the keyring named by KALILLAC_CONTENT_KEYRING_FILE exactly as the service does and, in ONE owned
transaction (the accepted governed semantics: one absolute deadline, outcome only from an acknowledged COMMIT):

1. takes the service gate (shared), then binds itself to the target before any write: the database's instance
   identity (the registration receipt) must be the keyring's, and a deployment already recorded must be the
   keyring's. Otherwise nothing is written;
2. as the key-maintenance role (reached from the administrative login through the owner, SET only), records the
   deployment identity and each KEK version's key check value, oldest first, so the keyring's active KEK is the
   database's active version. Each function takes the service gate first.

Only a synthetic keyring is accepted at this stage (unsupported_mode otherwise). Every step is idempotent: a repeat
reports `exists`. Without --apply the transaction is rolled back at the end (a dry run). Nothing is printed but
outcomes: never a key, a check value or a URL.

Exit codes: 0 applied, or the dry run passed; 1 not applied (a failure before COMMIT: nothing was written; rerun);
2 refused before any change; 3 OUTCOME_UNKNOWN: COMMIT was sent and not acknowledged, so it may or may not have been
applied: rerun, which is safe and reports what the database holds. Writing or testing this tool is not authorization
to run it against production.
"""
from __future__ import annotations

import argparse
import base64
import ipaddress
import json
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

DEADLINE_SECONDS = 30.0


class Refused(Exception):
    pass


class _DryRun(Exception):
    def __init__(self, outcomes):
        super().__init__("dry run")
        self.outcomes = outcomes


def synthetic_keyring(out: Path, deployment_id: str, database_instance_id: str, random=os.urandom) -> None:
    for value in (deployment_id, database_instance_id):
        if str(uuid.UUID(value)) != value:
            raise Refused("identities must be canonical UUIDs")
    def key():
        return base64.b64encode(random(32)).decode()
    document = {"format_version": 2, "deployment_id": deployment_id, "database_instance_id": database_instance_id,
                "active_kek": "kek-v1", "keks": [{"version": "kek-v1", "key_b64": key()}],
                "telemetry_pepper_b64": key(), "search_cursor_key_b64": key()}
    raw = json.dumps(document, indent=1).encode()
    from kalillac_keys.keyring import parse_keyring
    parse_keyring(raw)                                    # exactly what the service will accept
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
    finally:
        os.close(fd)


def admin_params(url: str, application_name: str = "kalillac-key-provisioning") -> dict:
    """A governable target from an administrative URL: one literal IP address (or a socket directory) and an explicit
    sslmode, exactly as the governed engine requires. Raises Refused naming the problem, never a value."""
    from sqlalchemy.engine import make_url
    try:
        parsed = make_url(url)
    except Exception:
        raise Refused("the administrative URL is not a database URL") from None
    query = dict(parsed.query)
    host = query.pop("host", None) or parsed.host
    sslmode = query.pop("sslmode", None)
    if query or not host or not parsed.database or not parsed.username or sslmode is None:
        raise Refused("the administrative URL needs a host, a database, a user and an explicit sslmode, nothing else")
    params = {"host": host, "port": str(parsed.port or 5432), "dbname": parsed.database, "user": parsed.username,
              "password": parsed.password or "", "sslmode": sslmode, "target_session_attrs": "any",
              "load_balance_hosts": "disable", "gssencmode": "disable", "application_name": application_name}
    if host.startswith("/"):
        params["hostaddr"] = ""
    else:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise Refused("the administrative URL's host must be one literal IP address or a socket directory") from None
        params["hostaddr"] = host
    return params


def register(engine, keyring, *, synthetic: bool, apply: bool, deadline: float | None = None, cancelled=None) -> list:
    """One owned transaction on `engine` (an administrative login that can SET ROLE to the owner). Returns the
    outcomes once COMMIT is acknowledged (apply) or once the dry run rolled back. Raises Refused (nothing written),
    KeyUnavailable (nothing committed) or KeyOutcomeUnknown (COMMIT not acknowledged)."""
    from sqlalchemy import text
    from kalillac_db.migration_roles import key_maintenance_role, migration_owner_role
    from kalillac_keys.owned import deadline_after, run
    from kalillac_keys.service import keyring_check_values
    if not synthetic:
        raise Refused("unsupported_mode: only a synthetic development keyring is accepted at this stage")
    values = keyring_check_values(keyring)
    order = sorted(values, key=lambda version: int(version[5:]))
    if order[-1] != keyring.active_kek:
        raise Refused("the keyring's active KEK must be its newest version")
    owner, maintenance = migration_owner_role(), key_maintenance_role()

    def work(session):
        # 0. The service gate first (shared), as the key-maintenance role, before anything else is read or locked.
        session.execute(text("SET LOCAL ROLE " + owner))
        session.execute(text("SET LOCAL ROLE " + maintenance))
        session.execute(text("SELECT kalillac.service_gate_shared()"))
        # 1. The target, before any write: this database instance and deployment are the keyring's (read as the owner).
        session.execute(text("SET LOCAL ROLE " + owner))
        instance = session.execute(text("SELECT database_instance_id FROM kalillac.account_registration_activation"
                                        " WHERE singleton_id = 1")).all()
        if len(instance) != 1 or instance[0][0] != keyring.database_instance_id:
            raise Refused("wrong_target: this database is not the keyring's database instance")
        recorded = session.execute(text("SELECT deployment_id FROM kalillac.content_deployment")).all()
        if recorded and [row[0] for row in recorded] != [keyring.deployment_id]:
            raise Refused("deployment_mismatch: this database belongs to another deployment")
        # 2. As the key-maintenance role; every function takes the service gate first (again, shared).
        session.execute(text("SET LOCAL ROLE " + maintenance))
        outcomes = []
        outcome = session.execute(text("SELECT * FROM kalillac.initialize_content_deployment(:d)"),
                                  {"d": keyring.deployment_id}).scalar_one()
        outcomes.append(("deployment", outcome))
        if outcome not in ("initialized", "exists"):
            raise Refused("deployment_mismatch: this database belongs to another deployment")
        for version in order:
            # The provisioning identity is derived from the registration itself, so a repeat is recognized.
            provisioning = uuid.uuid5(uuid.NAMESPACE_OID, f"kalillac-s4:{keyring.deployment_id}:{version}")
            outcome = session.execute(text("SELECT * FROM kalillac.register_key_version(:k, :c, :p)"),
                                      {"k": version, "c": values[version], "p": provisioning}).scalar_one()
            outcomes.append((version, outcome))
            if outcome not in ("registered", "exists"):
                raise Refused(f"{version} was refused ({outcome})")
        if not apply:
            raise _DryRun(outcomes)                         # rolled back: nothing is committed
        return outcomes
    try:
        return run(engine, work, deadline=deadline if deadline is not None else deadline_after(DEADLINE_SECONDS),
                   cancelled=cancelled)
    except _DryRun as dry:
        return dry.outcomes


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Kalillac content-key provisioning (development keyring)")
    commands = parser.add_subparsers(dest="command", required=True)
    synthetic = commands.add_parser("synthetic-keyring")
    synthetic.add_argument("--out", type=Path, required=True)
    synthetic.add_argument("--deployment-id", required=True)
    synthetic.add_argument("--database-instance-id", required=True)
    registering = commands.add_parser("register")
    registering.add_argument("--admin-url-file", type=Path, required=True)
    registering.add_argument("--apply", action="store_true")
    arguments = parser.parse_args(argv)
    from kalillac_keys import KeyOutcomeUnknown, KeyStartupRefused, KeyUnavailable
    try:
        if arguments.command == "synthetic-keyring":
            synthetic_keyring(arguments.out, arguments.deployment_id, arguments.database_instance_id)
            print("SYNTHETIC_KEYRING_WRITTEN (development only: no custody, no escrow)")
            return 0
        from kalillac_db.governed import GovernedError, create_owned_engine
        from kalillac_keys.keyring import load_keyring
        keyring, synthetic_mode = load_keyring(os.environ)
        if not synthetic_mode:
            raise Refused("unsupported_mode: only a synthetic development keyring is accepted at this stage")
        params = admin_params(arguments.admin_url_file.read_text(encoding="utf-8").strip())
        try:
            engine = create_owned_engine(params, pool_size=1)
        except GovernedError:
            raise Refused("the administrative target is not governable") from None
        try:
            outcomes = register(engine, keyring, synthetic=synthetic_mode, apply=arguments.apply)
        finally:
            engine.close()
        for name, outcome in outcomes:
            print(f"{name}: {outcome}")
        print("APPLIED" if arguments.apply else "DRY_RUN_PASSED (nothing was changed)")
        return 0
    except (Refused, KeyStartupRefused) as refused:
        print(f"REFUSED: {getattr(refused, 'code', refused)}")
        return 2
    except KeyOutcomeUnknown:
        print("OUTCOME_UNKNOWN: COMMIT was sent and not acknowledged; rerun to read what the database holds")
        return 3
    except KeyUnavailable as failed:
        print(f"NOT_APPLIED: {failed.code} (nothing was committed; rerun)")
        return 1
    except Exception as error:
        print(f"NOT_APPLIED: {type(error).__name__} (nothing was committed; rerun)")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
