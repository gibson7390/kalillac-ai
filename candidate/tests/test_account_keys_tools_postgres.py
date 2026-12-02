"""Stage S4 (F2, F4): the content-key registration tool on real disposable PostgreSQL 16.

* It binds itself to its target before any write: the database instance (the registration receipt) and a deployment
  already recorded must be the keyring's; a wrong target or a mismatched keyring writes nothing.
* It accepts only a synthetic keyring at this stage (unsupported_mode otherwise).
* A dry run commits nothing.
* A lost COMMIT acknowledgement (a real protocol fault through the accepted proxy) is reported as OUTCOME_UNKNOWN
  (exit 3), never as applied or failed; a rerun reports what the database holds.
* Behind an exclusive fixture gate it waits at the gate itself, before reading or locking anything else, and its
  deadline ends the wait with nothing written.

Every keyring and database is synthetic and disposable.
"""
from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import text

from account_keys_support import admin_owned, admin_url, keyring_env, write_keyring
from governed_pg_support import Proxy
from kalillac_keys import KeyOutcomeUnknown, KeyUnavailable
from kalillac_keys.owned import deadline_after
from test_account_keys_postgres import closure, waiting
from test_v1_login_postgres import world  # noqa: F401
from tools.provision_content_keys import Refused, register

CANDIDATE = Path(__file__).resolve().parents[1]


def registered(w):
    with w.admin_engine.connect() as c:
        return (c.execute(text("SELECT count(*) FROM kalillac.content_deployment")).scalar_one(),
                c.execute(text("SELECT count(*) FROM kalillac.content_key_versions")).scalar_one())


def run(w, keyring, **kwargs):
    engine = admin_owned(w)
    try:
        return register(engine, keyring, synthetic=kwargs.pop("synthetic", True), **kwargs)
    finally:
        engine.close()


def test_the_target_is_bound_before_any_write(world, tmp_path):  # noqa: F811
    w = world
    wrong, _ = write_keyring(w, tmp_path, instance=uuid.uuid4(), name="wrong.json")
    with pytest.raises(Refused, match="wrong_target"):
        run(w, wrong, apply=True)
    assert registered(w) == (0, 0), "S4-TOOL-TARGET"
    with pytest.raises(Refused, match="unsupported_mode"):
        run(w, wrong, apply=True, synthetic=False)
    ours, _ = write_keyring(w, tmp_path, name="ours.json")
    assert run(w, ours, apply=False) == [("deployment", "initialized"), ("kek-v1", "registered")]
    assert registered(w) == (0, 0)                                   # the dry run committed nothing
    assert run(w, ours, apply=True) == [("deployment", "initialized"), ("kek-v1", "registered")]
    assert registered(w) == (1, 1)
    # Another deployment's keyring for the same database instance: refused before anything is written.
    other, _ = write_keyring(w, tmp_path, name="other.json")
    with pytest.raises(Refused, match="deployment_mismatch"):
        run(w, other, apply=True)
    assert registered(w) == (1, 1)
    assert run(w, ours, apply=True) == [("deployment", "exists"), ("kek-v1", "exists")]


def cli(w, keyring_path, url, *arguments, synthetic=True):
    url_file = Path(str(keyring_path) + ".admin-url")
    url_file.write_text(url, encoding="utf-8")
    env = {**os.environ, **keyring_env(keyring_path)}
    if not synthetic:
        env.pop("KALILLAC_CONTENT_KEYRING_SYNTHETIC")
    done = subprocess.run([sys.executable, "-B", str(CANDIDATE / "tools" / "provision_content_keys.py"), "register",
                           "--admin-url-file", str(url_file), *arguments], env=env, capture_output=True, text=True,
                          timeout=120, cwd=str(CANDIDATE))
    return done.returncode, done.stdout.strip().splitlines()


def _url(w, port=None):
    url = admin_url(w)
    if port is not None:
        url = url.set(port=port)
    return url.set(query={"sslmode": "disable"}).render_as_string(hide_password=False)


def test_the_command_reports_refusal_dry_run_and_application_distinctly(world, tmp_path):  # noqa: F811
    w = world
    _keyring, path = write_keyring(w, tmp_path)
    assert cli(w, path, _url(w), "--apply", synthetic=False)[0] == 2
    assert cli(w, path, _url(w)) == (0, ["deployment: initialized", "kek-v1: registered",
                                         "DRY_RUN_PASSED (nothing was changed)"])
    assert registered(w) == (0, 0)
    assert cli(w, path, _url(w), "--apply") == (0, ["deployment: initialized", "kek-v1: registered", "APPLIED"])
    assert registered(w) == (1, 1)
    wrong_keyring, wrong_path = write_keyring(w, tmp_path, instance=uuid.uuid4(), name="wrong.json")
    code, lines = cli(w, wrong_path, _url(w), "--apply")
    assert code == 2 and lines[-1].startswith("REFUSED: wrong_target")


def _commit_rule(action):
    """The registration transaction's COMMIT (after register_key_version on that connection) gets `action`."""
    seen = {}

    def rule(st, mtype, payload):
        data = payload.decode(errors="replace")
        if mtype in ("P", "Q") and "register_key_version" in data:
            seen[st["id"]] = True
            return None
        if mtype == "Q" and data.rstrip("\0").strip().upper() == "COMMIT" and seen.pop(st["id"], False):
            rule.fired = True
            return action
        return None
    rule.fired = False
    return rule


@pytest.mark.parametrize("mode", ["before", "after"])
def test_a_lost_commit_is_reported_unknown_and_a_rerun_tells_the_truth(world, tmp_path, mode):  # noqa: F811
    w = world
    _keyring, path = write_keyring(w, tmp_path)
    proxy = Proxy(admin_url(w).port)
    try:
        rule = _commit_rule("drop_close" if mode == "before" else "forward_swallow")
        proxy.rules.append(rule)
        code, lines = cli(w, path, _url(w, proxy.port), "--apply")
        assert rule.fired and code == 3 and lines[-1].startswith("OUTCOME_UNKNOWN"), ("S4-TOOL-UNKNOWN", code, lines)
    finally:
        proxy.close()
    time.sleep(0.2)
    assert registered(w) == ((1, 1) if mode == "after" else (0, 0))
    expected = ("exists", "exists") if mode == "after" else ("initialized", "registered")
    assert cli(w, path, _url(w), "--apply") == (0, [f"deployment: {expected[0]}", f"kek-v1: {expected[1]}", "APPLIED"])
    assert registered(w) == (1, 1)


def test_the_registration_waits_at_the_gate_first_and_its_deadline_ends_the_wait(world, tmp_path):  # noqa: F811
    w = world
    keyring, _path = write_keyring(w, tmp_path)
    holder, result = closure(w), {}
    holder_pid = holder.scalar(text("SELECT pg_backend_pid()"))
    try:
        thread = threading.Thread(target=lambda: result.update(value=_attempt(w, keyring, deadline_after(30.0))))
        thread.start()
        waiting(w, "service_gate_shared")
        with w.admin_engine.connect() as c:
            waiter = c.scalar(text("SELECT a.pid FROM pg_stat_activity a WHERE a.wait_event_type = 'Lock'"
                                   " AND :h = ANY (pg_blocking_pids(a.pid))"), {"h": holder_pid})
            held = c.execute(text("SELECT c.relname FROM pg_locks l JOIN pg_class c ON c.oid = l.relation"
                                  " WHERE l.pid = :p AND c.relname IN ('content_deployment', 'content_key_versions',"
                                  " 'account_registration_activation')"), {"p": waiter}).all()
        assert waiter is not None and held == [], "S4-TOOL-GATE-FIRST"
        holder.rollback()
        thread.join(60)
    finally:
        holder.close()
    assert result["value"] == [("deployment", "initialized"), ("kek-v1", "registered")]
    # Held past a short deadline: the wait ends with the deadline, nothing is written, the outcome is known.
    other, _ = write_keyring(w, tmp_path, name="second.json")
    holder = closure(w)
    try:
        started = time.monotonic()
        outcome = _attempt(w, other, deadline_after(1.0))
        took = time.monotonic() - started
    finally:
        holder.rollback()
        holder.close()
    assert outcome in ("KeyUnavailable:rolled_back", "KeyUnavailable:deadline_exceeded") and took < 3.0
    assert registered(w) == (1, 1)


def _attempt(w, keyring, deadline):
    try:
        return run(w, keyring, apply=True, deadline=deadline)
    except (KeyUnavailable, KeyOutcomeUnknown) as failed:
        return type(failed).__name__ + ":" + failed.code
