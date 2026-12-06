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
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import hmac
import json
import os
import re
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


COMMANDS = {"unit": cmd_unit, "db-user": cmd_db_user, "load-credentials": cmd_load_credentials, "process": cmd_process, "scram": cmd_scram,
            "authenticate": cmd_authenticate}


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
