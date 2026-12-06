#!/usr/bin/env python3
"""Billable AI providers on the staging rehearsal only under active Financial Safeguards.

The previous release, N1 and every rollback to them run without the Financial Safeguards (C1 turns them on). A
billable provider key in such a process could spend without the approved $0.50 ceiling. So:

    provider_gate.py startcheck   ExecStartPre=+ of the application unit (10-staging-guards.conf). It sees the
                                  environment the process is about to get: with any provider key in it, the start
                                  is refused (exit 2) unless the safeguards are on and every ceiling is within the
                                  owner's approved staging values. Without a key, the start goes on (nothing billable).
    provider_gate.py enable       once C1 is active: reads the RUNNING process's environment (service identity
                                  checked as in PROD-READ: loaded, active, main PID in the unit's cgroup, PID
                                  unchanged across the read), requires the approved ceilings there, then attaches
                                  the root-only key file through a drop-in. The operator then re-applies the active
                                  profile (reconfigure.sh apply, the tooling's verified restart)
    provider_gate.py verify       the restarted process holds the keys AND the approved ceilings
    provider_gate.py disable      removes the drop-in (the next start carries no key)

The approved values are fixed here (owner approval 2026-12-06, staging settings sheet), not read from a file the
process could change. Lower ceilings and higher prices are accepted: both make the application refuse sooner.
Output names settings, never a key.
"""
import os
import subprocess
import sys
from decimal import Decimal, InvalidOperation

UNIT = "kalillac-rehearsal-app.service"
KEYS_FILE = "/etc/kalillac-rehearsal/private/provider-keys.env"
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


def _service(unit, run):
    out = run(["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState", "-p", "MainPID"],
              capture_output=True, text=True, timeout=10, check=True).stdout
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    if props.get("LoadState") != "loaded" or props.get("ActiveState") != "active":
        raise Refused(f"{unit} is not loaded and active")
    pid = props.get("MainPID", "")
    if not pid.isdigit() or int(pid) <= 0:
        raise Refused(f"{unit} has no main process")
    return pid


def running_environ(unit=UNIT, run=subprocess.run, proc="/proc"):
    """The running main process's environment, read only if the process is the unit's (PROD-READ's checks)."""
    pid = _service(unit, run)
    with open(f"{proc}/{pid}/cgroup", "rb") as handle:
        if not any(line.rstrip().endswith(b"/" + unit.encode()) for line in handle):
            raise Refused(f"the main process does not belong to {unit}")
    with open(f"{proc}/{pid}/environ", "rb") as handle:
        raw = handle.read(MAX_ENV + 1)
    if len(raw) > MAX_ENV:
        raise Refused("the environment is larger than expected")
    if _service(unit, run) != pid:
        raise Refused(f"{unit} restarted while it was read")
    environ = {}
    for entry in raw.split(b"\0"):
        name, sep, value = entry.partition(b"=")
        if sep:
            environ[name.decode("ascii", "replace")] = value.decode("utf-8", "replace")
    return environ


def _keys_file_ok(path):
    st = os.lstat(path)
    if not os.path.isfile(path) or os.path.islink(path) or st.st_uid != 0 or st.st_mode & 0o077:
        raise Refused("the provider key file is not a root-only regular file")
    with open(path) as handle:
        names = {line.split("=", 1)[0] for line in handle if "=" in line}
    if not set(PROVIDER_KEYS) <= names:
        raise Refused("the provider key file does not hold the three provider keys")


def dropin_path(unit=UNIT, base=DROPIN_DIR):
    return os.path.join(base, unit + ".d", DROPIN_NAME)


def enable(unit=UNIT, keys=KEYS_FILE, run=subprocess.run, proc="/proc", base=DROPIN_DIR, check_keys=_keys_file_ok):
    environ = running_environ(unit, run, proc)
    if has_provider_key(environ):
        raise Refused("the running process already holds a provider key")
    safeguarded(environ)
    check_keys(keys)
    try:
        fd = os.open(dropin_path(unit, base), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                     0o644)
    except FileExistsError:
        raise Refused("the provider keys are already attached (provider_gate.py disable first)") from None
    with os.fdopen(fd, "w") as handle:
        handle.write("# provider_gate.py enable: attached only after the running process showed the approved\n"
                     "# Financial Safeguards. Remove with provider_gate.py disable.\n"
                     f"[Service]\nEnvironmentFile={keys}\n")
    run(["systemctl", "daemon-reload"], check=True, timeout=60)
    return ("PROVIDER_KEYS_ATTACHED_PENDING_RESTART: re-apply the active profile (reconfigure.sh apply), then run "
            "provider_gate.py verify")


def verify(unit=UNIT, run=subprocess.run, proc="/proc"):
    environ = running_environ(unit, run, proc)
    if not has_provider_key(environ):
        raise Refused("the running process holds no provider key yet")
    safeguarded(environ)
    return "PROVIDERS_ENABLED_UNDER_SAFEGUARDS: the running process holds the keys and the approved ceilings"


def disable(unit=UNIT, run=subprocess.run, base=DROPIN_DIR):
    try:
        os.unlink(dropin_path(unit, base))
    except FileNotFoundError:
        pass
    run(["systemctl", "daemon-reload"], check=True, timeout=60)
    return "PROVIDER_KEYS_DETACHED: the next start of the service carries no provider key"


def main(argv):
    command = argv[1] if len(argv) == 2 else ""
    try:
        if command == "startcheck":
            print(startcheck(os.environ))
        elif command == "enable":
            print(enable())
        elif command == "verify":
            print(verify())
        elif command == "disable":
            print(disable())
        else:
            print("usage: provider_gate.py startcheck|enable|verify|disable")
            return 2
    except Refused as error:
        print(f"BILLABLE_PROVIDERS_REFUSED: {error}")
        return 2
    except Exception as error:     # the class only: never a value read from the process
        print(f"BILLABLE_PROVIDERS_REFUSED: unexpected {type(error).__name__}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
