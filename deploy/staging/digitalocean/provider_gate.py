#!/usr/bin/env python3
"""Billable AI providers on the staging rehearsal only under active Financial Safeguards. STAGING ONLY.

The previous release, N1 and every rollback to them run without the Financial Safeguards (C1 turns them on). A
billable provider key in such a process could spend without the approved $0.50 ceiling. So:

    provider_gate.py startcheck   ExecStartPre=+ of the application unit (10-staging-guards.conf). It sees the
                                  environment the process is about to get: with any provider key in it, the start
                                  is refused (exit 2) unless the safeguards are on and every ceiling is within the
                                  owner's approved staging values. Without a key, the start goes on (nothing billable).
                                  On staging the launcher may add no credential (lib.sh staging_environment_ok
                                  refuses such LAUNCHER_ENV_VARS), so this is the environment the process runs with.
    provider_gate.py attach       once C1 is active: reads the RUNNING process (service identity checked as in
                                  PROD-READ), requires the approved ceilings there, records its PID, and attaches the
                                  root-only key file (exactly the three provider keys) through a drop-in.
                                  The restart is the tooling's own: reconfigure.sh check/apply of
                                  profiles/C1-staging-providers.env (PROFILE_CHANGES = the three key names only).
    provider_gate.py verify       the restart succeeded: the unit is active under a NEW main process (not the PID
                                  recorded by attach), which holds the keys AND the approved ceilings
    provider_gate.py detach       removes the drop-in and proves complete absence for the next start with the
                                  release tooling's typed composition (envcheck.py: manager environment,
                                  Environment=, every EnvironmentFile), refusing PassEnvironment=,
                                  UnsetEnvironment=, PAMName=, an unreviewed ExecStartPre= and every systemd
                                  credential source except the unit's four reviewed LoadCredential= entries
                                  (ALLOWED_CREDENTIALS: own ID, own root-only regular file, no link, directory or
                                  mount point except the declared LUKS-backed credential directory mount
                                  itself, not the provider key file's identity, no provider key inside)
    provider_gate.py verify-detached  after the next start: the credentials checked again, a new main process
                                  with none of the three names whose own credential directory (credential_probe's
                                  process-specific check) holds exactly copies equal to the reviewed sources; the
                                  same process (PID, start time, cgroup) and sources from first read to last

There is no rollback below C1: once N1 has migrated the schema and the V1 latch is active, rollback.sh to an earlier
release is unsupported and is never used. Recovery to an earlier release or database state is the fenced recovery
procedure (restore-handoff.sh, STAGING_REHEARSAL.md section 6); its restored service runs under a profile with the
safeguards, so the attached keys are admitted. Should a start ever lack the safeguards, startcheck refuses it.

The approved values are fixed here (owner approval 2026-12-06, staging settings sheet), not read from a file the
process could change. Lower ceilings and higher prices are accepted: both make the application refuse sooner.
Output names settings, never a key. Application behaviour is unchanged: this only decides whether keys are present.
"""
import hashlib
import hmac
import os
import re
import stat
import subprocess
import sys
from decimal import Decimal, InvalidOperation

UNIT = "kalillac-rehearsal-app.service"
KEYS_FILE = "/etc/kalillac-rehearsal/private/provider-keys.env"
STATE_FILE = "/etc/kalillac-rehearsal/provider-gate.pid"
DROPIN_DIR = "/etc/systemd/system"
DROPIN_NAME = "50-provider-keys.conf"
PROVIDER_KEYS = ("OPENAI_API_KEY", "BRAVE_API_KEY", "TAVILY_API_KEY")
TRUE = {"1", "true", "yes", "on"}
REQUIRED_ON = ("KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED", "KALILLAC_PROVIDER_CEILINGS_ENABLED",
               "KALILLAC_REQUEST_BUDGET_ENABLED", "KALILLAC_USAGE_ENFORCEMENT_ENABLED",
               "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS")
F = "KALILLAC_FINANCE_"
GLOBAL_CEILING = Decimal("0.50")          # the approved staging ceiling: nothing above it, whatever else is set
APPROVED_MAX = {
    F + "DAY_GLOBAL_LIMIT_USD": GLOBAL_CEILING, F + "MONTH_GLOBAL_LIMIT_USD": GLOBAL_CEILING,
    F + "DAY_FREE_LIMIT_USD": Decimal("0.20"), F + "MONTH_FREE_LIMIT_USD": Decimal("0.20"),
    F + "DAY_PAID_LIMIT_USD": Decimal("0.25"), F + "MONTH_PAID_LIMIT_USD": Decimal("0.25"),
    F + "DAY_OPENAI_LIMIT_USD": Decimal("0.40"), F + "MONTH_OPENAI_LIMIT_USD": Decimal("0.40"),
    F + "DAY_BRAVE_LIMIT_USD": Decimal("0.05"), F + "MONTH_BRAVE_LIMIT_USD": Decimal("0.05"),
    F + "DAY_TAVILY_LIMIT_USD": Decimal("0.05"), F + "MONTH_TAVILY_LIMIT_USD": Decimal("0.05"),
    F + "MAX_REQUEST_FREE_USD": Decimal("0.10"), F + "MAX_REQUEST_PAID_USD": Decimal("0.25"),
    F + "ACCOUNT_DAY_FREE_LIMIT_USD": Decimal("0.10"), F + "ACCOUNT_MONTH_FREE_LIMIT_USD": Decimal("0.10"),
    F + "ACCOUNT_DAY_PAID_LIMIT_USD": Decimal("0.20"), F + "ACCOUNT_MONTH_PAID_LIMIT_USD": Decimal("0.20"),
}
P = "KALILLAC_PRICE_"
APPROVED_MIN_PRICE = {
    P + "OPENAI_INPUT_USD_PER_MTOK": Decimal("0.10"), P + "OPENAI_CACHED_INPUT_USD_PER_MTOK": Decimal("0.01"),
    P + "OPENAI_CACHE_WRITE_USD_PER_MTOK": Decimal("0.125"), P + "OPENAI_OUTPUT_USD_PER_MTOK": Decimal("0.50"),
    P + "BRAVE_USD_PER_REQUEST": Decimal("0.01"), P + "TAVILY_USD_PER_CREDIT": Decimal("0.01"),
}
MAX_ENV = 1 << 20


class Refused(Exception):
    pass


def _number(environ, name):
    raw = environ.get(name, "")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise Refused(f"{name} is missing or not a number") from None
    if not value.is_finite() or value < 0:
        raise Refused(f"{name} is not a finite non-negative number")
    return value


def safeguarded(environ):
    """Refuses unless the Financial Safeguards are on with every ceiling and price within the approved values."""
    for name in REQUIRED_ON:
        if environ.get(name, "").strip().lower() not in TRUE:
            raise Refused(f"{name} is not on")
    for name, ceiling in APPROVED_MAX.items():
        if _number(environ, name) > ceiling:
            raise Refused(f"{name} is above the approved {ceiling}")
    for name, floor in APPROVED_MIN_PRICE.items():
        if _number(environ, name) < floor:
            raise Refused(f"{name} is below the approved price {floor}")


def has_provider_key(environ):
    return any(environ.get(name, "").strip() for name in PROVIDER_KEYS)


def startcheck(environ):
    if not has_provider_key(environ):
        return "PROVIDERS_NOT_ATTACHED: this start carries no billable provider key"
    safeguarded(environ)
    return "PROVIDERS_UNDER_SAFEGUARDS: approved ceilings in force for this start"


def _show(unit, run, *props):
    args = ["systemctl", "show", unit]
    for prop in props:
        args += ["-p", prop]
    out = run(args, capture_output=True, text=True, timeout=10, check=True).stdout
    return dict(line.split("=", 1) for line in out.splitlines() if "=" in line)


def _service(unit, run):
    props = _show(unit, run, "LoadState", "ActiveState", "MainPID")
    if props.get("LoadState") != "loaded" or props.get("ActiveState") != "active":
        raise Refused(f"{unit} is not loaded and active")
    pid = props.get("MainPID", "")
    if not pid.isdigit() or int(pid) <= 0:
        raise Refused(f"{unit} has no main process")
    return pid


def running_environ(unit=UNIT, run=subprocess.run, proc="/proc"):
    """(pid, environment) of the running main process, read only if it is the unit's and stays so."""
    pid = _service(unit, run)
    with open(f"{proc}/{pid}/cgroup", "rb") as handle:
        if not any(line.rstrip().endswith(b"/" + unit.encode()) for line in handle):
            raise Refused(f"the main process does not belong to {unit}")
    environ = _process_environ(proc, pid)
    if _service(unit, run) != pid:
        raise Refused(f"{unit} restarted while it was read")
    return pid, environ


def _process_environ(proc, pid):
    with open(f"{proc}/{pid}/environ", "rb") as handle:
        raw = handle.read(MAX_ENV + 1)
    if len(raw) > MAX_ENV:
        raise Refused("the environment is larger than expected")
    environ = {}
    for entry in raw.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if sep:
            environ[name.decode("ascii", "replace")] = value.decode("utf-8", "replace")
    return environ


def keys_file_ok(path, owner=0):
    """Root-only regular file holding exactly the three provider keys (any other name would be a pending change the
    C1-staging-providers profile does not allow)."""
    st = os.lstat(path)
    if not os.path.isfile(path) or os.path.islink(path) or st.st_uid != owner or st.st_mode & 0o077:
        raise Refused("the provider key file is not a root-only regular file")
    with open(path) as handle:
        names = [line.split("=", 1)[0].strip() for line in handle if line.strip() and not line.startswith("#")]
    if sorted(names) != sorted(PROVIDER_KEYS):
        raise Refused("the provider key file must hold exactly OPENAI_API_KEY, BRAVE_API_KEY and TAVILY_API_KEY")


def dropin_path(unit=UNIT, base=DROPIN_DIR):
    return os.path.join(base, unit + ".d", DROPIN_NAME)


def attach(unit=UNIT, keys=KEYS_FILE, run=subprocess.run, proc="/proc", base=DROPIN_DIR, state=STATE_FILE,
           check_keys=keys_file_ok):
    pid, environ = running_environ(unit, run, proc)
    if has_provider_key(environ):
        raise Refused("the running process already holds a provider key")
    safeguarded(environ)
    check_keys(keys)
    try:
        fd = os.open(dropin_path(unit, base), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o644)
    except FileExistsError:
        raise Refused("the provider keys are already attached (provider_gate.py detach first)") from None
    with os.fdopen(fd, "w") as handle:
        handle.write("# provider_gate.py attach: only after the running process showed the approved Financial\n"
                     "# Safeguards. Removed by provider_gate.py detach.\n"
                     f"[Service]\nEnvironmentFile={keys}\n")
    with open(state, "w") as handle:
        handle.write(pid + "\n")
    run(["systemctl", "daemon-reload"], check=True, timeout=60)
    return ("PROVIDER_KEYS_ATTACHED_PENDING_RESTART: now reconfigure.sh check, then apply, "
            "profiles/C1-staging-providers.env; then provider_gate.py verify")


def read_keys(path):
    """{name: value} of the installed key file (read as root; never printed)."""
    values = {}
    with open(path) as handle:
        for line in handle:
            if line.strip() and not line.startswith("#") and "=" in line:
                name, _, value = line.rstrip("\n").partition("=")
                values[name.strip()] = value
    return values


def verify(unit=UNIT, keys=KEYS_FILE, run=subprocess.run, proc="/proc", state=STATE_FILE, check_keys=keys_file_ok):
    """After attach and the verified restart: a new main process holding each of the three keys with exactly the
    installed value (compared in constant time, never shown) and the approved ceilings."""
    with open(state) as handle:
        before = handle.read().strip()
    if not before.isdigit():
        raise Refused("the attach record is missing or is not a process id")
    check_keys(keys)
    installed = read_keys(keys)
    pid, environ = running_environ(unit, run, proc)
    if pid == before:
        raise Refused("the main process is still the one from before the keys were attached: no restart happened")
    for name in PROVIDER_KEYS:
        value = environ.get(name)
        if not value or not installed.get(name):
            raise Refused(f"{name} is missing from the restarted process or the key file")
        if not hmac.compare_digest(value.encode(), installed[name].encode()):
            raise Refused(f"{name} in the restarted process is not the installed value")
    safeguarded(environ)
    return ("PROVIDERS_ENABLED_UNDER_SAFEGUARDS: restart verified (main process changed); OPENAI_API_KEY, "
            "BRAVE_API_KEY and TAVILY_API_KEY equal the installed values; the approved ceilings are in force")


# The rehearsal unit's only systemd credentials (STAGING_REHEARSAL.md section 1 step 4 and section 4 step 4;
# staging.env.draft RUNTIME_CREDENTIALS): purpose (credential ID) -> the exact file. Any other source is refused.
PRIVATE = "/etc/kalillac-rehearsal/private/"
ALLOWED_CREDENTIALS = {"kalillac_db_password": PRIVATE + "app",                   # the application's database login
                       # the registration login (POST_MIGRATION_LOGIN_ROLES, RUNTIME_CREDENTIALS; M1 2026-12-09)
                       "kalillac_registration_db_password": PRIVATE + "registration",
                       "stripe_secret_key": PRIVATE + "stripe_secret_key",        # Stripe test mode, C3
                       "stripe_webhook_secret": PRIVATE + "stripe_webhook_secret"}
# The one declared mount a reviewed credential may lie under: the credential directory itself, on its own LUKS
# volume. Admitted only as exactly that (_declared_luks_mount); any other mount at or above a credential is refused.
CREDENTIAL_MOUNT = PRIVATE.rstrip("/")
LUKS_FILESYSTEMS = ("ext4", "xfs")
UNNEEDED_CREDENTIAL_PROPS = ("LoadCredentialEncrypted", "SetCredential", "SetCredentialEncrypted", "ImportCredential")
SYSTEMD = "org.freedesktop.systemd1"


def _release_module(name):
    """A release-tooling module (installed beside this file in step B4; in the repository, in deploy/release),
    loaded by path: reused, not re-implemented."""
    import importlib.util
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, name + ".py"), os.path.join(here, "..", "..", "release", name + ".py")):
        if os.path.isfile(path):
            spec = importlib.util.spec_from_file_location(name, path)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            return module
    raise Refused(f"{name}.py is not installed beside provider_gate.py")


def _envcheck():
    """envcheck.py: its typed composition of the next start."""
    return _release_module("envcheck")


def _credential_probe():
    """credential_probe.py: its process-specific check of the copies systemd handed a process."""
    return _release_module("credential_probe")


def _identity(path):
    """(device, inode) that path resolves to (a bind mount resolves to its source), None when it does not exist."""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    except OSError:
        raise Refused("a credential or the provider key file cannot be examined") from None
    return st.st_dev, st.st_ino


def _unescape(field):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), field)


def _mounts(proc):
    """Every mount of systemd's own mount namespace (PID 1, the one that resolves LoadCredential= paths), as
    (mount point, device major:minor, root within its file system, file system type, source)."""
    unreadable = "systemd's mounts cannot be read: a bind-mounted credential cannot be excluded"
    try:
        with open(f"{proc}/1/mountinfo", encoding="utf-8") as handle:
            lines = handle.read().splitlines()
    except (OSError, UnicodeError):
        raise Refused(unreadable) from None
    mounts = []
    for line in lines:
        fields = line.split()
        if len(fields) < 5:
            raise Refused(unreadable)
        sep = next((i for i in range(6, len(fields)) if fields[i] == "-"), None)   # after the optional fields
        tail = fields[sep + 1:] if sep is not None else []
        mounts.append((_unescape(fields[4]), fields[2], _unescape(fields[3]),
                       tail[0] if tail else "", _unescape(tail[1]) if len(tail) > 1 else ""))
    return mounts


def _mount_points(proc):
    """Every mount point of systemd's own mount namespace except the root."""
    return {point for point, *_ in _mounts(proc)} - {"/"}


def _devno(st_dev):
    return f"{os.major(st_dev)}:{os.minor(st_dev)}"


def _declared_luks_mount(mounts, point, st_dev, sysfs):
    """The declared credential directory mount, and nothing wider: exactly one mount at `point` (nothing stacked),
    a whole file system (root /, never a bind of a subtree), of a disk file system type, that the credential file
    lives on (its device), mounted at no other place (no second path to the same files), whose device is a dm-crypt
    LUKS mapping (sysfs dm/uuid CRYPT-LUKS1-/CRYPT-LUKS2-)."""
    here = [m for m in mounts if m[0] == point]
    if len(here) != 1:
        return False
    _point, devno, root, fstype, _source = here[0]
    if root != "/" or fstype not in LUKS_FILESYSTEMS or devno != _devno(st_dev):
        return False
    if sum(1 for m in mounts if m[1] == devno) != 1:
        return False
    uuid = _dm_uuid(sysfs, devno)
    return uuid is not None and LUKS_DM_UUID.fullmatch(uuid) is not None


LUKS_DM_UUID = re.compile(r"CRYPT-LUKS[12]-[0-9a-f]{32}-[A-Za-z0-9_.-]+")   # what cryptsetup gives a LUKS mapping


def _dm_uuid(sysfs, devno):
    """The device-mapper UUID of block device major:minor, None when it is not a device-mapper device."""
    try:
        with open(f"{sysfs}/dev/block/{devno}/dm/uuid", encoding="ascii") as handle:
            return handle.read().strip()
    except (OSError, UnicodeError):
        return None


def _covering(path, points):
    """The mount points at or above `path`."""
    found = []
    while True:
        if path in points:
            found.append(path)
        parent = os.path.dirname(path)
        if parent == path:
            return found
        path = parent


def _installed_key_values(keys):
    """The provider key values of the key file, if it is there (read as root; compared, never shown)."""
    if not os.path.isfile(keys):
        return []
    return [value.strip() for value in read_keys(keys).values() if value.strip()]


KEY_NAME = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(PROVIDER_KEYS) + r")(?![A-Za-z0-9_])")


def _carries_provider_key(text, installed):
    """A credential's content names a provider key or holds one of the installed values (a copy of the key file)."""
    if KEY_NAME.search(text):
        return True
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return any(hmac.compare_digest(line.encode(), value.encode()) for line in lines for value in installed)


def _credential_file(path, owner):
    """(device, inode) of a reviewed credential file: an absolute path that resolves to itself (no symlink anywhere
    on it), a regular file (never a directory of credentials), its only name (no hard-link alias, such as of the
    provider key file), owned by root and readable by no one else."""
    try:
        st = os.lstat(path)
    except OSError:
        raise Refused("a reviewed credential file is missing") from None
    if stat.S_ISLNK(st.st_mode) or os.path.normcase(os.path.realpath(path)) != os.path.normcase(os.path.abspath(path)):
        raise Refused("a reviewed credential is loaded through a symbolic link (an alias)")
    if not stat.S_ISREG(st.st_mode):
        raise Refused("a reviewed credential is loaded from a directory or a non-regular file")
    if st.st_nlink != 1:
        raise Refused("a reviewed credential file has another name (a hard-link alias)")
    if st.st_uid != owner or st.st_mode & 0o077:
        raise Refused("a reviewed credential file is not root-only")
    return st.st_dev, st.st_ino


def reviewed_credentials(entries, credentials=ALLOWED_CREDENTIALS, owner=0, keys=KEYS_FILE, proc="/proc",
                         mount=CREDENTIAL_MOUNT, sysfs="/sys"):
    """Every LoadCredential= of the next start is one reviewed purpose, from exactly its reviewed file, once; no
    source is (or lies under) a mount point except the declared LUKS-backed credential directory mount itself
    (_declared_luks_mount), none is the provider key file under another name (a bind mount resolves to the
    identity of its source), and none holds a provider key. Returns the snapshot
    {id: (source, identity, content digest)}: the digest catches an in-place change the identity cannot. Never
    printed."""
    seen, points, installed, probe, mounts = {}, None, None, None, None
    key_identity = _identity(keys)
    for entry in entries:
        if not (isinstance(entry, list) and len(entry) == 2 and all(isinstance(part, str) for part in entry)):
            raise Refused("a LoadCredential= entry of the next start cannot be read")
        name, source = entry
        if name not in credentials or source != credentials[name]:
            raise Refused("an unreviewed LoadCredential= credential source for the next start")
        identity = _credential_file(source, owner)
        if name in seen or identity in [known for _, known, _ in seen.values()]:
            raise Refused("a reviewed credential is loaded twice (a duplicate or an alias)")
        if points is None:
            mounts = _mounts(proc)
            points, installed, probe = {m[0] for m in mounts} - {"/"}, _installed_key_values(keys), _credential_probe()
        covering = _covering(source, points)
        if covering and not (covering == [mount] and _declared_luks_mount(mounts, mount, identity[0], sysfs)):
            raise Refused("a reviewed credential file is (or lies under) a mount point: a possible bind-mounted alias")
        if key_identity is not None and identity == key_identity:
            raise Refused("a reviewed credential file is the provider key file (an alias)")
        try:
            content = probe._secret(probe.Path(source), "a reviewed credential file")
        except probe.Refused as error:
            raise Refused(str(error)) from None
        if _carries_provider_key(content, installed):
            raise Refused("a reviewed credential file holds a provider key")
        seen[name] = (source, identity, _digest(content))
    return seen


def _digest(content):
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def handed_credentials_match(unit, pid, environ, sources, keys=KEYS_FILE, proc="/proc", still=lambda: None):
    """After the restart, through credential_probe's process-specific check: the process's own credential directory
    (CREDENTIALS_DIRECTORY, read in its mount namespace; missing is refused) holds exactly the reviewed sources'
    names, each copy equal to its source now and to the content snapshotted before (by digest; never shown), and
    none a provider key. still() revalidates the process after the listing and after each copy."""
    probe = _credential_probe()
    try:
        folder = probe.handed_directory(unit, pid, environ, own_view_only=True, proc=proc)
        try:
            names = set(os.listdir(folder))
        except OSError:
            raise Refused("the restarted process's credentials cannot be listed") from None
        if names - set(sources):
            raise Refused("the restarted process holds an unreviewed credential")
        if set(sources) - names:
            raise Refused("the restarted process lacks a credential its configuration loads (a stale process)")
        still()
        installed = _installed_key_values(keys)
        for name, (source, _identity_, digest) in sorted(sources.items()):
            copy = probe.handed_copy(folder, name, source, pid)
            if not hmac.compare_digest(_digest(copy), digest):
                raise Refused(f"the copy of {name} handed to process {pid} is not the content reviewed before: a "
                              "credential changed during the verification")
            if _carries_provider_key(copy, installed):
                raise Refused("a credential handed to the restarted process holds a provider key")
            still()
    except probe.Refused as error:
        raise Refused(str(error)) from None


def _start_time(proc, pid):
    """The process's start time (field 22 of /proc/<pid>/stat): with the PID, its identity (a reused PID differs)."""
    try:
        with open(f"{proc}/{pid}/stat", "rb") as handle:
            fields = handle.read().rsplit(b")", 1)[1].split()
        return fields[19].decode("ascii")
    except (OSError, IndexError, UnicodeError):
        raise Refused("the main process's identity cannot be read") from None


def _main_process(unit, run, proc):
    """(pid, start time) of the unit's main process, captured before anything is read from it."""
    pid = _service(unit, run)
    started = _start_time(proc, pid)
    _same_process(unit, run, proc, pid, started)
    return pid, started


def _same_process(unit, run, proc, pid, started):
    if _service(unit, run) != pid or _start_time(proc, pid) != started:
        raise Refused(f"{unit}'s main process changed during the verification")
    with open(f"{proc}/{pid}/cgroup", "rb") as handle:
        if not any(line.rstrip().endswith(b"/" + unit.encode()) for line in handle):
            raise Refused(f"{unit}'s main process changed during the verification")


def effective_absent(unit=UNIT, keys=KEYS_FILE, credentials=ALLOWED_CREDENTIALS, owner=0, proc="/proc"):
    """Complete absence for the next start, from systemd's loaded state over D-Bus (envcheck): the key file is not
    named; the composed environment (manager environment, Environment=, every EnvironmentFile, typed and strictly
    parsed) holds none of the three names; no PassEnvironment=, UnsetEnvironment=, PAMName= or unreviewed
    ExecStartPre= could change it; no credential source but the reviewed LoadCredential= files (purpose and
    resolved file identity: reviewed_credentials), and no encrypted, inline or imported credential at all.
    Anything that cannot be modelled is refused. Returns the reviewed sources {id: (source, identity)}."""
    envcheck = _envcheck()
    try:
        path = envcheck.bus("call", SYSTEMD, "/org/freedesktop/systemd1", SYSTEMD + ".Manager", "GetUnit", "s",
                            unit)[0]

        def prop(name):
            return envcheck.bus("get-property", SYSTEMD, path, SYSTEMD + ".Service", name)

        if any(entry[0] == keys for entry in prop("EnvironmentFiles")):
            raise Refused("systemd's next start still names the provider key file")
        env, _ = envcheck.next_start_environment(unit, envcheck.reviewed_set("staging-guards", unit))
        present = [name for name in PROVIDER_KEYS if name in env]
        if present:
            raise Refused("systemd's next start would still receive " + ", ".join(present))
        for name in UNNEEDED_CREDENTIAL_PROPS:
            if prop(name):
                raise Refused(f"unsupported credential source for the next start: {name}= (not needed; refused)")
        return reviewed_credentials(prop("LoadCredential"), credentials, owner, keys, proc)
    except envcheck.Refuse as error:
        raise Refused("the next start cannot be shown to be free of provider keys: " + str(error)) from None


def detach(unit=UNIT, keys=KEYS_FILE, run=subprocess.run, proc="/proc", base=DROPIN_DIR, state=STATE_FILE,
           credentials=ALLOWED_CREDENTIALS, owner=0):
    """Removes the drop-in, proves the next start's whole effective environment holds no key, and records the
    running process so verify-detached can prove the next start happened without them."""
    pid = _service(unit, run)
    try:
        os.unlink(dropin_path(unit, base))
    except FileNotFoundError:
        pass
    run(["systemctl", "daemon-reload"], check=True, timeout=60)
    effective_absent(unit, keys, credentials, owner, proc)  # before the restart: complete absence, then recorded
    with open(state, "w") as handle:
        handle.write(f"detached {pid}\n")
    return ("PROVIDER_KEYS_DETACHED: systemd's next start holds no provider key (the running process keeps its "
            "keys until it restarts); then provider_gate.py verify-detached")


def verify_detached(unit=UNIT, keys=KEYS_FILE, run=subprocess.run, proc="/proc", state=STATE_FILE,
                    credentials=ALLOWED_CREDENTIALS, owner=0):
    """After detach and a restart: a new main process with none of the three names in its environment at all, and
    whose own credential directory holds exactly copies of the reviewed sources. The process's identity (PID,
    start time, cgroup) is captured before its environment is read and revalidated after that read, during the
    credential inspection and immediately before success; the sources' identities and content digests must be the
    same before and after."""
    with open(state) as handle:
        recorded = handle.read().split()
    if len(recorded) != 2 or recorded[0] != "detached" or not recorded[1].isdigit():
        raise Refused("no detach record: run provider_gate.py detach first")
    sources = effective_absent(unit, keys, credentials, owner, proc)   # after the restart: the configuration ...
    pid, started = _main_process(unit, run, proc)            # identity first: PID, start time, cgroup

    def still():
        _same_process(unit, run, proc, pid, started)
    environ = _process_environ(proc, pid)
    still()                                                   # the environment read is this process's
    if pid == recorded[1]:
        raise Refused("the main process is still the one that held the keys: restart it, then verify again")
    present = [name for name in PROVIDER_KEYS if name in environ]
    if present:
        raise Refused("the running process still has " + ", ".join(present))
    handed_credentials_match(unit, pid, environ, sources, keys, proc, still)   # ... what the process received
    if effective_absent(unit, keys, credentials, owner, proc) != sources:  # identities and content digests
        raise Refused("the unit's credential sources changed during the verification")
    still()                                                   # immediately before reporting success
    return "PROVIDER_KEYS_ABSENT: the restarted process and systemd's configuration hold no provider key"


def main(argv):
    command = argv[1] if len(argv) == 2 else ""
    commands = {"startcheck": lambda: startcheck(os.environ), "attach": attach, "verify": verify,
                "detach": detach, "verify-detached": verify_detached}
    if command not in commands:
        print("usage: provider_gate.py startcheck|attach|verify|detach|verify-detached")
        return 2
    try:
        print(commands[command]())
    except Refused as error:
        print(f"BILLABLE_PROVIDERS_REFUSED: {error}")
        return 2
    except Exception as error:     # the class only: never a value read from the process
        print(f"BILLABLE_PROVIDERS_REFUSED: unexpected {type(error).__name__}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
