"""Provision the two roles an EXISTING Kalillac database needs before it migrates past 0021 (T-6).

Production was provisioned at 0015 with the owner, runtime, registration, migration and V1 service (S)
and executor (E) roles. Two later migrations need roles nothing on that cluster created:
  * 0022 requires the V1 operator role P (KALILLAC_V1_SECURITY_OPERATOR_ROLE): it must exist, be NOLOGIN
    and NOINHERIT, hold no attribute (SUPERUSER, CREATEDB, CREATEROLE, REPLICATION, BYPASSRLS), be a member
    of no role and have no member, and own or be granted nothing in the cluster's shared catalog or this
    database. The migration verifies all of this and never creates a role, so without P it stops.
  * 0032 grants the owner administration privileges to KALILLAC_ADMIN_ROLE (D) when that is set: NOLOGIN,
    no attribute, a member of no role. Optional: unset, 0032 grants nothing and the owner administration
    server refuses to start, which N1 does not run.

Usage (as root on the database host; peer authentication as the database OS user, no password):
    python3 -I -B provision_roles.py plan  --db-os-user postgres --database kalillac --operator-role P [--admin-role D]
    python3 -I -B provision_roles.py apply --db-os-user postgres --database kalillac --operator-role P [--admin-role D]
(a rehearsal cluster, as its own OS user: --socket <dir> --port <port> instead of --db-os-user)

`plan` reads the catalog and reports, per role, absent / ready / WRONG (with the reason); it changes
nothing. `apply` creates each absent role with exactly the required shape, in one transaction, and then
checks every role again; an existing role of the wrong shape is refused (exit 2) and never altered, and
nothing is created. Each name must be a lowercase identifier, not pg_*, and the two names must differ.
Roles are cluster-wide: creating one is the only change. This tool grants nothing; the migrations do.
It is for a database still below 0022: once 0022 has granted P its functions, P "owns or is granted
something" and is reported WRONG, by design (nothing here may change a role a migration has bound).

Writing or testing this tool is not authorization to run it against production (OAG gates in the
release preparation, 05).
Exit codes: 0 ready (plan: every role ready or absent and creatable; apply: every role ready);
2 refused; 1 failed.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys

NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
ATTRIBUTES = "NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS"


class Refused(Exception):
    pass


def role_name(value, what):
    if not NAME.fullmatch(value or "") or value.startswith("pg_"):
        raise Refused(f"{what} must be a lowercase identifier that does not start with pg_")
    return value


# One row per role: exists, and each property the migrations check. Names are validated identifiers.
def state_query(names):
    values = ", ".join(f"('{n}')" for n in names)
    return f"""
SELECT pg_catalog.json_agg(pg_catalog.json_build_object(
  'name', w.name,
  'exists', r.oid IS NOT NULL,
  'login', COALESCE(r.rolcanlogin, false),
  'inherit', COALESCE(r.rolinherit, false),
  'attributes', COALESCE(r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR r.rolbypassrls, false),
  'member_of', COALESCE((SELECT count(*) FROM pg_catalog.pg_auth_members m WHERE m.member = r.oid), 0),
  'members', COALESCE((SELECT count(*) FROM pg_catalog.pg_auth_members m WHERE m.roleid = r.oid), 0),
  'dependencies', COALESCE((SELECT count(*) FROM pg_catalog.pg_shdepend d
                            WHERE d.refclassid = 'pg_catalog.pg_authid'::pg_catalog.regclass AND d.refobjid = r.oid
                              AND d.dbid IN (0, (SELECT oid FROM pg_catalog.pg_database
                                                 WHERE datname = pg_catalog.current_database()))), 0)
) ORDER BY w.name)
FROM (VALUES {values}) AS w(name) LEFT JOIN pg_catalog.pg_roles r ON r.rolname = w.name"""


def problems(row, kind):
    """Reasons an existing role cannot serve as `kind` (operator: 0022's rules; admin: 0032's)."""
    found = []
    if row["login"]:
        found.append("can log in")
    if row["attributes"]:
        found.append("has a role attribute")
    if row["member_of"]:
        found.append("is a member of another role")
    if kind == "operator":
        if row["inherit"]:
            found.append("inherits")
        if row["members"]:
            found.append("has members")
        if row["dependencies"]:
            found.append("owns or is granted something")
    return found


def create_statement(name):
    return (f"DO $kalillac_role$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = '{name}') "
            f"THEN CREATE ROLE {name} {ATTRIBUTES}; END IF; END $kalillac_role$")


def assess(rows, wanted):
    report, wrong = [], False
    by_name = {row["name"]: row for row in rows}
    for name, kind in wanted:
        row = by_name.get(name)
        if row is None:
            raise Refused("the catalog report is incomplete")
        if not row["exists"]:
            report.append({"role": kind, "name": name, "state": "absent"})
            continue
        reasons = problems(row, kind)
        wrong = wrong or bool(reasons)
        report.append({"role": kind, "name": name, "state": "WRONG" if reasons else "ready", "reasons": reasons})
    return report, wrong


class Psql:
    def __init__(self, args):
        psql = shutil.which("psql", path="/usr/lib/postgresql/16/bin:/usr/bin:/bin:/usr/local/bin")
        if not psql:
            raise Refused("psql is required")
        self.prefix = [psql, "-X", "-A", "-t", "-q", "-v", "ON_ERROR_STOP=1", "-d", role_name(args.database, "--database")]
        if args.socket:
            self.prefix += ["-h", args.socket, "-p", str(args.port)]
        if args.db_os_user:
            runuser = shutil.which("runuser", path="/usr/sbin:/usr/bin:/sbin:/bin")
            if not runuser:
                raise Refused("runuser is required")
            self.prefix = [runuser, "-u", role_name(args.db_os_user, "--db-os-user"), "--"] + self.prefix

    def run(self, sql, *, read_only):
        argv = self.prefix + ["-1"]
        if read_only:
            argv += ["-c", "SET TRANSACTION READ ONLY"]
        argv += ["-c", sql]
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                check=False, timeout=60, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        if result.returncode != 0:
            raise RuntimeError("psql failed: " + result.stderr.decode("utf-8", "replace").strip()[-300:])
        return result.stdout.decode("utf-8").strip()


def run(action, wanted, psql):
    names = [name for name, _ in wanted]
    rows = json.loads(psql.run(state_query(names), read_only=True))
    report, wrong = assess(rows, wanted)
    if wrong:
        return report, 2
    if action == "plan":
        return report, 0
    absent = [entry["name"] for entry in report if entry["state"] == "absent"]
    if absent:
        psql.run("; ".join(create_statement(name) for name in absent), read_only=False)
    report, wrong = assess(json.loads(psql.run(state_query(names), read_only=True)), wanted)
    if wrong or any(entry["state"] != "ready" for entry in report):
        return report, 1
    return report, 0


def main(argv=None, psql_factory=Psql):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=("plan", "apply"))
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--db-os-user")
    target.add_argument("--socket")   # a rehearsal cluster's private socket directory, as its own OS user
    parser.add_argument("--port", type=int, default=5432)
    parser.add_argument("--database", required=True)
    parser.add_argument("--operator-role", required=True)
    parser.add_argument("--admin-role")
    args = parser.parse_args(argv)
    try:
        wanted = [(role_name(args.operator_role, "--operator-role"), "operator")]
        if args.admin_role is not None:
            wanted.append((role_name(args.admin_role, "--admin-role"), "admin"))
            if wanted[0][0] == wanted[1][0]:
                raise Refused("the operator and administration roles must differ")
        if args.socket is not None and not args.socket.startswith("/"):
            raise Refused("--socket must be an absolute path")
        report, status = run(args.action, wanted, psql_factory(args))
    except Refused as error:
        print(json.dumps({"status": "refused", "reason": str(error)}))
        return 2
    for entry in report:
        print(json.dumps(entry, sort_keys=True))
    print(json.dumps({"status": {0: "ready", 1: "failed", 2: "refused"}[status], "action": args.action}))
    return status


if __name__ == "__main__":
    sys.exit(main())
