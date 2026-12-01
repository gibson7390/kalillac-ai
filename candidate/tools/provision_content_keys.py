"""Operator command (stage S4): a synthetic development keyring, and registering a keyring's deployment and KEKs.

Usage (from candidate/, with the application's settings):
    python tools/provision_content_keys.py synthetic-keyring --out PATH --deployment-id UUID --database-instance-id UUID
    python tools/provision_content_keys.py register --admin-url-file PATH [--apply]

synthetic-keyring writes a keyring of fresh random keys (one KEK, kek-v1) to PATH, which must not exist, with mode
0600. It is a development keyring: it has no custody, no escrow and no recovery copy, so it must never protect real
customer data. Production key provisioning (escrow before use, custodians, the unlock tool) is a later stage.

register reads the keyring named by KALILLAC_CONTENT_KEYRING_FILE exactly as the service does and, in ONE transaction
as the key-maintenance role (reached from the administrative login through the owner, SET only), records the
deployment identity and each KEK version's key check value, oldest first, so the keyring's active KEK is the
database's active version. Every step is idempotent: a repeat reports `exists`. Without --apply the transaction is
rolled back at the end (a dry run). Nothing is printed but outcomes: never a key, a check value or a URL.

Writing or testing this tool is not authorization to run it against production. Exit codes: 0 done or dry run
passed; 1 failed and rolled back; 2 refused before any change.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class Refused(Exception):
    pass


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


def register(connection, keyring, *, apply: bool) -> list:
    """One transaction on connection (an administrative login that can SET ROLE to the owner). Returns the outcomes."""
    from sqlalchemy import text
    from kalillac_db.migration_roles import key_maintenance_role, migration_owner_role
    from kalillac_keys.service import keyring_check_values
    values = keyring_check_values(keyring)
    order = sorted(values, key=lambda version: int(version[5:]))
    if order[-1] != keyring.active_kek:
        raise Refused("the keyring's active KEK must be its newest version")
    outcomes = []
    transaction = connection.begin()
    try:
        connection.exec_driver_sql("SET LOCAL lock_timeout = '5s'")
        connection.exec_driver_sql("SET LOCAL statement_timeout = '60s'")
        connection.exec_driver_sql("SET LOCAL ROLE " + migration_owner_role())
        connection.exec_driver_sql("SET LOCAL ROLE " + key_maintenance_role())
        outcome = connection.execute(text("SELECT * FROM kalillac.initialize_content_deployment(:d)"),
                                     {"d": keyring.deployment_id}).scalar_one()
        outcomes.append(("deployment", outcome))
        if outcome not in ("initialized", "exists"):
            raise Refused("the database belongs to another deployment")
        for version in order:
            # The provisioning identity is derived from the registration itself, so a repeat is recognized.
            provisioning = uuid.uuid5(uuid.NAMESPACE_OID, f"kalillac-s4:{keyring.deployment_id}:{version}")
            outcome = connection.execute(text("SELECT * FROM kalillac.register_key_version(:k, :c, :p)"),
                                         {"k": version, "c": values[version], "p": provisioning}).scalar_one()
            outcomes.append((version, outcome))
            if outcome not in ("registered", "exists"):
                raise Refused(f"{version} was refused ({outcome})")
        if apply:
            transaction.commit()
        else:
            transaction.rollback()
        return outcomes
    except BaseException:
        if transaction.is_active:
            transaction.rollback()
        raise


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
    try:
        if arguments.command == "synthetic-keyring":
            synthetic_keyring(arguments.out, arguments.deployment_id, arguments.database_instance_id)
            print("SYNTHETIC_KEYRING_WRITTEN (development only: no custody, no escrow)")
            return 0
        from sqlalchemy import create_engine
        from kalillac_keys.keyring import load_keyring
        keyring, _synthetic = load_keyring(os.environ)
        engine = create_engine(arguments.admin_url_file.read_text(encoding="utf-8").strip(), hide_parameters=True)
        try:
            with engine.connect() as connection:
                for name, outcome in register(connection, keyring, apply=arguments.apply):
                    print(f"{name}: {outcome}")
        finally:
            engine.dispose()
        print("APPLIED" if arguments.apply else "DRY_RUN_PASSED (nothing was changed)")
        return 0
    except Refused as refused:
        print(f"REFUSED: {refused}")
        return 2
    except Exception as error:
        print(f"FAILED: {type(error).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
