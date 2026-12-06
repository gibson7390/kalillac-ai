#!/usr/bin/env python3
"""The staging server's own rental deadline: containment, never destruction.

    staging_deadline.py admit     ExecStartPre=+ of the application and the tunnel: refuses (exit 2) once the
                                  authorized window has ended, or if the deadline is missing or implausible
    staging_deadline.py enforce   staging-deadline.timer, every 10 minutes: after the deadline, stops the tunnel and
                                  the application, then VERIFIES each is inactive with no main process; reports
                                  DEADLINE_CONTAINED only then, otherwise exits 1 and tries again at the next tick

The deadline (/etc/staging-deadline, root-owned, epoch seconds) is written once by cloud-init at first boot: first
boot + 92 hours, inside the 96-hour authorized window counted from the droplet's creation. Nothing here destroys
anything: the droplet bills until the owner destroys it by its ID (README phase G). There is no automatic
destruction anywhere in this kit, and no DigitalOcean credential on the server.
"""
import os
import stat
import subprocess
import sys
import time

DEADLINE_FILE = "/etc/staging-deadline"
UNITS = ("cloudflared-staging.service", "kalillac-rehearsal-app.service")
WINDOW = 96 * 3600


class Refused(Exception):
    pass


def read_deadline(path=DEADLINE_FILE, now=None, owner=0):
    """The deadline, refused if missing, not root's, not a plain integer, already more than the window away, or
    before 2026-12-01 (an impossible value)."""
    now = time.time() if now is None else now
    try:
        st = os.lstat(path)
        with open(path) as handle:
            text = handle.read(64).strip()
    except OSError:
        raise Refused("the deadline file is missing") from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
        raise Refused("the deadline file is not a root-owned regular file only root can change")
    if not text.isdigit():
        raise Refused("the deadline is not a whole number of seconds")
    deadline = int(text)
    if deadline < 1796083200 or deadline > now + WINDOW:     # 2026-12-01T00:00Z; never beyond the whole window
        raise Refused("the deadline is impossible (before December 2026 or beyond the 96-hour window)")
    return deadline


def admit(deadline, now):
    if now >= deadline:
        raise Refused("the authorized rental window has ended: no staging service may start; destroy the droplet")
    return f"DEADLINE_ADMITTED: {int((deadline - now) // 60)} minutes of the authorized window remain"


def _state(unit, run):
    out = run(["systemctl", "show", unit, "-p", "ActiveState", "-p", "MainPID"], capture_output=True, text=True,
              timeout=30).stdout
    props = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return props.get("ActiveState", ""), props.get("MainPID", "")


def enforce(deadline, now, run=subprocess.run):
    if now < deadline:
        return "DEADLINE_NOT_REACHED"
    run(["systemctl", "stop", *UNITS], capture_output=True, text=True, timeout=120)
    running = []
    for unit in UNITS:
        active, pid = _state(unit, run)
        if active not in ("inactive", "failed") or pid not in ("", "0"):
            running.append(unit)
    if running:
        raise Refused("still running after the stop: " + " ".join(running))
    return ("DEADLINE_CONTAINED: tunnel and application stopped and verified inactive. This is NOT destruction: "
            "the droplet bills until the owner destroys it by ID")


def main(argv, run=subprocess.run):
    command = argv[1] if len(argv) == 2 else ""
    try:
        now = time.time()
        try:
            deadline = read_deadline(now=now)
        except Refused:
            if command != "enforce":
                raise
            deadline = 0            # an unreadable deadline is treated as passed: contain now
        if command == "admit":
            print(admit(deadline, now))
        elif command == "enforce":
            print(enforce(deadline, now, run))
        else:
            print("usage: staging_deadline.py admit|enforce")
            return 2
    except Refused as error:
        print(f"DEADLINE_REFUSED: {error}")
        return 2 if command == "admit" else 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
