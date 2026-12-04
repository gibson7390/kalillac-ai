"""Qualify a RESTORED Kalillac database before any service may use it (launch schema 0034). Read-only.

The disaster-recovery tool (deploy/recovery) restores a matched database and FileStore into a fresh, isolated
cluster and stops there: its receipt says `restored_isolated_review_required`. Two things must hold before a
restored database may serve, and this check proves both, changing nothing:

1. No service runs before qualification. The application's login roles stay NOLOGIN in the restored cluster
   (as the DR procedure creates them, and as the migration window's fence leaves them) until this check passes:
   every role given with --fenced-role, and every non-superuser login role that is a member of one, must be
   unable to log in, and no session of any non-superuser role may be open in the database.
2. The restore brings back no usable authentication authority. A historical point can hold sessions and
   one-time tokens that were revoked, used or expired in the live system after the point was taken. At the
   launch schema (accounts dormant) none may be live: no unrevoked, unexpired session; no unconsumed, unexpired
   password-reset or email-verification token; no open registration intent. The V1 account-security latch must
   still be `prepared` (V1 inactive). Invalidating live authentication material in place needs the V1
   authority (a later release, N2+); until that exists a restore that holds any is refused, never repaired.

It also checks the schema revision, that no prepared transaction remains, and that the tables Financial
Safeguards and billing would write are empty (--empty-table), as the release tooling requires while they are off.

Usage (as root; peer authentication, no password):
    python3 -I -B restorecheck.py --db-os-user postgres --database kalillac_dr_<id> \
        --revision 0034_commercial_checkout_fence --fenced-role kalillac_app [--fenced-role ...] \
        [--empty-table finance_ledger_buckets ...]
or, in a rehearsal as the cluster's OS user, against a private socket:
    python3 -I -B restorecheck.py --socket /path/socket --port 55482 --database ... (same checks)

Prints one JSON line per check (counts only, never a row) and RESTORE_QUALIFIED or RESTORE_REFUSED. Exit codes:
0 qualified; 2 refused; 1 the check itself failed. On RESTORE_QUALIFIED it prints the statements that lift the
fence (ALTER ROLE ... LOGIN); it never runs them.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys

NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
REVISION = re.compile(r"[A-Za-z0-9_.-]{1,32}")
SCHEMA = "kalillac"

# Live authentication material, by table: the predicate that makes a row usable.
AUTH_MATERIAL = {
    "live_sessions": ("account_sessions", "revoked_at IS NULL AND expires_at > pg_catalog.now()"),
    "live_password_reset_tokens": ("account_recovery_tokens", "consumed_at IS NULL AND expires_at > pg_catalog.now()"),
    "live_email_verification_tokens": ("account_email_verification_tokens",
                                       "consumed_at IS NULL AND expires_at > pg_catalog.now()"),
    "open_registration_intents": ("account_registration_intents",
                                  "consumed_at IS NULL AND superseded_at IS NULL AND expired_at IS NULL"
                                  " AND expires_at > pg_catalog.now()"),
}


class Refused(Exception):
    pass


def name(value, what):
    if not NAME.fullmatch(value or "") or value.startswith("pg_"):
        raise Refused(f"{what}: not a lowercase identifier")
    return value


def array(names):
    return "ARRAY[" + ",".join(f"'{n}'" for n in names) + "]::name[]" if names else "ARRAY[]::name[]"


def table_exists(table):
    return f"pg_catalog.to_regclass('{SCHEMA}.{table}') IS NOT NULL"


def queries(args):
    """(check, sql, expectation) in order. Each sql returns one value; names are validated identifiers."""
    fenced = array(args.fenced_role)
    yield ("revision", f"SELECT coalesce(string_agg(version_num, ','), '') FROM {SCHEMA}.alembic_version",
           lambda v: v == args.revision)
    yield ("prepared_transactions", "SELECT count(*) FROM pg_catalog.pg_prepared_xacts"
                                    " WHERE database = pg_catalog.current_database()", lambda v: v == "0")
    yield ("fenced_roles_present", f"SELECT count(*) FROM pg_catalog.pg_roles WHERE rolname = ANY ({fenced})",
           lambda v: v == str(len(args.fenced_role)))
    yield ("fenced_roles_that_can_log_in",
           "SELECT count(*) FROM pg_catalog.pg_roles r WHERE r.rolcanlogin AND NOT r.rolsuper AND"
           f" (r.rolname = ANY ({fenced}) OR EXISTS (SELECT 1 FROM pg_catalog.pg_roles g WHERE g.rolname = ANY ({fenced})"
           " AND pg_catalog.pg_has_role(r.oid, g.oid, 'MEMBER')))", lambda v: v == "0")
    yield ("application_sessions_open",
           "SELECT count(*) FROM pg_catalog.pg_stat_activity a JOIN pg_catalog.pg_roles r ON r.oid = a.usesysid"
           " WHERE a.datname = pg_catalog.current_database() AND a.pid <> pg_catalog.pg_backend_pid()"
           " AND NOT r.rolsuper", lambda v: v == "0")
    yield ("v1_latch_not_active",
           f"SELECT CASE WHEN {table_exists('account_security_activation')} THEN (SELECT count(*) FROM"
           f" {SCHEMA}.account_security_activation WHERE state <> 'prepared')::text ELSE '0' END", lambda v: v == "0")
    for check, (table, live) in AUTH_MATERIAL.items():
        yield (check, f"SELECT CASE WHEN {table_exists(table)} THEN"
                      f" (SELECT count(*) FROM {SCHEMA}.{table} WHERE {live})::text ELSE '0' END", lambda v: v == "0")
    for table in args.empty_table:
        yield (f"empty:{table}", f"SELECT CASE WHEN {table_exists(table)} THEN"
                                 f" (SELECT count(*) FROM {SCHEMA}.{table})::text ELSE 'absent' END",
               lambda v: v == "0")


class Psql:
    def __init__(self, args):
        psql = shutil.which("psql", path="/usr/lib/postgresql/16/bin:/usr/bin:/bin")
        if not psql:
            raise Refused("psql is required")
        self.argv = [psql, "-X", "-A", "-t", "-q", "-v", "ON_ERROR_STOP=1", "-d", args.database]
        if args.socket:
            self.argv += ["-h", args.socket, "-p", str(args.port)]
        if args.db_os_user:
            runuser = shutil.which("runuser", path="/usr/sbin:/usr/bin:/sbin:/bin")
            if not runuser:
                raise Refused("runuser is required")
            self.argv = [runuser, "-u", args.db_os_user, "--"] + self.argv

    def value(self, sql):
        result = subprocess.run(self.argv + ["-c", "BEGIN TRANSACTION READ ONLY", "-c", sql, "-c", "ROLLBACK"],
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=60, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        if result.returncode != 0:
            raise RuntimeError("psql failed: " + result.stderr.decode("utf-8", "replace").strip()[-300:])
        return result.stdout.decode("utf-8").strip()


def qualify(args, psql):
    results, refused = [], []
    for check, sql, ok in queries(args):
        value = psql.value(sql)
        passed = ok(value)
        results.append({"check": check, "value": value, "ok": passed})
        if not passed:
            refused.append(check)
    return results, refused


def main(argv=None, psql_factory=Psql):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database", required=True)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--fenced-role", action="append", default=[])
    parser.add_argument("--empty-table", action="append", default=[])
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--db-os-user")
    target.add_argument("--socket")
    parser.add_argument("--port", type=int, default=5432)
    args = parser.parse_args(argv)
    try:
        name(args.database, "--database")
        if args.db_os_user is not None:
            name(args.db_os_user, "--db-os-user")
        if args.socket is not None and not args.socket.startswith("/"):
            raise Refused("--socket must be an absolute path")
        if not REVISION.fullmatch(args.revision):
            raise Refused("--revision: invalid")
        if not args.fenced_role:
            raise Refused("name the application's login roles with --fenced-role")
        for role in args.fenced_role:
            name(role, "--fenced-role")
        for table in args.empty_table:
            name(table, "--empty-table")
        results, refused = qualify(args, psql_factory(args))
    except Refused as error:
        print(json.dumps({"status": "refused", "reason": str(error)}))
        print("RESTORE_REFUSED")
        return 2
    for result in results:
        print(json.dumps(result, sort_keys=True))
    if refused:
        print("RESTORE_REFUSED " + " ".join(refused))
        return 2
    print("RESTORE_QUALIFIED")
    print("To lift the fence (not run here): " + " ".join(f"ALTER ROLE {r} LOGIN;" for r in args.fenced_role))
    return 0


if __name__ == "__main__":
    sys.exit(main())
