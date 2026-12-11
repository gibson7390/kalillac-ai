#!/usr/bin/env python3
"""Activated disaster-recovery rehearsal of the registration rebind on a real PostgreSQL 16 (as root, disposable).

    sudo python3 -I deploy/release/tests/registration-rebind-rehearsal.py --pg-bin /usr/lib/postgresql/16/bin \
        --app-python <venv python with requirements-database.txt> [--db-os-user postgres] [--app-os-user runner] \
        [--pg-share DIR]

A recovery target laid out as deploy/recovery's register-target leaves it (private, the recovery UID's: root, pg/,
socket/, the registration file), a socket-only cluster on a nondefault port run by the recovery (database) UID, a
restored database whose receipt is ACTIVE, the protected files C2R writes, a fresh offline operator key in the owner
signer policy and a separate machine-attestation key. The application runs as a third UID. It proves, live:

  REBIND_UNCUSTODIED_REFUSED                               the target is not yet in root custody
  CUSTODY_SUBSTITUTED_CLUSTER_REFUSED                      r2 finding 1 exactly: pg/ renamed and re-created beneath
                                                           the intact root and registration, by the recovery UID
  CUSTODY_SAME_PATH_CLONE_REFUSED                          a physical clone served at the same socket and port
  REGISTRATION_TARGET_CUSTODY                              root took custody of the target served by its own pg/
  CLUSTER_SUBSTITUTION_DENIED                              the recovery UID can no longer rename pg/ or socket/
  REBIND_MACHINE_KEY_REFUSED / REBIND_UNSIGNED_REFUSED     nothing written
  REBIND_INTERRUPTED_RETRY_WRITTEN                         a stop between link and unlink, completed by the retry
  APP_ACCEPTS_RECOVERED_TARGET                             the release's own checks as the application UID, over
                                                           the target's socket (TARGET_SQL as kalillac_app)
  APP_UID_PG_DENIED                                        the application UID cannot list or read pg/
  ROUTE_ENDPOINT_VERIFIED, ROUTE_RESTORECHECK_REGISTERED_ENDPOINT, ROUTE_WRONG_PORT_REFUSED,
  ROUTE_PSQL_RO_REGISTERED_ENDPOINT                        r2 finding 3: explicit socket and port, hostile PG* set
  BILLING_DISABLED_NO_OBLIGATIONS_PASS, BILLING_DISABLED_OUTSTANDING_REFUSED, BILLING_DISABLED_CLOSURE_REFUSED,
  BILLING_DISABLED_UNVERIFIABLE_REFUSED                    the C2R (billing off) path: restorecheck.py --obligations,
                                                           routed, on the target's real billing tables
  SOCKET_TAKEOVER_DENIED                                   the original stopped, the recovery UID cannot serve a
                                                           clone (or anything) at the registered socket
  CUSTODY_RESTART_BY_ROOT_VERIFIED / APP_ACCEPTS_AFTER_RESTART   root's restart procedure keeps the anchor
  CLONE_SAME_TARGET_TUPLE / CLONE_REBIND_REFUSED / CLONE_APP_REFUSED   a whole-root copy at the same path
  UNREGISTERED_REBIND_REFUSED / UNREGISTERED_APP_REFUSED   the registration absent
  REGISTRATION_REBIND_REHEARSAL_PASS

Synthetic data only; no provider, network listener or production material. The work directory under /run is
removed at the end.
"""
import argparse
import contextlib
import io
import json
import os
import pwd
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import registration_activation as ra  # noqa: E402
import registration_rebind as rr  # noqa: E402
import restorecheck  # noqa: E402

PORT = 55501
TID = secrets.token_hex(16)
DB = "kalillac_dr_" + TID[:16]
DEPLOYMENT = "kalillac-rehearsal"                  # the activation's (original) deployment
RECOVERY_DEPLOYMENT = "kalillac-rehearsal-recovery"  # a recovery is a new deployment
POINT = secrets.token_hex(16)
APP_CHECK = r'''
import json, sys
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from kalillac_accounts import registration_startup as rs
from kalillac_accounts.registration_crypto import RegistrationUnavailable
d = json.load(sys.stdin)
url = URL.create("postgresql+psycopg", username="kalillac_app", password=d["password"], host=d["host"],
                 port=d["port"], database=d["db"])
engine = create_engine(url)
with engine.connect() as c:
    live = c.execute(text(rs.TARGET_SQL)).scalar_one()
    who = c.execute(text("SELECT session_user")).scalar_one()
assert who == "kalillac_app"
try:
    rs._rebind_shape(d["activation"], d["evidence"], d["rebind"], live)
    rs._rebind_anchor(d["rebind"], url)
    rs._evidence_shape(d["activation"], d["evidence"], url, d["rebind"])
    if rs.serving_deployment(d["activation"], d["rebind"]) != d["recovery_deployment"]:
        raise RegistrationUnavailable()
    print("APP_ACCEPTS", live)
except RegistrationUnavailable:
    print("APP_REFUSED", live)
'''


def run(argv, *, user=None, env=None, input=None, check=True):
    prefix = ["/usr/sbin/runuser", "-u", user, "--"] if user else []
    done = subprocess.run(prefix + [str(a) for a in argv], env=env, input=input, capture_output=True, text=True)
    if check and done.returncode:
        raise SystemExit(f"FAILED: {argv[0]}: {done.stderr.strip()[-400:]}")
    return done


def mark(line):
    print(line, flush=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--pg-bin", required=True)
    p.add_argument("--pg-share")
    p.add_argument("--app-python", required=True)
    p.add_argument("--db-os-user", default="postgres")
    p.add_argument("--app-os-user", default="nobody")
    a = p.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("run as root (disposable host)")
    bins, user, app_user = Path(a.pg_bin), a.db_os_user, a.app_os_user
    pw, app_pw = pwd.getpwnam(user), pwd.getpwnam(app_user)
    if len({0, pw.pw_uid, app_pw.pw_uid}) != 3:
        raise SystemExit("root, the recovery UID and the application UID must be three different users")
    env = {"PATH": "/usr/bin:/bin", **({"LD_LIBRARY_PATH": os.environ["LD_LIBRARY_PATH"]}
                                       if "LD_LIBRARY_PATH" in os.environ else {})}
    work = Path(tempfile.mkdtemp(prefix="kalillac-rebind-rehearsal.", dir="/run"))
    os.chmod(work, 0o755)
    root = work / "target"
    socket_dir = root / "socket"
    own = work / "recovery-uid"                            # the recovery UID's own scratch space
    clone = own / "clone-pg"
    running = []                                           # data directories a postmaster was started for

    def pg_ctl(action, data=None, *extra, check=True):
        data = data or root / "pg"
        done = run([bins / "pg_ctl", "-D", data, "-w", "-t", "30", *extra, action], user=user, env=env, check=check)
        if action == "start" and not done.returncode:
            running.append(data)
        if action == "stop" and not done.returncode and data in running:
            running.remove(data)
        return done

    def sql(statement, db="postgres"):
        return run([bins / "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", socket_dir, "-p", PORT,
                    "-U", user, "-d", db, "-c", statement], user=user, env=env).stdout.strip()

    def as_db(*argv):
        return run(argv, user=user, env=env, check=False).returncode

    def stale_socket_removed():                            # root's part of a restart (the directory is root's)
        for name in (f".s.PGSQL.{PORT}", f".s.PGSQL.{PORT}.lock"):
            (socket_dir / name).unlink(missing_ok=True)

    try:
        # --- the target as register-target leaves it, its cluster and the restored, activated database --------
        for path in (root, root / "pg", socket_dir):
            path.mkdir(mode=0o700)
            os.chown(path, pw.pw_uid, pw.pw_gid)
        logs = work / "log"
        for path in (logs, own):
            path.mkdir(mode=0o700)
            os.chown(path, pw.pw_uid, pw.pw_gid)
        run([bins / "initdb", "-D", root / "pg", "-U", user, "--no-locale", "--encoding=UTF8",
             *(["-L", a.pg_share] if a.pg_share else [])], user=user, env=env)
        with open(root / "pg/postgresql.conf", "a") as conf:
            conf.write(f"\nlisten_addresses = ''\nunix_socket_directories = '{socket_dir}'\nport = {PORT}\n")
        (root / "pg/pg_hba.conf").write_text(f"local all {user} peer\nlocal all kalillac_app scram-sha-256\n"
                                             "local all all reject\n")
        pg_ctl("start", None, "-l", logs / "pg.log")
        password = secrets.token_urlsafe(24)
        sql(f"CREATE ROLE kalillac_app LOGIN PASSWORD '{password}'")
        sql(f"CREATE DATABASE {DB}")
        system_id = sql("SELECT system_identifier FROM pg_control_system()")
        info = root.stat()
        registration = root / rr.TARGET_REGISTRATION
        registration.write_text(json.dumps({"format": 1, "purpose": "isolated-rehearsal", "id": TID,
                                            "device": info.st_dev, "inode": info.st_ino, "database": DB,
                                            "port": PORT, "user": user, "system_id": system_id}))
        os.chmod(registration, 0o600)
        os.chown(registration, pw.pw_uid, pw.pw_gid)
        # The activated receipt as restored (synthetic C2R output; the schema's own guards are not under test).
        moment = datetime.now(timezone.utc).replace(microsecond=0)
        options = argparse.Namespace(schema="kalillac", deployment_id=DEPLOYMENT, database="kalillac",
                                     db_host="127.0.0.1", db_port=5432, stopped_release="a" * 40,
                                     lease_id=str(uuid.uuid4()), registration_role="kalillac_registration")
        activation, files = ra.documents(options, {"instance": str(uuid.uuid4()), "total": 3, "unverified": 0},
                                         secrets.token_urlsafe(32)[:43], moment, moment)
        sql("CREATE SCHEMA kalillac; CREATE TABLE kalillac.account_registration_activation (state text,"
            " database_instance_id uuid, activation_id uuid, cutover_id uuid, deployment_id text,"
            " evidence_sha256 text, legacy_unverified_count int)", db=DB)
        sql("INSERT INTO kalillac.account_registration_activation VALUES ('active_zero_legacy', "
            + ", ".join(f"'{activation[k]}'" for k in ("database_instance_id", "activation_id", "cutover_id",
                                                        "deployment_id", "evidence_sha256")) + ", 0)", db=DB)
        receipt_sql = ("SELECT json_build_object('state', state, 'database_instance_id', database_instance_id,"
                       " 'activation_id', activation_id, 'cutover_id', cutover_id, 'deployment_id', deployment_id,"
                       " 'evidence_sha256', evidence_sha256, 'legacy_unverified_count', legacy_unverified_count)"
                       " FROM kalillac.account_registration_activation")
        oid = sql(f"SELECT oid FROM pg_database WHERE datname = '{DB}'")
        target_identity = f"{system_id}:{oid}"
        protected = work / "protected"
        protected.mkdir(mode=0o750)
        for name, raw in files.items():
            if name == ra.FILES["credential"]:          # as the handoff's rotation issues it for the recovery deployment
                raw = rr.canonical({**json.loads(raw), "deployment_id": RECOVERY_DEPLOYMENT})
            (protected / name).write_bytes(raw)
            os.chmod(protected / name, 0o440)
        # --- the owner's offline signer policy and the machine-attestation allowlist (separate keys) ---------
        recovery = work / "etc/kalillac/recovery"
        recovery.mkdir(parents=True, mode=0o755)
        keys = work / "keys"
        keys.mkdir(mode=0o700)
        for name in ("operator", "machine"):
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", keys / name])
        op = (keys / "operator.pub").read_text().split()
        mach = (keys / "machine.pub").read_text().split()
        (recovery / "operator_signers").write_text(f'{rr.PRINCIPAL} namespaces="{rr.NAMESPACE}" {op[0]} {op[1]}\n')
        (recovery / "allowed_signers").write_text(f"kalillac-producer {mach[0]} {mach[1]}\n")
        rr.REGISTRATION_SIGNERS, rr.MACHINE_SIGNERS = str(recovery / "operator_signers"), str(recovery / "allowed_signers")
        authorization = work / "authorization"
        endpoint = f"{socket_dir}:{PORT}"
        authorization.write_bytes((rr.HEADER + "\n" + "".join(f"{k}={v}\n" for k, v in zip(rr.AUTH_FIELDS, [
            POINT, target_identity, TID, DB, endpoint, RECOVERY_DEPLOYMENT, activation["activation_id"],
            activation["evidence_sha256"]]))).encode())
        os.chmod(authorization, 0o600)
        o = argparse.Namespace(protected_dir=str(protected), authorization=str(authorization),
                               recovery_target=str(root), point=POINT, target_identity=target_identity, database=DB,
                               endpoint=endpoint, deployment_id=RECOVERY_DEPLOYMENT, role="kalillac_registration")

        def receipt():
            return json.loads(sql(receipt_sql, db=DB))

        def sign(key):
            Path(str(authorization) + ".sig").unlink(missing_ok=True)
            run(["ssh-keygen", "-Y", "sign", "-n", rr.NAMESPACE, "-f", keys / key, authorization])

        def refused(label, call=None, row=None):
            try:
                (call or (lambda: rr.check(o, row or receipt())))()
            except rr.Refused as error:
                mark(f"{label} ({error})")
                return
            raise SystemExit(f"FAILED: {label} was not refused")

        def app(label_ok, label_refused, expect_accept):
            rebind = json.loads((protected / rr.REBIND_NAME).read_bytes())
            data = {"activation": activation, "evidence": json.loads(files[ra.FILES["evidence"]]), "rebind": rebind,
                    "password": password, "host": str(socket_dir), "port": PORT, "db": DB,
                    "recovery_deployment": RECOVERY_DEPLOYMENT}
            out = run([a.app_python, "-B", "-c", APP_CHECK], user=app_user, input=json.dumps(data),
                      env={**os.environ, "PYTHONPATH": os.pathsep.join(
                          [str(REPO / "candidate")] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH")
                                                       else []))}).stdout.strip()
            verdict, live = out.split()
            if (verdict == "APP_ACCEPTS") != expect_accept:
                raise SystemExit(f"FAILED: the release said {verdict} on {live}")
            mark(f"{label_ok if expect_accept else label_refused} live={live} uid={app_pw.pw_uid}")
            return live

        assert receipt()["state"] == "active_zero_legacy"
        sign("operator")
        row = receipt()
        refused("REBIND_UNCUSTODIED_REFUSED", row=row)
        # --- r2 finding 1: before custody, the exact substitution and a same-path clone are refused ---------------
        assert as_db("mv", root / "pg", root / "pg-old") == 0 and as_db("mkdir", "-m", "700", root / "pg") == 0
        refused("CUSTODY_SUBSTITUTED_CLUSTER_REFUSED", lambda: rr.custody(str(root), DB))
        assert as_db("rmdir", root / "pg") == 0 and as_db("mv", root / "pg-old", root / "pg") == 0
        pg_ctl("stop")
        assert as_db("cp", "-a", root / "pg", clone) == 0                     # a cold physical copy
        pg_ctl("start", clone, "-l", logs / "clone.log")                      # served at the same socket and port
        if sql(f"SELECT (SELECT system_identifier FROM pg_control_system())::text || ':' || oid::text"
               f" FROM pg_database WHERE datname = '{DB}'") != target_identity:
            raise SystemExit("FAILED: the clone does not reproduce the target identity")
        refused("CUSTODY_SAME_PATH_CLONE_REFUSED", lambda: rr.custody(str(root), DB))
        pg_ctl("stop", clone)
        pg_ctl("start", None, "-l", logs / "pg.log")
        mark(rr.custody(str(root), DB))
        modes = [(os.lstat(x).st_uid, oct(os.lstat(x).st_mode & 0o777)) for x in (root, socket_dir, registration)]
        assert modes == [(0, "0o711"), (0, "0o711"), (0, "0o444")], modes
        if as_db("mv", root / "pg", root / "pg-old") == 0 or as_db("mkdir", root / "pg-new") == 0 \
                or as_db("mv", socket_dir, root / "socket-old") == 0:
            raise SystemExit("FAILED: the recovery UID can still substitute beneath the root")
        mark("CLUSTER_SUBSTITUTION_DENIED")
        # --- the signed rebind, interrupted and completed -----------------------------------------------------
        sign("machine")
        refused("REBIND_MACHINE_KEY_REFUSED")
        Path(str(authorization) + ".sig").unlink()
        refused("REBIND_UNSIGNED_REFUSED")
        assert not (protected / rr.REBIND_NAME).exists()
        sign("operator")
        assert rr.check(o, receipt()) == "REGISTRATION_REBIND_READY"
        assert rr.apply(o, receipt(), stop_at="linked") == "INTERRUPTED"
        assert rr.check(o, receipt()) == "REGISTRATION_REBIND_READY"
        assert rr.apply(o, receipt()) == "REGISTRATION_REBIND_WRITTEN"
        assert rr.apply(o, receipt()) == "REGISTRATION_REBIND_PRESENT"
        mark("REBIND_INTERRUPTED_RETRY_WRITTEN")
        live = app("APP_ACCEPTS_RECOVERED_TARGET", "", True)
        if run(["ls", root / "pg"], user=app_user, check=False).returncode == 0 \
                or run(["cat", root / "pg/PG_VERSION"], user=app_user, check=False).returncode == 0:
            raise SystemExit("FAILED: the application UID can read pg/")
        mark("APP_UID_PG_DENIED")
        # --- r2 finding 3: explicit routing, with every hostile libpq variable set ----------------------------
        hostile = {"PGHOST": "/nonexistent", "PGPORT": "5432", "PGHOSTADDR": "127.0.0.1", "PGDATABASE": "postgres"}
        route = run([sys.executable, "-I", "-B", HERE / "registration_rebind.py", "endpoint", "--recovery-target",
                     root, "--database", DB]).stdout.strip()
        assert route == f"ENDPOINT {socket_dir} {PORT}", route
        mark(f"ROUTE_ENDPOINT_VERIFIED {route}")
        tools = work / "tools"                    # psql through a wrapper only when the binaries need a library path
        tools.mkdir(mode=0o755)
        psql_tool = bins / "psql"
        if "LD_LIBRARY_PATH" in env:
            psql_tool = tools / "psql"
            psql_tool.write_text(f'#!/bin/sh\nLD_LIBRARY_PATH={env["LD_LIBRARY_PATH"]} exec {bins}/psql "$@"\n')
            os.chmod(psql_tool, 0o755)
        real_which = restorecheck.shutil.which
        restorecheck.shutil.which = lambda tool, **kw: str(psql_tool) if tool == "psql" else real_which(tool, **kw)
        os.environ.update(hostile)
        try:
            checked = restorecheck.Psql(argparse.Namespace(database=DB, db_os_user=user, socket=str(socket_dir),
                                                           port=PORT))
            seen = checked.value(rr_target_sql := "SELECT current_database() || ' ' || (SELECT system_identifier"
                                 " FROM pg_control_system())::text || ':' || (SELECT oid FROM pg_database"
                                 " WHERE datname = current_database())::text")
            assert seen == f"{DB} {target_identity}", seen
            mark(f"ROUTE_RESTORECHECK_REGISTERED_ENDPOINT {seen}")
            try:
                restorecheck.Psql(argparse.Namespace(database=DB, db_os_user=user, socket=str(socket_dir),
                                                     port=PORT + 1))
                raise SystemExit("FAILED: a wrong port was reached")
            except (restorecheck.Refused, RuntimeError) as error:
                mark(f"ROUTE_WRONG_PORT_REFUSED ({type(error).__name__})")
            lib = HERE / "lib.sh"
            # restore-handoff.sh's own line (an inherited PGHOSTADDR would override -h: libpq), then lib.sh psql_ro
            scrub = next(line for line in (HERE / "restore-handoff.sh").read_text().splitlines()
                         if line.startswith("for pg_variable in ${!PG@}; do unset"))
            shell = run(["bash", "-c", 'source "$1"; eval "$7"; [[ -z ${PGHOSTADDR:-} ]]; DB_OS_USER=$2 DB_NAME=$3; '
                         'PSQL_ROUTE=(-h "$4" -p "$5"); psql_ro "$6"', "rehearsal", lib, user, DB, socket_dir, PORT,
                         rr_target_sql, scrub],
                        env={**env, **hostile, "PATH": f"{tools}:{bins}:/usr/sbin:/usr/bin:/bin"}).stdout.strip()
            assert shell == f"{DB} {target_identity}", shell
            mark(f"ROUTE_PSQL_RO_REGISTERED_ENDPOINT {shell}")
            # --- the billing-disabled (C2R) recovery path: every live obligation count must be 0 -------------
            sql("CREATE TABLE kalillac.alembic_version (version_num text);"
                " INSERT INTO kalillac.alembic_version VALUES ('0039_billing_closure_guard');"
                " CREATE TABLE kalillac.account_billing (stripe_subscription_id text, subscription_status text,"
                " stripe_checkout_session_id text, checkout_attempt_id uuid, closure_operation_id uuid);"
                " CREATE TABLE kalillac.finance_reservations (state text);"
                " CREATE TABLE kalillac.billing_cases (review_status text);"
                " INSERT INTO kalillac.account_billing VALUES ('sub_x', 'canceled', NULL, NULL, NULL);"
                " INSERT INTO kalillac.finance_reservations VALUES ('settled');"
                " INSERT INTO kalillac.billing_cases VALUES ('closed')", db=DB)

            def obligations():
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    code = restorecheck.main(["--obligations", "--db-os-user", user, "--socket", str(socket_dir),
                                              "--port", str(PORT), "--database", DB,
                                              "--revision", "0039_billing_closure_guard"])
                return code, out.getvalue().strip().splitlines()[-1]
            assert obligations() == (0, f"OBLIGATIONS_NONE {target_identity}"), obligations()
            mark(f"BILLING_DISABLED_NO_OBLIGATIONS_PASS {obligations()[1]}")
            sql("UPDATE kalillac.account_billing SET stripe_checkout_session_id = 'cs_x'", db=DB)
            code, line = obligations()
            assert code == 2 and line == "OBLIGATIONS_OUTSTANDING pending_checkouts", line
            mark(f"BILLING_DISABLED_OUTSTANDING_REFUSED ({line})")
            sql("UPDATE kalillac.account_billing SET stripe_checkout_session_id = NULL,"
                " closure_operation_id = gen_random_uuid()", db=DB)
            code, line = obligations()
            assert code == 2 and line == "OBLIGATIONS_OUTSTANDING closures_in_progress", line
            mark(f"BILLING_DISABLED_CLOSURE_REFUSED ({line})")
            sql("UPDATE kalillac.account_billing SET closure_operation_id = NULL;"
                " DROP TABLE kalillac.billing_cases", db=DB)
            refusals = [obligations()]
            sql("CREATE TABLE kalillac.billing_cases (review_status text);"
                " UPDATE kalillac.alembic_version SET version_num = '0034_commercial_checkout_fence'", db=DB)
            refusals.append(obligations())
            assert all(r == (2, "OBLIGATIONS_UNVERIFIED") for r in refusals), refusals
            mark("BILLING_DISABLED_UNVERIFIABLE_REFUSED (a table missing; another revision)")
            sql("UPDATE kalillac.alembic_version SET version_num = '0039_billing_closure_guard'", db=DB)
            assert obligations()[0] == 0
        finally:
            restorecheck.shutil.which = real_which
            for key in hostile:
                os.environ.pop(key, None)
        # --- after custody the recovery UID cannot serve anything else at the registered socket ----------------
        pg_ctl("stop")
        if as_db("cp", "-a", root / "pg", own / "clone-2") != 0:
            raise SystemExit("FAILED: the clone could not be prepared")
        took = pg_ctl("start", own / "clone-2", "-l", logs / "clone-2.log", check=False)
        again = pg_ctl("start", None, "-l", logs / "pg.log", check=False)
        if not took.returncode or not again.returncode:
            raise SystemExit("FAILED: the recovery UID started a server at the custodied socket")
        mark("SOCKET_TAKEOVER_DENIED")
        # root's restart procedure: socket/ handed to the database UID for the start, then sealed again (custody)
        stale_socket_removed()
        os.chown(socket_dir, pw.pw_uid, pw.pw_gid)
        pg_ctl("start", None, "-l", logs / "pg.log")
        mark(rr.custody(str(root), DB).replace("REGISTRATION_TARGET_CUSTODY", "CUSTODY_RESTART_BY_ROOT_VERIFIED"))
        app("APP_ACCEPTS_AFTER_RESTART", "", True)
        # --- a whole-root cold copy at the same root path and socket endpoint --------------------------------
        pg_ctl("stop")
        stale_socket_removed()
        original = work / "original-target"
        root.rename(original)
        run(["cp", "-a", original, root])                      # ownership and modes kept; inodes and ctime new
        os.chown(socket_dir, pw.pw_uid, pw.pw_gid)            # (whoever controls the copy can start it)
        pg_ctl("start", None, "-l", logs / "pg.log")
        clone_live = sql(f"SELECT (SELECT system_identifier FROM pg_control_system())::text || ':' || oid::text"
                         f" FROM pg_database WHERE datname = '{DB}'")
        if clone_live != live or receipt()["state"] != "active_zero_legacy":
            raise SystemExit("FAILED: the clone does not reproduce the target tuple and receipt")
        mark(f"CLONE_SAME_TARGET_TUPLE {clone_live}")
        refused("CLONE_REBIND_REFUSED")
        app("", "CLONE_APP_REFUSED", False)
        (root / rr.TARGET_REGISTRATION).unlink()
        refused("UNREGISTERED_REBIND_REFUSED")
        app("", "UNREGISTERED_APP_REFUSED", False)
        mark("REGISTRATION_REBIND_REHEARSAL_PASS")
    finally:
        for data in list(running):
            run([bins / "pg_ctl", "-D", data, "-w", "-t", "30", "stop", "-m", "fast"], user=user, env=env,
                check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
