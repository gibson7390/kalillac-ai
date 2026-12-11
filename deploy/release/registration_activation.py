"""Registration V2 activation of an EXISTING deployment (R-a, owner decisions R1-R3, 2026-12-09).

Run only by reconfigure.sh, as root, when a profile turns KALILLAC_ACCOUNT_REGISTRATION_V2_ENABLED on while the
database's registration activation is still `unactivated`. reconfigure.sh has by then checked the owner's approval
(naming a verified recovery point of this deployment), set the edge traffic fence, and stopped the service and every
writer unit. It is never a standalone command against production.

    python3 -I -B registration_activation.py plan  <options>   read-only: every precondition; changes nothing
    python3 -I -B registration_activation.py apply <options>   the activation (below)
    python3 -I -B registration_activation.py undo  <options>   before the activation is recorded only: put back the
                                                               registration login and remove this run's files

`apply`, in this order (the release's tools/provision_deployment.py does the same for a NEW database):
  1. preconditions, each refusing with nothing changed: the activation row `unactivated` (policy 1); the V1 latch
     `active`; no account without a verified email; no session of the runtime or registration login in the
     database; the registration role a LOGIN role without attributes or inheritance; the protected directory and
     every ancestor root-owned, without group or other write and without POSIX ACLs; none of the four files present;
  2. new material: the registration keyring and a new registration password (32 random bytes, canonical unpadded
     base64url, the form the release's credential loader requires);
  3. the previous login saved (the server's SCRAM verifier and the LoadCredential file, root-only, in the run
     directory), then the four protected files written (root:<service group> 0440, one link, fsync, rename): the
     keyring, the activation receipt, its evidence and the JSON database credential, each bound to this database
     instance and deployment;
  4. the registration role's password replaced by its SCRAM-SHA-256 verifier (never the password, never in a log)
     and the server's stored verifier shown to accept the new password and refuse the previous one; then the
     LoadCredential file replaced with the same password (root 600, one link, fsync, rename);
  5. proofs before anything irreversible: the registration login authenticates over TCP to the service's own
     endpoint as itself with SCRAM (system_user = scram-sha-256:<role>); the service user reads the four files with
     the RELEASE's own strict loader (kalillac_accounts.registration_files.read_protected), the keyring parses, the
     evidence digest and the credential's role, instance, deployment and password digest match;
  6. THE POINT OF NO RETURN: the activation row moved unactivated -> active_zero_legacy as the schema owner, in one
     transaction; the database's own guard (migration 0021) counts the unverified accounts again under the row lock;
  7. the recorded row read back and compared with the receipt.
The service is started by reconfigure.sh afterwards; the release's registration bootstrap and
GET /api/account/registration-contract (email-first-v1) are verified there before the edge is opened.

Last line: REGISTRATION_ACTIVATION_READY (plan), REGISTRATION_ACTIVATED <activation id> (apply), UNDONE (undo),
REFUSED: <reason> (exit 2, nothing changed), or FAILED: <reason> (exit 1). After a FAILED apply the run directory's
`committed` file says whether step 6 happened: absent, `undo` restores the previous state; present, the activation
is recorded and only a restore of the recovery point returns the deployment to registration off.
No password, key or verifier is printed.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import uuid

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from credential_probe import scram_matches  # noqa: E402

FILES = {"keyring": "registration-keyring.json", "activation": "registration-activation.json",
         "evidence": "registration-activation.json.evidence.json", "credential": "registration-credential.json"}
SCHEMA_REVISION = "0011_registration_intents"   # the receipt's fixed value (registration_startup.bootstrap)
NAME = re.compile(r"[a-z_][a-z0-9_]{0,62}")
DEPLOYMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
SHA = re.compile(r"[0-9a-f]{40}")
HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}")
SCRAM = re.compile(r"SCRAM-SHA-256\$4096:[A-Za-z0-9+/]{22}==\$[A-Za-z0-9+/]{43}=:[A-Za-z0-9+/]{43}=")
ACL_XATTRS = ("system.posix_acl_access", "system.posix_acl_default")


class Refused(Exception):
    pass


class Failed(Exception):
    pass


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def new_password():
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


def new_keyring():
    key = lambda: base64.b64encode(secrets.token_bytes(32)).decode()  # noqa: E731
    return {"format_version": 1, "active_encryption": "reg-enc-v1", "active_lookup": "reg-lookup-v1",
            "encryption_keys": [{"version": "reg-enc-v1", "key_b64": key()}],
            "lookup_keys": [{"version": "reg-lookup-v1", "key_b64": key()}]}


def scram_verifier(password):
    salt, rounds = os.urandom(16), 4096
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    client = __import__("hmac").new(salted, b"Client Key", "sha256").digest()
    server = __import__("hmac").new(salted, b"Server Key", "sha256").digest()
    b64 = lambda raw: base64.b64encode(raw).decode()  # noqa: E731
    return "SCRAM-SHA-256$%d:%s$%s:%s" % (rounds, b64(salt), b64(hashlib.sha256(client).digest()), b64(server))


def stamp(moment):
    return moment.replace(microsecond=0).isoformat()


# ---------------------------------------------------------------- the host (replaced by tests)

SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


def _runuser():
    """runuser's absolute path. Debian and Ubuntu install it in /usr/sbin, so it is looked up there, never through
    the caller's PATH or the reduced PATH a child is given (provision_roles.py and restorecheck.py do the same)."""
    path = shutil.which("runuser", path=SYSTEM_PATH)
    if not path:
        raise Failed("runuser is not installed")
    return path


class Host:
    """Database and file-system access. Every SQL text here is fixed or built from validated names/values only."""

    def __init__(self, options):
        self.o = options

    def psql(self, sql):
        """As the database OS user (local peer authentication), one script on standard input; tuples only."""
        done = subprocess.run([_runuser(), "-u", self.o.db_os_user, "--", "psql", "-X", "-A", "-t", "-q",
                               "-v", "ON_ERROR_STOP=1", "-d", self.o.database], input=sql, capture_output=True,
                              text=True, timeout=120)
        if done.returncode != 0:
            raise Failed("the database refused a statement")
        return done.stdout

    def login_identity(self, role, password, run_dir):
        """session_user and system_user of a TCP login as <role> to the service's own endpoint."""
        passfile = run_dir / "pgpass"
        fd = os.open(passfile, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.write(fd, f"{self.o.db_host}:{self.o.db_port}:{self.o.database}:{role}:{password}\n".encode())
        finally:
            os.close(fd)
        try:
            env = {"PATH": SYSTEM_PATH, "PGPASSFILE": str(passfile), "PGCONNECT_TIMEOUT": "10"}
            done = subprocess.run(["psql", "-X", "-A", "-t", "-q", "-v", "ON_ERROR_STOP=1", "-w",
                                   "-h", self.o.db_host, "-p", str(self.o.db_port), "-U", role, "-d", self.o.database,
                                   "-c", "SELECT session_user || ' ' || system_user"],
                                  capture_output=True, text=True, timeout=60, env=env)
        finally:
            passfile.unlink()
        return done.stdout.strip() if done.returncode == 0 else None

    def verify_as_service(self, paths, expected):
        """The release's own strict loader, run as the service user: FILES_OK or a refusal."""
        script = r"""
import hashlib, json, sys
sys.path.insert(0, ".")
from kalillac_accounts.registration_files import read_protected
from kalillac_accounts.registration_crypto import Keyring, strict_json
paths, expected = json.loads(sys.argv[1]), json.loads(sys.argv[2])
Keyring.parse(read_protected(paths["keyring"], 16384))
activation = strict_json(read_protected(paths["activation"], 8192))
evidence_raw = read_protected(paths["evidence"], 65536)
evidence = strict_json(evidence_raw)
digest = hashlib.sha256(json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()
credential = strict_json(read_protected(paths["credential"], 8192))
assert activation["evidence_sha256"] == digest == expected["evidence_sha256"]
assert activation["activation_id"] == expected["activation_id"]
assert (credential["role"], credential["database_instance_id"], credential["deployment_id"]) == (
    expected["role"], expected["instance"], expected["deployment"])
assert hashlib.sha256(credential["password"].encode()).hexdigest() == expected["password_sha256"]
print("FILES_OK")
"""
        done = subprocess.run([_runuser(), "-u", self.o.service_user, "--", self.o.venv_python, "-I", "-B", "-c", script,
                               json.dumps(paths), json.dumps(expected)], cwd=self.o.release_cwd, capture_output=True,
                              text=True, timeout=120, env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1"})
        return done.returncode == 0 and done.stdout.strip().endswith("FILES_OK")

    def group_id(self, name):
        import grp
        return grp.getgrnam(name).gr_gid

    def acl_names(self, path):
        return [n for n in os.listxattr(path, follow_symlinks=False) if n in ACL_XATTRS]


# ---------------------------------------------------------------- the steps

def _q(host, sql):
    return [line.split("|") for line in host.psql(sql).splitlines() if line.strip()]


def survey(host, o, writers_stopped=True):
    """The preconditions. Returns the facts the documents are built from; raises Refused, changing nothing.

    `plan` runs while the service still serves (writers_stopped=False), so it does not count sessions;
    `apply` runs behind the fence and refuses any open runtime or registration session."""
    s = o.schema
    rows = _q(host, f"SELECT state, policy_version, database_instance_id FROM {s}.account_registration_activation")
    if len(rows) != 1:
        raise Refused("the registration activation row is missing")
    state, policy, instance = rows[0]
    if state != "unactivated" or policy != "1":
        raise Refused(f"the registration activation is '{state}', not unactivated (policy 1)")
    instance = str(uuid.UUID(instance))
    latch = _q(host, f"SELECT state FROM {s}.account_security_activation")
    if [r[0] for r in latch] != [o.expect_latch]:
        raise Refused(f"the V1 latch is not {o.expect_latch}")
    total, unverified = (int(v) for v in _q(host, f"SELECT count(*), count(*) FILTER (WHERE email_verified_at IS NULL)"
                                                   f" FROM {s}.users")[0])
    if unverified:
        raise Refused(f"{unverified} account(s) have no verified email: registration cannot be activated")
    sessions = 0
    if writers_stopped:
        sessions = int(_q(host, "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE datname = current_database()"
                                f" AND usename IN ('{o.app_role}', '{o.registration_role}')")[0][0])
    if sessions:
        raise Refused("a runtime or registration login has an open session: the writers are not all stopped")
    role = _q(host, "SELECT rolcanlogin, rolinherit, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls"
                    f" FROM pg_catalog.pg_roles WHERE rolname = '{o.registration_role}'")
    if role != [["t", "f", "f", "f", "f", "f", "f"]]:
        raise Refused("the registration role is not a LOGIN role without attributes and inheritance")
    _directory_ok(host, o)
    for name in FILES.values():
        if os.path.lexists(o.protected_dir / name):
            raise Refused(f"{name} already exists in the protected directory")
    login_mode = _login_file_ok(o.login_credential)
    return {"instance": instance, "total": total, "unverified": unverified, "login_mode": login_mode}


def _login_file_ok(path):
    """The registration role's RUNTIME_CREDENTIALS file, as lib.sh accepts it (root, 600 or 400, one link): its mode."""
    st = os.lstat(path)
    if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) not in (0o600, 0o400)
            or st.st_nlink != 1):
        raise Refused("the registration credential file is not a root-only (600 or 400) regular file with one link")
    return stat.S_IMODE(st.st_mode)


def _directory_ok(host, o):
    gid = host.group_id(o.service_group)
    ancestors = [Path("/")] + [Path("/", *o.protected_dir.parts[1:i]) for i in range(2, len(o.protected_dir.parts))]
    for path in ancestors:
        st = os.lstat(path)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) & 0o022 or host.acl_names(path):
            raise Refused(f"{path} must be a root-owned directory without group or other write and without ACLs")
    if os.path.lexists(o.protected_dir):
        st = os.lstat(o.protected_dir)
        if (not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or st.st_gid != gid or stat.S_IMODE(st.st_mode) != 0o750
                or host.acl_names(o.protected_dir)):
            raise Refused(f"{o.protected_dir} must be root:{o.service_group} 0750 without ACLs")
    return gid


def documents(o, facts, password, inventory_at, activated_at):
    query = f"SELECT count(*) FROM {o.schema}.users WHERE email_verified_at IS NULL"
    activation = {"format_version": 1, "policy_version": 1, "database_instance_id": facts["instance"],
                  "activation_id": str(uuid.uuid4()), "cutover_id": str(uuid.uuid4()), "deployment_id": o.deployment_id,
                  "schema_revision": SCHEMA_REVISION, "evidence_sha256": "", "inventory_at": stamp(inventory_at),
                  "activated_at": stamp(activated_at), "legacy_unverified_count": 0}
    evidence = {"query_text": query, "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
                "aggregates": {"total_users": facts["total"], "legacy_unverified_count": facts["unverified"]},
                "database_identity": {"database_instance_id": facts["instance"], "database_name": o.database,
                                      "endpoint_identity": f"{o.db_host}:{o.db_port}"},
                "schema_revision": SCHEMA_REVISION, "inventory_at": activation["inventory_at"],
                "cutover_id": activation["cutover_id"], "deployment_id": o.deployment_id,
                "writer_exclusion": {"stopped_release": o.stopped_release, "lease_id": o.lease_id,
                                     "cutover_id": activation["cutover_id"]}}
    activation["evidence_sha256"] = hashlib.sha256(canonical(evidence)).hexdigest()
    credential = {"format_version": 1, "role": o.registration_role, "database_instance_id": facts["instance"],
                  "deployment_id": o.deployment_id, "password": password}
    return activation, {FILES["keyring"]: canonical(new_keyring()), FILES["activation"]: canonical(activation),
                        FILES["evidence"]: canonical(evidence), FILES["credential"]: canonical(credential)}


def _write(path, raw, uid, gid, mode):
    """A new regular file at <path>: written beside it, fsynced, owned and moded, then renamed into place."""
    tmp = path.with_name(path.name + ".kalillac-new")
    if os.path.lexists(tmp):
        os.unlink(tmp)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        os.write(fd, raw)
        os.fsync(fd)
        os.fchown(fd, uid, gid)
        os.fchmod(fd, mode)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    dfd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


def _stored_verifier(host, o):
    rows = _q(host, f"SELECT rolpassword FROM pg_catalog.pg_authid WHERE rolname = '{o.registration_role}'")
    return rows[0][0] if rows and rows[0] and rows[0][0] else ""


def _set_verifier(host, o, verifier):
    if not SCRAM.fullmatch(verifier):
        raise Failed("not a SCRAM-SHA-256 verifier")
    host.psql(f"ALTER ROLE {o.registration_role} PASSWORD '{verifier}';\n")


def _record(run_dir, name, text):
    _write(run_dir / name, text.encode(), 0, 0, 0o600)


def apply(host, o, clock=None):
    clock = clock or (lambda: datetime.now(timezone.utc))
    run_dir = o.run_dir
    if (run_dir / "committed").exists() or (run_dir / "written").exists():
        raise Refused("this run directory was used before: start a new run")
    facts = survey(host, o)
    inventory_at = clock()
    gid = _directory_ok(host, o)
    password = new_password()
    # The previous login, for `undo` until the activation is recorded.
    previous = _stored_verifier(host, o)
    _record(run_dir, "previous-verifier", previous)
    shutil.copy2(o.login_credential, run_dir / "previous-login")
    os.chmod(run_dir / "previous-login", 0o600)
    _record(run_dir, "previous-login-mode", format(facts["login_mode"], "o"))
    if not os.path.lexists(o.protected_dir):
        os.mkdir(o.protected_dir, 0o750)
        os.chown(o.protected_dir, 0, gid)
        os.chmod(o.protected_dir, 0o750)
        _record(run_dir, "created-directory", str(o.protected_dir))
    activation, files = documents(o, facts, password, inventory_at, clock())
    written = []
    for name, raw in files.items():
        written.append(name)                       # recorded first: `undo` removes it even if the write stops halfway
        _record(run_dir, "written", "\n".join(written))
        _write(o.protected_dir / name, raw, 0, gid, 0o440)
    # The login: verifier first (shown to accept the new password and refuse the previous one), then the file.
    _set_verifier(host, o, scram_verifier(password))
    stored = _stored_verifier(host, o)
    old = (run_dir / "previous-login").read_text().strip()
    if not stored or not scram_matches(stored, password) or (old and scram_matches(stored, old)):
        raise Failed("the server's verifier does not hold exactly the new registration password")
    _write(o.login_credential, password.encode(), 0, 0, facts["login_mode"])   # as window.sh writes it
    _record(run_dir, "login-replaced", "yes")
    # Proofs before the point of no return.
    identity = host.login_identity(o.registration_role, password, run_dir)
    if identity != f"{o.registration_role} scram-sha-256:{o.registration_role}":
        raise Failed("the registration login does not authenticate to the service's endpoint as itself with SCRAM")
    paths = {key: str(o.protected_dir / name) for key, name in FILES.items()}
    expected = {"evidence_sha256": activation["evidence_sha256"], "activation_id": activation["activation_id"],
                "role": o.registration_role, "instance": facts["instance"], "deployment": o.deployment_id,
                "password_sha256": hashlib.sha256(password.encode()).hexdigest()}
    if not host.verify_as_service(paths, expected):
        raise Failed("the service user cannot read the protected files with the release's strict loader")
    # THE POINT OF NO RETURN.
    _record(run_dir, "committing", activation["activation_id"])
    a = activation
    out = host.psql(
        "BEGIN;\n"
        f"SET LOCAL ROLE {o.owner_role};\n"
        "SET LOCAL lock_timeout = '10s';\n"
        f"UPDATE {o.schema}.account_registration_activation SET state = 'active_zero_legacy',"
        f" activation_id = '{a['activation_id']}', cutover_id = '{a['cutover_id']}', deployment_id = '{a['deployment_id']}',"
        f" evidence_sha256 = '{a['evidence_sha256']}', inventory_at = '{a['inventory_at']}',"
        f" activated_at = '{a['activated_at']}', legacy_unverified_count = 0"
        " WHERE state = 'unactivated' RETURNING activation_id;\n"
        "COMMIT;\n")
    if [line.strip() for line in out.splitlines() if line.strip()] != [a["activation_id"]]:
        raise Failed("the activation row was not moved exactly once")
    _record(run_dir, "committed", a["activation_id"])
    row = _q(host, "SELECT state, activation_id, cutover_id, deployment_id, evidence_sha256, legacy_unverified_count,"
                   f" inventory_at = '{a['inventory_at']}'::timestamptz, activated_at = '{a['activated_at']}'::timestamptz"
                   f" FROM {o.schema}.account_registration_activation")
    if row != [["active_zero_legacy", a["activation_id"], a["cutover_id"], a["deployment_id"], a["evidence_sha256"],
                "0", "t", "t"]]:
        raise Failed("the recorded activation differs from the receipt")
    return a["activation_id"]


def undo(host, o):
    """Before the activation is recorded only: the previous login back, this run's files removed."""
    run_dir = o.run_dir
    rows = _q(host, f"SELECT state FROM {o.schema}.account_registration_activation")
    if (run_dir / "committed").exists() or rows != [["unactivated"]]:
        raise Refused("the activation is recorded (or unreadable): only a restore of the recovery point returns")
    if (run_dir / "previous-verifier").exists():
        previous = (run_dir / "previous-verifier").read_text()
        if previous:
            _set_verifier(host, o, previous)
        else:
            host.psql(f"ALTER ROLE {o.registration_role} PASSWORD NULL;\n")
        if (run_dir / "login-replaced").exists() or not (o.login_credential.read_bytes()
                                                         == (run_dir / "previous-login").read_bytes()):
            mode = (run_dir / "previous-login-mode").read_text() if (run_dir / "previous-login-mode").exists() else "600"
            _write(o.login_credential, (run_dir / "previous-login").read_bytes(), 0, 0, int(mode, 8))
    if (run_dir / "written").exists():
        for name in (run_dir / "written").read_text().split():
            if name in FILES.values():
                for path in (o.protected_dir / name, o.protected_dir / (name + ".kalillac-new")):
                    if os.path.lexists(path):
                        os.unlink(path)
    if (run_dir / "created-directory").exists() and os.path.isdir(o.protected_dir) and not os.listdir(o.protected_dir):
        os.rmdir(o.protected_dir)


# ---------------------------------------------------------------- the command

class Options:
    def __init__(self, a):
        def need(value, pattern, what):
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise Refused(f"invalid {what}")
            return value
        self.deployment_id = need(a.deployment_id, DEPLOYMENT, "deployment id")
        self.release_sha = need(a.release_sha, SHA, "release commit")
        self.stopped_release = need(a.stopped_release, SHA, "stopped release")
        self.lease_id = str(uuid.UUID(a.lease_id))
        for key in ("database", "schema", "owner_role", "app_role", "registration_role", "db_os_user", "service_user",
                    "service_group"):
            setattr(self, key, need(getattr(a, key), NAME, key.replace("_", " ")))
        if len({self.owner_role, self.app_role, self.registration_role}) != 3:
            raise Refused("the owner, runtime and registration roles must differ")
        self.db_host = need(a.db_host, HOST, "database host")
        if not 1 <= a.db_port <= 65535:
            raise Refused("invalid database port")
        self.db_port = a.db_port
        if a.expect_latch not in ("active", "prepared"):
            raise Refused("--expect-latch is active or prepared")
        self.expect_latch = a.expect_latch
        for key in ("protected_dir", "login_credential", "run_dir", "release_cwd", "venv_python"):
            value = getattr(a, key)
            if not value.startswith("/") or "\0" in value or any(p in ("", ".", "..") for p in value.split("/")[1:]):
                raise Refused(f"--{key.replace('_', '-')} must be a canonical absolute path")
            setattr(self, key, Path(value))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("plan", "apply", "undo"))
    for flag in ("deployment-id", "release-sha", "stopped-release", "lease-id", "database", "schema", "owner-role",
                 "app-role", "registration-role", "db-os-user", "db-host", "service-user", "service-group",
                 "protected-dir", "login-credential", "run-dir", "release-cwd", "venv-python", "expect-latch"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--db-port", type=int, required=True)
    args = parser.parse_args(argv)
    try:
        if sys.platform != "linux" or os.geteuid() != 0:
            raise Refused("run as root on the deployment's host, by reconfigure.sh")
        o = Options(args)
        st = os.lstat(o.run_dir)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o700:
            raise Refused("the run directory must be a root-only (700) directory")
        host = Host(o)
        if args.mode == "plan":
            facts = survey(host, o, writers_stopped=False)
            print(json.dumps({"total_users": facts["total"], "legacy_unverified_count": 0}, sort_keys=True))
            print("REGISTRATION_ACTIVATION_READY")
        elif args.mode == "apply":
            print(f"REGISTRATION_ACTIVATED {apply(host, o)}")
        else:
            undo(host, o)
            print("UNDONE")
        return 0
    except Refused as error:
        print(f"REFUSED: {error}")
        return 2
    except Failed as error:
        print(f"FAILED: {error}")
        return 1
    except Exception as error:   # never a traceback that could carry a value
        print(f"FAILED: {type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
