"""Launcher restart safety (opt-in): the maintenance marker, distinct exit statuses, and the systemd policy files.

No server, database, provider or network: the singleton, the monitor and Uvicorn are stubs, exactly as in
test_kalillac_server.py. Default behaviour (neither variable set) must stay what tools/preview_supervisor.py
expects: markers unchanged, a held singleton exits 1.
"""
import os
from pathlib import Path
import re
import sys

import pytest

import kalillac_server as server

CANDIDATE = Path(__file__).resolve().parents[1]
REPO = CANDIDATE.parent
DROP_IN = REPO / "deploy" / "ops" / "kalillac-restart-policy.conf.template"
STAGING_UNIT = REPO / "deploy" / "staging" / "kalillac-staging.service.template"
MAINTENANCE = server.MAINTENANCE_FILE_VARIABLE
DISTINCT = server.DISTINCT_EXITS_VARIABLE
ARGV = ["--deployment-id", "prod"]


class Launcher:
    """Stubbed singleton, monitor and Uvicorn around the real main(); records everything that is touched."""

    def __init__(self, monkeypatch, tmp_path):
        import kalillac_db.config
        self.events = []
        self.held = False
        self.fails = False
        events = self.events
        launcher = self

        def database_enabled():
            events.append("database")
            return False
        monkeypatch.setattr(kalillac_db.config, "database_enabled", database_enabled)
        for name in ("WEB_CONCURRENCY", "UVICORN_WORKERS", "GUNICORN_CMD_ARGS", "UVICORN_RELOAD",
                     MAINTENANCE, DISTINCT):
            monkeypatch.delenv(name, raising=False)

        class Lease:
            def __init__(self, *args):
                events.append("lease")
            def acquire(self):
                events.append("acquire")
                if launcher.held:
                    raise server.SingletonHeld()
            def close(self):
                events.append("close")

        class Instance:
            should_exit = False
            started = True
            def __init__(self, config):
                pass
            def run(self):
                events.append("run")
                if launcher.fails:
                    raise RuntimeError("synthetic server failure")

        def config(app, **kwargs):
            events.append("app-config")
            return kwargs

        class Monitor:
            lost = False
            def __init__(self, lease, *args, **kwargs):
                self.lease = lease
            def start(self):
                events.append("monitor-start")
            def close(self):
                events.append("monitor-stop")
                self.lease.close()
                return True

        class Uvicorn:
            # Every use of the server or its configuration is recorded: none may happen under maintenance.
            # Other attributes (the import system looks up __spec__) are absent, as on SimpleNamespace.
            def __getattr__(self, name):
                if name not in ("Config", "Server"):
                    raise AttributeError(name)
                events.append("uvicorn")
                return {"Config": config, "Server": Instance}[name]

        monkeypatch.setattr(server, "HostSingleton", Lease)
        monkeypatch.setattr(server, "SingletonMonitor", Monitor)
        monkeypatch.setitem(sys.modules, "uvicorn", Uvicorn())
        self.argv = ARGV + ["--lock-directory", str(tmp_path / "locks")]

    def run(self, capsys):
        result = server.main(self.argv)
        return result, capsys.readouterr().out.splitlines()


@pytest.fixture
def launcher(monkeypatch, tmp_path):
    return Launcher(monkeypatch, tmp_path)


NORMAL = ["lease", "acquire", "uvicorn", "uvicorn", "app-config", "monitor-start", "run", "monitor-stop", "close"]


def test_exit_status_constants_are_fixed():
    assert (server.EXIT_OK, server.EXIT_FAILED, server.EXIT_CONFIG, server.EXIT_HELD, server.EXIT_MAINTENANCE) == (
        0, 1, 2, 3, 4)


@pytest.mark.parametrize("distinct", [None, "1"])
def test_maintenance_marker_refuses_before_singleton_database_and_application(launcher, monkeypatch, tmp_path,
                                                                              capsys, distinct):
    marker = tmp_path / "MAINTENANCE"
    marker.write_text("", encoding="utf-8")
    monkeypatch.setenv(MAINTENANCE, str(marker))
    if distinct is not None:
        monkeypatch.setenv(DISTINCT, distinct)
    result, out = launcher.run(capsys)
    assert result == server.EXIT_MAINTENANCE == 4
    assert out == ["MAINTENANCE_ACTIVE"]
    assert launcher.events == []          # no lease constructed or acquired, no database, no Uvicorn, no app
    assert marker.exists()                # the launcher never removes the marker


def test_absent_maintenance_marker_takes_the_normal_path(launcher, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv(MAINTENANCE, str(tmp_path / "MAINTENANCE"))
    result, out = launcher.run(capsys)
    assert result == server.EXIT_OK
    assert out == ["SINGLETON_LOCK_ACQUIRED"]
    assert launcher.events == ["database"] + NORMAL


def test_without_the_variables_the_normal_path_is_unchanged(launcher, capsys):
    result, out = launcher.run(capsys)
    assert result == 0 and out == ["SINGLETON_LOCK_ACQUIRED"]
    assert launcher.events == ["database"] + NORMAL


@pytest.mark.parametrize("value", ["MAINTENANCE", "relative/MAINTENANCE", "<STATE_DIR>/MAINTENANCE"])
def test_a_relative_maintenance_path_is_invalid_configuration(launcher, monkeypatch, capsys, value):
    monkeypatch.setenv(MAINTENANCE, value)
    result, out = launcher.run(capsys)
    assert result == server.EXIT_CONFIG == 2
    assert out == ["LAUNCHER_CONFIG_INVALID"]
    assert launcher.events == []
    with pytest.raises(server.LauncherConfigError):
        server.settings(ARGV, {MAINTENANCE: value})


def test_an_empty_maintenance_setting_is_off():
    assert server.settings(ARGV, {MAINTENANCE: ""}).maintenance_file is None
    assert server.settings(ARGV, {}).maintenance_file is None


@pytest.mark.parametrize("dangling", [False, True])
def test_a_symlink_marker_counts_as_present(launcher, monkeypatch, tmp_path, capsys, dangling):
    target = tmp_path / "target"
    if not dangling:
        target.write_text("", encoding="utf-8")
    marker = tmp_path / "MAINTENANCE"
    try:
        os.symlink(target, marker)
    except OSError:
        if os.name == "nt":
            pytest.skip("this Windows account may not create symbolic links (no Developer Mode or privilege)")
        raise
    monkeypatch.setenv(MAINTENANCE, str(marker))
    result, out = launcher.run(capsys)
    assert result == server.EXIT_MAINTENANCE
    assert out == ["MAINTENANCE_ACTIVE"]
    assert launcher.events == []


def test_an_unverifiable_marker_fails_closed(launcher, monkeypatch, tmp_path, capsys):
    marker = tmp_path / "MAINTENANCE"
    real = os.lstat
    def lstat(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(marker):
            raise PermissionError(13, "synthetic permission failure")
        return real(path, *args, **kwargs)
    monkeypatch.setattr(server.os, "lstat", lstat)
    monkeypatch.setenv(MAINTENANCE, str(marker))
    result, out = launcher.run(capsys)
    assert result == server.EXIT_MAINTENANCE
    assert out == ["MAINTENANCE_MARKER_UNVERIFIABLE error=PermissionError", "MAINTENANCE_ACTIVE"]
    assert launcher.events == []


@pytest.mark.parametrize("value,expected", [(None, 1), ("", 1), ("1", 3)])
def test_a_held_singleton_exits_three_only_when_distinct_exits_are_on(launcher, monkeypatch, capsys, value,
                                                                      expected):
    if value is not None:
        monkeypatch.setenv(DISTINCT, value)
    launcher.held = True
    result, out = launcher.run(capsys)
    assert result == expected
    assert out == ["SINGLETON_LOCK_HELD"]                  # the marker never changes
    # The refused lease releases only its own handle, once (HostSingleton.close never unlinks the lock file;
    # DatabaseSingleton.close discards its own connection), and nothing starts.
    assert launcher.events == ["database", "lease", "acquire", "close"]


@pytest.mark.parametrize("value", ["0", "2", "true", "yes", "on", " 1", "1 ", "01"])
def test_any_other_distinct_exits_value_is_invalid_configuration(launcher, monkeypatch, capsys, value):
    monkeypatch.setenv(DISTINCT, value)
    result, out = launcher.run(capsys)
    assert result == server.EXIT_CONFIG
    assert out == ["LAUNCHER_CONFIG_INVALID"]
    assert launcher.events == []


def test_distinct_exits_change_nothing_but_the_held_status(launcher, monkeypatch, capsys):
    monkeypatch.setenv(DISTINCT, "1")
    result, out = launcher.run(capsys)
    assert result == server.EXIT_OK and out == ["SINGLETON_LOCK_ACQUIRED"]
    launcher.fails = True
    launcher.events.clear()
    result, out = launcher.run(capsys)
    assert result == server.EXIT_FAILED
    assert out == ["SINGLETON_LOCK_ACQUIRED", "SINGLETON_START_FAILED"]


def _sections(path):
    """systemd unit file directives per section, comments and blank lines ignored."""
    sections, current = {}, None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        header = re.fullmatch(r"\[([A-Za-z]+)\]", line)
        if header:
            current = header.group(1)
            sections.setdefault(current, [])
            continue
        assert current is not None, f"directive outside a section: {line}"
        sections[current].append(line)
    return sections


PREVENTED = f"RestartPreventExitStatus={server.EXIT_CONFIG} {server.EXIT_HELD} {server.EXIT_MAINTENANCE}"


def test_the_drop_in_template_carries_the_restart_policy():
    assert b"\r" not in DROP_IN.read_bytes()
    sections = _sections(DROP_IN)
    assert set(sections) == {"Unit", "Service"}
    assert "StartLimitIntervalSec=900" in sections["Unit"] and "StartLimitBurst=5" in sections["Unit"]
    assert not any(line.startswith("StartLimit") for line in sections["Service"])
    service = sections["Service"]
    assert PREVENTED == "RestartPreventExitStatus=2 3 4" and PREVENTED in service
    for line in ("Restart=on-failure", "RestartSec=10", "TimeoutStopSec=30",
                 "Environment=KALILLAC_LAUNCHER_DISTINCT_EXITS=1",
                 "Environment=KALILLAC_MAINTENANCE_FILE=<STATE_DIR>/MAINTENANCE"):
        assert line in service, line
    text = DROP_IN.read_text(encoding="utf-8")
    assert "never bypassed" in text.lower()


def test_the_staging_unit_template_carries_the_same_policy_lines():
    sections = _sections(STAGING_UNIT)
    assert "StartLimitIntervalSec=900" in sections["Unit"] and "StartLimitBurst=5" in sections["Unit"]
    service = sections["Service"]
    assert PREVENTED in service and "Restart=on-failure" in service
    assert "Environment=KALILLAC_LAUNCHER_DISTINCT_EXITS=1" in service
    marker = [line for line in service if line.startswith(f"Environment={MAINTENANCE}=")]
    assert marker == [f"Environment={MAINTENANCE}=/var/lib/<UNIT_NAME>/MAINTENANCE"]
    # The state directory the marker lives in is the unit's own.
    assert "StateDirectory=<UNIT_NAME> <UNIT_NAME>/files" in service


def test_the_preview_supervisor_markers_are_still_printed_by_the_launcher():
    sys.path.insert(0, str(CANDIDATE / "tools"))
    try:
        import preview_supervisor as supervisor
    finally:
        sys.path.remove(str(CANDIDATE / "tools"))
    source = (CANDIDATE / "kalillac_server.py").read_text(encoding="utf-8")
    for marker in set(supervisor.REFUSING) | set(supervisor.MARKERS):
        assert f'print("{marker}", flush=True)' in source, marker
    # The supervisor refuses on the marker, not on the status, and never sees the opt-in statuses.
    assert "MAINTENANCE_ACTIVE" not in supervisor.MARKERS
