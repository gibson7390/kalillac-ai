#!/usr/bin/env python3
"""Activated disaster-recovery rehearsal of the registration rebind on a real PostgreSQL 16 (as root, disposable).

    sudo python3 -I deploy/release/tests/registration-rebind-rehearsal.py --pg-bin /usr/lib/postgresql/16/bin \
        --app-python <venv python with requirements-database.txt> [--db-os-user postgres] [--pg-share DIR]

A recovery target registered as deploy/recovery's register-target does (socket-only cluster in its root, the
registration file beside it), a restored database whose receipt is ACTIVE, the protected files C2R writes, a fresh
offline operator key in the owner signer policy and a separate machine-attestation key. It proves, live:

  REBIND_UNSIGNED_REFUSED / REBIND_MACHINE_KEY_REFUSED    nothing written
  REBIND_INTERRUPTED_RETRY_WRITTEN                         a stop between link and unlink, completed by the retry
  APP_ACCEPTS_RECOVERED_TARGET                             the release's own checks, TARGET_SQL as kalillac_app
  CLONE_SAME_TARGET_TUPLE                                  a cold physical copy at the same root path and socket
  CLONE_REBIND_REFUSED / CLONE_APP_REFUSED                 refused: the registration is a copy
  UNREGISTERED_REBIND_REFUSED / UNREGISTERED_APP_REFUSED   refused: the registration is absent
  REGISTRATION_REBIND_REHEARSAL_PASS

Synthetic data only; no provider, network listener or production material. The cluster runs as --db-os-user; the
work directory under /run is removed at the end.
"""
import argparse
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

PORT = 55501
TID = secrets.token_hex(16)
DB = "kalillac_dr_" + TID[:16]
DEPLOYMENT = "kalillac-rehearsal"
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
    a = p.parse_args()
    if os.geteuid() != 0:
        raise SystemExit("run as root (disposable host)")
    bins, user = Path(a.pg_bin), a.db_os_user
    pw = pwd.getpwnam(user)
    env = {"PATH": "/usr/bin:/bin", **({"LD_LIBRARY_PATH": os.environ["LD_LIBRARY_PATH"]}
                                       if "LD_LIBRARY_PATH" in os.environ else {})}
    work = Path(tempfile.mkdtemp(prefix="kalillac-rebind-rehearsal.", dir="/run"))
    os.chmod(work, 0o755)
    root = work / "target"
    started = [False]

    def pg_ctl(action, *extra):
        run([bins / "pg_ctl", "-D", root / "pg", "-w", "-t", "30", *extra, action], user=user, env=env)
        started[0] = action == "start"

    def sql(statement, db="postgres"):
        return run([bins / "psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-h", root / "socket", "-p", PORT,
                    "-U", user, "-d", db, "-c", statement], user=user, env=env).stdout.strip()

    try:
        # --- the registered recovery target and its restored, activated database ----------------------------
        for name, mode in (("pg", 0o700), ("socket", 0o755)):
            (root / name).mkdir(parents=True, mode=mode)
            os.chown(root / name, pw.pw_uid, pw.pw_gid)
        os.chmod(root, 0o755)
        logs = work / "log"
        logs.mkdir()
        os.chown(logs, pw.pw_uid, pw.pw_gid)
        run([bins / "initdb", "-D", root / "pg", "-U", user, "--no-locale", "--encoding=UTF8",
             *(["-L", a.pg_share] if a.pg_share else [])], user=user, env=env)
        with open(root / "pg/postgresql.conf", "a") as conf:
            conf.write(f"\nlisten_addresses = ''\nunix_socket_directories = '{root}/socket'\nport = {PORT}\n")
        (root / "pg/pg_hba.conf").write_text(f"local all {user} peer\nlocal all kalillac_app scram-sha-256\n"
                                             "local all all reject\n")
        pg_ctl("start", "-l", logs / "pg.log")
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
        endpoint = f"{root}/socket:{PORT}"
        authorization.write_bytes((rr.HEADER + "\n" + "".join(f"{k}={v}\n" for k, v in zip(rr.AUTH_FIELDS, [
            POINT, target_identity, TID, DB, endpoint, DEPLOYMENT, activation["activation_id"],
            activation["evidence_sha256"]]))).encode())
        os.chmod(authorization, 0o600)
        o = argparse.Namespace(protected_dir=str(protected), authorization=str(authorization),
                               recovery_target=str(root), point=POINT, target_identity=target_identity, database=DB,
                               endpoint=endpoint, deployment_id=DEPLOYMENT, role="kalillac_registration")

        def receipt():
            return json.loads(sql(receipt_sql, db=DB))

        def sign(key):
            Path(str(authorization) + ".sig").unlink(missing_ok=True)
            run(["ssh-keygen", "-Y", "sign", "-n", rr.NAMESPACE, "-f", keys / key, authorization])

        def refused(label):
            try:
                rr.check(o, receipt())
            except rr.Refused as error:
                mark(f"{label} ({error})")
                return
            raise SystemExit(f"FAILED: {label} was not refused")

        def app(label_ok, label_refused, expect_accept):
            rebind = json.loads((protected / rr.REBIND_NAME).read_bytes())
            data = {"activation": activation, "evidence": json.loads(files[ra.FILES["evidence"]]), "rebind": rebind,
                    "password": password, "host": f"{root}/socket", "port": PORT, "db": DB}
            out = run([a.app_python, "-B", "-c", APP_CHECK], input=json.dumps(data),
                      env={**os.environ, "PYTHONPATH": os.pathsep.join(
                          [str(REPO / "candidate")] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH")
                                                       else []))}).stdout.strip()
            verdict, live = out.split()
            if (verdict == "APP_ACCEPTS") != expect_accept:
                raise SystemExit(f"FAILED: the release said {verdict} on {live}")
            mark(f"{label_ok if expect_accept else label_refused} live={live}")
            return live

        assert receipt()["state"] == "active_zero_legacy"
        refused("REBIND_UNSIGNED_REFUSED")
        sign("machine")
        refused("REBIND_MACHINE_KEY_REFUSED")
        assert not (protected / rr.REBIND_NAME).exists()
        sign("operator")
        assert rr.check(o, receipt()) == "REGISTRATION_REBIND_READY"
        assert rr.apply(o, receipt(), stop_at="linked") == "INTERRUPTED"
        assert rr.check(o, receipt()) == "REGISTRATION_REBIND_READY"
        assert rr.apply(o, receipt()) == "REGISTRATION_REBIND_WRITTEN"
        assert rr.apply(o, receipt()) == "REGISTRATION_REBIND_PRESENT"
        mark("REBIND_INTERRUPTED_RETRY_WRITTEN")
        live = app("APP_ACCEPTS_RECOVERED_TARGET", "", True)
        # --- a cold physical copy served at the same root path and socket endpoint ---------------------------
        pg_ctl("stop")
        original = work / "original-target"
        root.rename(original)
        run(["cp", "-a", original, root])                      # ownership and modes kept; inodes and ctime new
        pg_ctl("start", "-l", logs / "pg.log")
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
        if started[0]:
            run([bins / "pg_ctl", "-D", root / "pg", "-w", "-t", "30", "stop", "-m", "fast"], user=user, env=env,
                check=False)
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
