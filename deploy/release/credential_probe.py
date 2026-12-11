#!/usr/bin/env python3
"""Runtime credential evidence for window.sh (lib.sh), from typed sources only. Never prints a password.

A credential file being mounted into a unit is not evidence that the application consumes it. Each subcommand
establishes one fact, fails closed (exit 1, one reason on stderr) and prints one line on success:

  unit <unit> <path> [--name N] [--role R]
      The unit's EFFECTIVE configuration as systemd holds it, read as typed D-Bus properties (busctl --json; never
      parsed from systemctl's text output): loaded, no daemon-reload pending, and <path> handed to it by exactly
      one LoadCredential= entry, whose credential name is printed. No other source for that name
      (LoadCredential=, LoadCredentialEncrypted=, SetCredential=, SetCredentialEncrypted=, ImportCredential=), and
      no LoadCredentialEncrypted= of the same path. --name: the name must be exactly N. --role: the unit is the
      application and R its database role: its database user (KALILLAC_DB_USER, default kalillac_app, from
      Environment= and EnvironmentFile=) is R, and no Environment=, EnvironmentFile= or PassEnvironment= sets a
      variable that bypasses the credential (BYPASS).
  db-user <unit>
      The application's effective database user from the unit's configuration (typed, as above).
  load-credentials <unit>
      The unit's effective LoadCredential= entries, one "<name>:<path>" per line (typed; for reconfigure.sh to hand
      the same credentials to a transient unit). Refused for a name or path systemd itself would not accept.
  process <unit> <pid> <role>
      The running process: in the unit's cgroup, CREDENTIALS_DIRECTORY is systemd's directory for the unit,
      database mode on, its database user is <role>, and no BYPASS variable is set in its environment.
  scram <password file>
      stdin: the SCRAM-SHA-256 verifier PostgreSQL stores; prints "match" or "nomatch" for the file's password.
  authenticate <unit> <pid> <role> <name> <candidate dir> [--obsolete FILE] [--not-before EPOCH]
      (run by the release's venv interpreter) The application's own configuration code (kalillac_db.config), with
      the running process's exact environment and the credential copy systemd handed that process, logs in to
      the database the process is configured for: the session is <role>. With --obsolete, the previous password
      is refused by the server with the same parameters; with --not-before, no other session of <role> began
      before the rotation.
  stripe-unit <unit>
      (reconfigure.sh, billing on) stripe_secret_key and stripe_webhook_secret each from exactly one LoadCredential=
      with an absolute path, no LoadCredentialEncrypted=/SetCredential*/ImportCredential= for either name, and no
      environment fallback (KALILLAC_STRIPE_SECRET_KEY, KALILLAC_STRIPE_WEBHOOK_SECRET) in Environment=,
      PassEnvironment= or any line of an EnvironmentFile= in any spelling. Prints "<name>:<path>" per line.
  stripe-process <unit> <pid> --expect-mode test|live [--confirmation FILE]
      The restarted process: in the unit's cgroup, no fallback in its environment, CREDENTIALS_DIRECTORY is
      systemd's directory, KALILLAC_STRIPE_MODE and the key's own mode are the expected mode, and the copies mounted
      for the process equal their source files (compared by digest, never printed). Test mode also requires FILE:
      candidate/tools/stripe_probes.py evidence (root 600) in which Stripe identified this very key (fingerprint)
      as a test-mode key, with no live-mode or unidentified answer.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

DESTINATION = "org.freedesktop.systemd1"
UNIT_INTERFACE = "org.freedesktop.systemd1.Unit"
SERVICE_INTERFACE = "org.freedesktop.systemd1.Service"
APP_CREDENTIAL = "kalillac_db_password"
DEFAULT_DB_USER = "kalillac_app"
# Every variable through which the application, libpq or psycopg would take a database password or connection
# from somewhere other than the rotated credential file.
BYPASS = ("KALILLAC_DATABASE_URL", "KALILLAC_DB_PASSWORD", "PGPASSWORD", "PGPASSFILE", "PGSERVICE", "PGSERVICEFILE",
          "PGSYSCONFDIR")
TRUE = {"1", "true", "yes", "on"}
NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,255}$")
UNIT_RE = re.compile(r"^[A-Za-z0-9:_.@\\-]{1,255}\.service$")
ROLE_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
PROC = Path("/proc")
RUN_CREDENTIALS = Path("/run/credentials")
ROOT_UID = 0  # the owner a root-only secret file must have; the unit tests point it at the unprivileged test user
ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


class Refused(Exception):
    pass


def busctl(*args: str):
    try:
        done = subprocess.run(["busctl", "--system", "--json=short", *args], capture_output=True, text=True,
                              timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Refused(f"busctl could not be run: {type(error).__name__}") from None
    if done.returncode != 0:
        raise Refused(f"busctl {args[0]} failed: {done.stderr.strip()[:200]}")
    try:
        return json.loads(done.stdout)
    except ValueError:
        raise Refused(f"busctl {args[0]} returned no JSON") from None


class Unit:
    """One unit's effective configuration, as typed D-Bus properties of the object systemd loaded."""

    def __init__(self, name: str):
        if not UNIT_RE.match(name):
            raise Refused(f"not a service unit name: {name!r}")
        self.name = name
        reply = busctl("call", DESTINATION, "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager",
                       "LoadUnit", "s", name)
        if reply.get("type") != "o" or not reply.get("data"):
            raise Refused(f"systemd returned no object for {name}")
        self.path = reply["data"][0]

    def get(self, interface: str, prop: str, kind: str, *, since_version: bool = False):
        try:
            reply = busctl("get-property", DESTINATION, self.path, interface, prop)
        except Refused as error:
            # A property this systemd does not have cannot be configured on it either (ImportCredential= is 254+,
            # the encrypted credentials 250+); every other read failure refuses.
            if since_version and "unknown property" in str(error).lower():
                return []
            raise
        if reply.get("type") != kind:
            raise Refused(f"{self.name} {prop} has type {reply.get('type')}, expected {kind}")
        return reply["data"]

    def settled(self) -> None:
        """Loaded, and its files unchanged since systemd loaded them. Asked before and again after the properties
        are read, so a file changed while they were read is refused too."""
        if self.get(UNIT_INTERFACE, "LoadState", "s") != "loaded":
            raise Refused(f"{self.name} is not loaded")
        if self.get(UNIT_INTERFACE, "NeedDaemonReload", "b"):
            raise Refused(f"{self.name}: its unit files changed since systemd loaded them (daemon-reload pending); "
                          "its effective configuration is not the one on disk")

    def sources(self) -> dict:
        self.settled()
        found = self._sources()
        self.settled()
        return found

    def _sources(self) -> dict:
        return {
            "load": [tuple(e) for e in self.get(SERVICE_INTERFACE, "LoadCredential", "a(ss)")],
            "load_encrypted": [tuple(e) for e in self.get(SERVICE_INTERFACE, "LoadCredentialEncrypted", "a(ss)",
                                                          since_version=True)],
            "set": [e[0] for e in self.get(SERVICE_INTERFACE, "SetCredential", "a(say)")],
            "set_encrypted": [e[0] for e in self.get(SERVICE_INTERFACE, "SetCredentialEncrypted", "a(say)",
                                                     since_version=True)],
            "import": list(self.get(SERVICE_INTERFACE, "ImportCredential", "as", since_version=True)),
        }

    def environment(self) -> dict:
        """The variables the unit's next start sets: Environment=, then each EnvironmentFile= (which override it, in
        order), and the names PassEnvironment= takes from the manager. Values are never printed."""
        values: dict[str, str] = {}
        for entry in self.get(SERVICE_INTERFACE, "Environment", "as"):
            key, _, value = entry.partition("=")
            values[key] = value
        for path, ignore_missing in self.get(SERVICE_INTERFACE, "EnvironmentFiles", "a(sb)"):
            try:
                text = Path(path).read_text(encoding="utf-8")
            except FileNotFoundError:
                if ignore_missing:
                    continue
                raise Refused(f"{self.name}: its EnvironmentFile {path} is missing") from None
            except (OSError, UnicodeError):
                raise Refused(f"{self.name}: its EnvironmentFile {path} cannot be read") from None
            for line in text.splitlines():
                if line.lstrip().startswith(("#", ";")):
                    continue
                match = ENV_LINE.match(line)
                if match:
                    values[match.group(1)] = match.group(2).strip("\"'")
        passed = set(self.get(SERVICE_INTERFACE, "PassEnvironment", "as"))
        return {"values": values, "passed": passed}


def _bypass(names) -> list[str]:
    return sorted(set(names) & set(BYPASS))


def credential_name(unit: Unit, path: str, expected: str | None) -> str:
    sources = unit.sources()
    names = [name for name, source in sources["load"] if source == path]
    if len(names) != 1:
        raise Refused(f"{unit.name} loads {path} through {len(names)} LoadCredential= entries, expected exactly one")
    if any(source == path for _, source in sources["load_encrypted"]):
        raise Refused(f"{unit.name} also loads {path} through LoadCredentialEncrypted=")
    name = names[0]
    if not NAME_RE.match(name):
        raise Refused(f"{unit.name} loads {path} under an invalid credential name")
    if expected is not None and name != expected:
        raise Refused(f"{unit.name} loads {path} as {name!r}, but the application reads {expected!r}")
    others = (sum(1 for n, _ in sources["load"] if n == name) - 1
              + sum(1 for n, _ in sources["load_encrypted"] if n == name)
              + sources["set"].count(name) + sources["set_encrypted"].count(name)
              + sum(1 for pattern in sources["import"] if fnmatch.fnmatchcase(name, pattern)))
    if others:
        raise Refused(f"{unit.name} has {others} other source(s) for the credential {name!r} "
                      "(LoadCredential*/SetCredential*/ImportCredential=): the rotated file may not be the one used")
    return name


def unit_db_user(unit: Unit) -> tuple[str, bool, list[str]]:
    env = unit.environment()
    values = env["values"]
    bypass = _bypass(k for k, v in values.items() if v.strip()) + _bypass(env["passed"])
    user = values.get("KALILLAC_DB_USER", "").strip() or DEFAULT_DB_USER
    return user, values.get("KALILLAC_DB_ENABLED", "").strip().lower() in TRUE, sorted(set(bypass))


def cmd_unit(args: list[str]) -> str:
    unit_name, path, *rest = args
    expected = role = None
    while rest:
        flag, value, *rest = rest
        if flag == "--name":
            expected = value
        elif flag == "--role":
            role = value
        else:
            raise Refused(f"unknown option {flag}")
    if not path.startswith("/"):
        raise Refused("the credential path must be absolute")
    unit = Unit(unit_name)
    name = credential_name(unit, path, expected)
    if role is not None:
        if not ROLE_RE.match(role):
            raise Refused(f"invalid role {role!r}")
        user, _enabled, bypass = unit_db_user(unit)
        if bypass:
            raise Refused(f"{unit.name} sets {', '.join(bypass)}: a database password or connection that bypasses "
                          "the rotated credential")
        if user != role:
            raise Refused(f"{unit.name} logs in as {user}, not {role}")
    return name


def cmd_db_user(args: list[str]) -> str:
    (unit_name,) = args
    user, enabled, _bypass_names = unit_db_user(Unit(unit_name))
    return f"{user} {'enabled' if enabled else 'disabled'}"


def cmd_registration_unit(args: list[str]) -> str:
    """What the unit's NEXT start gives registration_startup (restore-handoff.sh, the service stopped): the database
    name and host:port its ordinary URL is built from, its registration role and the three protected file settings.
    Non-secret values only; refused when KALILLAC_DATABASE_URL would override the component settings."""
    (unit_name,) = args
    values = Unit(unit_name).environment()["values"]
    if values.get("KALILLAC_DATABASE_URL", "").strip():
        raise Refused(f"{unit_name} sets KALILLAC_DATABASE_URL: registration needs KALILLAC_DB_HOST/PORT/NAME")
    host = values.get("KALILLAC_DB_HOST", "").strip()
    port = values.get("KALILLAC_DB_PORT", "").strip() or "5432"
    name = values.get("KALILLAC_DB_NAME", "").strip() or "kalillac"
    role = values.get("KALILLAC_MIGRATION_REGISTRATION_ROLE", "").strip()
    files = [values.get(k, "").strip() for k in ("KALILLAC_ACCOUNT_REGISTRATION_ACTIVATION_FILE",
                                                 "KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE",
                                                 "KALILLAC_ACCOUNT_REGISTRATION_DATABASE_CREDENTIAL_FILE")]
    if not (re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.:-]{0,252}", host) or re.fullmatch(r"/[A-Za-z0-9._/-]{1,250}", host)) or not re.fullmatch(r"[0-9]{1,5}", port) \
            or not ROLE_RE.match(name) or not ROLE_RE.match(role) \
            or not all(f.startswith("/") and not re.search(r"\s", f) for f in files):
        raise Refused(f"{unit_name} does not set plain registration settings (host, port, name, role, the three files)")
    return " ".join([name, f"{host}:{port}", role, *files])


def cmd_billing_unit(args: list[str]) -> str:
    """Whether the unit's NEXT start enables billing, by the application's own reading of KALILLAC_BILLING_ENABLED
    (kalillac_billing.config.billing_enabled): "enabled" or "disabled". A value that is neither, or one passed in
    from outside the unit, is refused: the billing-disabled recovery path is never chosen on a guess."""
    (unit_name,) = args
    environment = Unit(unit_name).environment()
    if "KALILLAC_BILLING_ENABLED" in environment["passed"]:
        raise Refused(f"{unit_name} passes KALILLAC_BILLING_ENABLED in from outside the unit")
    value = environment["values"].get("KALILLAC_BILLING_ENABLED", "").strip().lower()
    if value in ("1", "true", "yes", "on"):
        return "enabled"
    if value in ("", "0", "false", "no", "off"):
        return "disabled"
    raise Refused(f"{unit_name} sets KALILLAC_BILLING_ENABLED to a value that is neither on nor off")


def cmd_load_credentials(args: list[str]) -> str:
    (unit_name,) = args
    lines = []
    for name, path in Unit(unit_name).sources()["load"]:
        if not NAME_RE.match(name) or not path.startswith("/") or any(c.isspace() for c in path):
            raise Refused(f"{unit_name} has a LoadCredential= entry that cannot be handed on as it is")
        lines.append(f"{name}:{path}")
    return "\n".join(lines)


def process_environment(pid: str) -> dict[str, str]:
    if not pid.isdigit() or pid == "0":
        raise Refused(f"invalid pid {pid!r}")
    try:
        raw = (PROC / pid / "environ").read_bytes()
    except OSError:
        raise Refused(f"process {pid} cannot be read") from None
    env = {}
    for item in raw.split(b"\0"):
        key, sep, value = item.partition(b"=")
        if sep:
            env[key.decode("utf-8", "replace")] = value.decode("utf-8", "replace")
    return env


def check_process(unit_name: str, pid: str, role: str) -> dict[str, str]:
    if not UNIT_RE.match(unit_name) or not ROLE_RE.match(role):
        raise Refused("invalid unit or role")
    env = process_environment(pid)
    try:
        cgroup = (PROC / pid / "cgroup").read_text(encoding="utf-8")
    except OSError:
        raise Refused(f"process {pid} cannot be read") from None
    if not any(line.rstrip().endswith("/" + unit_name) for line in cgroup.splitlines()):
        raise Refused(f"process {pid} does not run in {unit_name}")
    bypass = _bypass(k for k, v in env.items() if v.strip())
    if bypass:
        raise Refused(f"process {pid} has {', '.join(bypass)} set: a database password or connection that bypasses "
                      "the rotated credential")
    if env.get("CREDENTIALS_DIRECTORY") != f"/run/credentials/{unit_name}":
        raise Refused(f"process {pid} does not read its credentials from systemd's directory for {unit_name}")
    if env.get("KALILLAC_DB_ENABLED", "").strip().lower() not in TRUE:
        raise Refused(f"process {pid} runs with the database disabled: it consumes no database credential")
    user = env.get("KALILLAC_DB_USER", "").strip() or DEFAULT_DB_USER
    if user != role:
        raise Refused(f"process {pid} logs in as {user}, not {role}")
    return env


def cmd_process(args: list[str]) -> str:
    unit_name, pid, role = args
    check_process(unit_name, pid, role)
    return f"process {pid} of {unit_name}: database user {role}, credentials from systemd, no bypass"


def scram_matches(verifier: str, password: str) -> bool:
    match = re.fullmatch(r"SCRAM-SHA-256\$(\d+):([A-Za-z0-9+/=]+)\$([A-Za-z0-9+/=]+):([A-Za-z0-9+/=]+)", verifier)
    if not match:
        raise Refused("the stored password is not a SCRAM-SHA-256 verifier")
    rounds, salt, stored, server = int(match.group(1)), *(base64.b64decode(g) for g in match.group(2, 3, 4))
    salted = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
    client = hmac.new(salted, b"Client Key", "sha256").digest()
    return (hmac.compare_digest(hashlib.sha256(client).digest(), stored)
            and hmac.compare_digest(hmac.new(salted, b"Server Key", "sha256").digest(), server))


def cmd_scram(args: list[str]) -> str:
    (password_file,) = args
    password = Path(password_file).read_text(encoding="utf-8").strip()
    if not password:
        raise Refused("no password in the file")
    return "match" if scram_matches(sys.stdin.read().strip(), password) else "nomatch"


def cmd_authenticate(args: list[str]) -> str:
    unit_name, pid, role, name, candidate, *rest = args
    obsolete = not_before = None
    while rest:
        flag, value, *rest = rest
        if flag == "--obsolete":
            obsolete = Path(value).read_text(encoding="utf-8").strip() or None
        elif flag == "--not-before":
            not_before = float(value)
        else:
            raise Refused(f"unknown option {flag}")
    if not NAME_RE.match(name):
        raise Refused("invalid credential name")
    env = check_process(unit_name, pid, role)
    copy = PROC / pid / "root" / "run" / "credentials" / unit_name
    if not (copy / name).is_file():
        copy = RUN_CREDENTIALS / unit_name
    if not (copy / name).is_file():
        raise Refused(f"no credential {name!r} was handed to process {pid}")
    if name != APP_CREDENTIAL:
        raise Refused(f"the application reads {APP_CREDENTIAL!r}, not {name!r}")
    # The application's own resolution (kalillac_db.config), on the process's exact environment and its copy.
    os.environ.clear()
    os.environ.update(env)
    os.environ["CREDENTIALS_DIRECTORY"] = str(copy)
    sys.path.insert(0, str(Path(candidate).resolve()))
    from kalillac_db import config  # noqa: PLC0415  (the release's code, from the release directory)
    import psycopg  # noqa: PLC0415

    if config.load_database_url() is not None:
        raise Refused("the application would connect through KALILLAC_DATABASE_URL, not the credential")
    settings = config.load_database_config()
    if settings is None or settings.user != role:
        raise Refused(f"the application's configuration does not log in as {role}")
    params = dict(host=settings.host, port=settings.port, dbname=settings.database, user=settings.user,
                  connect_timeout=5, application_name="kalillac-credential-probe")
    try:
        with psycopg.connect(password=settings.password, **params) as connection:
            session_user, current_user = connection.execute("SELECT session_user, current_user").fetchone()
            older = 0
            if not_before is not None:
                older = connection.execute(
                    "SELECT count(*) FROM pg_catalog.pg_stat_activity WHERE usename = session_user"
                    " AND pid <> pg_catalog.pg_backend_pid() AND backend_start < pg_catalog.to_timestamp(%s)",
                    (not_before,)).fetchone()[0]
    except psycopg.Error as error:
        raise Refused(f"the application's credential does not authenticate as {role}: "
                      f"{type(error).__name__}") from None
    if (session_user, current_user) != (role, role):
        raise Refused(f"the session is {session_user}/{current_user}, not {role}")
    if older:
        raise Refused(f"{older} session(s) of {role} began before the rotation: they hold the previous password")
    refused = "not checked"
    if obsolete is not None:
        if obsolete == settings.password:
            raise Refused("the previous password is the current one: nothing was rotated")
        try:
            with psycopg.connect(password=obsolete, **params):
                pass
        except psycopg.OperationalError as error:
            if getattr(error, "sqlstate", None) != "28P01" and "password authentication failed" not in str(error):
                raise Refused(f"the previous password was not refused as a wrong password: {type(error).__name__}") \
                    from None
            refused = "refused"
        else:
            raise Refused(f"the previous password of {role} still logs in")
    return f"RUNTIME_AUTHENTICATED unit={unit_name} pid={pid} role={role} name={name} obsolete={refused}"


# --------------------------------------------------------------------------- Stripe's secrets (reconfigure.sh, C3)
# The application reads them from its systemd credentials (kalillac_billing.config) and falls back to these variables
# only when a credential is absent or empty: any of them configured or present competes with the credential.
STRIPE_CREDENTIALS = ("stripe_secret_key", "stripe_webhook_secret")
STRIPE_FALLBACKS = ("KALILLAC_STRIPE_SECRET_KEY", "KALILLAC_STRIPE_WEBHOOK_SECRET")
STRIPE_FORMATS = {"stripe_secret_key": re.compile(r"(sk|rk)_(test|live)_[A-Za-z0-9]+"),
                  "stripe_webhook_secret": re.compile(r"whsec_[A-Za-z0-9]+")}
# The same fingerprint candidate/tools/stripe_probes.py records with Stripe's own test-mode identification.
STRIPE_FINGERPRINT_DOMAIN = b"kalillac-stripe-key-fingerprint-v1\0"
STRIPE_EVIDENCE_SCHEMA = "kalillac-stripe-probes v1"


def stripe_fingerprint(key: str) -> str:
    return hashlib.sha256(STRIPE_FINGERPRINT_DOMAIN + key.encode("utf-8")).hexdigest()


def stripe_sources(unit: Unit) -> dict[str, str]:
    """Each Stripe secret from exactly one LoadCredential= and no other source, and no environment fallback in the
    unit's effective configuration (Environment=, EnvironmentFile=, PassEnvironment=)."""
    sources = unit.sources()
    env = unit.environment()
    fallback = set(STRIPE_FALLBACKS) & (set(env["values"]) | set(env["passed"]))
    # Stricter than the parser above: a line of an EnvironmentFile that names a fallback in any spelling (`export`,
    # spaces around `=`, quoting) is refused, whether or not systemd would read it as an assignment.
    for path, _ignore_missing in unit.get(SERVICE_INTERFACE, "EnvironmentFiles", "a(sb)"):
        try:
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            continue                                   # environment() above already refused a required one
        except (OSError, UnicodeError):
            raise Refused(f"{unit.name}: its EnvironmentFile {path} cannot be read") from None
        fallback |= {name for line in lines if not line.lstrip().startswith(("#", ";"))
                     for name in STRIPE_FALLBACKS if re.search(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])", line)}
    fallback = sorted(fallback)
    if fallback:
        raise Refused(f"{unit.name} sets {', '.join(fallback)}: an environment fallback competing with the systemd "
                      "credential")
    paths = {}
    for name in STRIPE_CREDENTIALS:
        loads = [path for n, path in sources["load"] if n == name]
        if len(loads) != 1:
            raise Refused(f"{unit.name} loads {name} through {len(loads)} LoadCredential= entries, expected exactly one")
        others = (sum(1 for n, _ in sources["load_encrypted"] if n == name) + sources["set"].count(name)
                  + sources["set_encrypted"].count(name)
                  + sum(1 for pattern in sources["import"] if fnmatch.fnmatchcase(name, pattern)))
        if others:
            raise Refused(f"{unit.name} has {others} competing source(s) for {name} "
                          "(LoadCredentialEncrypted=/SetCredential*/ImportCredential=)")
        if not Path(loads[0]).is_absolute() or any(c.isspace() for c in loads[0]):
            raise Refused(f"{unit.name} loads {name} from a path that is not absolute")
        paths[name] = loads[0]
    return paths


def cmd_stripe_unit(args: list[str]) -> str:
    (unit_name,) = args
    return "\n".join(f"{name}:{path}" for name, path in stripe_sources(Unit(unit_name)).items())


def _secret(path: Path, what: str) -> str:
    if path.is_symlink() or not path.is_file():
        raise Refused(f"{what} is not a regular file")
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise Refused(f"{what} cannot be read") from None
    if not value:
        raise Refused(f"{what} is empty")
    return value


def _same(a: str, b: str) -> bool:
    return hmac.compare_digest(hashlib.sha256(a.encode()).digest(), hashlib.sha256(b.encode()).digest())


def handed_directory(unit_name: str, pid: str, env: dict[str, str], *, own_view_only: bool = False,
                     proc: str | Path | None = None) -> Path:
    """The directory of the copies systemd handed process <pid>: its CREDENTIALS_DIRECTORY must be systemd's
    directory for the unit, read through the process's own mount namespace (/proc/<pid>/root). own_view_only: only
    that view counts (no fallback to this namespace's /run/credentials), and a missing directory is refused."""
    if env.get("CREDENTIALS_DIRECTORY") != f"/run/credentials/{unit_name}":
        raise Refused(f"process {pid} does not read its credentials from systemd's directory for {unit_name}")
    mounted = Path(proc if proc is not None else PROC) / pid / "root" / "run" / "credentials" / unit_name
    if own_view_only:
        if mounted.is_symlink() or not mounted.is_dir():
            raise Refused(f"process {pid} has no credential directory of its own for {unit_name}")
        return mounted
    if not mounted.is_dir():
        mounted = RUN_CREDENTIALS / unit_name
    return mounted


def handed_copy(directory: Path, name: str, source: str, pid: str) -> str:
    """The copy of <name> handed to the process, refused unless it equals its source file (by digest; never
    printed): a copy from before the source changed is a stale copy."""
    copy = _secret(directory / name, f"the copy of {name} handed to process {pid}")
    if not _same(copy, _secret(Path(source), f"the source of {name}")):
        raise Refused(f"the copy of {name} handed to process {pid} is not its source file: the process runs on "
                      "another secret (restart it after the credential changed)")
    return copy


def stripe_confirmed(evidence_path: str, fingerprint: str) -> None:
    """Stripe's own answer that this exact key is a test-mode key: the evidence of candidate/tools/stripe_probes.py
    run with it (its first call answered livemode:false, and no object it saw was live), root's alone."""
    path = Path(evidence_path)
    if path.is_symlink() or not path.is_file():
        raise Refused("the Stripe test-mode confirmation is not a regular file")
    if os.name == "posix":
        info = path.stat()
        if info.st_uid != ROOT_UID or info.st_mode & 0o077:
            raise Refused("the Stripe test-mode confirmation must be owned by root with mode 600 or 400")
    try:
        evidence = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise Refused("the Stripe test-mode confirmation is not readable JSON") from None
    if not isinstance(evidence, dict) or evidence.get("schema") != STRIPE_EVIDENCE_SCHEMA \
            or evidence.get("expect_mode") != "test":
        raise Refused("the Stripe test-mode confirmation is not stripe_probes.py evidence of a test-mode run")
    if evidence.get("test_mode_identified") is not True or str(evidence.get("abort") or "").startswith(
            ("livemode", "first_answer")):
        raise Refused("Stripe did not identify the key as a test-mode key in that run")
    key = evidence.get("key")
    recorded = key.get("fingerprint") if isinstance(key, dict) else None
    if not isinstance(recorded, str) or not hmac.compare_digest(recorded, fingerprint):
        raise Refused("the Stripe test-mode confirmation is for another key than the one the service was handed")


def cmd_stripe_process(args: list[str]) -> str:
    unit_name, pid, *rest = args
    mode = confirmation = None
    while rest:
        flag, value, *rest = rest
        if flag == "--expect-mode" and value in ("test", "live"):
            mode = value
        elif flag == "--confirmation":
            confirmation = value
        else:
            raise Refused(f"unknown option {flag} {value}")
    if mode is None:
        raise Refused("--expect-mode test|live is required")
    if not UNIT_RE.match(unit_name):
        raise Refused("invalid unit")
    paths = stripe_sources(Unit(unit_name))
    env = process_environment(pid)
    try:
        cgroup = (PROC / pid / "cgroup").read_text(encoding="utf-8")
    except OSError:
        raise Refused(f"process {pid} cannot be read") from None
    if not any(line.rstrip().endswith("/" + unit_name) for line in cgroup.splitlines()):
        raise Refused(f"process {pid} does not run in {unit_name}")
    fallback = sorted(set(STRIPE_FALLBACKS) & set(env))
    if fallback:
        raise Refused(f"process {pid} has {', '.join(fallback)} in its environment: a fallback competing with the "
                      "systemd credential")
    # The copies the restarted process was handed, as its own mount namespace shows them.
    mounted = handed_directory(unit_name, pid, env)
    if env.get("KALILLAC_STRIPE_MODE", "").strip() != mode:
        raise Refused(f"process {pid} does not run with KALILLAC_STRIPE_MODE={mode}")
    copies = {}
    for name in STRIPE_CREDENTIALS:
        copy = handed_copy(mounted, name, paths[name], pid)
        if not STRIPE_FORMATS[name].fullmatch(copy):
            raise Refused(f"{name} has an invalid format")
        copies[name] = copy
    if not copies["stripe_secret_key"].startswith((f"sk_{mode}_", f"rk_{mode}_")):
        raise Refused(f"stripe_secret_key is not a {mode}-mode key")
    confirmed = ""
    if mode == "test":
        if confirmation is None:
            raise Refused("test mode must be confirmed by Stripe for this key: --confirmation <stripe_probes.py "
                          "evidence>")
        stripe_confirmed(confirmation, stripe_fingerprint(copies["stripe_secret_key"]))
        confirmed = ", confirmed by Stripe for this key"
    return (f"STRIPE_CREDENTIALS_CONSUMED unit={unit_name} pid={pid} mode={mode}{confirmed}: systemd credentials "
            "only, the copies handed to the process equal their sources, no environment fallback")


# --- a secret the application reads from its environment (the Resend key): root-only EnvironmentFiles only -----

ENV_SECRETS = ("KALILLAC_RESEND_API_KEY",)


def cmd_env_secret(args: list[str]) -> str:
    """The secret reaches the unit only through root-only EnvironmentFile= lines: never Environment= (any local user
    reads it with `systemctl show`), never PassEnvironment= (the manager's environment), and every file that names
    it is a regular file owned by root with no group or other permission."""
    unit_name, name = args
    if name not in ENV_SECRETS:
        raise Refused(f"{name} is not an environment secret this probe knows")
    unit = Unit(unit_name)
    unit.sources()                                    # loaded, no daemon-reload pending
    mention = re.compile(rf"(?<![A-Za-z0-9_]){name}(?![A-Za-z0-9_])")
    if any(mention.search(entry) for entry in unit.get(SERVICE_INTERFACE, "Environment", "as")):
        raise Refused(f"{unit_name} sets {name} in Environment=, which any local user reads (systemctl show)")
    if name in unit.get(SERVICE_INTERFACE, "PassEnvironment", "as"):
        raise Refused(f"{unit_name} takes {name} from the manager (PassEnvironment=)")
    files = 0
    for path, ignore_missing in unit.get(SERVICE_INTERFACE, "EnvironmentFiles", "a(sb)"):
        file = Path(path)
        try:
            lines = file.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            if ignore_missing:
                continue
            raise Refused(f"{unit_name}: its EnvironmentFile {path} is missing") from None
        except (OSError, UnicodeError):
            raise Refused(f"{unit_name}: its EnvironmentFile {path} cannot be read") from None
        if not any(mention.search(line) for line in lines if not line.lstrip().startswith(("#", ";"))):
            continue
        info = file.lstat()
        if file.is_symlink() or not stat.S_ISREG(info.st_mode):
            raise Refused(f"{path}, which sets {name}, is not a regular file")
        if os.name == "posix" and (info.st_uid != ROOT_UID or info.st_mode & 0o077):
            raise Refused(f"{path}, which sets {name}, must be owned by root with mode 600 or 400")
        files += 1
    if not files:
        raise Refused(f"{unit_name} sets {name} in no EnvironmentFile")
    return f"ENV_SECRET_PROTECTED unit={unit_name} name={name} files={files}: root-only EnvironmentFile only"


COMMANDS = {"unit": cmd_unit, "db-user": cmd_db_user, "load-credentials": cmd_load_credentials, "process": cmd_process, "scram": cmd_scram,
            "authenticate": cmd_authenticate, "stripe-unit": cmd_stripe_unit, "stripe-process": cmd_stripe_process,
            "env-secret": cmd_env_secret, "registration-unit": cmd_registration_unit,
            "billing-unit": cmd_billing_unit}


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in COMMANDS:
        print(f"usage: credential_probe.py {{{'|'.join(COMMANDS)}}} ...", file=sys.stderr)
        return 2
    try:
        out = COMMANDS[argv[0]](argv[1:])
        if out:
            print(out)
    except Refused as error:
        print(f"CREDENTIAL_REFUSED {error}", file=sys.stderr)
        return 1
    except (ValueError, TypeError):
        print(f"usage: credential_probe.py {argv[0]}: wrong arguments", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
