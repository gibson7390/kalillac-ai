"""Stage S4 end to end on real disposable PostgreSQL 16: the account-key service with the real authority.

Each scenario runs in a fresh interpreter (tests/account_keys_scenarios.py) that activates the real cryptographic
authority, exactly as a serving or provisioning process does, and talks to the database as the runtime login through
the accepted governed engine. This file prepares the world (a synthetic keyring, the deployment and KEK registered by
the real registration tool, synthetic accounts), runs the scenarios and checks both what they report and what the
database and its statement log hold afterwards.

Covered: the startup checks and each refusal; the first key with authenticated wrapping and readback; ticket
accounting that never refunds; convergence across threads and across processes; the lifecycle decided again on every
path to an existing key, with cache eviction (F3); a killed process and lost COMMIT acknowledgements as real protocol
faults; one absolute deadline and cancellation at cold acquisition, a statement and COMMIT (F2); current authority on
every use whatever the cache holds; historical reads across a restart with a new epoch and in a process that never
activated; and the existing-account provisioning tool's stop-and-resume rules and target binding (F3).
"""
from __future__ import annotations

import base64
import json
import os
import signal
import subprocess
import sys
import uuid
from pathlib import Path

import pytest
from sqlalchemy import make_url, text

from account_keys_support import register_keyring
from governed_pg_support import ServerLog
from kalillac_keys.keyring import parse_keyring
from test_account_keys_postgres import as_maintenance, key_rows
from test_v1_login_postgres import customer, operator_request, world  # noqa: F401
from test_v1_revocation_postgres import admin_sql, set_user

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="the process boundary exists on Linux only")

CANDIDATE = Path(__file__).resolve().parents[1]
SCENARIOS = Path(__file__).with_name("account_keys_scenarios.py")


def _key():
    return base64.b64encode(os.urandom(32)).decode()


def keyring_document(deployment, instance, versions=("kek-v1",), active=None, keys=None):
    keys = keys or {}
    return {"format_version": 2, "deployment_id": str(deployment), "database_instance_id": str(instance),
            "active_kek": active or versions[-1],
            "keks": [{"version": v, "key_b64": keys.get(v) or _key()} for v in versions],
            "telemetry_pepper_b64": _key(), "search_cursor_key_b64": _key()}


def write_keyring(path, document):
    path.write_bytes(json.dumps(document).encode())
    path.chmod(0o600)
    return path


def register(w, path):
    """Register the keyring's deployment and KEKs with the real operator tool, as the key-maintenance role."""
    return register_keyring(w, parse_keyring(path.read_bytes()))


@pytest.fixture
def keyed(world, tmp_path):  # noqa: F811
    """The world with a registered synthetic keyring; returns (world, keyring path, its document)."""
    w = world
    document = keyring_document(uuid.uuid4(), w.instance)
    path = write_keyring(tmp_path / "content-keyring.json", document)
    assert register(w, path) == [("deployment", "initialized"), ("kek-v1", "registered")]
    assert register(w, path) == [("deployment", "exists"), ("kek-v1", "exists")]          # idempotent
    return w, path, document


def environment(w, path, **extra):
    return dict(os.environ, S4_RUNTIME_URL=w.runtime_engine.url.render_as_string(hide_password=False),
                S4_ADMIN_URL=w.admin_engine.url.render_as_string(hide_password=False),
                KALILLAC_CONTENT_KEYRING_FILE=str(path), KALILLAC_CONTENT_KEYRING_SYNTHETIC="1", **extra)


def command(scenario, arguments):
    return [sys.executable, "-I", "-B", str(SCENARIOS), scenario, json.dumps(arguments)]


def run(w, path, scenario, arguments=None, **extra):
    done = subprocess.run(command(scenario, arguments or {}), env=environment(w, path, **extra), capture_output=True,
                          text=True, timeout=240)
    assert done.returncode == 0, done.stderr[-3000:]
    return json.loads(done.stdout.strip().splitlines()[-1])


def wraps(w, user):
    with w.admin_engine.connect() as c:
        return [(r[0], r[1], bytes(r[2]).hex(), len(bytes(r[3])), len(bytes(r[4]))) for r in c.execute(text(
            "SELECT dek_version, kek_version, wrap_epoch, wrap_nonce, wrapped_dek FROM kalillac.account_data_keys"
            " WHERE user_id=:u AND wrapped_dek IS NOT NULL ORDER BY 1"), {"u": user})]


def scenario_statements(lines):
    """(backend, statement) the server logged for the scenarios' engine."""
    return ServerLog.statements(lines, app="kalillac-s4-scenario")


# --- startup (specification 4.2) ----------------------------------------------------------------------------------------

def test_startup_passes_on_the_reviewed_state_and_the_boundary_is_established(keyed):
    w, path, _document = keyed
    assert run(w, path, "startup") == {"ok": "passed", "established": True}


def test_startup_refuses_each_failing_check_with_its_own_code(keyed, tmp_path):
    w, path, document = keyed
    user, _ = customer(w)
    assert run(w, path, "ensure", {"accounts": [str(user)]})["first"] == [{"ok": [1, 1]}]

    def refusal(changed, **arguments):
        other = write_keyring(tmp_path / f"keyring-{uuid.uuid4().hex}.json", changed)
        return run(w, other, "startup", arguments).get("refused")
    kek = document["keks"][0]["key_b64"]
    # 4: another deployment's keyring. 5: another database instance's.
    assert refusal({**document, "deployment_id": str(uuid.uuid4())}) == "KeyStartupRefused:deployment_mismatch"
    assert refusal({**document, "database_instance_id": str(uuid.uuid4())}) == "KeyStartupRefused:database_instance_mismatch"
    # 6: a KEK whose check value is not the registered one; a keyring KEK the database never registered.
    assert refusal({**document, "keks": [{"version": "kek-v1", "key_b64": _key()}]}) == "KeyStartupRefused:kcv_mismatch"
    two = {**document, "keks": [{"version": "kek-v1", "key_b64": kek}, {"version": "kek-v2", "key_b64": _key()}]}
    assert refusal({**two, "active_kek": "kek-v2"}) == "KeyStartupRefused:kcv_mismatch"
    # 9: the image does not reproduce the known answers.
    assert run(w, path, "startup", {"break_known_answer": True}).get("refused") == "KeyStartupRefused:known_answer_failed"
    # Register kek-v2 (it becomes the active version; kek-v1 stays for decryption).
    second = write_keyring(tmp_path / "keyring-two.json", {**two, "active_kek": "kek-v2"})
    assert register(w, second) == [("deployment", "exists"), ("kek-v1", "exists"), ("kek-v2", "registered")]
    assert run(w, second, "startup") == {"ok": "passed", "established": True}
    # 3 with the database: the keyring's active KEK is not the database's active version.
    assert refusal({**two, "active_kek": "kek-v1"}) == "KeyStartupRefused:active_kek_mismatch"
    # 7: a KEK that live wrapped material still references is missing from the keyring.
    only_new = {**two, "active_kek": "kek-v2", "keks": [two["keks"][1]]}
    assert refusal(only_new) == "KeyStartupRefused:referenced_kek_missing"
    # The gate row is gone (its guard bypassed by the superuser): the catalog check passes, the gate fails closed.
    admin_sql(w, "SET LOCAL session_replication_role = replica", "DELETE FROM kalillac.service_gate")
    assert run(w, second, "startup").get("refused") == "KeyStartupRefused:key_state_unreadable"
    admin_sql(w, "SET LOCAL session_replication_role = replica", "INSERT INTO kalillac.service_gate (id) VALUES (1)")
    assert run(w, second, "startup") == {"ok": "passed", "established": True}


def test_startup_refuses_a_database_whose_deployment_was_never_registered(world, tmp_path):  # noqa: F811
    w = world
    path = write_keyring(tmp_path / "keyring.json", keyring_document(uuid.uuid4(), w.instance))
    assert run(w, path, "startup").get("refused") == "KeyStartupRefused:deployment_uninitialized"


# --- the first key, tickets and readback ----------------------------------------------------------------------------------

def test_the_first_key_is_wrapped_under_a_ticket_and_read_back_authenticated(keyed):
    w, path, _document = keyed
    first, second = customer(w)[0], customer(w)[0]
    out = run(w, path, "ensure", {"accounts": [str(first), str(second)]})
    assert out["first"] == [{"ok": [1, 1]}, {"ok": [1, 1]}] and out["again"] == out["first"]
    # One ticket per first key, in order, under this process's one epoch; none for a key that already exists.
    assert out["issued_after_first"] == 2 and [sequence for sequence, _epoch in out["tickets"]] == [1, 2]
    assert {epoch for _sequence, epoch in out["tickets"]} == {out["epoch"]}
    assert len(set(out["tags"].values())) == 2 and all(len(tag) == 16 for tag in out["tags"].values())
    for account in (first, second):
        assert wraps(w, account) == [(1, "kek-v1", out["epoch"], 12, 48)]
        assert key_rows(w, account)[0] == [(1, 1)]
    with w.admin_engine.connect() as c:
        nonces = [bytes(r[0]) for r in c.execute(text("SELECT wrap_nonce FROM kalillac.account_data_keys"))]
    assert len(set(nonces)) == 2


def test_a_refused_first_key_spends_no_ticket_and_writes_nothing(keyed):
    """The lifecycle is decided before a wrap is made: an account that cannot have a key costs no ticket. A ticket
    taken for a provisioning that is then refused is still never refunded (the unknown-COMMIT test shows it)."""
    w, path, _document = keyed
    pending, missing, eligible = customer(w)[0], uuid.uuid4(), customer(w)[0]
    assert operator_request(w, pending) == ("requested", False)
    out = run(w, path, "ensure", {"accounts": [str(pending), str(missing), str(eligible)]})
    assert out["first"] == [{"refused": "KeyUnavailable:deletion_pending"},
                            {"refused": "KeyUnavailable:account_not_found"}, {"ok": [1, 1]}], "S4-PENDING-REFUSED"
    assert [sequence for sequence, _epoch in out["tickets"]] == [1] and out["issued_after_first"] == 1
    assert key_rows(w, pending) == ([], []) and key_rows(w, eligible)[0] == [(1, 1)]
    assert out["tags"][str(pending)] == "KeyUnavailable:deletion_pending"


def test_threads_of_one_process_converge_and_every_discarded_candidate_stays_counted(keyed):
    w, path, _document = keyed
    user, _ = customer(w)
    out = run(w, path, "ensure_threads", {"account": str(user), "threads": 8})
    assert out["results"] == [{"ok": [1, 1]}] * 8
    assert 1 <= out["tickets"] <= 8 and out["distinct_sequences"] == out["tickets"]
    assert len(wraps(w, user)) == 1 and key_rows(w, user)[0] == [(1, 1)]


def test_separate_processes_converge_on_one_key_each_with_its_own_epoch(keyed):
    w, path, _document = keyed
    user, _ = customer(w)
    children = [subprocess.Popen(command("ensure", {"accounts": [str(user)]}), env=environment(w, path),
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(4)]
    outputs = []
    for child in children:
        stdout, stderr = child.communicate(timeout=240)
        assert child.returncode == 0, stderr[-2000:]
        outputs.append(json.loads(stdout.strip().splitlines()[-1]))
    assert all(out["first"] == [{"ok": [1, 1]}] for out in outputs)
    assert len({out["tags"][str(user)] for out in outputs}) == 1
    assert len({out["epoch"] for out in outputs}) == 4
    stored = wraps(w, user)
    assert len(stored) == 1 and stored[0][2] in {out["epoch"] for out in outputs}


# --- the lifecycle on every path to an existing key (F3) -------------------------------------------------------------------

def test_every_path_to_an_existing_key_decides_the_lifecycle_and_a_refusal_evicts(keyed):
    w, path, _document = keyed
    user, _ = customer(w)
    out = run(w, path, "lifecycle", {"account": str(user)})
    assert out["ensure"] == [1, 1] and out["cached"] == 1
    assert out["suspended"] == {"ensure": "KeyUnavailable:account_suspended", "read": "KeyUnavailable:account_suspended",
                                "write": "KeyUnavailable:account_suspended",
                                "state": "KeyUnavailable:account_suspended"}, "S4-EXISTING-KEY-LIFECYCLE"
    assert out["cached_after_refusal"] == 0, "S4-REFUSAL-EVICTS"
    assert out["reinstated"] == [1, 1] and out["inactive"] == "KeyUnavailable:account_inactive"
    assert out["pending"] == {"ensure": "KeyUnavailable:deletion_pending",
                              "read": "KeyUnavailable:deletion_pending"}, "S4-EXISTING-KEY-PENDING"
    assert out["tickets"] == 1                                   # only the first key: using a key takes no ticket


# --- interruption and uncertain outcomes (real protocol faults) ------------------------------------------------------------

@pytest.mark.parametrize("mode", ["before", "after"])
def test_a_lost_commit_acknowledgement_is_unknown_and_a_repeat_resolves_it(keyed, mode):
    w, path, _document = keyed
    log = ServerLog(os.environ["KALILLAC_GOVERNED_SERVER_LOG"])
    user, _ = customer(w)
    offset = log.offset()
    out = run(w, path, "unknown_commit", {"account": str(user), "mode": mode})
    assert out["fired"] and out["first"] == "KeyOutcomeUnknown:commit_unknown", "S4-KEY-UNKNOWN"
    # Protocol evidence: the server received that COMMIT only in the 'after' case.
    found = scenario_statements(log.since(offset))
    provisioning = [i for i, (_p, s) in enumerate(found) if "ensure_account_key" in s][1]
    pid = found[provisioning][0]
    after = [s for p, s in found[provisioning + 1:] if p == pid]
    assert ("COMMIT" in after) is (mode == "after")
    # Nothing was assumed: the durable state is whatever the server did with the COMMIT.
    assert out["durable_after_unknown"] == (None if mode == "before" else [1, 1])
    assert out["again"] == [1, 1] and len(out["tag"]) == 16
    # The lost attempt's ticket stays spent. After a COMMIT that never happened the repeat wraps again; after one that
    # did, the repeat authenticates the committed winner and wraps nothing.
    assert out["tickets"] == (2 if mode == "before" else 1)
    assert len(wraps(w, user)) == 1 and key_rows(w, user)[0] == [(1, 1)]


def test_a_process_killed_before_commit_leaves_nothing_and_the_next_one_provisions(keyed):
    w, path, _document = keyed
    user, _ = customer(w)
    child = subprocess.Popen(command("hold_open", {"account": str(user)}), env=environment(w, path),
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert json.loads(child.stdout.readline()) == {"holding": "provisioned"}
        assert key_rows(w, user) == ([], [])                     # the uncommitted key is invisible
        child.send_signal(signal.SIGKILL)
        child.wait(30)
    finally:
        if child.poll() is None:
            child.kill()
    assert key_rows(w, user) == ([], [])                         # the server rolled the dead session back
    out = run(w, path, "ensure", {"accounts": [str(user)]})
    assert out["first"] == [{"ok": [1, 1]}] and len(wraps(w, user)) == 1


def test_one_deadline_and_cancellation_govern_every_admission(keyed):
    w, path, _document = keyed
    log = ServerLog(os.environ["KALILLAC_GOVERNED_SERVER_LOG"])
    user, _ = customer(w)
    offset = log.offset()
    out = run(w, path, "deadline", {"account": str(user)})
    # Cold acquisition after the deadline: refused, and no connection was even opened.
    assert out["cold"] == "KeyUnavailable:deadline_exceeded" and out["cold_connections"] == 0, "S4-COLD-DEADLINE"
    # A late reply: the deadline passed while the server had already executed the statement: no COMMIT, nothing.
    assert out["late_reply"] == "KeyUnavailable:deadline_exceeded" and out["after_late_reply"] is None, \
        "S4-NO-LATE-COMMIT"
    # Cancelled while a reply was outstanding: nothing more admitted.
    assert out["cancelled"] == "KeyUnavailable:cancelled" and out["after_cancel"] is None, "S4-CANCELLED"
    # A lock wait ends at the deadline (limits refreshed to the remaining time), well before the fixed limits.
    assert out["gate_held"] in ("KeyUnavailable:rolled_back", "KeyUnavailable:deadline_exceeded")
    assert out["gate_held_seconds"] < 2.5
    assert out["finally"] == [1, 1] and key_rows(w, user)[0] == [(1, 1)]
    # Protocol evidence: each provisioning statement whose transaction was refused ended by ROLLBACK, never COMMIT.
    found = scenario_statements(log.since(offset, settle=0.5))
    provisions = [i for i, (_p, s) in enumerate(found) if "ensure_account_key" in s]
    endings = []
    for index in provisions:
        pid = found[index][0]
        rest = [s for p, s in found[index + 1:] if p == pid and s in ("COMMIT", "ROLLBACK")]
        endings.append(rest[0] if rest else None)
    # check, late provision; state; check, cancelled provision; state; gate-held check; check, provision.
    assert endings == ["COMMIT", "ROLLBACK", "COMMIT", "COMMIT", "ROLLBACK", "COMMIT", "ROLLBACK", "COMMIT",
                       "COMMIT"], endings
    # Every ticket taken stays counted: one per provisioning attempt that reached the wrap.
    assert out["tickets"] >= 2


# --- current authority, whatever the cache holds -------------------------------------------------------------------------

def test_every_use_asks_the_database_so_a_cached_key_never_outlives_its_authority(keyed):
    w, path, _document = keyed
    user, _ = customer(w)
    out = run(w, path, "authority", {"account": str(user)})
    assert out["ensure"] == [1, 1] and out["cached_after_first_read"] == 1
    assert out["rewrap"] == "rewrapped" and out["same_key_after_rewrap"] is True
    assert (out["tampered_read"], out["tampered_write"], out["tampered_ensure"]) == ("KeyUnavailable:key_integrity",) * 3
    assert out["restored_read"] is True
    assert out["create"] == "created" and out["switch"] == ["switched", 2]
    assert out["write_after_switch"] == [[2, 2], True]
    assert out["stale_generation"] == "KeyUnavailable:stale_generation"
    assert out["old_version_still_readable"] is True
    assert out["retire"] == "retired" and out["retired_read"] == "KeyUnavailable:key_retired"
    assert out["tickets"] == 3                                   # the first key, the rewrap and the second version
    state, keys = key_rows(w, user)
    assert state == [(2, 2)] and [(v, s) for v, s, _k, _d in keys] == [(1, "retired"), (2, "writable")]


# --- restarts and historical reads ---------------------------------------------------------------------------------------

def test_a_restart_draws_a_new_epoch_and_history_is_read_without_a_ticket(keyed):
    w, path, _document = keyed
    user, unkeyed = customer(w)[0], customer(w)[0]
    first = run(w, path, "ensure", {"accounts": [str(user)]})
    tag = first["tags"][str(user)]
    second = run(w, path, "read", {"account": str(user), "versions": [1]})
    assert second["epoch"] != first["epoch"] and len(second["epoch"]) == 32
    assert second["state"] == {"ok": [1, 1]} and second["versions"] == {"1": tag} and second["write"] == tag
    assert second["tickets"] == 0
    dormant = run(w, path, "read", {"account": str(user), "versions": [1, 2], "activate": False,
                                    "unkeyed": str(unkeyed)})
    assert dormant["epoch"] is None and dormant["versions"] == {"1": tag, "2": "KeyUnavailable:key_missing"}
    assert dormant["ensure_without_authority"] == "KeyUnavailable:wrap_unavailable"
    assert key_rows(w, unkeyed) == ([], [])
    assert wraps(w, user) == [(1, "kek-v1", first["epoch"], 12, 48)]
    stale = run(w, path, "read", {"account": str(user), "versions": [], "generation": 7})
    assert stale["write"] == "KeyUnavailable:stale_generation"


# --- existing-account provisioning (ND-4, F3) --------------------------------------------------------------------------

def test_the_backfill_never_moves_past_unfinished_work_and_binds_its_checkpoint(keyed, tmp_path):
    w, path, _document = keyed
    accounts = sorted(customer(w)[0] for _ in range(5))
    pending, suspended = accounts[0], accounts[3]
    assert operator_request(w, pending) == ("requested", False)
    set_user(w, suspended, "quarantined_at = clock_timestamp()")
    checkpoint = tmp_path / "checkpoint.json"
    # A temporary failure (the connection lost before COMMIT) at the second eligible account's provisioning: the run
    # stops; the checkpoint is before that account (policy refusals before it are finished and counted).
    out = run(w, path, "backfill", {"checkpoint": str(checkpoint), "fault": "temporary", "at": 4})
    assert out["fired"] and out["stopped"][0] == "temporary", "S4-BACKFILL-STOPS"
    after = out["checkpoint"]["after"]
    unfinished = [a for a in accounts if str(a) > (after or "")][0]
    assert key_rows(w, unfinished) == ([], [])
    # An unknown outcome (COMMIT forwarded, its acknowledgement swallowed): stops again, without guessing.
    out = run(w, path, "backfill", {"checkpoint": str(checkpoint), "fault": "unknown", "at": 2})
    assert out["fired"] and out["stopped"][0] == "unknown", "S4-BACKFILL-UNKNOWN"
    assert out["checkpoint"]["after"] == after                  # still before the account whose outcome is unknown
    # Resume without a fault: every account is finished exactly once; the key committed under the lost acknowledgement
    # is authenticated and reused, not replaced.
    out = run(w, path, "backfill", {"checkpoint": str(checkpoint)})
    # From the checkpoint: the unknown account's committed key (authenticated), the suspended one, the last one.
    assert out["done"] == {"provisioned": 1, "already_present": 1, "refused_by_policy": 1}
    eligible = [a for a in accounts if a not in (pending, suspended)]
    assert all(key_rows(w, a)[0] == [(1, 1)] for a in eligible), "S4-BACKFILL-RESUMES"
    assert key_rows(w, pending) == ([], []) and key_rows(w, suspended) == ([], [])
    assert out["checkpoint"]["after"] == str(accounts[-1])
    # The checkpoint is bound to its target: another deployment's run refuses it.
    out = run(w, path, "backfill", {"checkpoint": str(checkpoint), "other_target": True})
    assert out.get("refused") == "checkpoint_target_mismatch", "S4-CHECKPOINT-TARGET"
    with w.admin_engine.connect() as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_data_keys")) == len(eligible)


def tool(w, path, *arguments, **extra):
    url = make_url(w.runtime_engine.url.render_as_string(hide_password=False))
    env = environment(w, path, **{"KALILLAC_ACCOUNT_KEYS": "1", "KALILLAC_DB_ENABLED": "true",
                                  "KALILLAC_DB_HOST": "127.0.0.1", "KALILLAC_DB_HOSTADDR": "127.0.0.1",
                                  "KALILLAC_DB_PORT": str(url.port), "KALILLAC_DB_NAME": url.database,
                                  "KALILLAC_DB_USER": url.username, "KALILLAC_DB_PASSWORD": url.password,
                                  "KALILLAC_DB_SSLMODE": "disable", **extra})
    env.pop("KALILLAC_DATABASE_URL", None)
    done = subprocess.run([sys.executable, "-B", str(CANDIDATE / "tools" / "provision_account_keys.py"), *arguments],
                          env=env, capture_output=True, text=True, timeout=240, cwd=str(CANDIDATE))
    return done.returncode, done.stdout.strip().splitlines()[-1] if done.stdout.strip() else done.stderr[-500:]


def test_the_provisioning_command_runs_as_an_encrypting_tool(keyed, tmp_path):
    w, path, _document = keyed
    accounts = sorted(customer(w)[0] for _ in range(3))
    checkpoint = tmp_path / "checkpoint.json"
    assert tool(w, path, "--checkpoint", str(checkpoint), KALILLAC_ACCOUNT_KEYS="")[0] == 2
    assert tool(w, path, "--checkpoint", str(checkpoint)) == (
        0, "DRY_RUN accounts_to_visit=3 (nothing was activated, wrapped or written)")
    assert [key_rows(w, a)[0] for a in accounts] == [[], [], []]
    assert tool(w, path, "--apply", "--batch", "1", "--checkpoint", str(checkpoint)) == (
        0, "DONE provisioned=3 already_present=0 refused_by_policy=0")
    assert tool(w, path, "--apply", "--checkpoint", str(checkpoint)) == (
        0, "DONE provisioned=0 already_present=0 refused_by_policy=0")
    assert all(key_rows(w, a)[0] == [(1, 1)] for a in accounts)
    with as_maintenance(w) as c:
        assert c.scalar(text("SELECT count(*) FROM kalillac.account_data_keys")) == 3
