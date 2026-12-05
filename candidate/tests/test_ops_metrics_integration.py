"""kalillac_ops.metrics (pass-through middleware, bounded labels, snapshot) and kalillac_ops.integration (flags,
GET /api/ready). The public application file is checked statically: /api/health keeps its exact body and the
monitoring hook is the file's last statement, inert unless a flag is on."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re

import pytest

from kalillac_ops import health, integration, metrics, model, storefile

CANDIDATE = Path(__file__).resolve().parents[1]
APP = CANDIDATE / "app_fastapi_candidate.py"


def run(coro):
    return asyncio.run(coro)


async def call(app, path="/api/chat", method="POST"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)
    await app({"type": "http", "path": path, "method": method, "headers": []}, receive, send)
    return sent


# --- labels ---------------------------------------------------------------------------------------------

@pytest.mark.parametrize("path,family", [
    ("/api/health", "health"), ("/api/ready", "health"), ("/api/chat", "chat"), ("/api/chat/stream", "chat"),
    ("/api/plan", "chat"), ("/api/account/billing/portal", "billing"), ("/api/billing/webhook", "billing"),
    ("/api/account/sessions/6f1c0a8e", "account"), ("/api/spaces/123/files", "spaces"), ("/api/files/x", "files"),
    ("/api/support/requests", "support"), ("/api/unknown", "api_other"), ("/", "web"), ("/register", "web"),
    ("/api/chatty", "api_other"), (None, "web"),
])
def test_route_family_is_a_closed_set(path, family):
    assert metrics.route_family(path) == family and family in metrics.FAMILY_NAMES


def test_series_cannot_grow_with_traffic():
    registry = metrics.Registry()

    async def ok(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})
    app = metrics.MetricsMiddleware(ok, registry)
    for i in range(300):
        run(call(app, f"/api/account/{i:032x}/x{i}", ["GET", "POST", "PATCH", f"X{i}"][i % 4]))
    snapshot = registry.snapshot()
    assert len(snapshot["requests"]) <= len(metrics.FAMILY_NAMES) * len(metrics.METHODS) * len(metrics.STATUS_CLASSES)
    text = json.dumps(snapshot)
    assert "x1" not in text and "0000000000" not in text and "X1" not in text


# --- the middleware passes everything through -----------------------------------------------------------

def test_streamed_messages_are_forwarded_unchanged_and_in_order():
    registry = metrics.Registry()
    chunks = [b"data: one\n\n", b"data: two\n\n", b""]
    forwarded_before_next = []

    async def streaming(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/event-stream")]})
        for index, chunk in enumerate(chunks):
            await send({"type": "http.response.body", "body": chunk, "more_body": index < len(chunks) - 1})
            forwarded_before_next.append(len(sent))
    sent = []

    async def send(message):
        sent.append(message)

    async def go():
        await metrics.MetricsMiddleware(streaming, registry)({"type": "http", "path": "/api/chat", "method": "POST"},
                                                             None, send)
    run(go())
    assert [m.get("body") for m in sent[1:]] == chunks
    assert sent[0]["headers"] == [(b"content-type", b"text/event-stream")]
    assert forwarded_before_next == [2, 3, 4]                     # Each chunk reached the client immediately.
    assert registry.snapshot()["requests"] == [{"family": "chat", "method": "POST", "status": "2xx", "count": 1}]


def test_an_exception_is_counted_as_500_and_re_raised():
    registry = metrics.Registry()

    async def broken(scope, receive, send):
        raise RuntimeError("provider said: secret prompt text")
    with pytest.raises(RuntimeError):
        run(call(metrics.MetricsMiddleware(broken, registry)))
    snapshot = registry.snapshot()
    assert snapshot["requests"][0]["status"] == "5xx" and "secret" not in json.dumps(snapshot)
    assert snapshot["in_flight"] == {}


def test_non_http_scopes_are_untouched():
    registry = metrics.Registry()
    seen = []

    async def inner(scope, receive, send):
        seen.append(scope["type"])
    run(metrics.MetricsMiddleware(inner, registry)({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"] and registry.snapshot()["requests"] == []


def test_a_response_that_never_finishes_is_still_counted_once():
    registry = metrics.Registry()

    async def disconnects(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"x", "more_body": True})
    run(call(metrics.MetricsMiddleware(disconnects, registry)))
    assert registry.snapshot()["requests"][0]["count"] == 1


# --- snapshot -------------------------------------------------------------------------------------------

def test_snapshot_file_holds_counts_pools_identity_and_readiness(tmp_path):
    registry = metrics.Registry()
    pool = type("P", (), {"size": lambda s: 5, "checkedout": lambda s: 1, "overflow": lambda s: -5,
                          "_max_overflow": 0})()
    report = health.Report("2026-12-04T00:00:00Z", "ready", True, True, (model.result("app", "ok", "x"),))
    writer = metrics.SnapshotWriter(tmp_path / metrics.SNAPSHOT_NAME, registry, interval=5,
                                    pools={"db_pool": lambda: type("E", (), {"pool": pool})(), "billing_pool": lambda: None},
                                    readiness=lambda: report, identity={"release": None, "deployment": "prod-1"})
    writer.write_once()
    snapshot = storefile.read_json(tmp_path / metrics.SNAPSHOT_NAME)
    assert snapshot["pools"] == {"billing_pool": None, "db_pool": {"size": 5, "checked_out": 1, "overflow": 0,
                                                                    "maximum": 5}}
    assert snapshot["readiness"]["overall"] == "ready" and snapshot["identity"]["deployment"] == "prod-1"


def test_the_snapshot_publishes_the_serving_processs_own_spending_controls(tmp_path):
    writer = metrics.SnapshotWriter(tmp_path / metrics.SNAPSHOT_NAME, metrics.Registry(), interval=5,
                                    controls=lambda: {"financial_safeguards": "enforced"})
    writer.write_once()
    assert storefile.read_json(tmp_path / metrics.SNAPSHOT_NAME)["spending_controls"] == {
        "financial_safeguards": "enforced"}

    def broken():
        raise RuntimeError("unreadable")
    metrics.SnapshotWriter(tmp_path / metrics.SNAPSHOT_NAME, metrics.Registry(), interval=5,
                           controls=broken).write_once()
    assert storefile.read_json(tmp_path / metrics.SNAPSHOT_NAME)["spending_controls"] is None


def test_serving_controls_come_from_the_loaded_admission_service_and_import_nothing():
    from types import SimpleNamespace as NS
    from kalillac_ops import serving_controls as sc
    name = sc.SERVICE_MODULE
    assert sc.spending_controls({}) is None                        # Not loaded: nothing published, never "on".
    assert sc.spending_controls({name: NS()}) is None              # No SERVICE attribute: not evidence.
    assert sc.spending_controls({name: NS(SERVICE=None)}) == {
        "provider_attempt_ceilings": "off", "financial_safeguards": "off", "account_attempt_limits": "off"}
    ceilings_only = NS(SERVICE=NS(finance=None, config=NS(accounts=None)))
    assert sc.spending_controls({name: ceilings_only}) == {
        "provider_attempt_ceilings": "enforced", "financial_safeguards": "off", "account_attempt_limits": "off"}
    everything = NS(SERVICE=NS(finance=object(), config=NS(accounts=object())))
    assert sc.spending_controls({name: everything}) == {
        "provider_attempt_ceilings": "enforced", "financial_safeguards": "enforced",
        "account_attempt_limits": "enforced"}
    source = (CANDIDATE / "kalillac_ops" / "serving_controls.py").read_text(encoding="utf-8")
    assert "import kalillac_routing" not in source and "from kalillac_routing" not in source
    assert "importlib" not in source and "__import__" not in source
    for forbidden in ("openai", "system_prompt", "stream_chat", "tavily", "brave", "app_fastapi_candidate"):
        assert forbidden not in source.lower()
    assert integration.spending_controls is sc.spending_controls


def test_snapshot_failure_never_reaches_the_application(tmp_path):
    writer = metrics.SnapshotWriter(tmp_path / "missing-dir" / "s.json", metrics.Registry(), interval=1)
    writer.interval = 0.01
    writer._stop.set()
    writer._run()                                  # Returns at once; nothing raised.
    with pytest.raises(storefile.StateError):
        writer.write_once()


def test_error_ratio_uses_deltas_and_restarts():
    def snap(started, ok, errors, probes=0):
        return {"started_at": started, "requests": [
            {"family": "chat", "method": "POST", "status": "2xx", "count": ok},
            {"family": "chat", "method": "POST", "status": "5xx", "count": errors},
            {"family": "health", "method": "GET", "status": "5xx", "count": probes}]}
    first = snap("2026-12-04T00:00:00Z", 100, 0, probes=50)
    second = snap("2026-12-04T00:00:00Z", 150, 50, probes=500)
    assert metrics.error_ratio(first, second) == {"requests": 100, "server_error_ratio": 0.5}
    restarted = snap("2026-12-04T01:00:00Z", 10, 0)
    assert metrics.error_ratio(second, restarted) == {"requests": 10, "server_error_ratio": 0.0}


# --- integration flags ----------------------------------------------------------------------------------

def test_flags_off_installs_nothing():
    class Recorder:
        def __getattr__(self, name):
            raise AssertionError(f"touched the application: {name}")
    assert integration.install(Recorder(), {}) == {"metrics": False, "readiness": False}


@pytest.mark.parametrize("environ", [
    {"KALILLAC_OPS_METRICS_ENABLED": "maybe"},
    {"KALILLAC_OPS_METRICS_ENABLED": "on"},
    {"KALILLAC_OPS_METRICS_ENABLED": "on", "KALILLAC_OPS_STATE_DIR": "relative"},
    {"KALILLAC_OPS_METRICS_ENABLED": "on", "KALILLAC_OPS_STATE_DIR": "/srv/ops", "KALILLAC_OPS_SNAPSHOT_SECONDS": "1"},
])
def test_invalid_flags_stop_startup(environ):
    with pytest.raises(integration.OpsConfigurationError):
        if environ.get("KALILLAC_OPS_METRICS_ENABLED") == "maybe":
            integration.flag(environ, "KALILLAC_OPS_METRICS_ENABLED")
        else:
            integration.state_directory(environ, required=True)
            integration.snapshot_interval(environ)


def test_readiness_route_answers_one_word(tmp_path, monkeypatch):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    app = fastapi.FastAPI()
    unsafe = health.Report("2026-12-04T00:00:00Z", "unsafe", True, False,
                           (model.result("crypto", "unsafe", "encryption_activation_refused",
                                         settings=("KALILLAC_ACCOUNT_KEYS",)),))
    monkeypatch.setattr(health, "run_checks", lambda checks, **kw: unsafe)
    monkeypatch.setattr(integration, "readiness_checks", lambda environ, started: [])
    installed = integration.install(app, {"KALILLAC_OPS_READINESS_ENABLED": "on"})
    assert installed == {"metrics": False, "readiness": True}
    response = TestClient(app).get("/api/ready")
    assert response.status_code == 503 and response.json() == {"status": "unsafe"}
    assert response.headers["cache-control"] == "no-store"


def test_metrics_middleware_is_outermost_when_enabled(tmp_path):
    fastapi = pytest.importorskip("fastapi")
    app = fastapi.FastAPI()
    app.add_middleware(type("Other", (), {"__init__": lambda s, app: setattr(s, "app", app),
                                          "__call__": lambda s, *a: s.app(*a)}))
    integration.install(app, {"KALILLAC_OPS_METRICS_ENABLED": "on", "KALILLAC_OPS_STATE_DIR": str(tmp_path)})
    assert app.user_middleware[0].cls is metrics.MetricsMiddleware


# --- the public application file ------------------------------------------------------------------------

def test_health_endpoint_is_unchanged_and_the_hook_is_last():
    source = APP.read_text(encoding="utf-8")
    assert re.search(r'@api\.get\("/api/health"\)\ndef health\(\):\n(?:\s+#.*\n)*\s+return \{"status": "ok"\}\n',
                     source)
    statements = [line for line in source.rstrip().splitlines() if line and not line.startswith("#")]
    assert statements[-2:] == ["from kalillac_ops.integration import install as _install_operational_monitoring",
                               "_install_operational_monitoring(api)"]
    assert source.count("kalillac_ops") == 1


def test_integration_never_imports_response_generation():
    for name in ("integration.py", "metrics.py", "health.py", "checks.py"):
        text = (CANDIDATE / "kalillac_ops" / name).read_text(encoding="utf-8")
        assert "app_fastapi_candidate" not in text
        for forbidden in ("openai", "system_prompt", "kalillac_routing", "stream_chat", "tavily", "brave"):
            assert forbidden not in text.lower()


# --- the real application, in a child process ------------------------------------------------------------

REAL_APP = (
    "import socket\nattempts=[]\n_gai=socket.getaddrinfo\n"
    "def _g(host,*a,**k):\n"
    " if host not in (None,'localhost','127.0.0.1','::1','testserver'): attempts.append(host); raise OSError('blocked')\n"
    " return _gai(host,*a,**k)\n"
    "socket.getaddrinfo=_g\n"
    "import app_fastapi_candidate as a\n"
    "from fastapi.testclient import TestClient\n"
    "from kalillac_ops.metrics import MetricsMiddleware\n"
    "with TestClient(a.api) as c:\n"
    "    r=c.get('/api/health'); print('health', r.status_code, r.text)\n"
    "    r=c.get('/api/ready'); print('ready', r.status_code, sorted(r.json()) if r.status_code != 404 else None)\n"
    "print('middleware', sum(m.cls is MetricsMiddleware for m in a.api.user_middleware),\n"
    "      bool(a.api.user_middleware) and a.api.user_middleware[0].cls is MetricsMiddleware)\n"
    "print('attempts', len(attempts))\n"
)


def _real_app(tmp_path, overrides):
    import os
    import subprocess
    import sys
    pytest.importorskip("fastapi")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KALILLAC_", "CREDENTIALS_DIRECTORY"))}
    env.update({"GROQ_API_KEY": "test-not-real", **overrides})
    return subprocess.run([sys.executable, "-c", REAL_APP], cwd=CANDIDATE, env=env, capture_output=True, text=True,
                          timeout=180)


def test_the_real_application_is_unchanged_with_the_flags_off(tmp_path):
    result = _real_app(tmp_path, {})
    assert result.returncode == 0, result.stderr[-2000:]
    lines = result.stdout.strip().splitlines()[-4:]
    assert lines == ['health 200 {"status":"ok"}', "ready 404 None", "middleware 0 False", "attempts 0"]


def test_the_real_application_with_both_flags(tmp_path):
    result = _real_app(tmp_path, {"KALILLAC_OPS_METRICS_ENABLED": "on", "KALILLAC_OPS_READINESS_ENABLED": "on",
                                  "KALILLAC_OPS_STATE_DIR": str(tmp_path)})
    assert result.returncode == 0, result.stderr[-2000:]
    lines = result.stdout.strip().splitlines()[-4:]
    assert lines[0] == 'health 200 {"status":"ok"}'
    assert lines[1] in ("ready 200 ['status']", "ready 503 ['status']")
    assert lines[2:] == ["middleware 1 True", "attempts 0"]


def test_an_invalid_flag_stops_the_real_application(tmp_path):
    result = _real_app(tmp_path, {"KALILLAC_OPS_METRICS_ENABLED": "on"})
    assert result.returncode != 0 and "KALILLAC_OPS_STATE_DIR is required" in result.stderr
