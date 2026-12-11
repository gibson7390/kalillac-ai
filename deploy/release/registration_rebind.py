#!/usr/bin/env python3
"""registration_rebind.py: carry ACTIVE registration V2 onto an authorized, qualified disaster-recovery target.

    restore-handoff.sh only, as root with the system interpreter; the restored receipt as JSON on stdin:
    registration_rebind.py <check|apply> --protected-dir D --authorization A --recovery-target ROOT --point P \
        --target-identity SYSID:OID --database N --endpoint SOCKETDIR:PORT --deployment-id ID --role ROLE
    registration_rebind.py custody  --recovery-target ROOT --database N    (operator, as root, after the restore)
    registration_rebind.py endpoint --recovery-target ROOT --database N    (restore-handoff.sh: "ENDPOINT dir port")
    (every mode also takes --db-os-user U: the OS user that owns pg/ and runs the postmaster, when the operator
    moved the data to a database user other than the recovery identity the registration names; default that one)

Registration's activation evidence binds the database name and endpoint it was activated on; recovery restores into
an isolated kalillac_dr_* database on another port (deploy/recovery's guard). The release accepts that only through
<activation>.rebind.json (kalillac_accounts.registration_startup._rebind_shape and _rebind_anchor). This tool writes
it, and only when all of the following hold.

* SIGNER POLICY (fixed, never an argument). The authorization is verified against REGISTRATION_SIGNERS, the owner's
  offline operator allowlist (/etc/kalillac/recovery/operator_signers: the key that already signs reconciliation and
  rehearsal receipts offline), with namespace kalillac-registration-rebind and principal kalillac-recovery-operator.
  It must share no key with MACHINE_SIGNERS (/etc/kalillac/recovery/allowed_signers, the producer's machine
  attestation of recovery points), so a host's own signing key can never authorize a rebind.
* FILE ACQUISITION. The authorization, its signature and the signer policy are opened component by component from
  "/" (no symbolic link anywhere; every directory and the file owned by root, not writable by group or others; the
  file regular with one link), read once, and verified as those exact bytes (private copies handed to ssh-keygen,
  the message on stdin). The descriptors stay open and must be unchanged (device, inode, size, mtime, ctime) after
  verification; values are parsed from the verified bytes only.
* CONTENT. The operator signed, one line each, in this order:
      kalillac-registration-rebind v3
      point=<32 hex>  target=<sysid:oid>  recovery_target=<registered target id>  database=<name>
      endpoint=<socket dir:port>  recovery_deployment=<id>  activation_id=<uuid>  evidence_sha256=<64 hex>
  and every value is this restore's: the point, restorecheck's qualified target identity, the target deploy/recovery
  registered at --recovery-target for this database (restore_binding.target: id, device and inode), its socket
  directory as the endpoint, DEPLOYMENT_ID, and the live receipt's activation (matching the protected files).
* RECOVERY DEPLOYMENT. A recovery is a new deployment (the V1 rebind refuses the restored binding's own): DEPLOYMENT_ID
  (--deployment-id) must differ from the activation's deployment, which the activation, its evidence, the receipt and
  the rebind keep unchanged; the rebind adds recovery_deployment, the one deployment the release then runs registration
  as. v2 authorizations (whose deployment was the activation's) are refused by their header. The registration
  credential must be the activation's role and database instance; `apply` also requires it issued for the recovery
  deployment (restore-handoff.sh issues it in its credential rotation, after `check` verified this authorization).
  A recovery of a recovered deployment works the same way (its activation is still the original one; DEPLOYMENT_ID is
  the next new deployment), starting from the activation's own protected files: a previous recovery's rebind (another
  target) is refused, never replaced.
* CUSTODY. deploy/recovery's register-target leaves the target root, its socket directory and its registration file
  owned by the recovery (database) UID, which could rename pg/ and serve another cluster at the same socket. After
  the restore, root takes custody (`custody`): it proves the live postmaster serves exactly the registered pg/ on
  the registered socket and port (postmaster.pid; /proc/<pid>/cwd is pg/; its listening descriptor is the one Unix
  socket bound at <root>/socket/.s.PGSQL.<port>), then makes the root and socket/ root:root 0711 and the
  registration file root:root 0444, and proves it again. From then on the database UID can neither rename pg/ nor
  create, replace or remove an entry in the root or in socket/, so no other cluster can be served at that socket
  (a stopped postmaster leaves it unservable: fail closed); pg/ stays the database UID's, 0700, unreadable to the
  application UID, which only traverses root and socket/ (0711) to the socket. `check`, `apply` and `endpoint`
  require custody and repeat the live proof; the rebind records the root, socket/ and pg/ inodes, the database UID
  and the registration file's inode and ctime, which the release checks live (ownership and modes included).
  TRUST BOUNDARY: root and the host are trusted; the recovery UID is trusted for the restore it performs until
  custody, and not after. Someone able to clone the whole trusted recovery host (root included) is outside it.

PUBLICATION. A temporary file (root:<activation group> 0440, fsynced) is hard-linked to the final name (no-clobber),
then the temporary is unlinked and the directory fsynced. Every interrupted state is completed or cleaned on the
next apply: a temporary without a final is removed and rewritten only when it is provably this tool's own interrupted
write of these exact bytes (regular, one link, root-owned, root:root or root:<activation group>, 0600 as created or
0440 as completed, holding a prefix of the expected bytes, the whole of them when 0440); any other temporary is
refused and left in place. A final linked twice to that temporary
(stopped between link and unlink) is completed if it holds exactly the expected bytes; a final holding exactly those
bytes is PRESENT. Anything else (other bytes, another inode, another link) is refused. `check` classifies the same
states read-only. Prints REGISTRATION_REBIND_READY (check), REGISTRATION_REBIND_WRITTEN or
REGISTRATION_REBIND_PRESENT (apply), or REFUSED: <reason> (exit 2).
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import restore_binding  # noqa: E402

FILES = {"keyring": "registration-keyring.json", "activation": "registration-activation.json",
         "evidence": "registration-activation.json.evidence.json", "credential": "registration-credential.json"}
REBIND_NAME = FILES["activation"] + ".rebind.json"
TEMPORARY_NAME = REBIND_NAME + ".kalillac-new"
TARGET_REGISTRATION = restore_binding.TARGET_IDENTITY_FILE
LIMITS = {"keyring": 16384, "activation": 8192, "evidence": 65536, "credential": 8192}
ACTIVATION_KEYS = {"format_version", "policy_version", "database_instance_id", "activation_id", "cutover_id",
                   "deployment_id", "schema_revision", "evidence_sha256", "inventory_at", "activated_at",
                   "legacy_unverified_count"}
EVIDENCE_KEYS = {"query_text", "query_sha256", "aggregates", "database_identity", "schema_revision", "inventory_at",
                 "cutover_id", "deployment_id", "writer_exclusion"}
CREDENTIAL_KEYS = {"format_version", "role", "database_instance_id", "deployment_id", "password"}
ROW_KEYS = ("database_instance_id", "activation_id", "cutover_id", "deployment_id", "evidence_sha256",
            "legacy_unverified_count")
PURPOSE = "kalillac-registration-recovery-rebind"          # registration_startup.REBIND_PURPOSE
NAMESPACE, PRINCIPAL = "kalillac-registration-rebind", "kalillac-recovery-operator"
HEADER = "kalillac-registration-rebind v3"
AUTH_FIELDS = ("point", "target", "recovery_target", "database", "endpoint", "recovery_deployment", "activation_id",
               "evidence_sha256")
REBIND_FORMAT = 2                                       # registration_startup.REBIND_FORMAT
PATTERNS = {"point": r"[0-9a-f]{32}", "target": r"[0-9]{1,20}:[0-9]{1,10}", "recovery_target": r"[0-9a-f]{32}",
            "database": r"[a-z_][a-z0-9_]{0,62}", "endpoint": r"/[A-Za-z0-9._/-]{1,250}:[0-9]{1,5}",
            "deployment": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", "recovery_deployment": r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}",
            "activation_id": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
            "evidence_sha256": r"[0-9a-f]{64}", "role": r"[a-z_][a-z0-9_]{0,62}"}
# The signer policy and the machine-attestation allowlist: fixed, provisioned by the owner, never caller-chosen.
REGISTRATION_SIGNERS = "/etc/kalillac/recovery/operator_signers"
MACHINE_SIGNERS = "/etc/kalillac/recovery/allowed_signers"
TRUSTED_UIDS = (0,)
TOOL_PATH = os.defpath      # ssh-keygen from the system default path, never the caller's PATH


class Refused(Exception):
    pass


def canonical(value) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def strict(raw: bytes, what: str):
    def no_duplicates(pairs):
        keys = [k for k, _ in pairs]
        if len(keys) != len(set(keys)):
            raise Refused(f"{what} has a duplicate key")
        return dict(pairs)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=no_duplicates)
    except (UnicodeError, ValueError):
        raise Refused(f"{what} is not valid JSON") from None


def _identity(st):
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


class Acquired:
    """A file opened from "/" with no symbolic link, every directory and the file root-owned (TRUSTED_UIDS) and not
    group/other writable, the file regular with one link; its bytes read once; the descriptor kept for `stable`."""

    def __init__(self, path: str, limit: int, what: str):
        if not isinstance(path, str) or not path.startswith("/") or "\0" in path \
                or any(c in ("", ".", "..") for c in path.split("/")[1:]):
            raise Refused(f"{what}: not a canonical absolute path")
        self.what, self.fds = what, []
        try:
            fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            self.fds.append(fd)
            self._trusted(os.fstat(fd), directory=True)
            parts = path.split("/")[1:]
            for name in parts[:-1]:
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                self.fds.append(fd)
                self._trusted(os.fstat(fd), directory=True)
            self.fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
            self.fds.append(self.fd)
            st = os.fstat(self.fd)
            self._trusted(st, directory=False)
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= limit:
                raise Refused(f"{what} is not a bounded single-link regular file")
            self.before = _identity(st)
            self.data = os.read(self.fd, limit + 1)
            if len(self.data) != st.st_size:
                raise Refused(f"{what} changed while it was read")
        except FileNotFoundError:
            self.close()
            raise Refused(f"{what} is missing") from None
        except OSError:
            self.close()
            raise Refused(f"{what} cannot be opened without following a link") from None
        except Refused:
            self.close()
            raise

    def _trusted(self, st, *, directory):
        if st.st_uid not in TRUSTED_UIDS or st.st_mode & 0o022 or (directory and not stat.S_ISDIR(st.st_mode)):
            raise Refused(f"{self.what}: a path component is not root-owned or is writable by others")

    def stable(self):
        if _identity(os.fstat(self.fd)) != self.before:
            raise Refused(f"{self.what} changed during verification")

    def close(self):
        for fd in reversed(self.fds):
            os.close(fd)
        self.fds = []


def _keys(text: bytes):
    keys = set()
    for line in text.decode("utf-8", "replace").splitlines():
        for token in line.split():
            if re.fullmatch(r"AAAA[A-Za-z0-9+/=]{40,}", token):
                keys.add(token)
    return keys


def ssh_verify(data: bytes, signature: bytes, signers: bytes) -> bool:
    """ssh-keygen -Y verify over exactly these bytes (private copies; the message on stdin)."""
    tool = shutil.which("ssh-keygen", path=TOOL_PATH)
    if not tool:
        raise Refused("ssh-keygen is not available")
    with tempfile.TemporaryDirectory(prefix="kalillac-rebind-") as private:
        os.chmod(private, 0o700)
        sig, allow = Path(private, "authorization.sig"), Path(private, "signers")
        sig.write_bytes(signature)
        allow.write_bytes(signers)
        try:
            done = subprocess.run([tool, "-Y", "verify", "-f", str(allow), "-I", PRINCIPAL, "-n", NAMESPACE,
                                   "-s", str(sig)], input=data, capture_output=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError):
            raise Refused("ssh-keygen could not run") from None
    return done.returncode == 0


def authorization(path: str, verify=ssh_verify) -> dict:
    files = []
    try:
        auth = Acquired(path, 4096, "the rebind authorization")
        files.append(auth)
        sig = Acquired(path + ".sig", 16384, "the rebind authorization's signature")
        files.append(sig)
        signers = Acquired(REGISTRATION_SIGNERS, 65536, "the registration signer policy")
        files.append(signers)
        if os.path.lexists(MACHINE_SIGNERS):
            machine = Acquired(MACHINE_SIGNERS, 65536, "the machine attestation allowlist")
            files.append(machine)
            if (os.fstat(machine.fd).st_dev, os.fstat(machine.fd).st_ino) == (os.fstat(signers.fd).st_dev,
                                                                           os.fstat(signers.fd).st_ino) \
                    or _keys(machine.data) & _keys(signers.data):
                raise Refused("the registration signer policy shares a key with machine attestation")
        if not _keys(signers.data):
            raise Refused("the registration signer policy names no key")
        if not verify(auth.data, sig.data, signers.data):
            raise Refused("the rebind authorization is not signed by the recovery operator")
        for acquired in files:
            acquired.stable()
        raw = auth.data
    finally:
        for acquired in files:
            acquired.close()
    try:
        lines = raw.decode("ascii").split("\n")
    except UnicodeError:
        raise Refused("the rebind authorization is not ASCII") from None
    if lines[-1:] != [""] or lines[0] != HEADER or len(lines) != len(AUTH_FIELDS) + 2:
        raise Refused("the rebind authorization is not a kalillac-registration-rebind v2 document")
    values = {}
    for field, line in zip(AUTH_FIELDS, lines[1:-1]):
        key, sep, value = line.partition("=")
        if key != field or not sep or not re.fullmatch(PATTERNS[field], value):
            raise Refused(f"the rebind authorization's {field} line is malformed")
        values[field] = value
    values["sha256"] = hashlib.sha256(raw).hexdigest()
    return values


def read_file(path: Path, limit: int) -> bytes:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        raise Refused(f"{path.name} is missing") from None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= limit:
        raise Refused(f"{path.name} is not a bounded single-link regular file")
    if st.st_uid not in TRUSTED_UIDS or st.st_mode & 0o022:
        raise Refused(f"{path.name} is not root-owned or is writable by others")
    return path.read_bytes()


TARGET_ENTRIES = {"pg", "socket", TARGET_REGISTRATION}     # and restore/ (deploy/recovery's restore state), if present


def _registered(root: str, database: str, db_user=None):
    try:
        base, identity = restore_binding._registration(root, database=database)
    except restore_binding.Refused as error:
        raise Refused(f"the recovery target is not registered for this database: {error}") from None
    port, user = identity.get("port"), db_user or identity.get("user")   # the database OS user, else the registered one
    if type(port) is not int or not 1024 <= port <= 65535 or port == 5432 \
            or not isinstance(user, str) or not re.fullmatch(PATTERNS["role"], user):
        raise Refused("the target's registration names no valid port and database user")
    try:
        uid = __import__("pwd").getpwnam(user).pw_uid
    except KeyError:
        raise Refused("the target's database user does not exist") from None
    return base, identity, port, uid


def _layout(base: Path, uid: int, *, custodied: bool):
    """The root's ancestry, entries and ownership: root:root and not group/other writable once custodied."""
    for parent in base.parents:
        p = os.lstat(parent)
        if not stat.S_ISDIR(p.st_mode) or p.st_uid not in TRUSTED_UIDS or p.st_mode & 0o022:
            raise Refused("an ancestor of the recovery target is not root-owned or is writable by others")
    names = set(os.listdir(base))
    if not TARGET_ENTRIES <= names <= TARGET_ENTRIES | {"restore"}:
        raise Refused("the recovery target's root holds other entries than pg, socket, restore and its registration")
    r, s, g, f = (os.lstat(base / n) for n in ("", "socket", "pg", TARGET_REGISTRATION))
    if "restore" in names and not stat.S_ISDIR(os.lstat(base / "restore").st_mode):
        raise Refused("the recovery target's restore entry is not a directory")
    if not (stat.S_ISDIR(r.st_mode) and stat.S_ISDIR(s.st_mode) and stat.S_ISDIR(g.st_mode)
            and stat.S_ISREG(f.st_mode) and f.st_nlink == 1
            and r.st_dev == s.st_dev == g.st_dev == f.st_dev):
        raise Refused("the recovery target's root, pg, socket and registration are not its own entries")
    if g.st_uid != uid or g.st_mode & 0o077:
        raise Refused("the recovery target's pg/ is not the database user's alone")
    if custodied:
        if any(x.st_uid not in TRUSTED_UIDS or x.st_mode & 0o022 for x in (r, s, f)) \
                or (r.st_mode & 0o011) != 0o011 or (s.st_mode & 0o011) != 0o011:
            raise Refused("the recovery target is not in root custody (registration-rebind custody first)")
    return r, s, g, f


def _served(base: Path, port: int, uid: int):
    """The live postmaster serving <root>/socket/.s.PGSQL.<port> is the registered pg/'s (read through /proc)."""
    pg, socket = base / "pg", base / "socket"
    path = f"{socket}/.s.PGSQL.{port}"
    try:
        fd = os.open(pg / "postmaster.pid", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            lines = os.read(fd, 4096).decode("ascii").split("\n")
        finally:
            os.close(fd)
        pid = int(lines[0])
        if lines[1] != str(pg) or lines[3] != str(port) or lines[4] != str(socket):
            raise Refused("the postmaster of pg/ is not configured for the registered socket and port")
        if os.stat(f"/proc/{pid}").st_uid != uid or not os.path.samestat(os.stat(f"/proc/{pid}/cwd"), os.lstat(pg)):
            raise Refused("the running postmaster is not the database user's, serving pg/")
        listening = []
        with open("/proc/net/unix", encoding="ascii") as table:
            next(table)
            for row in table:
                fields = row.split()
                # accepted connections carry the listener's path too: only __SO_ACCEPTCON entries listen
                if len(fields) == 8 and fields[7] == path and int(fields[3], 16) & 0x10000:
                    listening.append(fields[6])
        if len(listening) != 1:
            raise Refused("the registered socket is not exactly one listening socket")
        held = {os.readlink(f"/proc/{pid}/fd/{n}") for n in os.listdir(f"/proc/{pid}/fd")}
        if f"socket:[{listening[0]}]" not in held:
            raise Refused("the registered socket is not the postmaster's")
        sock = os.lstat(path)
        if not stat.S_ISSOCK(sock.st_mode) or sock.st_uid != uid:
            raise Refused("the registered socket file is not the database user's socket")
    except (OSError, ValueError, IndexError, UnicodeError, StopIteration):
        raise Refused("the cluster serving the registered socket cannot be shown to be pg/") from None


def custody(root: str, database: str, db_user=None) -> str:
    """Root takes custody of a registered, running recovery target (see CUSTODY). Idempotent: run again after a
    restart (root hands socket/ back to the database UID for the start, then this seals it again), it changes only
    what is not already sealed, so the registration file's ctime, recorded by a rebind, is kept."""
    base, identity, port, uid = _registered(root, database, db_user)
    _layout(base, uid, custodied=False)
    _served(base, port, uid)
    owner = 0 if os.geteuid() == 0 else os.geteuid()       # tests as an ordinary user: TRUSTED_UIDS widened
    for path, mode in ((base / "socket", 0o711), (base / TARGET_REGISTRATION, 0o444), (base, 0o711)):
        st = os.lstat(path)                  # only what differs: a sealed entry keeps its ctime (the rebind's anchor)
        if (st.st_uid, st.st_gid) != (owner, os.getegid()):
            os.chown(path, owner, os.getegid(), follow_symlinks=False)
        if stat.S_IMODE(st.st_mode) != mode:
            os.chmod(path, mode)
    _fsync_dir(base)
    _fsync_dir(base.parent)
    target(root, database, db_user)         # proven again, now that the database UID can change nothing here
    return f"REGISTRATION_TARGET_CUSTODY {identity['id']}"


def target(root: str, database: str, db_user=None):
    """A registered target in root custody, served live by its own pg/: (base, identity, port, uid, stats)."""
    base, identity, port, uid = _registered(root, database, db_user)
    stats = _layout(base, uid, custodied=True)
    _served(base, port, uid)
    _registered(root, database, db_user)             # the registration still names this root (device, inode)
    return base, identity, port, uid, stats


def recovery_anchor(root: str, database: str, endpoint: str, db_user=None) -> dict:
    """The target deploy/recovery registered for this database, in root custody and served by its own pg/, and the
    live facts the release re-checks."""
    base, identity, port, uid, (r, s, g, f) = target(root, database, db_user)
    if endpoint != f"{base}/socket:{port}":
        raise Refused("the endpoint is not the registered recovery target's socket directory and port")
    return {"id": identity["id"], "root": str(base), "root_device": r.st_dev, "root_inode": r.st_ino,
            "registration_inode": f.st_ino, "registration_ctime_ns": f.st_ctime_ns,
            "socket_inode": s.st_ino, "pg_inode": g.st_ino, "database_uid": uid}


def plan(o, row, verify=ssh_verify, issued=False) -> bytes:
    """Every check, nothing written; returns the exact rebind document's bytes. issued (apply): the registration
    credential must already be issued for the recovery deployment."""
    for key in ("point", "database", "endpoint", "role"):
        if not re.fullmatch(PATTERNS[key], getattr(o, key)):
            raise Refused(f"invalid --{key}")
    if not re.fullmatch(PATTERNS["target"], o.target_identity) or not re.fullmatch(PATTERNS["deployment"],
                                                                                    o.deployment_id):
        raise Refused("invalid --target-identity or --deployment-id")
    if not isinstance(row, dict) or row.get("state") != "active_zero_legacy" or not set(ROW_KEYS) <= set(row):
        raise Refused("the restored receipt is not an active registration: nothing may be rebound")
    d = Path(o.protected_dir)
    docs = {k: strict(read_file(d / FILES[k], LIMITS[k]), FILES[k]) for k in ("activation", "evidence", "credential")}
    read_file(d / FILES["keyring"], LIMITS["keyring"])
    activation, evidence, credential = docs["activation"], docs["evidence"], docs["credential"]
    if not isinstance(activation, dict) or set(activation) != ACTIVATION_KEYS:
        raise Refused("the activation file is not a registration activation")
    if not isinstance(evidence, dict) or set(evidence) != EVIDENCE_KEYS:
        raise Refused("the evidence file is not activation evidence")
    if hashlib.sha256(canonical(evidence)).hexdigest() != activation["evidence_sha256"]:
        raise Refused("the evidence does not match the activation's digest")
    for key in ROW_KEYS:
        if str(row[key]) != str(activation[key]):
            raise Refused(f"the restored receipt's {key} is not the protected activation's")
    if o.deployment_id == activation["deployment_id"]:
        raise Refused("a recovery is a new deployment: DEPLOYMENT_ID is the activation's own deployment")
    if not isinstance(credential, dict) or set(credential) != CREDENTIAL_KEYS or credential["role"] != o.role \
            or credential["database_instance_id"] != activation["database_instance_id"]:
        raise Refused("the registration credential belongs to another role or database instance")
    if issued and credential["deployment_id"] != o.deployment_id:
        raise Refused("the registration credential is not issued for the recovery deployment")
    identity = evidence["database_identity"]
    if not isinstance(identity, dict) or identity.get("database_instance_id") != activation["database_instance_id"]:
        raise Refused("the evidence names another database instance")
    source = {"database_name": identity.get("database_name"), "endpoint_identity": identity.get("endpoint_identity")}
    if (source["database_name"], source["endpoint_identity"]) == (o.database, o.endpoint):
        raise Refused("the target is the activated database itself: there is nothing to rebind")
    anchor = recovery_anchor(o.recovery_target, o.database, o.endpoint, getattr(o, "db_os_user", None))
    auth = authorization(o.authorization, verify)
    expected = {"point": o.point, "target": o.target_identity, "recovery_target": anchor["id"],
                "database": o.database, "endpoint": o.endpoint, "recovery_deployment": o.deployment_id,
                "activation_id": activation["activation_id"], "evidence_sha256": activation["evidence_sha256"]}
    for field, value in expected.items():
        if auth[field] != value:
            raise Refused(f"the rebind authorization names another {field}")
    rebind = {"format_version": REBIND_FORMAT, "purpose": PURPOSE, "recovery_deployment": o.deployment_id,
              **{k: activation[k] for k in ("activation_id", "cutover_id", "database_instance_id", "deployment_id",
                                            "evidence_sha256")},
              "recovery_point": o.point, "source": source,
              "target": {"database_name": o.database, "endpoint_identity": o.endpoint,
                         "target_identity": o.target_identity, "recovery_target": anchor},
              "authorization_sha256": auth["sha256"]}
    return canonical(rebind)


def _holds(path: Path, raw: bytes, links: int, gid=None):
    """The file is exactly the expected publication: regular, `links` links, root:<gid> 0440, these bytes."""
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != links or stat.S_IMODE(st.st_mode) != 0o440 \
            or st.st_uid not in TRUSTED_UIDS or (gid is not None and st.st_gid != gid) or st.st_size != len(raw):
        return False
    return path.read_bytes() == raw


def _own_temporary(path: Path, raw: bytes, gid) -> bool:
    """This tool's own interrupted write of these exact bytes (see PUBLICATION), read without following a link."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        st = os.fstat(fd)
        mode = stat.S_IMODE(st.st_mode)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid not in TRUSTED_UIDS \
                or st.st_gid not in {os.getegid(), gid} or mode not in (0o600, 0o440) or st.st_size > len(raw) \
                or (mode == 0o440 and st.st_size != len(raw)):
            return False
        data = os.read(fd, len(raw) + 1)
        if not os.path.samestat(st, os.lstat(path)):
            return False
        return len(data) == st.st_size and raw.startswith(data)
    finally:
        os.close(fd)


def publication_state(d: Path, raw: bytes, gid) -> str:
    """absent | stale_temporary | linked_pair | present; anything else refuses."""
    final, temporary = d / REBIND_NAME, d / TEMPORARY_NAME
    has_final, has_temporary = os.path.lexists(final), os.path.lexists(temporary)
    if not has_final:
        if has_temporary and not _own_temporary(temporary, raw, gid):
            raise Refused("an unrecognized temporary is in place: refused and left as found")
        return "stale_temporary" if has_temporary else "absent"
    if has_temporary:
        if os.path.samestat(os.lstat(final), os.lstat(temporary)) and _holds(final, raw, 2, gid):
            return "linked_pair"            # stopped between the link and the unlink of this exact publication
        raise Refused("an interrupted publication of another rebind is in place")
    if _holds(final, raw, 1, gid):
        return "present"
    raise Refused("a different rebind is already in place (another target, point, deployment or authorization; a previous"
                  " recovery's rebind is never replaced: a recovery starts from the activation's own protected files)")


def _fsync_dir(d: Path):
    fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def apply(o, row, verify=ssh_verify, stop_at=None) -> str:
    """stop_at (tests only): 'temporary_partial' | 'temporary_written' | 'linked' simulate an interruption there."""
    raw = plan(o, row, verify, issued=True)
    d = Path(o.protected_dir)
    gid = os.lstat(d / FILES["activation"]).st_gid
    final, temporary = d / REBIND_NAME, d / TEMPORARY_NAME
    state = publication_state(d, raw, gid)
    if state == "present":
        return "REGISTRATION_REBIND_PRESENT"
    if state == "linked_pair":
        os.unlink(temporary)
        _fsync_dir(d)
        if publication_state(d, raw, gid) != "present":
            raise Refused("the interrupted publication could not be completed")
        return "REGISTRATION_REBIND_WRITTEN"
    if state == "stale_temporary":           # provably our own interrupted write: never linked, no reader saw it
        os.unlink(temporary)
        _fsync_dir(d)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        if stop_at == "temporary_partial":
            os.write(fd, raw[: len(raw) // 2])
            return "INTERRUPTED"
        os.write(fd, raw)
        if os.geteuid() == 0:
            os.fchown(fd, 0, gid)
        os.fchmod(fd, 0o440)
        os.fsync(fd)
    finally:
        os.close(fd)
    if stop_at == "temporary_written":
        return "INTERRUPTED"
    os.link(temporary, final)                # no-clobber: refuses if the final name exists
    if stop_at == "linked":
        return "INTERRUPTED"
    os.unlink(temporary)
    _fsync_dir(d)
    if publication_state(d, raw, gid) != "present":
        raise Refused("the written rebind does not read back")
    return "REGISTRATION_REBIND_WRITTEN"


def check(o, row, verify=ssh_verify) -> str:
    raw = plan(o, row, verify)
    d = Path(o.protected_dir)
    publication_state(d, raw, os.lstat(d / FILES["activation"]).st_gid)   # refuses what apply would refuse
    return "REGISTRATION_REBIND_READY"


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("mode", choices=("check", "apply", "custody", "endpoint"))
    target_only = argv is not None and argv[:1] in (["custody"], ["endpoint"]) or \
        argv is None and sys.argv[1:2] in (["custody"], ["endpoint"])
    for flag in ("protected-dir", "authorization", "recovery-target", "point", "target-identity", "database",
                 "endpoint", "deployment-id", "role"):
        parser.add_argument("--" + flag, required=not target_only or flag in ("recovery-target", "database"))
    parser.add_argument("--db-os-user")     # the OS user owning pg/ and running the postmaster (default: registered)
    o = parser.parse_args(argv)
    try:
        if sys.platform != "linux" or os.geteuid() != 0:
            raise Refused("run as root on the recovery host, by restore-handoff.sh")
        for path in (o.protected_dir or "/", o.recovery_target):
            if not path.startswith("/") or ".." in path.split("/"):
                raise Refused("paths must be absolute")
        if not re.fullmatch(PATTERNS["database"], o.database) \
                or (o.db_os_user is not None and not re.fullmatch(PATTERNS["role"], o.db_os_user)):
            raise Refused("invalid --database or --db-os-user")
        if o.mode == "custody":
            print(custody(o.recovery_target, o.database, o.db_os_user))
            return 0
        if o.mode == "endpoint":
            base, _, port, _, _ = target(o.recovery_target, o.database, o.db_os_user)
            print(f"ENDPOINT {base}/socket {port}")
            return 0
        row = strict(sys.stdin.buffer.read(4096), "the restored receipt")
        print(check(o, row) if o.mode == "check" else apply(o, row))
        return 0
    except Refused as error:
        print(f"REFUSED: {error}")
        return 2
    except Exception as error:   # never a traceback that could carry a value
        print(f"FAILED: {type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
