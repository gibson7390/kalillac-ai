#!/usr/bin/env python3
"""The staging server's own rental deadline, anchored to the droplet's recorded creation time: containment, never
destruction.

    staging_deadline.py record <created>   once, in step B4, as root: <created> is the droplet's creation time as
                                           the owner recorded it in phase B (ISO 8601 UTC ending in Z, the same value
                                           given to teardown_check.py). Writes /etc/staging-deadline; refuses if one
                                           exists (the window is never extended) or if the time is inconsistent
    staging_deadline.py admit              ExecStartPre=+ of the application and the tunnel: refuses (exit 2) at or
                                           after containment (creation + 92 h), and whenever the deadline record is
                                           missing, incomplete or inconsistent
    staging_deadline.py enforce            staging-deadline.timer, every 10 minutes: at or after containment (or with
                                           no valid record), stops the tunnel and the application, then requires a
                                           successful `systemctl show` for each with ActiveState inactive or failed,
                                           SubState dead or failed and MainPID 0; only then DEADLINE_CONTAINED.
                                           Otherwise exit 1, and the next tick tries again

Consistency: cloud-init's receipt (/root/cloud-init-receipt.txt, written at the end of first boot) must be after the
recorded creation and within 2 hours of it, so a mistyped or invented creation time is refused. The record holds
created, containment (created + 92 h) and expiry (created + 96 h, the authorized window); each is checked against the
others. Nothing here destroys anything: the droplet bills until the owner destroys it by its ID (README phase G).
There is no automatic destruction anywhere in this kit, and no DigitalOcean credential on the server.
"""
import os
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone

DEADLINE_FILE = "/etc/staging-deadline"
RECEIPT = "/root/cloud-init-receipt.txt"
RECEIPT_TAG = "KALILLAC_STAGING_CLOUD_INIT_DONE"
UNITS = ("cloudflared-staging.service", "kalillac-rehearsal-app.service")
CONTAINMENT = 92 * 3600
EXPIRY = 96 * 3600
FIRST_BOOT_WITHIN = 2 * 3600
EARLIEST = 1796083200                    # 2026-12-01T00:00:00Z: nothing of this rehearsal exists before


class Refused(Exception):
    pass


def instant(text, name):
    """Epoch seconds of an ISO 8601 UTC time ending in Z."""
    if not isinstance(text, str) or not text.endswith("Z"):
        raise Refused(f"{name} must be ISO 8601 UTC ending in Z")
    try:
        value = datetime.fromisoformat(text[:-1] + "+00:00").timestamp()
    except ValueError:
        raise Refused(f"{name} is not a valid ISO 8601 time") from None
    if value < EARLIEST:
        raise Refused(f"{name} is before December 2026")
    return int(value)


def first_boot(path=RECEIPT):
    try:
        with open(path) as handle:
            words = handle.read(200).split()
    except OSError:
        raise Refused("cloud-init's receipt is missing: first boot has not finished") from None
    if len(words) != 2 or words[0] != RECEIPT_TAG:
        raise Refused("cloud-init's receipt is malformed")
    return instant(words[1], "cloud-init's receipt")


def consistent(created, now, boot):
    if created > now:
        raise Refused("the recorded creation time is in the future")
    if not created <= boot <= created + FIRST_BOOT_WITHIN:
        raise Refused("the recorded creation time does not match this droplet's first boot (it must precede it by "
                      "at most 2 hours)")


def record(created_text, now, path=DEADLINE_FILE, receipt=RECEIPT):
    created = instant(created_text, "the creation time")
    consistent(created, now, first_boot(receipt))
    text = f"created={created_text}\ncontainment={created + CONTAINMENT}\nexpiry={created + EXPIRY}\n"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
    except FileExistsError:
        raise Refused("a deadline is already recorded: the window is never re-anchored or extended") from None
    with os.fdopen(fd, "wb") as handle:
        handle.write(text.encode())
    return (f"DEADLINE_RECORDED: containment {datetime.fromtimestamp(created + CONTAINMENT, timezone.utc):%Y-%m-%dT%H:%MZ}"
            f", expiry {datetime.fromtimestamp(created + EXPIRY, timezone.utc):%Y-%m-%dT%H:%MZ}")


def read_deadline(path=DEADLINE_FILE, now=None, receipt=RECEIPT, owner=0):
    """The containment instant, refused if the record is missing, not root's, incomplete or inconsistent."""
    now = time.time() if now is None else now
    try:
        st = os.lstat(path)
        with open(path) as handle:
            lines = handle.read(512).splitlines()
    except OSError:
        raise Refused("no deadline is recorded (staging_deadline.py record <created>)") from None
    if not stat.S_ISREG(st.st_mode) or st.st_uid != owner or st.st_mode & 0o022:
        raise Refused("the deadline record is not a root-owned regular file only root can change")
    fields = dict(line.split("=", 1) for line in lines if "=" in line)
    if len(lines) != 3 or set(fields) != {"created", "containment", "expiry"}:
        raise Refused("the deadline record is incomplete or holds something else")
    created = instant(fields["created"], "the recorded creation time")
    if fields["containment"] != str(created + CONTAINMENT) or fields["expiry"] != str(created + EXPIRY):
        raise Refused("the deadline record is inconsistent with its creation time")
    consistent(created, now, first_boot(receipt))
    return created + CONTAINMENT


def admit(containment, now):
    if now >= containment:
        raise Refused("the authorized rental window has ended: no staging service may start; destroy the droplet")
    return f"DEADLINE_ADMITTED: {int((containment - now) // 60)} minutes until containment"


def _verified_down(unit, run):
    out = run(["systemctl", "show", unit, "-p", "LoadState", "-p", "ActiveState", "-p", "SubState", "-p", "MainPID"],
              capture_output=True, text=True, timeout=30)
    if out.returncode != 0:
        return False
    props = dict(line.split("=", 1) for line in out.stdout.splitlines() if "=" in line)
    if not {"LoadState", "ActiveState", "SubState", "MainPID"} <= set(props):
        return False
    return (props["ActiveState"] in ("inactive", "failed") and props["SubState"] in ("dead", "failed")
            and props["MainPID"] == "0")


def enforce(containment, now, run=subprocess.run):
    """containment None means no valid record: contain now."""
    if containment is not None and now < containment:
        return "DEADLINE_NOT_REACHED"
    run(["systemctl", "stop", *UNITS], capture_output=True, text=True, timeout=120)
    running = [unit for unit in UNITS if not _verified_down(unit, run)]
    if running:
        raise Refused("not shown to be down after the stop: " + " ".join(running))
    return ("DEADLINE_CONTAINED: tunnel and application stopped, each shown inactive with no main process. This is "
            "NOT destruction: the droplet bills until the owner destroys it by ID")


def main(argv, run=subprocess.run):
    command = argv[1] if len(argv) >= 2 else ""
    now = time.time()
    try:
        if command == "record" and len(argv) == 3:
            print(record(argv[2], now))
        elif command == "admit" and len(argv) == 2:
            print(admit(read_deadline(now=now), now))
        elif command == "enforce" and len(argv) == 2:
            try:
                containment = read_deadline(now=now)
            except Refused:
                containment = None
            print(enforce(containment, now, run))
        else:
            print("usage: staging_deadline.py record <created> | admit | enforce")
            return 2
    except Refused as error:
        print(f"DEADLINE_REFUSED: {error}")
        return 1 if command == "enforce" else 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
