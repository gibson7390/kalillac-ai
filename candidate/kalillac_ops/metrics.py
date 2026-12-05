"""Privacy-conscious request metrics for the public application (docs/OPERATIONS_MONITORING.md, package 2).

What is recorded, per request: its route FAMILY (a fixed prefix table: chat, account, billing, ...), its
method class (GET, POST, other), its status class (2xx ... 5xx) and its duration in fixed buckets. Nothing
else: no path, query, id, header, cookie, address, body, prompt or response. Every label comes from a closed
set, so the number of series is fixed (families x methods x classes) and cannot grow with traffic.

`MetricsMiddleware` is a pure ASGI pass-through. It forwards every message unchanged and immediately, never
buffers or delays a body, and never changes a status or header. It reads only the status of
`http.response.start`, and records after the last body message has already been handed on. Streaming
responses therefore stream exactly as before. It is installed only when KALILLAC_OPS_METRICS_ENABLED is on
(kalillac_ops.integration).

The registry lives in the application process. `SnapshotWriter` writes it, with the connection-pool
counters, to a private state file every few seconds (atomic replace, mode 0600). The operator tools read
that file. No network listener is added and nothing is exported off the host.
"""
from __future__ import annotations

import threading
import time
from typing import Callable, Mapping

from . import model, storefile

# Longest prefix first. A path that matches none is "api_other" under /api/, else "web".
FAMILIES = (
    ("/api/health", "health"), ("/api/ready", "health"), ("/api/chat", "chat"), ("/api/plan", "chat"),
    ("/api/account/billing", "billing"), ("/api/billing", "billing"), ("/api/account", "account"),
    ("/api/spaces", "spaces"), ("/api/files", "files"), ("/api/support", "support"),
)
FAMILY_NAMES = tuple(sorted({name for _, name in FAMILIES} | {"api_other", "web"}))
METHODS = ("GET", "POST", "other")
STATUS_CLASSES = ("1xx", "2xx", "3xx", "4xx", "5xx", "none")
SNAPSHOT_NAME = "metrics-snapshot.json"
BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)


def route_family(path: str) -> str:
    if not isinstance(path, str):
        return "web"
    for prefix, name in FAMILIES:
        if path == prefix or path.startswith(prefix + "/"):
            return name
    return "api_other" if path.startswith("/api/") or path == "/api" else "web"


def method_class(method) -> str:
    return method if method in ("GET", "POST") else "other"


def status_class(status) -> str:
    if type(status) is int and 100 <= status <= 599:
        return f"{status // 100}xx"
    return "none"


class Registry:
    """Counters and duration histograms over the closed label sets. Thread-safe."""

    def __init__(self):
        self._lock = threading.Lock()
        self.started_at = model.utc_timestamp()
        self._requests = {(f, m, s): 0 for f in FAMILY_NAMES for m in METHODS for s in STATUS_CLASSES}
        self._histograms = {f: [0] * (len(BUCKETS) + 1) for f in FAMILY_NAMES}
        self._sums = {f: 0.0 for f in FAMILY_NAMES}
        self._in_flight = {f: 0 for f in FAMILY_NAMES}

    def begin(self, family: str) -> None:
        with self._lock:
            self._in_flight[family] += 1

    def observe(self, family: str, method: str, status: str, seconds: float) -> None:
        if family not in self._histograms or method not in METHODS or status not in STATUS_CLASSES:
            return                                   # Never a new series.
        seconds = max(0.0, float(seconds))
        index = next((i for i, bound in enumerate(BUCKETS) if seconds <= bound), len(BUCKETS))
        with self._lock:
            self._requests[(family, method, status)] += 1
            self._histograms[family][index] += 1
            self._sums[family] += seconds
            self._in_flight[family] = max(0, self._in_flight[family] - 1)

    def snapshot(self) -> dict:
        with self._lock:
            requests = [{"family": f, "method": m, "status": s, "count": c}
                        for (f, m, s), c in sorted(self._requests.items()) if c]
            durations = {f: {"buckets": list(BUCKETS), "counts": list(self._histograms[f]),
                             "sum_seconds": round(self._sums[f], 6), "count": sum(self._histograms[f])}
                         for f in FAMILY_NAMES if sum(self._histograms[f])}
            in_flight = {f: n for f, n in self._in_flight.items() if n}
        return {"format": 1, "started_at": self.started_at, "requests": requests, "durations": durations,
                "in_flight": in_flight}


REGISTRY = Registry()


class MetricsMiddleware:
    def __init__(self, app, registry: Registry | None = None):
        self.app = app
        self.registry = registry or REGISTRY

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        family = route_family(scope.get("path", ""))
        method = method_class(scope.get("method"))
        registry, started = self.registry, time.perf_counter()
        state = {"status": None, "done": False}

        def finish(status):
            if not state["done"]:
                state["done"] = True
                registry.observe(family, method, status_class(status), time.perf_counter() - started)

        async def observed(message):
            if message.get("type") == "http.response.start":
                state["status"] = message.get("status")
            await send(message)                      # Unchanged, immediately.
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                finish(state["status"])

        registry.begin(family)
        try:
            await self.app(scope, receive, observed)
        except BaseException:
            finish(state["status"] if state["status"] is not None else 500)
            raise
        finish(state["status"])


def pool_counters(engine) -> dict | None:
    """Occupancy of a SQLAlchemy QueuePool from its counters (no connection is checked out)."""
    if engine is None:
        return None
    try:
        target = engine.pool
        return {"size": int(target.size()), "checked_out": int(target.checkedout()),
                "overflow": max(0, int(target.overflow())),
                "maximum": int(target.size()) + max(0, int(getattr(target, "_max_overflow", 0)))}
    except Exception:
        return None


class SnapshotWriter:
    """Writes registry + pool counters to `path` every `interval` seconds, on a daemon thread."""

    def __init__(self, path, registry: Registry | None = None, *, interval: float = 15.0,
                 pools: Mapping[str, Callable] | None = None, readiness: Callable | None = None,
                 identity: Mapping | None = None, mode: int = 0o600, controls: Callable | None = None):
        if interval < 1.0:
            raise ValueError("interval")
        if mode not in storefile.MODES:
            raise ValueError("mode")
        self.mode = mode                     # 0o640: readable by the monitoring group (finding F-1).
        self.path, self.registry, self.interval = path, registry or REGISTRY, interval
        self.pools = dict(pools or {})
        self.readiness = readiness           # () -> health.Report: the in-process checks, for ops_check.
        self.identity = dict(identity or {})
        self.controls = controls             # () -> dict | None: what this process enforces (serving_controls).
        for name in self.pools:
            model.code(name)
        self._stop = threading.Event()
        self._thread = None
        self.failures = 0

    def write_once(self) -> None:
        snapshot = self.registry.snapshot()
        snapshot["written_at"] = model.utc_timestamp()
        pools = {}
        for name, provider in sorted(self.pools.items()):
            try:
                pools[name] = pool_counters(provider())
            except Exception:
                pools[name] = None
        snapshot["pools"] = pools
        snapshot["identity"] = self.identity
        if self.controls is not None:
            try:
                snapshot["spending_controls"] = self.controls()
            except Exception:
                snapshot["spending_controls"] = None
        if self.readiness is not None:
            try:
                snapshot["readiness"] = self.readiness().as_dict()
            except Exception:
                snapshot["readiness"] = None
        storefile.write_json(self.path, snapshot, mode=self.mode)

    def _run(self):
        delay = 1.0                              # First snapshot shortly after start, then every interval.
        while not self._stop.wait(delay):
            delay = self.interval
            try:
                self.write_once()
                self.failures = 0
            except Exception:
                self.failures += 1               # Monitoring never disturbs the application.

    def start(self):
        self._thread = threading.Thread(target=self._run, name="kalillac-ops-snapshot", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()


def error_ratio(previous: Mapping | None, current: Mapping) -> dict:
    """Requests and server-error ratio between two snapshots (a restart, i.e. a new started_at, starts
    over from the current counts). Health and readiness probes are excluded."""
    def totals(snapshot):
        total = errors = 0
        for row in snapshot.get("requests", []):
            if row.get("family") == "health":
                continue
            total += int(row.get("count", 0))
            if row.get("status") == "5xx":
                errors += int(row.get("count", 0))
        return total, errors

    now_total, now_errors = totals(current)
    if previous and previous.get("started_at") == current.get("started_at"):
        before_total, before_errors = totals(previous)
        now_total, now_errors = max(0, now_total - before_total), max(0, now_errors - before_errors)
    return {"requests": now_total, "server_error_ratio": (now_errors / now_total) if now_total else 0.0}
