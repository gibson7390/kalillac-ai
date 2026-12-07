#!/usr/bin/env python3
"""The staging guard drop-in against REAL systemd (the hosted ubuntu-24.04 runner, as root; never a server).

envcheck's staging admission (--reviewed-pre staging-guards) relies on what systemd itself reports over D-Bus:
the ExecStartPre= list and the typed ExecStartPreEx property (signature a(sasasttttuii), flag "privileged" for
"+"). Unit tests can only assume that shape. This script installs a disposable kalillac-rehearsal-ci-* unit with
the repository's exact drop-in (units/10-staging-guards.conf) under /run/systemd/system, starts it once so that
systemd keeps it loaded (the guards' scripts are absent here, so the start fails and the unit stays "failed"),
and then checks, through envcheck's own busctl reader:

  * the exact drop-in is admitted for the rehearsal unit with --reviewed-pre staging-guards;
  * the same unit is refused without the staging set (production's rule);
  * a reordered, shortened, duplicated, unprivileged or failure-ignoring variant of the drop-in is refused.

Everything it creates is removed afterwards. Output: one line per check, then REAL_SYSTEMD_GUARDS_OK, or exit 1.
"""
import importlib.util
import os
import subprocess
import sys
import uuid
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
ROOT = KIT.parents[2]
RUN = Path("/run/systemd/system")
DROPIN = (KIT / "units" / "10-staging-guards.conf").read_text(encoding="utf-8")
UNIT = f"kalillac-rehearsal-ci-{uuid.uuid4().hex[:12]}.service"
STANDIN = "staging-isolation.service"      # the drop-in Requires= it; a stand-in that does nothing


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


envcheck = load(ROOT / "deploy" / "release" / "envcheck.py", "envcheck")


def systemctl(*args, check=True):
    return subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=60, check=check)


def guard_lines(text):
    return [line for line in text.splitlines() if line.startswith("ExecStartPre=")]


def with_guards(lines):
    kept = [line for line in DROPIN.splitlines() if not line.startswith("ExecStartPre=")]
    return "\n".join(kept + lines) + "\n"


def install_dropin(text):
    (RUN / (UNIT + ".d") / "10-staging-guards.conf").write_text(text)
    systemctl("daemon-reload")


def admitted(reviewed):
    try:
        envcheck.next_start_environment(UNIT, envcheck.reviewed_set(reviewed, UNIT))
        return True, ""
    except envcheck.Refuse as refusal:
        return False, str(refusal)


def main():
    if os.geteuid() != 0:
        print("REAL_SYSTEMD_GUARDS_FAILED: run as root on the disposable runner")
        return 2
    if (RUN / STANDIN).exists() or (Path("/etc/systemd/system") / STANDIN).exists():
        print("REAL_SYSTEMD_GUARDS_FAILED: a staging-isolation.service already exists here: not a disposable runner")
        return 2
    failures = []
    try:
        (RUN / STANDIN).write_text("[Service]\nType=oneshot\nRemainAfterExit=yes\nExecStart=/bin/true\n")
        (RUN / UNIT).write_text("[Unit]\nDescription=disposable staging guard check\n"
                                "[Service]\nType=oneshot\nExecStart=/bin/true\n")
        (RUN / (UNIT + ".d")).mkdir()
        install_dropin(DROPIN)
        start = systemctl("start", UNIT, check=False)
        state = systemctl("show", UNIT, "-p", "LoadState", "-p", "ActiveState", "--value", check=False).stdout.split()
        print(f"unit started once (exit {start.returncode}); state {' '.join(state)}")
        typed = envcheck.bus_typed("get-property", "org.freedesktop.systemd1",
                                   envcheck.bus("call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
                                                "org.freedesktop.systemd1.Manager", "GetUnit", "s", UNIT)[0],
                                   "org.freedesktop.systemd1.Service", "ExecStartPreEx")
        print(f"ExecStartPreEx type {typed.get('type')}; flags {[entry[2] for entry in typed.get('data', [])]}")

        def expect(name, want_admitted, reviewed="staging-guards"):
            ok, why = admitted(reviewed)
            print(f"{name}: {'admitted' if ok else 'refused'}" + ("" if ok else f" ({why})"))
            if ok != want_admitted:
                failures.append(name)

        expect("exact drop-in, staging set", True)
        expect("exact drop-in, no set (production's rule)", False, reviewed="")
        lines = guard_lines(DROPIN)
        variants = {
            "reordered": [lines[1], lines[0], lines[2]],
            "a guard missing": lines[:2],
            "a guard repeated": [*lines, lines[2]],
            "one guard without +": [lines[0], lines[1].replace("=+", "=", 1), lines[2]],
            "one guard with -+ (failure ignored)": [lines[0].replace("=+", "=-+", 1), lines[1], lines[2]],
        }
        for name, variant in variants.items():
            install_dropin(with_guards(variant))
            expect(name, False)
    except Exception as error:                                   # the runner's own failure, reported plainly
        failures.append(f"{type(error).__name__}: {error}")
    finally:
        systemctl("stop", UNIT, check=False)
        systemctl("reset-failed", UNIT, check=False)
        systemctl("stop", STANDIN, check=False)
        for path in (RUN / (UNIT + ".d") / "10-staging-guards.conf", RUN / UNIT, RUN / STANDIN):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        try:
            (RUN / (UNIT + ".d")).rmdir()
        except OSError:
            pass
        systemctl("daemon-reload", check=False)
    if failures:
        print("REAL_SYSTEMD_GUARDS_FAILED: " + "; ".join(failures))
        return 1
    print("REAL_SYSTEMD_GUARDS_OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
