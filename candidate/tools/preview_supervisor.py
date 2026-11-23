"""Restart supervision for a local preview's processes (tools/acceptance_preview.py).

The application ends itself on purpose when its singleton lock is lost (kalillac_server.py prints
SINGLETON_LOCK_LOST and exits): that stays exactly as it is. What a preview needs besides is someone to start it
again. A Supervised process is started again after it ends unexpectedly:

  * after a short wait that grows with each failure in a row (2, 4, 8, 16, 32, then 60 seconds);
  * the count starts again once a run has lasted HEALTHY_AFTER seconds;
  * after MAX_FAILURES failures in a row it is not started again ("failed") until someone restarts the preview,
    so a process that cannot start is never restarted in a loop;
  * a process that reports SINGLETON_LOCK_HELD (another process already holds the lock) or
    LAUNCHER_CONFIG_INVALID is never started again ("refused"): a second instance must not be forced, and
    a wrong configuration does not repair itself;
  * at most one child at a time: a new one is started only after the previous one has been reaped.

Each start gets the newly written part of the process's log searched for the launcher's lock markers, so every exit
is recorded with its cause (supervisor log and status file). Nothing here touches the lock itself: a restarted
application takes its own lock, or refuses to run.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time

DELAYS = (2.0, 4.0, 8.0, 16.0, 32.0, 60.0)
MAX_FAILURES = 8
HEALTHY_AFTER = 60.0
MARKERS = ("SINGLETON_LOCK_ACQUIRED", "SINGLETON_LOCK_LOST", "SINGLETON_LOCK_HELD", "SINGLETON_START_FAILED",
           "LAUNCHER_CONFIG_INVALID")
REFUSING = {"SINGLETON_LOCK_HELD": "another process holds the singleton lock; not starting a second instance",
            "LAUNCHER_CONFIG_INVALID": "the launcher refused its configuration"}


class RestartPolicy:
    """How long to wait before the next start, or None when the process must not be started again."""

    def __init__(self, delays=DELAYS, max_failures=MAX_FAILURES, healthy_after=HEALTHY_AFTER):
        self.delays, self.max_failures, self.healthy_after = tuple(delays), max_failures, healthy_after
        self.failures = 0

    def after_exit(self, ran_seconds: float):
        if ran_seconds >= self.healthy_after:
            self.failures = 0
        self.failures += 1
        if self.failures > self.max_failures:
            return None
        return self.delays[min(self.failures - 1, len(self.delays) - 1)]

    def reset(self):
        self.failures = 0


def last_marker(log_path: Path, offset: int):
    """The last lock marker the launcher wrote to log_path after byte offset, or None."""
    try:
        with open(log_path, "rb") as log:
            log.seek(offset)
            text = log.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return None
    found = None
    for line in text.splitlines():
        line = line.strip()
        if line in MARKERS:
            found = line
    return found


def last_loss_reason(log_path: Path, offset: int):
    """The cause the launcher gave for its last singleton loss after byte offset (its SINGLETON_LOSS_REASON line:
    fixed codes and durations), or None."""
    try:
        with open(log_path, "rb") as log:
            log.seek(offset)
            text = log.read().decode("utf-8", "replace")
    except FileNotFoundError:
        return None
    found = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("SINGLETON_LOSS_REASON ") and len(line) <= 400:
            found = line[len("SINGLETON_LOSS_REASON "):]
    return found


class Supervised:
    """One process under supervision. spawn() starts it and returns a Popen-like object (poll, pid)."""

    def __init__(self, name, spawn, log_path: Path, *, policy=None, clock=time.monotonic, wall=time.time,
                 record=print, before_start=None):
        self.name, self.spawn, self.log_path = name, spawn, Path(log_path)
        self.policy = policy or RestartPolicy()
        self.clock, self.wall, self.record, self.before_start = clock, wall, record, before_start
        self.child = None
        self.state = "starting"
        self.next_at = clock()
        self.started_at = None
        self.offset = 0
        self.starts = 0
        self.last_exit = None
        self.reason = None

    def _start(self):
        if self.before_start is not None:
            self.before_start()
        try:
            self.offset = self.log_path.stat().st_size
        except FileNotFoundError:
            self.offset = 0
        self.child = self.spawn()
        self.started_at = self.clock()
        self.starts += 1
        self.state, self.reason = "running", None
        self.record(f"{self.name}: started (pid {self.child.pid}, start {self.starts})")

    def step(self):
        """Advance by one look: start when due, or notice an exit and decide what follows."""
        now = self.clock()
        if self.child is None:
            if self.state in ("starting", "restarting") and now >= self.next_at:
                try:
                    self._start()
                except (Exception, SystemExit) as error:     # Local staging's helpers end with SystemExit.
                    self.child = None
                    self._schedule(now, 0.0, None, f"could not start: {type(error).__name__} {error}".strip())
            return
        code = self.child.poll()
        if code is None:
            return
        self.child = None                                  # Reaped: only now may another one start.
        ran = now - self.started_at
        marker = last_marker(self.log_path, self.offset)
        self.last_exit = {"code": code, "marker": marker, "ran_seconds": round(ran, 1), "at": self.wall()}
        cause = last_loss_reason(self.log_path, self.offset) if marker == "SINGLETON_LOCK_LOST" else None
        if cause is not None:
            self.last_exit["loss_reason"] = cause
            marker_text = f"{marker}: {cause}"
        else:
            marker_text = marker
        if marker in REFUSING:
            self.state, self.reason = "refused", REFUSING[marker]
            self.record(f"{self.name}: exited {code} after {ran:.0f}s ({marker}); not restarted: {self.reason}")
            return
        self._schedule(now, ran, code, f"exited {code} after {ran:.0f}s ({marker_text or 'no lock marker'})")

    def _schedule(self, now, ran, code, what):
        if code is None:
            self.last_exit = {"code": None, "marker": None, "ran_seconds": 0.0, "at": self.wall(), "error": what}
        delay = self.policy.after_exit(ran)
        if delay is None:
            self.state = "failed"
            self.reason = f"{self.policy.max_failures} failures in a row; restart the preview after fixing the cause"
            self.record(f"{self.name}: {what}; not restarted: {self.reason}")
            return
        self.state, self.next_at = "restarting", now + delay
        self.reason = f"{what}; restarting in {delay:.0f}s"
        self.record(f"{self.name}: {what}; restarting in {delay:.0f}s "
                    f"(failure {self.policy.failures} of {self.policy.max_failures} in a row)")

    def stop(self, terminate):
        """Stop for good: terminate(child) ends and reaps the running child, if any."""
        if self.child is not None:
            terminate(self.child)
            self.child = None
        self.state = "stopped"

    def status(self):
        now = self.clock()
        return {"state": self.state, "pid": self.child.pid if self.child is not None else None,
                "starts": self.starts, "failures_in_a_row": self.policy.failures, "reason": self.reason,
                "next_start_in_seconds": round(max(0.0, self.next_at - now), 1) if self.state == "restarting" else None,
                "last_exit": self.last_exit}


def write_status(path: Path, data: dict):
    """The status file, replaced atomically so a reader never sees half of it."""
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
    os.chmod(temporary, 0o644)
    os.replace(temporary, path)
