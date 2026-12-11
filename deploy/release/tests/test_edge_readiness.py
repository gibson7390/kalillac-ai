"""The activated fixture's edge readiness gate (edge-readiness.sh) against real systemd and nginx.

Hosted run 48716408378 failed at edge-check-before-handoff: the edge unit is Type=exec, so `systemctl start` returned
once nginx was exec'd and the HTTPS probe, under a millisecond later, found no listener (curl exit 7). The real-systemd
cases start nginx as a transient Type=exec unit (as root, Linux, nginx installed; skipped otherwise) and show the
single probe failing on a delayed start, the gate waiting for the unit's own listener and requiring exactly 502 over
verified TLS, and every other outcome refused at once with fixed diagnostic records.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
GATE = HERE / "edge-readiness.sh"
FIXTURE = HERE / "activated-restore-fixture.sh"
PROBE = HERE / "activated-restore-fixture.py"
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
TOOLS = ("nginx", "ss", "curl", "openssl", "systemd-run", "systemctl", "journalctl")


def _real_systemd() -> bool:
    if not sys.platform.startswith("linux") or os.geteuid() != 0:
        return False
    if Path("/proc/1/comm").read_text().strip() != "systemd":
        return False
    return all(shutil.which(tool, path=SYSTEM_PATH) for tool in TOOLS)


real = pytest.mark.skipif(not _real_systemd(), reason="needs root, systemd as PID 1 and nginx, ss, curl, openssl")


def test_the_fixture_gates_the_edge_between_its_start_and_the_handoff():
    text = FIXTURE.read_text()
    start = text.index('fixture_step systemd-start-edge systemctl start "$edge_service"\n')
    gate = text.index('fixture_step edge-check-before-handoff bash "$script/edge-readiness.sh" "$edge_service" '
                      '"$tls_port" "$fixture/edge-ca.pem" 502\n')
    handoff = text.index('fixture_step activated-handoff ')
    assert start < gate < handoff
    between = [line for line in text[start:gate].splitlines()[1:] if not line.startswith(("#", " ", "}", "edge_status"))]
    assert between == [], "nothing may probe the edge before the readiness gate"
    assert ('\ngrep -Ex "EDGE_READY listener=127\\.0\\.0\\.1:$tls_port status=502 waited_ms=[0-9]+" '
            '"$private/edge-check-before-handoff.log"\n') in text
    assert "edge-check-*) diagnostic_mode=edge ;;" in text


def test_edge_diagnostics_export_only_fixed_records(tmp_path, capsys):
    spec = importlib.util.spec_from_file_location("activated_restore_fixture_probe", PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    log = tmp_path / "edge.log"
    log.write_text(
        "EDGE_NOT_READY reason=unit_stopped\n"
        "EDGE_DIAGNOSTIC unit active=failed sub=failed result=exit-code exec_main_status=1 main_pid_running=no\n"
        "EDGE_DIAGNOSTIC listener=none waited_ms=41\n"
        "EDGE_DIAGNOSTIC journal=certificate_key_load_failed\n"
        "nginx: [emerg] cannot load certificate key \"/run/kalillac-activated-handoff.x/private/edge.key\"\n"
        "EDGE_DIAGNOSTIC journal=/run/secret\n"
    )
    probe.diagnose(str(log), "edge")
    assert capsys.readouterr().out.splitlines() == [
        "ACTIVATED_FIXTURE_DIAGNOSTIC EDGE_NOT_READY reason=unit_stopped",
        "ACTIVATED_FIXTURE_DIAGNOSTIC EDGE_DIAGNOSTIC unit active=failed sub=failed result=exit-code "
        "exec_main_status=1 main_pid_running=no",
        "ACTIVATED_FIXTURE_DIAGNOSTIC EDGE_DIAGNOSTIC listener=none waited_ms=41",
        "ACTIVATED_FIXTURE_DIAGNOSTIC EDGE_DIAGNOSTIC journal=certificate_key_load_failed",
    ]


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run(*argv: str, check: bool = True, **kwargs) -> subprocess.CompletedProcess:
    env = {"PATH": SYSTEM_PATH, "LC_ALL": "C"}
    return subprocess.run(argv, check=check, env=env, capture_output=True, text=True, timeout=60, **kwargs)


class Edge:
    """One nginx edge in a transient Type=exec unit, shaped like the fixture's (fenced: /api/ proxies to a closed port)."""

    def __init__(self, root: Path):
        import grp
        import pwd

        self.root = root
        self.port = _free_port()
        self.unit = f"kalillac-edge-readiness-{uuid.uuid4().hex[:12]}.service"
        user = pwd.getpwnam("nobody")
        self.user = f"{user.pw_name} {grp.getgrgid(user.pw_gid).gr_name}"
        for name in ("edge", "other"):
            _run("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "1",
                 "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                 "-keyout", str(root / f"{name}.key"), "-out", str(root / f"{name}-ca.pem"))

    def configure(self, api: str | None = None, listen: int | None = None, key: str = "edge.key") -> None:
        api = api or f"proxy_pass http://127.0.0.1:{_free_port()};"
        (self.root / "nginx.conf").write_text(f"""user {self.user};
worker_processes 1;
pid {self.root}/nginx.pid;
error_log stderr warn;
events {{ worker_connections 16; }}
http {{
    access_log off;
    server {{
        listen 127.0.0.1:{listen or self.port} ssl;
        ssl_certificate {self.root}/edge-ca.pem;
        ssl_certificate_key {self.root}/{key};
        location /api/ {{ {api} }}
    }}
}}
""")

    def start(self, delay: float = 0) -> subprocess.CompletedProcess:
        nginx = f'/usr/sbin/nginx -c {self.root}/nginx.conf -g "daemon off;"'
        command = ["/bin/sh", "-c", f"sleep {delay}; exec {nginx}"] if delay else \
            ["/usr/sbin/nginx", "-c", f"{self.root}/nginx.conf", "-g", "daemon off;"]
        return _run("systemd-run", "--quiet", f"--unit={self.unit}", "-p", "Type=exec", "-p", "TimeoutStopSec=10s",
                    "--", *command, check=False)

    def probe_once(self) -> int:
        """The fixture's former check: one HTTPS request straight after the start."""
        return _run("curl", "-sS", "--max-time", "5", "--cacert", str(self.root / "edge-ca.pem"), "-o", "/dev/null",
                    "-w", "%{http_code}", f"https://127.0.0.1:{self.port}/api/health", check=False).returncode

    def gate(self, ca: str = "edge-ca.pem", deadline: int = 20) -> tuple[subprocess.CompletedProcess, float]:
        began = time.monotonic()
        result = _run("/bin/bash", str(GATE), self.unit, str(self.port), str(self.root / ca), "502", str(deadline),
                      check=False, cwd="/")
        return result, time.monotonic() - began

    def stop(self) -> None:
        _run("systemctl", "stop", self.unit, check=False)
        _run("systemctl", "reset-failed", self.unit, check=False)


@pytest.fixture
def edge():
    root = Path(tempfile.mkdtemp(prefix="kalillac-edge-readiness."))
    root.chmod(0o755)
    instance = Edge(root)
    try:
        yield instance
    finally:
        instance.stop()
        if re.fullmatch(r"/tmp/kalillac-edge-readiness\.[A-Za-z0-9_]+", str(root)):
            shutil.rmtree(root)


def _records(result: subprocess.CompletedProcess) -> list[str]:
    lines = result.stdout.splitlines()
    assert all(re.fullmatch(r"EDGE_(?:READY|NOT_READY|DIAGNOSTIC) [A-Za-z0-9_=.: -]+", line) for line in lines), lines
    assert "/" not in result.stdout, "no path may leave the gate"
    return lines


@real
def test_delayed_start_fails_the_single_probe_and_passes_the_gate(edge):
    edge.configure()
    assert edge.start(delay=1.5).returncode == 0
    assert edge.probe_once() == 7, "the start returned before nginx listened: the hosted boundary"
    result, elapsed = edge.gate()
    assert result.returncode == 0, result.stdout
    (line,) = _records(result)
    assert re.fullmatch(rf"EDGE_READY listener=127\.0\.0\.1:{edge.port} status=502 waited_ms=[0-9]+", line)
    assert 0.5 < elapsed < 10


@real
def test_immediate_start_is_ready_with_the_fenced_answer(edge):
    edge.configure()
    assert edge.start().returncode == 0
    result, _ = edge.gate()
    assert result.returncode == 0, result.stdout
    assert _records(result)[0].startswith(f"EDGE_READY listener=127.0.0.1:{edge.port} status=502 ")


@real
def test_permanent_startup_failure_refuses_at_once_with_its_class(edge):
    edge.configure(key="missing.key")
    edge.start()
    result, elapsed = edge.gate()
    lines = _records(result)
    assert result.returncode == 1
    assert lines[0] == "EDGE_NOT_READY reason=unit_stopped"
    assert re.fullmatch(r"EDGE_DIAGNOSTIC unit active=failed sub=failed result=exit-code exec_main_status=1 "
                        r"main_pid_running=no", lines[1])
    assert lines[2].startswith("EDGE_DIAGNOSTIC listener=none ")
    assert "EDGE_DIAGNOSTIC journal=certificate_key_load_failed" in lines
    assert elapsed < 10


@real
def test_a_running_edge_that_never_listens_on_the_port_times_out(edge):
    edge.configure(listen=_free_port())
    assert edge.start().returncode == 0
    result, elapsed = edge.gate(deadline=2)
    lines = _records(result)
    assert result.returncode == 1
    assert lines[0] == "EDGE_NOT_READY reason=listener_timeout"
    assert "main_pid_running=yes" in lines[1] and lines[1].startswith("EDGE_DIAGNOSTIC unit active=active ")
    assert lines[2].startswith("EDGE_DIAGNOSTIC listener=none ")
    assert 2 <= elapsed < 8


@real
def test_any_answer_but_the_fenced_502_is_refused(edge):
    edge.configure(api="return 200;")
    assert edge.start().returncode == 0
    result, _ = edge.gate()
    assert result.returncode == 1
    assert _records(result)[0] == "EDGE_NOT_READY reason=unexpected_status status=200"


@real
def test_tls_is_verified_and_a_failure_is_not_retried(edge):
    edge.configure()
    assert edge.start().returncode == 0
    result, elapsed = edge.gate(ca="other-ca.pem")
    assert result.returncode == 1
    assert _records(result)[0] == "EDGE_NOT_READY reason=https_failed curl_exit=60"
    assert elapsed < 8


@real
def test_a_foreign_listener_on_the_port_is_refused(edge):
    edge.configure()
    with socket.socket() as squatter:
        squatter.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        squatter.bind(("127.0.0.1", edge.port))
        squatter.listen()
        edge.start(delay=1)
        result, elapsed = edge.gate()
    lines = _records(result)
    assert result.returncode == 1
    assert lines[0] == "EDGE_NOT_READY reason=foreign_listener"
    assert elapsed < 8
