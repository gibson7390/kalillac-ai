"""The REAL credential_probe.py with only its edge replaced: busctl answers from the bash harness's simulated units.

    python fake_systemd_bus.py <deploy/release dir> <units dir> <probe command> [args...]

A unit's typed properties come from <units dir>/<unit> and its <unit>.d/*.conf drop-ins (LoadCredential=,
LoadCredentialEncrypted=, SetCredential=, ImportCredential=, Environment=), unless the harness overrides them:
KD_SHOW_CRED (space-separated LoadCredential=<name>:<path> entries, or "none"), KD_UNIT_ENV (space-separated
NAME=value, the unit's Environment=, default KALILLAC_DB_ENABLED=1), KD_PASS_ENV, KD_LOAD_STATE, KD_RELOAD.
"""
import importlib.util
import os
import sys
from pathlib import Path


def unit_lines(units: Path, unit: str) -> list[str]:
    files = [units / unit, *sorted((units / f"{unit}.d").glob("*.conf"))]
    return [line.strip() for f in files if f.is_file() for line in f.read_text(encoding="utf-8").splitlines()]


def pairs(lines, key):
    out = []
    for line in lines:
        if line.startswith(key + "="):
            name, _, path = line[len(key) + 1:].partition(":")
            out.append([name, path])
    return out


def properties(units: Path, unit: str) -> dict:
    lines = unit_lines(units, unit)
    shown = os.environ.get("KD_SHOW_CRED")
    if shown is None:
        load = pairs(lines, "LoadCredential")
    else:
        load = [] if shown == "none" else pairs(shown.split(), "LoadCredential")
    environment = [line[len("Environment="):] for line in lines if line.startswith("Environment=")]
    environment += os.environ.get("KD_UNIT_ENV", "KALILLAC_DB_ENABLED=1").split()
    return {
        "LoadState": ("s", os.environ.get("KD_LOAD_STATE", "loaded")),
        "NeedDaemonReload": ("b", os.environ.get("KD_RELOAD") == "1"),
        "LoadCredential": ("a(ss)", load),
        "LoadCredentialEncrypted": ("a(ss)", pairs(lines, "LoadCredentialEncrypted")),
        "SetCredential": ("a(say)", [[n, []] for n, _ in pairs(lines, "SetCredential")]),
        "SetCredentialEncrypted": ("a(say)", []),
        "ImportCredential": ("as", [line.split("=", 1)[1] for line in lines if line.startswith("ImportCredential=")]),
        "Environment": ("as", environment),
        "EnvironmentFiles": ("a(sb)", []),
        "PassEnvironment": ("as", os.environ.get("KD_PASS_ENV", "").split()),
    }


def main() -> int:
    deploy, units, argv = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3:]
    spec = importlib.util.spec_from_file_location("credential_probe", deploy / "credential_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)

    def busctl(*args):
        with open(units / ".busctl", "a", encoding="utf-8") as calls:
            calls.write(" ".join(args) + "\n")
        if args[0] == "call" and args[4] == "LoadUnit":
            return {"type": "o", "data": [f"/org/freedesktop/systemd1/unit/{args[6]}"]}
        if args[0] == "get-property":
            unit = args[2].rsplit("/", 1)[1]
            kind, data = properties(units, unit)[args[4]]
            return {"type": kind, "data": data}
        raise probe.Refused(f"busctl {args[0]} failed: unexpected call")

    probe.busctl = busctl
    return probe.main(argv)


if __name__ == "__main__":
    sys.exit(main())
