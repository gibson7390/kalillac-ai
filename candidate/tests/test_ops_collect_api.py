"""The monitoring run (kalillac_ops.collect, tools/ops_check.py), recovery recording, job heartbeats, and the
private owner API (kalillac_ops.api, tools/ops_api_server.py). No database (the monitoring login is not
configured here; tests/test_ops_monitor_role_pg.py covers it), no network (the health probe is a fake).

Includes the no-leak scenario: secrets, emails, prompts and identifiers planted in every input never appear
in any state file or API answer."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
from pathlib import Path
import sys

import pytest

from kalillac_ops import alerts, api, collect, health, metrics, model, recovery_status, storefile

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE / "tools"))
import ops_api_server  # noqa: E402
import ops_check  # noqa: E402
import ops_job  # noqa: E402
import ops_record_recovery  # noqa: E402

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
TOKEN = "ops-read-token-for-tests"
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
BEARER = "Bearer " + TOKEN
PLANTED = ("sk_live_PLANTEDsecret0123456789", "planted.user@example.com", "PLANTED PROMPT ABOUT MY HEALTH",
           "6f1c0a8e-dead-4bee-8000-0123456789ab", "postgresql+psycopg://monitor:PLANTEDpw@db/kalillac")


def ok_probe():
    return model.result("app", model.OK, "health_endpoint_ok")


def down_probe():
    return model.result("app", model.UNAVAILABLE, "health_endpoint_unreachable")


def settings(tmp_path, **environ):
    base = {"KALILLAC_OPS_STATE_DIR": str(tmp_path), "KALILLAC_OPS_APP_URL": "http://127.0.0.1:8000",
            "KALILLAC_OPS_EXPECTED_HEAD": "0034_commercial_checkout_fence"}
    return collect.load_settings({**base, **environ})


def write_snapshot(tmp_path, *, at=NOW, components=(), identity=None, requests=(), **extra):
    report = health.Report(model.utc_timestamp(at), "ready", True, True, tuple(components))
    storefile.write_json(tmp_path / metrics.SNAPSHOT_NAME, {
        "format": 1, "started_at": "2026-12-04T00:00:00Z", "written_at": model.utc_timestamp(at),
        "requests": list(requests), "durations": {}, "in_flight": {}, "pools": {},
        "identity": identity or {"release": "b" * 40, "deployment": "prod-1"}, "readiness": report.as_dict(),
        **extra})


# --- settings -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("changes", [
    {"KALILLAC_OPS_STATE_DIR": "relative"}, {"KALILLAC_OPS_APP_URL": "http://example.com:80"},
    {"KALILLAC_OPS_APP_URL": "https://127.0.0.1:8000"}, {"KALILLAC_OPS_APP_URL": "http://127.0.0.1"},
    {"KALILLAC_OPS_APP_URL": "http://10.0.0.5:8000"}, {"KALILLAC_OPS_DATABASE_URL": "sqlite://"},
    {"KALILLAC_OPS_DATABASE_URL": "postgresql+psycopg://app@h/d", "KALILLAC_DATABASE_URL": "postgresql+psycopg://app@h/d"},
    {"KALILLAC_OPS_EXPECTED_HEAD": "x; DROP"}, {"KALILLAC_OPS_VOLUMES": "files=relative"},
    {"KALILLAC_OPS_EXPECTED_JOBS": "billing_reconcile=5"}, {"KALILLAC_OPS_BACKUP_MAX_AGE_HOURS": "0"},
    {"KALILLAC_OPS_BACKUP_MONITORING": "maybe"},
])
def test_invalid_settings_are_refused_by_name(tmp_path, changes):
    with pytest.raises(collect.OpsConfigurationError) as refused:
        settings(tmp_path, **changes)
    for value in changes.values():
        if len(value) > 12:
            assert value not in str(refused.value)


def test_the_database_url_is_never_in_a_repr(tmp_path):
    found = settings(tmp_path, KALILLAC_OPS_DATABASE_URL=PLANTED[4])
    assert "PLANTEDpw" not in repr(found)


def test_the_head_comes_from_this_checkout_by_default(tmp_path):
    found = collect.load_settings({"KALILLAC_OPS_STATE_DIR": str(tmp_path), "KALILLAC_OPS_APP_URL": "http://127.0.0.1:1"},
                                  migrations_dir=CANDIDATE / "migrations" / "versions")
    assert found.expected_head and found.expected_head.startswith("00")


# --- runs -----------------------------------------------------------------------------------------------

def test_a_healthy_app_with_missing_backups_alerts_on_backups_only(tmp_path):
    write_snapshot(tmp_path, components=[model.result("crypto", "ok", "encryption_inactive")])
    result = collect.run(settings(tmp_path), clock=lambda: NOW, probe=ok_probe)
    assert "backup_verified_missing" in result.outcome.opened
    assert "app_unavailable" not in result.outcome.opened
    report = storefile.read_json(tmp_path / collect.REPORT_NAME)
    assert report["identity"] == {"release": "b" * 40, "deployment": "prod-1"}
    assert any((tmp_path / collect.OUTBOX).iterdir())


def test_a_separate_monitoring_user_reads_the_app_directory_and_writes_only_its_own(tmp_path):
    # Finding F-1: the application writes its snapshot and job heartbeats in its own directory; everything
    # monitoring decides (alert state, outbox, events, report, its own heartbeat) stays in a directory the
    # application cannot write.
    own, app = tmp_path / "ops-state", tmp_path / "app-snapshot"
    own.mkdir()
    app.mkdir()
    write_snapshot(app, identity={"release": "c" * 40, "deployment": "prod-2"})
    (app / collect.HEARTBEATS).mkdir()
    storefile.write_json(app / collect.HEARTBEATS / "billing_reconcile.json",
                         {"job": "billing_reconcile", "outcome": "failed", "finished_at": model.utc_timestamp(NOW)})
    before = sorted(p.relative_to(app) for p in app.rglob("*"))
    found = settings(own, KALILLAC_OPS_APP_SNAPSHOT_DIR=str(app), KALILLAC_OPS_EXPECTED_JOBS="billing_reconcile=93600")
    result = collect.run(found, clock=lambda: NOW, probe=ok_probe)
    assert storefile.read_json(own / collect.REPORT_NAME)["identity"] == {"release": "c" * 40, "deployment": "prod-2"}
    assert any(item["component"] == "jobs" and item["status"] != model.OK for item in result.report["components"])
    assert (own / collect.HEARTBEATS / f"{collect.OWN_JOB}.json").is_file()
    assert sorted(p.relative_to(app) for p in app.rglob("*")) == before


def test_the_app_directory_setting_must_be_absolute(tmp_path):
    with pytest.raises(collect.OpsConfigurationError):
        settings(tmp_path, KALILLAC_OPS_APP_SNAPSHOT_DIR="relative")
    assert settings(tmp_path, KALILLAC_OPS_APP_SNAPSHOT_DIR=str(tmp_path)).app_snapshot_dir is None


def test_an_unreachable_app_opens_app_unavailable(tmp_path):
    result = collect.run(settings(tmp_path), clock=lambda: NOW, probe=down_probe)
    assert "app_unavailable" in result.outcome.opened and result.report["overall"] == "not_ready"


def test_app_reported_unsafe_configuration_reaches_alerting(tmp_path):
    write_snapshot(tmp_path, components=[model.result("deployment", "unsafe", "unsafe_settings_present",
                                                      settings=("WEB_CONCURRENCY",))])
    result = collect.run(settings(tmp_path), clock=lambda: NOW, probe=ok_probe)
    assert "deployment_configuration_unsafe" in result.outcome.opened and result.report["overall"] == "unsafe"


def test_a_stale_snapshot_is_reported(tmp_path):
    write_snapshot(tmp_path, at=NOW - timedelta(minutes=10))
    result = collect.run(settings(tmp_path), clock=lambda: NOW, probe=ok_probe)
    monitoring = [c for c in result.report["components"] if c["component"] == "monitoring"]
    assert monitoring[0]["code"] == "app_snapshot_stale"


def test_tampered_snapshot_entries_are_dropped(tmp_path):
    write_snapshot(tmp_path)
    snapshot = storefile.read_json(tmp_path / metrics.SNAPSHOT_NAME)
    snapshot["readiness"]["components"] = [
        {"component": "crypto", "status": "ok", "code": PLANTED[1], "facts": {}},
        {"component": "chat", "status": "ok", "code": "x", "facts": {}},
        {"component": "keys", "status": "ok", "code": "keys_present", "facts": {"note": PLANTED[2]}}]
    storefile.write_json(tmp_path / metrics.SNAPSHOT_NAME, snapshot)
    assert collect.app_components(snapshot) == []


def test_status_changes_are_events_and_a_second_run_is_deduplicated(tmp_path):
    s = settings(tmp_path)
    collect.run(s, clock=lambda: NOW, probe=ok_probe)
    second = collect.run(s, clock=lambda: NOW + timedelta(minutes=1), probe=down_probe)
    assert "app_unavailable" in second.outcome.opened
    third = collect.run(s, clock=lambda: NOW + timedelta(minutes=2), probe=down_probe)
    assert third.outcome.opened == []
    kinds = [e.kind for e in api.OpsState(tmp_path).events(500)]
    assert "component_status_changed" in kinds and "alert_opened" in kinds


def test_a_concurrent_run_is_refused(tmp_path):
    s = settings(tmp_path)
    with alerts.exclusive(tmp_path / collect.RUN_LOCK):
        with pytest.raises(collect.RunBusy):
            collect.run(s, clock=lambda: NOW, probe=ok_probe)
        assert ops_check.main(["run"], {"KALILLAC_OPS_STATE_DIR": str(tmp_path),
                                        "KALILLAC_OPS_APP_URL": "http://127.0.0.1:9"}) == ops_check.EXIT_BUSY


def test_error_rate_from_snapshot_deltas(tmp_path):
    s = settings(tmp_path)
    rows = lambda ok, bad: [{"family": "chat", "method": "POST", "status": "2xx", "count": ok},
                            {"family": "chat", "method": "POST", "status": "5xx", "count": bad}]
    opened = []
    for minute, (ok, bad) in enumerate([(0, 0), (100, 50), (200, 100), (300, 150), (400, 200)]):
        at = NOW + timedelta(minutes=minute)
        write_snapshot(tmp_path, at=at, requests=rows(ok, bad))
        opened += collect.run(s, clock=lambda at=at: at, probe=ok_probe).outcome.opened
    assert "error_rate_elevated" in opened


def test_ops_check_refuses_bad_configuration_with_exit_2():
    assert ops_check.main(["run"], {"KALILLAC_OPS_STATE_DIR": "relative"}) == ops_check.EXIT_REFUSED


def test_ops_check_verify_role_without_a_login_is_refused(tmp_path):
    assert ops_check.main(["verify-role"], {"KALILLAC_OPS_STATE_DIR": str(tmp_path),
                                            "KALILLAC_OPS_APP_URL": "http://127.0.0.1:9"}) == ops_check.EXIT_REFUSED


# --- recovery recording and job heartbeats --------------------------------------------------------------

def record(tmp_path, operation, text):
    return ops_record_recovery.main([operation], {"KALILLAC_OPS_STATE_DIR": str(tmp_path)}, io.StringIO(text),
                                    io.StringIO())


def test_recovery_outcomes_are_recorded_as_codes_only(tmp_path):
    # A success needs evidence (tests/test_ops_recovery_evidence.py); a failure line is recorded as its code alone.
    line = json.dumps({"status": "refused", "created_at": "2026-12-04T11:00:00Z",
                       "point": PLANTED[3], "path": "/srv/backup/" + PLANTED[3], "reason": PLANTED[2]})
    assert record(tmp_path, "inspect", "progress text\n" + line + "\n") == 0
    ledger = (tmp_path / collect.LEDGER_NAME).read_text()
    for planted in PLANTED:
        assert planted not in ledger
    status = recovery_status.read_status(tmp_path / collect.LEDGER_NAME)
    assert status.verification_failed_since_success is True and status.last_verified_at is None


def test_a_success_line_without_evidence_is_refused(tmp_path):
    line = json.dumps({"status": "contents_verified", "created_at": "2026-12-04T11:00:00Z", "point": "a" * 32})
    assert record(tmp_path, "inspect", line) == 2
    assert recovery_status.read_status(tmp_path / collect.LEDGER_NAME).last_verified_at is None


def test_unknown_outcomes_are_refused_and_silence_counts_as_interrupted(tmp_path):
    assert record(tmp_path, "create", '{"status": "all_good"}') == 2
    assert record(tmp_path, "create", "Traceback (most recent call last): ...") == 0
    status = recovery_status.read_status(tmp_path / collect.LEDGER_NAME)
    assert status.failed_since_success is True


def test_the_output_is_passed_through(tmp_path):
    out = io.StringIO()
    ops_record_recovery.main(["create"], {"KALILLAC_OPS_STATE_DIR": str(tmp_path)},
                             io.StringIO('{"status":"backup_created"}\n'), out)
    assert out.getvalue() == '{"status":"backup_created"}\n'


@pytest.mark.parametrize("exit_status,outcome", [(0, "ok"), (1, "failed"), (-15, "interrupted")])
def test_job_wrapper_records_outcome_and_keeps_the_exit_status(tmp_path, exit_status, outcome):
    status = ops_job.main(["--job", "billing_reconcile", "--", "true"], {"KALILLAC_OPS_STATE_DIR": str(tmp_path)},
                          runner=lambda command: exit_status)
    assert status == (exit_status if exit_status >= 0 else 128 + 15)
    beat = json.loads((tmp_path / collect.HEARTBEATS / "billing_reconcile.json").read_text())
    assert beat["outcome"] == outcome and set(beat) == {"job", "outcome", "finished_at"}


def test_job_wrapper_refuses_a_free_text_job_name(tmp_path):
    assert ops_job.main(["--job", "Billing Reconcile", "--", "true"], {}, runner=lambda c: 0) == 2


# --- the owner API --------------------------------------------------------------------------------------

@pytest.fixture()
def populated(tmp_path):
    write_snapshot(tmp_path, components=[model.result("crypto", "ok", "encryption_inactive")])
    collect.run(settings(tmp_path), clock=lambda: NOW, probe=down_probe)
    return api.OpsState(tmp_path, clock=lambda: NOW + timedelta(seconds=30))


@pytest.mark.parametrize("authorization", [None, "", "Bearer", "Bearer wrong", "Basic " + TOKEN, TOKEN,
                                           "Bearer " + TOKEN + " ", "Bearer " + "x" * 600])
def test_unauthorized_requests_learn_nothing(populated, authorization):
    for route in list(api.ROUTES) + ["/nope"]:
        assert api.handle(populated, api.token_authorizer(DIGEST), "GET", api.PREFIX + route, {}, authorization) == \
            (401, {"error": "unauthorized"})


def test_every_document_answers_with_safe_values(populated):
    for route in api.ROUTES:
        code, body = api.handle(populated, api.token_authorizer(DIGEST), "GET", api.PREFIX + route, {}, BEARER)
        assert code == 200, route
        assert str(populated.directory) not in json.dumps(body)


def test_documents_report_the_incident(populated):
    authorized = api.token_authorizer(DIGEST)
    _, incidents = api.handle(populated, authorized, "GET", api.PREFIX + "/incidents", {}, BEARER)
    assert "app_unavailable" in incidents["active_rules"] and incidents["open"]
    _, health_doc = api.handle(populated, authorized, "GET", api.PREFIX + "/health", {}, BEARER)
    assert health_doc["overall"] == "not_ready" and health_doc["report_stale"] is False
    _, finance = api.handle(populated, authorized, "GET", api.PREFIX + "/finance", {}, BEARER)
    assert finance["detail"]["finance"] == "/admin/v1/finance"
    _, admin = api.handle(populated, authorized, "GET", api.PREFIX + "/admin-actions", {}, BEARER)
    assert admin["unavailable"] == "monitoring_login_not_configured"


@pytest.mark.parametrize("method,route,query,status", [
    ("POST", "/health", {}, 405), ("DELETE", "/incidents", {}, 405), ("GET", "/health", {"x": "1"}, 400),
    ("GET", "/events", {"limit": "0"}, 400), ("GET", "/events", {"limit": "201"}, 400),
    ("GET", "/events", {"limit": "abc"}, 400), ("GET", "/finance", {"limit": "5"}, 400),
    ("GET", "/../admin/v1/finance", {}, 404), ("GET", "/events", {"limit": "5"}, 200),
])
def test_request_validation(populated, method, route, query, status):
    assert api.handle(populated, api.token_authorizer(DIGEST), method, api.PREFIX + route, query, BEARER)[0] == status


# --- the serving process's spending controls, as the owner dashboard relies on them -----------------------

CONTROLS = {"financial_safeguards": "enforced", "provider_attempt_ceilings": "enforced",
            "account_attempt_limits": "off"}


def spending_doc(tmp_path, *, read_at=NOW + timedelta(seconds=30)):
    state = api.OpsState(tmp_path, clock=lambda: read_at)
    code, body = api.handle(state, api.token_authorizer(DIGEST), "GET", api.PREFIX + "/spending", {}, BEARER)
    assert code == 200
    return body


def test_current_serving_controls_reach_the_dashboard_with_the_serving_release(tmp_path):
    from kalillac_admin import spending
    write_snapshot(tmp_path, spending_controls=CONTROLS)
    collect.run(settings(tmp_path), clock=lambda: NOW, probe=ok_probe)
    body = spending_doc(tmp_path)
    assert {k: body[k] for k in ("evidence", "release", "deployment", "written_at", "report_stale")} == {
        "evidence": "current", "release": "b" * 40, "deployment": "prod-1", "written_at": "2026-12-04T12:00:00Z",
        "report_stale": False}
    assert {k: body[k] for k in CONTROLS} == CONTROLS
    evidence = spending.serving_evidence(body, NOW + timedelta(seconds=30))
    assert evidence["status"] == "verified" and evidence["financial_safeguards"] == "enforced"
    # The same document read once the report is stale is no longer evidence.
    late = spending_doc(tmp_path, read_at=NOW + timedelta(hours=1))
    assert late["report_stale"] is True
    assert spending.serving_evidence(late, NOW + timedelta(hours=1)) == {"status": "unknown",
                                                                          "reason": "ops_report_stale"}


@pytest.mark.parametrize("snapshot, expected", [
    ({"at": NOW - timedelta(minutes=10), "spending_controls": CONTROLS}, "stale"),
    ({"at": NOW + timedelta(minutes=5), "spending_controls": CONTROLS}, "invalid"),
    ({}, "not_published"),
    ({"spending_controls": None}, "not_published"),
    ({"spending_controls": {**CONTROLS, "financial_safeguards": "on"}}, "invalid"),
    ({"spending_controls": {**CONTROLS, "spending_stopped": "enforced"}}, "invalid"),
    ({"spending_controls": {"financial_safeguards": "enforced"}}, "invalid"),
    ({"spending_controls": CONTROLS, "identity": {"release": None, "deployment": "prod-1"}}, "unidentified"),
    ({"spending_controls": CONTROLS, "identity": {"release": "b" * 40, "deployment": "no spaces!"}}, "unidentified"),
    (None, "absent"),
])
def test_stale_absent_or_invalid_serving_controls_carry_no_value(tmp_path, snapshot, expected):
    from kalillac_admin import spending
    if snapshot is not None:
        write_snapshot(tmp_path, **snapshot)
    collect.run(settings(tmp_path), clock=lambda: NOW, probe=ok_probe)
    body = spending_doc(tmp_path)
    assert body["evidence"] == expected
    assert not set(CONTROLS) & set(body) and "release" not in body
    assert spending.serving_evidence(body, NOW)["status"] == "unknown"


@pytest.mark.parametrize("tamper", [
    {"release": "B" * 40}, {"deployment": None}, {"written_at": "yesterday"}, {"financial_safeguards": "yes"},
    {"evidence": "trusted"},
])
def test_a_tampered_report_is_not_served_as_current_evidence(tmp_path, tamper):
    write_snapshot(tmp_path, spending_controls=CONTROLS)
    collect.run(settings(tmp_path), clock=lambda: NOW, probe=ok_probe)
    report = storefile.read_json(tmp_path / api.REPORT_NAME)
    report["spending_controls"] = {**report["spending_controls"], **tamper}
    storefile.write_json(tmp_path / api.REPORT_NAME, report)
    body = spending_doc(tmp_path)
    assert body["evidence"] == "invalid" and not set(CONTROLS) & set(body)


def test_a_missing_report_is_503_not_a_guess(tmp_path):
    state = api.OpsState(tmp_path)
    assert api.handle(state, api.token_authorizer(DIGEST), "GET", api.PREFIX + "/health", {}, BEARER) == \
        (503, {"error": "no_report_yet"})


def test_a_stale_report_says_so(populated):
    later = api.OpsState(populated.directory, clock=lambda: NOW + timedelta(hours=2))
    _, body = api.handle(later, api.token_authorizer(DIGEST), "GET", api.PREFIX + "/health", {}, BEARER)
    assert body["report_stale"] is True


def test_the_asgi_app_serves_json_without_caching(populated):
    app = api.build_ops_app(populated, api.token_authorizer(DIGEST))
    pytest.importorskip("anyio")
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request"}
    asyncio.run(app({"type": "http", "method": "GET", "path": "/ops/v1/health", "query_string": b"",
                     "headers": [(b"authorization", BEARER.encode())]}, receive, send))
    headers = dict(sent[0]["headers"])
    assert sent[0]["status"] == 200 and headers[b"cache-control"] == b"no-store"
    assert json.loads(sent[1]["body"])["overall"] == "not_ready"


@pytest.mark.parametrize("environ,ok", [
    ({"KALILLAC_OPS_API_TOKEN_SHA256": DIGEST}, True),
    ({"KALILLAC_OPS_API_TOKEN_SHA256": DIGEST, "KALILLAC_ADMIN_TOKEN_SHA256": DIGEST}, False),
    ({"KALILLAC_OPS_API_TOKEN_SHA256": "short"}, False), ({}, False),
    ({"KALILLAC_OPS_API_TOKEN_SHA256": DIGEST, "KALILLAC_OPS_API_PORT": "8060"}, False),
    ({"KALILLAC_OPS_API_TOKEN_SHA256": DIGEST, "KALILLAC_OPS_API_PORT": "80"}, False),
])
def test_the_api_server_settings(tmp_path, environ, ok):
    served = []
    status = ops_api_server.main([], {"KALILLAC_OPS_STATE_DIR": str(tmp_path), **environ},
                                 serve=lambda app, host, port: served.append((host, port)))
    assert (status == 0) is ok
    if ok:
        assert served == [("127.0.0.1", 8071)]


# --- no leak, end to end --------------------------------------------------------------------------------

def test_planted_sensitive_values_never_reach_state_or_api(tmp_path, monkeypatch):
    for index, planted in enumerate(PLANTED):
        monkeypatch.setenv(f"KALILLAC_PLANTED_{index}", planted)
    write_snapshot(tmp_path, components=[model.result("crypto", "ok", "encryption_inactive")],
                   identity={"release": PLANTED[0], "deployment": PLANTED[1]})
    record(tmp_path, "create", json.dumps({"status": "incomplete_backup", "detail": PLANTED[2]}))
    record(tmp_path, "create", json.dumps({"status": "backup_created", "point": PLANTED[3]}))   # Refused: no evidence.
    s = settings(tmp_path, KALILLAC_OPS_DATABASE_URL=PLANTED[4])

    def engine_factory(url):
        raise ConnectionError(f"could not connect: {url}")
    try:
        collect.run(s, clock=lambda: NOW, probe=ok_probe, engine_factory=engine_factory)
    except ConnectionError:
        pass
    collect.run(settings(tmp_path), clock=lambda: NOW, probe=ok_probe)
    state = api.OpsState(tmp_path, clock=lambda: NOW)
    # Everything monitoring wrote (the snapshot is this test's planted input, standing in for the application).
    texts = [p.read_text(errors="replace") for p in tmp_path.rglob("*")
             if p.is_file() and p.name != metrics.SNAPSHOT_NAME]
    texts += [json.dumps(api.handle(state, api.token_authorizer(DIGEST), "GET", api.PREFIX + r, {}, BEARER)[1])
              for r in api.ROUTES]
    for planted in PLANTED + ("PLANTEDpw", "PLANTEDsecret"):
        assert not any(planted in text for text in texts), planted


# --- the monitoring login's failure modes -----------------------------------------------------------------

def test_an_unusable_monitoring_login_is_reported_not_fatal(tmp_path):
    def engine_factory(url):
        raise ConnectionError("could not translate host name")
    s = settings(tmp_path, KALILLAC_OPS_DATABASE_URL="postgresql+psycopg://monitor@db/kalillac")
    result = collect.run(s, clock=lambda: NOW, probe=ok_probe, engine_factory=engine_factory)
    found = {c["component"]: c for c in result.report["components"] if c["component"] in ("database", "monitoring")}
    assert found["database"]["code"] == "monitoring_login_unusable"
    assert "database_unavailable" in result.outcome.opened
    assert "deployment_configuration_unsafe" not in result.outcome.opened
    assert result.report["admin_activity"] == {"unavailable": "monitoring_login_unusable"}


def test_an_over_privileged_monitoring_login_is_refused(tmp_path, monkeypatch):
    sqlalchemy = pytest.importorskip("sqlalchemy")
    from kalillac_ops import monitor_role
    monkeypatch.setattr(monitor_role, "verify", lambda session, forbidden: ["write_privilege"])
    monkeypatch.setattr(collect.checks, "_bounded", lambda session: None)
    s = settings(tmp_path, KALILLAC_OPS_DATABASE_URL="postgresql+psycopg://monitor@db/kalillac")
    result = collect.run(s, clock=lambda: NOW, probe=ok_probe,
                         engine_factory=lambda url: sqlalchemy.create_engine("sqlite://"))
    refused = {c["component"]: c for c in result.report["components"] if c["code"] == "monitoring_login_refused"}
    # Exactly two components carry the refusal: the login itself (unsafe, with its problems) and the schema, which
    # the refused login must not read (unknown, with no facts of its own).
    assert sorted(refused) == ["monitoring", "schema"]
    assert refused["monitoring"]["status"] == "unsafe"
    assert list(refused["monitoring"]["facts"]["problems"]) == ["write_privilege"]
    assert refused["schema"]["status"] == "unknown" and refused["schema"]["facts"] == {}
    assert "deployment_configuration_unsafe" in result.outcome.opened
    assert not any(c["component"] == "finance" for c in result.report["components"])   # Nothing collected.
