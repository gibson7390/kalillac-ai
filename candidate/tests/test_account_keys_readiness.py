"""Stage S4 (F4): with account keys on, the application serves only in the process the controlled launcher prepared.

Every other entry point is refused before it can serve: a direct ASGI server (its startup event refuses readiness, so
it exits), a server run without the lifespan protocol (every request is answered 503 and a WebSocket is closed), and
an in-process client of the application. With the feature off nothing changes: a direct server serves as before.

The readiness rule itself (kalillac_keys.runtime.ready) requires the launcher's installation in this very process, its
topology attestation and an established authority boundary; each part is checked. These tests open no database.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

CANDIDATE = Path(__file__).resolve().parents[1]


def _port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _env(keys: bool):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("KALILLAC_DB", "KALILLAC_DATABASE"))}
    env.pop("KALILLAC_ACCOUNT_KEYS", None)
    env.update(PYTHONDONTWRITEBYTECODE="1", KALILLAC_DB_ENABLED="false")
    if keys:
        env["KALILLAC_ACCOUNT_KEYS"] = "1"
    return env


def _serve(keys: bool, *extra):
    port = _port()
    process = subprocess.Popen([sys.executable, "-B", "-m", "uvicorn", "app_fastapi_candidate:api", "--host",
                                "127.0.0.1", "--port", str(port), *extra], env=_env(keys), cwd=str(CANDIDATE),
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return process, port


def _get(port, deadline=90.0):
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()
        except OSError:
            time.sleep(0.2)
    return None, b""


def test_a_direct_asgi_server_with_account_keys_on_refuses_to_start():
    process, port = _serve(True)
    try:
        output, _ = process.communicate(timeout=120)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode != 0, "S4-DIRECT-ASGI-REFUSED"
    assert "ACCOUNT_KEYS_NOT_READY code=not_started_by_launcher" in output
    assert "Application startup failed" in output


def test_a_server_without_the_lifespan_answers_every_request_503():
    process, port = _serve(True, "--lifespan", "off")
    try:
        status, body = _get(port)
        assert (status, json.loads(body or b"{}")) == (503, {"error": "service_unavailable"}), "S4-NO-LIFESPAN-503"
    finally:
        process.terminate()
        process.wait(30)


def test_with_account_keys_off_a_direct_server_serves_as_before():
    process, port = _serve(False)
    try:
        status, _body = _get(port)
        assert status == 200
    finally:
        process.terminate()
        process.wait(30)


def test_an_in_process_client_is_refused_and_its_startup_fails():
    script = """
import json, sys
sys.path.insert(0, '.')
from fastapi.testclient import TestClient
import app_fastapi_candidate as app
out = {}
client = TestClient(app.api)
out['without_lifespan'] = client.get('/api/health').status_code
try:
    with TestClient(app.api) as started:
        out['with_lifespan'] = started.get('/api/health').status_code
except RuntimeError as error:
    out['with_lifespan'] = 'refused:' + type(error).__name__
print(json.dumps(out))
"""
    done = subprocess.run([sys.executable, "-B", "-c", script], env=_env(True), cwd=str(CANDIDATE),
                          capture_output=True, text=True, timeout=180)
    assert done.returncode == 0, done.stderr[-2000:]
    out = json.loads(done.stdout.strip().splitlines()[-1])
    assert out == {"without_lifespan": 503, "with_lifespan": "refused:RuntimeError"}, "S4-IN-PROCESS-REFUSED"


def test_readiness_needs_the_launchers_installation_in_this_process_and_an_established_boundary(monkeypatch):
    from kalillac_keys import process as key_process
    from kalillac_keys import runtime
    monkeypatch.setattr(runtime, "_SERVICE", None)
    monkeypatch.setattr(runtime, "_STARTED", None)
    assert runtime.ready() is False
    sentinel = object()
    established = {"value": True}
    monkeypatch.setattr(key_process, "lifecycle_established", lambda: established["value"])
    # Installed by a tool (no topology attestation): never ready to serve.
    runtime.install(sentinel, process=object(), topology=None)
    assert runtime.ready() is False, "S4-READY-NEEDS-LAUNCHER"
    monkeypatch.setattr(runtime, "_SERVICE", None)
    runtime.install(sentinel, process=object(), topology=runtime.LAUNCHER_TOPOLOGY)
    assert runtime.ready() is True
    # In another process (a fork) the installation does not count.
    monkeypatch.setattr(runtime.os, "getpid", lambda: -1)
    assert runtime.ready() is False, "S4-READY-THIS-PROCESS"
    monkeypatch.undo()
    monkeypatch.setattr(runtime, "_SERVICE", sentinel)
    monkeypatch.setattr(runtime, "_STARTED", (os.getpid(), runtime.LAUNCHER_TOPOLOGY, object()))
    monkeypatch.setattr(key_process, "lifecycle_established", lambda: False)
    assert runtime.ready() is False                                  # the boundary is not established
    with pytest.raises(Exception):
        runtime.install(sentinel, process=object(), topology=runtime.LAUNCHER_TOPOLOGY)    # once per process
