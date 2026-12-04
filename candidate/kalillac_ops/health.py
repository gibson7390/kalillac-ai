"""Bounded execution of health checks and their classification (docs/OPERATIONS_MONITORING.md, package 1).

A check is a named callable returning a model.CheckResult. `run_checks`:
  * runs each check on its own daemon thread and waits at most `per_check` seconds for it, and at most
    `budget` seconds for all of them together (wall clock): a check still running is reported `unknown`
    with code `check_timeout` and is abandoned, never awaited;
  * never starts a check whose previous run is still in flight (it is reported `unknown`, `check_busy`),
    so repeated health requests cannot pile up threads or database connections behind a stuck dependency;
  * turns any exception into `unknown`, `check_failed` (the exception's text is never kept).

`classify` separates the states the brief requires:
  liveness   the process answers at all (true whenever this code runs; it is NOT health);
  readiness  every critical component is ok, degraded or disabled, and none is unsafe or in maintenance;
  overall    unsafe > maintenance > not_ready > degraded > ready.
A running process is therefore never "healthy" by itself: readiness needs positive evidence from every
critical component, and `unknown` counts against it.
"""
from __future__ import annotations

from dataclasses import dataclass
import threading
import time
from typing import Callable, Iterable, Mapping

from . import model

DEFAULT_BUDGET_SECONDS = 5.0
DEFAULT_PER_CHECK_SECONDS = 2.0


@dataclass(frozen=True)
class Check:
    name: str                       # A code; unique within a run.
    component: str
    run: Callable[[], model.CheckResult]


@dataclass(frozen=True)
class Report:
    checked_at: str
    overall: str
    live: bool
    ready: bool
    results: tuple

    def as_dict(self) -> dict:
        return {"checked_at": self.checked_at, "overall": self.overall, "live": self.live, "ready": self.ready,
                "components": [r.as_dict() for r in self.results]}

    def public(self) -> dict:
        """What an unauthenticated caller may see: one state word, nothing else."""
        return {"status": self.overall}


class _InFlight:
    """Names of checks whose last run has not finished (abandoned at a timeout)."""

    def __init__(self):
        self._lock = threading.Lock()
        self._running: set[str] = set()

    def claim(self, name: str) -> bool:
        with self._lock:
            if name in self._running:
                return False
            self._running.add(name)
            return True

    def release(self, name: str) -> None:
        with self._lock:
            self._running.discard(name)


_IN_FLIGHT = _InFlight()


def _guarded(check: Check, box: dict, done: threading.Event, in_flight: _InFlight, clock):
    started = clock()
    try:
        outcome = check.run()
        if not isinstance(outcome, model.CheckResult) or outcome.component != check.component:
            raise TypeError("check returned a foreign result")
        box["result"] = outcome
    except BaseException:                       # The text of an exception is never kept.
        box["result"] = model.result(check.component, model.UNKNOWN, "check_failed")
    finally:
        box["ms"] = int((clock() - started) * 1000)
        in_flight.release(check.name)
        done.set()


def run_checks(checks: Iterable[Check], *, budget: float = DEFAULT_BUDGET_SECONDS,
               per_check: float = DEFAULT_PER_CHECK_SECONDS, clock: Callable[[], float] = time.monotonic,
               now: Callable[[], str] = model.utc_timestamp, in_flight: _InFlight | None = None) -> Report:
    in_flight = in_flight or _IN_FLIGHT
    checks = list(checks)
    names = [c.name for c in checks]
    if len(set(names)) != len(names):
        raise ValueError("duplicate check name")
    ends = clock() + budget
    started = []
    results: dict[str, model.CheckResult] = {}
    for check in checks:
        model.code(check.name)
        if not in_flight.claim(check.name):
            results[check.name] = model.result(check.component, model.UNKNOWN, "check_busy")
            continue
        box: dict = {}
        done = threading.Event()
        thread = threading.Thread(target=_guarded, args=(check, box, done, in_flight, clock), daemon=True,
                                  name=f"kalillac-ops-check-{check.name}")
        thread.start()
        started.append((check, box, done, clock()))
    for check, box, done, began in started:
        wait = max(0.0, min(began + per_check, ends) - clock())
        if done.wait(wait):
            found = box["result"]
            results[check.name] = model.CheckResult(found.component, found.status, found.code, found.facts,
                                                    box.get("ms", 0))
        else:
            results[check.name] = model.result(check.component, model.UNKNOWN, "check_timeout")
    ordered = tuple(results[c.name] for c in checks)
    overall, ready = classify(ordered)
    return Report(checked_at=now(), overall=overall, live=True, ready=ready, results=ordered)


def classify(results: Iterable[model.CheckResult],
             components: Mapping[str, model.Component] = model.COMPONENTS) -> tuple[str, bool]:
    """(overall state, ready) from component results. Several results of one component combine to the worst."""
    worst: dict[str, str] = {}
    rank = {model.OK: 0, model.DISABLED: 0, model.DEGRADED: 1, model.UNKNOWN: 2, model.UNAVAILABLE: 3,
            model.MAINTENANCE: 4, model.UNSAFE: 5}
    for item in results:
        current = worst.get(item.component)
        if current is None or rank[item.status] > rank[current]:
            worst[item.component] = item.status
    statuses = set(worst.values())
    critical_bad = any(components[name].critical and status in (model.UNKNOWN, model.UNAVAILABLE)
                       for name, status in worst.items())
    if model.UNSAFE in statuses:
        return model.UNSAFE, False
    if model.MAINTENANCE in statuses:
        return model.MAINTENANCE, False
    if critical_bad:
        return model.NOT_READY, False
    if statuses & {model.DEGRADED, model.UNKNOWN, model.UNAVAILABLE}:
        return model.DEGRADED, True
    return model.READY, True


class CachedReadiness:
    """At most one evaluation per `interval` seconds, shared by every caller (an unauthenticated readiness
    probe can then never cause more than one round of checks per interval). Thread-safe."""

    def __init__(self, evaluate: Callable[[], Report], interval: float = 5.0,
                 clock: Callable[[], float] = time.monotonic):
        self._evaluate, self._interval, self._clock = evaluate, interval, clock
        self._lock = threading.Lock()
        self._report: Report | None = None
        self._at = 0.0

    def get(self) -> Report:
        with self._lock:
            if self._report is None or self._clock() - self._at >= self._interval:
                self._report = self._evaluate()
                self._at = self._clock()
            return self._report
