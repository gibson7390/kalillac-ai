"""Restart supervision for the local acceptance preview (tools/preview_supervisor.py, tools/acceptance_preview.py).

The application ends itself when its singleton lock is lost (kalillac_server.py: SINGLETON_LOCK_LOST); that is
unchanged and not exercised here. These tests hold what the supervisor does about it: a bounded, growing wait before
each restart; never a second child while one runs; no restart at all when the lock is held by another process or the
configuration is refused; every exit recorded with its cause. And that the acceptance preview stays apart from the
protected environments (ports, cookie host, fence) and keeps its accounts' passwords out of its output.
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS))

import preview_supervisor as ps  # noqa: E402


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class FakeChild:
    pids = iter(range(5000, 6000))

    def __init__(self, log, lines=(), code=None):
        self.pid = next(FakeChild.pids)
        self.code = code
        with open(log, "a") as out:
            for line in lines:
                out.write(line + "\n")

    def poll(self):
        return self.code


def supervised(tmp_path, plans, **policy):
    """A Supervised whose successive children follow plans: (lines written at start, exit code or None)."""
    log = tmp_path / "app.log"
    log.write_text("SINGLETON_LOCK_LOST\n")            # An earlier run's marker: must never be read as this one's.
    clock, records, children = Clock(), [], []
    plans = list(plans)

    def spawn():
        lines, code = plans.pop(0)
        child = FakeChild(log, lines, code)
        children.append(child)
        return child
    policy = ps.RestartPolicy(**policy) if policy else ps.RestartPolicy()
    item = ps.Supervised("application", spawn, log, policy=policy, clock=clock, wall=lambda: 0.0, record=records.append)
    return item, clock, records, children


def test_the_policy_waits_longer_after_each_failure_then_gives_up():
    policy = ps.RestartPolicy()
    delays = [policy.after_exit(1.0) for _ in range(ps.MAX_FAILURES)]
    assert delays == [2.0, 4.0, 8.0, 16.0, 32.0, 60.0, 60.0, 60.0]
    assert policy.after_exit(1.0) is None                    # The ninth failure in a row: no more starts.


def test_a_run_that_lasted_starts_the_count_again():
    policy = ps.RestartPolicy()
    for _ in range(5):
        policy.after_exit(1.0)
    assert policy.after_exit(ps.HEALTHY_AFTER) == 2.0         # A healthy run before this exit: back to the first wait.
    assert policy.failures == 1


def test_a_lost_lock_is_restarted_after_the_wait_and_only_one_child_runs(tmp_path):
    item, clock, records, children = supervised(tmp_path, [
        (["SINGLETON_LOCK_ACQUIRED"], None), (["SINGLETON_LOCK_ACQUIRED"], None)])
    item.step()
    assert item.state == "running" and len(children) == 1
    item.step()
    assert len(children) == 1                                 # Running: never a second one.
    clock.now += 30
    children[0].code = 1
    with open(tmp_path / "app.log", "a") as out:
        out.write("SINGLETON_LOCK_LOST\n")
    item.step()
    assert item.state == "restarting" and item.child is None
    assert item.last_exit == {"code": 1, "marker": "SINGLETON_LOCK_LOST", "ran_seconds": 30.0, "at": 0.0}
    assert "SINGLETON_LOCK_LOST" in records[-1] and "restarting in 2s" in records[-1]
    clock.now += 1.9
    item.step()
    assert len(children) == 1                                 # Not before the wait is over.
    clock.now += 0.2
    item.step()
    assert item.state == "running" and len(children) == 2 and item.starts == 2
    status = item.status()
    assert status["pid"] == children[1].pid and status["state"] == "running"


def test_a_lock_held_by_another_process_is_never_forced(tmp_path):
    item, clock, records, children = supervised(tmp_path, [(["SINGLETON_LOCK_HELD"], 1)])
    item.step()
    item.step()
    assert item.state == "refused" and "another process holds the singleton lock" in item.reason
    clock.now += 3600
    item.step()
    assert len(children) == 1                                 # No second attempt, however long it waits.


def test_a_refused_configuration_is_not_retried(tmp_path):
    item, clock, records, children = supervised(tmp_path, [(["LAUNCHER_CONFIG_INVALID"], 2)])
    item.step()
    item.step()
    clock.now += 3600
    item.step()
    assert item.state == "refused" and len(children) == 1


def test_a_process_that_keeps_failing_is_not_restarted_in_a_loop(tmp_path):
    item, clock, records, children = supervised(
        tmp_path, [(["SINGLETON_START_FAILED"], 1)] * 10, delays=(1.0,), max_failures=3)
    for _ in range(40):
        item.step()
        clock.now += 1.0
    assert item.state == "failed" and len(children) == 4      # The first start and three restarts.
    assert "3 failures in a row" in item.reason
    assert item.last_exit["marker"] == "SINGLETON_START_FAILED"


def test_a_start_that_fails_before_the_process_exists_counts_and_waits(tmp_path):
    calls = []

    def database_down():
        calls.append(1)
        if len(calls) == 1:
            raise SystemExit(2)                               # Local staging's helpers end with SystemExit.

    item, clock, records, children = supervised(tmp_path, [(["SINGLETON_LOCK_ACQUIRED"], None)])
    item.before_start = database_down
    item.step()
    assert item.state == "restarting" and children == [] and item.last_exit["code"] is None
    assert "could not start" in records[-1]
    clock.now += 2.0
    item.step()
    assert item.state == "running" and len(children) == 1


def test_stop_ends_the_running_child(tmp_path):
    item, clock, records, children = supervised(tmp_path, [(["SINGLETON_LOCK_ACQUIRED"], None)])
    item.step()
    ended = []
    item.stop(lambda child: ended.append(child.pid))
    assert ended == [children[0].pid] and item.state == "stopped" and item.child is None


def test_the_status_file_is_replaced_whole(tmp_path):
    path = tmp_path / "status.json"
    ps.write_status(path, {"a": 1})
    ps.write_status(path, {"b": 2})
    assert json.loads(path.read_text()) == {"b": 2} and not (tmp_path / "status.json.tmp").exists()


def test_a_real_process_that_loses_its_lock_is_started_again(tmp_path):
    """Real processes and real time: a child that prints SINGLETON_LOCK_LOST and exits is restarted after the wait,
    and the second child runs."""
    log = tmp_path / "app.log"
    script = textwrap.dedent("""
        import pathlib, sys, time
        marker = pathlib.Path(sys.argv[1])
        if not marker.exists():
            marker.write_text("1")
            print("SINGLETON_LOCK_ACQUIRED"); print("SINGLETON_LOCK_LOST", flush=True); sys.exit(1)
        print("SINGLETON_LOCK_ACQUIRED", flush=True); time.sleep(30)
    """)

    def spawn():
        out = open(log, "ab")
        try:
            return subprocess.Popen([sys.executable, "-c", script, str(tmp_path / "first-run")], stdout=out,
                                    stderr=subprocess.STDOUT)
        finally:
            out.close()
    records = []
    item = ps.Supervised("application", spawn, log, policy=ps.RestartPolicy(delays=(0.3,)), record=records.append)
    deadline = time.monotonic() + 20
    try:
        while time.monotonic() < deadline and item.starts < 2:
            item.step()
            time.sleep(0.05)
        assert item.starts == 2 and item.state == "running" and item.child.poll() is None
        assert item.last_exit["marker"] == "SINGLETON_LOCK_LOST" and item.last_exit["code"] == 1
    finally:
        item.stop(lambda child: (child.terminate(), child.wait()))


# --- the acceptance preview's isolation -------------------------------------------------------------------------

def _preview_facts():
    """The tool's constants and fence decisions, read in a separate process (importing it sets that process's
    fence settings)."""
    code = textwrap.dedent("""
        import json, sys
        sys.path[:0] = [sys.argv[1], sys.argv[1] + "/.."]
        import acceptance_preview as a
        def refused(env):
            try:
                a.child_environment(env)
            except SystemExit:
                return True
            return False
        base = {"KALILLAC_DB_HOST": "127.0.0.1", "KALILLAC_DB_PORT": str(a.PG_PORT)}
        print(json.dumps({
            "ports": [a.WEB_PORT, a.APP_PORT, a.PG_PORT], "protected": sorted(a.protected_ports()), "origin": a.ORIGIN,
            "root": str(a.ROOT), "deployment": a.DEPLOYMENT,
            "own_database_accepted": not refused(base),
            "dev_preview_database_refused": refused({**base, "KALILLAC_DB_PORT": "55434"}),
            "staging_origin_refused": refused({**base, "KALILLAC_SITE_ORIGIN": "http://localhost:8010"}),
            "dev_origin_refused": refused({**base, "KALILLAC_BILLING_SUCCESS_URL": "http://localhost:8020/x"}),
        }))
    """)
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(TOOLS)], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_the_acceptance_preview_uses_its_own_ports_host_root_and_database():
    facts = _preview_facts()
    assert facts["ports"] == [8040, 8041, 55437]
    assert not set(facts["ports"]) & set(facts["protected"])
    assert {8010, 8011, 55433, 8020, 8021, 8022, 55434} <= set(facts["protected"])
    # 127.0.0.1, not localhost: cookies are kept per host, so its session never meets a localhost one.
    assert facts["origin"] == "http://127.0.0.1:8040"
    assert facts["root"] == "/var/lib/kalillac-local-staging-acceptance" and facts["deployment"] == "kalillac-local-acceptance"
    assert facts["own_database_accepted"] and facts["dev_preview_database_refused"]
    assert facts["staging_origin_refused"] and facts["dev_origin_refused"]


def _function(name):
    tree = ast.parse((TOOLS / "acceptance_preview.py").read_text(encoding="utf-8"))
    return next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == name)


def test_the_deployment_is_named_before_its_root_is_checked():
    """The root's ownership marker records the deployment: naming it after the check marks the root with local
    staging's name, and reset then refuses (found in Phase 3B)."""
    configure = _function("configure")
    named = min(node.lineno for node in ast.walk(configure)
                if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "ls.DEPLOYMENT")
    checked = min(node.lineno for node in ast.walk(configure)
                  if isinstance(node, ast.Call) and ast.unparse(node.func) == "ls.owned_root")
    assert named < checked


def test_passwords_are_printed_only_by_the_credentials_command():
    source = (TOOLS / "acceptance_preview.py").read_text(encoding="utf-8")
    for name in ("quiet_status", "status", "setup", "start", "supervise"):
        assert "demo-accounts" not in ast.unparse(_function(name)), name
    assert "demo-accounts" in ast.unparse(_function("credentials"))
    assert "ls.status = quiet_status" in source                # Local staging's own status prints the file.
