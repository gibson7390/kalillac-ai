"""kalillac_ops.events and kalillac_ops.alerts: sanitized bounded events, alert deduplication, grouping,
flood limits, delivery failure, retries and interrupted state. Files only, in a temporary directory."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import os

import pytest

from kalillac_ops import alerts, events, model, storefile

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)


# --- events ---------------------------------------------------------------------------------------------

def test_an_event_has_the_fixed_schema(tmp_path):
    log = events.EventLog(tmp_path / "events.jsonl", deployment="prod-1", release="a" * 40)
    event = log.emit("alert_opened", "critical", "database", "database_unavailable",
                     incident=events.new_id(), incident_state="open", correlation=events.new_id())
    line = json.loads((tmp_path / "events.jsonl").read_text().splitlines()[0])
    assert set(line) == {"event_id", "kind", "severity", "component", "code", "occurred_at", "deployment",
                         "release", "correlation", "incident", "incident_state", "resolution", "facts"}
    assert line["event_id"] == event.event_id and len(event.event_id) == 32


@pytest.mark.parametrize("changes", [
    {"kind": "chat_message"}, {"severity": "fatal"}, {"component": "prompt"}, {"code": "user@example.com"},
    {"correlation": "6f1c0a8e-1234"}, {"incident": "not-hex"}, {"release": "main"}, {"deployment": "a b"},
    {"incident_state": "closed"}, {"resolution": "fixed by bob"}, {"facts": {"message": "hello world"}},
    {"facts": {"token": "sk_live_0123456789abcdef"}}, {"occurred_at": "yesterday"},
])
def test_unsafe_event_fields_are_refused(changes):
    base = dict(kind="ops_check_completed", severity="info", component="monitoring", code="run_completed")
    with pytest.raises((model.UnsafeValue, ValueError)):
        events.OperationalEvent(**{**base, **changes})


def test_the_log_is_bounded_and_rotates(tmp_path):
    log = events.EventLog(tmp_path / "events.jsonl", max_bytes=4096, keep=2)
    for _ in range(200):
        log.emit("ops_check_completed", "info", "monitoring", "run_completed", facts={"active_alerts": 0})
    files = sorted(p.name for p in tmp_path.iterdir())
    assert files == ["events.jsonl", "events.jsonl.1", "events.jsonl.2"]
    assert sum(p.stat().st_size for p in tmp_path.iterdir()) <= 3 * 4096
    assert 0 < len(log.read(limit=1000)) < 200


def test_an_interrupted_append_is_skipped_by_readers(tmp_path):
    log = events.EventLog(tmp_path / "events.jsonl")
    log.emit("ops_check_completed", "info", "monitoring", "run_completed")
    with open(tmp_path / "events.jsonl", "ab") as handle:
        handle.write(b'{"event_id": "torn')
    assert len(log.read()) == 1
    log.emit("ops_check_completed", "info", "monitoring", "run_completed")
    # The torn fragment ends up joined to the next line, which is then invalid and skipped; nothing crashes.
    assert 1 <= len(log.read()) <= 2


def test_a_tampered_line_is_not_served(tmp_path):
    log = events.EventLog(tmp_path / "events.jsonl")
    with open(tmp_path / "events.jsonl", "w") as handle:
        handle.write(json.dumps({"event_id": "0" * 32, "kind": "alert_opened", "severity": "critical",
                                 "component": "app", "code": "x", "occurred_at": "2026-12-04T00:00:00Z",
                                 "facts": {"email": "someone@example.com"}}) + "\n")
    assert log.read() == []


def test_prune_removes_only_old_rotated_files(tmp_path):
    log = events.EventLog(tmp_path / "events.jsonl", max_bytes=4096, keep=3, max_age_days=30)
    for _ in range(150):
        log.emit("ops_check_completed", "info", "monitoring", "run_completed")
    old = tmp_path / "events.jsonl.2"
    stale = (NOW - timedelta(days=40)).timestamp()
    os.utime(old, (stale, stale))
    assert log.prune(now=NOW) == 1
    assert (tmp_path / "events.jsonl").exists() and not old.exists()


def test_a_symlinked_log_is_refused(tmp_path):
    target = tmp_path / "elsewhere"
    target.write_text("")
    link = tmp_path / "events.jsonl"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises((storefile.StateError, OSError)):
        events.EventLog(link).emit("ops_check_completed", "info", "monitoring", "run_completed")


# --- alerts ---------------------------------------------------------------------------------------------

class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


class Channel:
    name = "test"

    def __init__(self):
        self.received, self.fail = [], False

    def deliver(self, notification):
        if self.fail:
            raise alerts.DeliveryFailed()
        self.received.append(json.loads(json.dumps(notification)))


def observe(**statuses):
    components = {name: model.result(name, status, f"{name}_{status}") for name, status in statuses.items()}
    return lambda state: alerts.Observation(components)


def evaluator(tmp_path, clock, channel, **kwargs):
    return alerts.Evaluator(tmp_path, channel=channel, clock=clock,
                            events=events.EventLog(tmp_path / "events.jsonl"), deployment="prod-1", **kwargs)


def test_an_alert_opens_once_and_is_deduplicated(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    first = ev.evaluate(observe(database="unavailable"))
    assert first.opened == ["database_unavailable"] and len(channel.received) == 1
    for _ in range(5):
        clock.advance(minutes=1)
        assert ev.evaluate(observe(database="unavailable")).opened == []
    assert len(channel.received) == 1


def test_a_reminder_after_the_repeat_interval(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    ev.evaluate(observe(database="unavailable"))
    clock.advance(hours=6, seconds=1)
    assert ev.evaluate(observe(database="unavailable")).reminded == ["database_unavailable"]
    assert channel.received[-1]["alerts"][0]["change"] == "reminder"


def test_sustain_prevents_flapping_and_clear_needs_consecutive_clean_runs(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    assert ev.evaluate(observe(storage="degraded")).opened == []                 # sustain=2
    assert ev.evaluate(observe(storage="ok")).opened == []
    assert ev.evaluate(observe(storage="degraded")).opened == []
    assert ev.evaluate(observe(storage="degraded")).opened == ["storage_capacity_low"]
    assert ev.evaluate(observe(storage="ok")).resolved == []                     # clear=2
    assert ev.evaluate(observe(storage="ok")).resolved == ["storage_capacity_low"]
    assert channel.received[-1]["alerts"][0]["change"] == "resolved"


def test_alerts_of_one_group_share_an_incident_and_one_notification(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    ev.evaluate(observe(app="unavailable", database="unavailable"))
    assert len(channel.received) == 1
    items = channel.received[0]["alerts"]
    assert {i["rule"] for i in items} == {"app_unavailable", "database_unavailable"}
    assert len({i["incident"] for i in items}) == 1


def test_notifications_hold_codes_only(tmp_path):
    clock, channel = Clock(), Channel()
    evaluator(tmp_path, clock, channel).evaluate(observe(database="unavailable", crypto="unsafe"))
    notification = channel.received[0]
    assert set(notification) <= {"notification_id", "created_at", "deployment", "alerts", "flood_summary"}
    for item in notification["alerts"]:
        assert set(item) == {"rule", "severity", "change", "incident", "since"}


def test_flood_protection_holds_and_summarizes(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel, max_notifications_per_hour=2)
    toggles = ["unavailable", "ok", "ok"] * 6
    for status in toggles:
        ev.evaluate(observe(database=status))
        clock.advance(seconds=30)
    assert len(channel.received) <= 2
    clock.advance(hours=1)
    ev.evaluate(observe(database="ok"))
    assert any("flood_summary" in n for n in channel.received)


def test_delivery_failure_retries_with_the_same_id_and_uses_the_fallback(tmp_path):
    clock, channel = Clock(), Channel()
    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir()
    ev = evaluator(tmp_path, clock, channel, fallback=alerts.FileOutbox(fallback_dir))
    channel.fail = True
    outcome = ev.evaluate(observe(database="unavailable"))
    assert outcome.failed and not outcome.sent
    notification_id = outcome.failed[0]
    assert (fallback_dir / f"{notification_id}.json").exists()
    clock.advance(seconds=30)
    assert ev.evaluate(observe(database="unavailable")).failed == []           # Not yet due (60 s).
    channel.fail = False
    clock.advance(seconds=60)
    retried = ev.evaluate(observe(database="unavailable"))
    assert retried.sent == [notification_id]


def test_repeated_delivery_failure_opens_its_own_alert(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    channel.fail = True
    opened = []
    for _ in range(12):
        opened += ev.evaluate(observe(database="unavailable")).opened
        clock.advance(hours=1, seconds=1)
    assert "alert_delivery_failing" in opened


def test_the_pending_queue_is_bounded(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    channel.fail = True
    for i in range(alerts.MAX_PENDING + 20):
        ev.evaluate(observe(database="unavailable" if i % 3 == 0 else "ok"))
        clock.advance(seconds=1)
    state = storefile.read_json(tmp_path / "alert-state.json")
    assert len(state["pending"]) <= alerts.MAX_PENDING


def test_a_concurrent_evaluation_is_refused_not_duplicated(tmp_path):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    with alerts.exclusive(tmp_path / "alert-state.lock"):
        with pytest.raises(alerts.AlertStateBusy):
            ev.evaluate(observe(database="unavailable"))
    assert channel.received == []


def test_corrupt_state_restarts_cleanly_and_is_recorded(tmp_path):
    (tmp_path / "alert-state.json").write_text("{not json")
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    assert ev.evaluate(observe(database="unavailable")).opened == ["database_unavailable"]
    kinds = [e.kind for e in events.EventLog(tmp_path / "events.jsonl").read()]
    assert "alert_notification_suppressed" in kinds


def test_an_interrupted_state_write_keeps_the_previous_state(tmp_path, monkeypatch):
    clock, channel = Clock(), Channel()
    ev = evaluator(tmp_path, clock, channel)
    ev.evaluate(observe(database="unavailable"))
    before = (tmp_path / "alert-state.json").read_bytes()

    def interrupted(*args):
        raise KeyboardInterrupt()
    monkeypatch.setattr(os, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        ev.evaluate(observe(database="ok"))
    assert (tmp_path / "alert-state.json").read_bytes() == before
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".tmp-")]


@pytest.mark.parametrize("statuses,rule", [
    ({"app": "unavailable"}, "app_unavailable"), ({"storage": "unavailable"}, "storage_capacity_exhausted"),
    ({"crypto": "unsafe"}, "crypto_configuration_unsafe"), ({"keys": "unavailable"}, "crypto_configuration_unsafe"),
    ({"finance": "unsafe"}, "financial_safeguard_failure"), ({"deployment": "unsafe"}, "deployment_configuration_unsafe"),
    ({"schema": "unsafe"}, "deployment_configuration_unsafe"), ({"monitoring": "unsafe"}, "deployment_configuration_unsafe"),
    ({"billing": "unsafe"}, "billing_reconciliation_failure"),
])
def test_rule_coverage(tmp_path, statuses, rule):
    assert rule in evaluator(tmp_path, Clock(), Channel()).evaluate(observe(**statuses)).opened


def test_code_based_rules(tmp_path):
    def obs(component, code_, status="unavailable", **facts):
        return lambda state: alerts.Observation({component: model.result(component, status, code_, **facts)})
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    assert "backup_failed" in evaluator(first, Clock(), Channel()).evaluate(obs("backup", "backup_failed")).opened
    finance = obs("finance", "spending_restricted", "degraded", spending_hold=True)
    assert "spending_hold_active" in evaluator(second, Clock(), Channel()).evaluate(finance).opened


def test_error_rate_needs_volume_and_three_runs(tmp_path):
    ev = evaluator(tmp_path, Clock(), Channel())
    low = lambda state: alerts.Observation({}, {"requests": 10, "server_error_ratio": 0.9})
    high = lambda state: alerts.Observation({}, {"requests": 500, "server_error_ratio": 0.2})
    for _ in range(5):
        assert ev.evaluate(low).opened == []
    assert ev.evaluate(high).opened == [] and ev.evaluate(high).opened == []
    assert ev.evaluate(high).opened == ["error_rate_elevated"]
