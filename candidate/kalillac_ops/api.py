"""Private owner operational API: data contracts and a read-only router (docs/OPERATIONS_MONITORING.md,
"Owner operational API").

Every document is built from the monitoring state directory alone (written by tools/ops_check.py and the
alert evaluator): this API opens no database connection, holds no database privilege, and cannot change
anything. It never returns conversation content, account data, emails, identifiers of customers, amounts,
paths, keys or exception text: only the fixed codes, counts, booleans and timestamps the state files hold
(and those were validated by kalillac_ops.model when written, and are re-filtered here).

Integration boundary with the commercial administration API (kalillac_admin, /admin/v1, under independent
review): this API does not duplicate it. Finance detail, anomalies with their account rows, the spending
hold, billing cases and the audit trail stay there; this API gives the operational summary and names the
/admin/v1 resource that holds the detail ("detail" fields). Mounting this router inside the admin server is
deferred until that server is accepted; until then `build_ops_app` serves it as its own small application,
bound to loopback, behind its own read-only token (never the admin token), see `token_authorizer`.

Endpoints (GET only; any query parameter other than `limit` is refused with 400):
    /ops/v1/health           overall state, readiness, component summary
    /ops/v1/components       every component result (status, code, facts, duration)
    /ops/v1/incidents        open and recently resolved incidents, with their rules   (?limit=1..100)
    /ops/v1/events           recent operational events                               (?limit=1..200)
    /ops/v1/finance          financial safeguard status: counts and flags only
    /ops/v1/provider-cost    provider cost anomaly status: counts only
    /ops/v1/spending         the serving process's own spending controls (Financial Safeguards, provider
                             attempt ceilings, account attempt limits), as its last snapshot published them
    /ops/v1/backup           backup health
    /ops/v1/recovery         recovery readiness (rehearsal)
    /ops/v1/admin-actions    counts of recent administrative actions by action and outcome
    /ops/v1/release          release and deployment identity, deployment status
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import hmac
from pathlib import Path
import re
from typing import Callable

from . import model, storefile
from .events import EventLog, HEX32

PREFIX = "/ops/v1"
REPORT_NAME = "latest-report.json"
ALERT_STATE_NAME = "alert-state.json"
EVENTS_NAME = "events.jsonl"
REPORT_STALE_SECONDS = 900                  # A report older than this is itself an incident signal.
ADMIN_DETAIL = {"finance": "/admin/v1/finance", "anomalies": "/admin/v1/anomalies",
                "spending_hold": "/admin/v1/spending-hold", "audit": "/admin/v1/audit-events"}
FINANCE_FACTS = ("latch_count", "ledger_drift_count", "overrun_count", "stale_reservation_count",
                 "scope_near_ceiling_count", "provider_near_ceiling_count", "account_near_ceiling_count",
                 "configuration_count", "spending_hold")


class Unavailable(Exception):
    def __init__(self, code_: str):
        super().__init__(code_)
        self.code = code_


@dataclass(frozen=True)
class OpsState:
    directory: Path
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

    def report(self) -> dict:
        try:
            value = storefile.read_json(self.directory / REPORT_NAME)
        except storefile.StateError:
            raise Unavailable("report_unreadable") from None
        if not isinstance(value, dict) or value.get("format") != 1:
            raise Unavailable("no_report_yet")
        return value

    def alert_state(self) -> dict:
        try:
            value = storefile.read_json(self.directory / ALERT_STATE_NAME)
        except storefile.StateError:
            raise Unavailable("alert_state_unreadable") from None
        return value if isinstance(value, dict) else {"alerts": {}, "incidents": {}}

    def events(self, limit: int) -> list:
        return EventLog(self.directory / EVENTS_NAME).read(limit=limit)

    def age_seconds(self, stamp) -> int | None:
        try:
            return int((self.clock() - model.parse_timestamp(stamp)).total_seconds())
        except (TypeError, ValueError):
            return None


# --- filtering: every value leaving this API passes through these --------------------------------------

def _component(value) -> dict | None:
    """Re-validate one stored component result; anything that no longer validates is dropped."""
    try:
        facts = {k: tuple(v) if isinstance(v, list) else v for k, v in dict(value.get("facts") or {}).items()}
        found = model.CheckResult(value["component"], value["status"], value["code"], facts,
                                  int(value.get("duration_ms", 0)))
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return found.as_dict()


def _components(report: dict) -> list:
    return [c for c in (_component(item) for item in report.get("components", [])) if c is not None]


def _by_name(report: dict) -> dict:
    return {c["component"]: c for c in _components(report)}


def _stamp(value):
    return value if isinstance(value, str) and model.TIMESTAMP.fullmatch(value) else None


def _report_meta(state: OpsState, report: dict) -> dict:
    checked = _stamp(report.get("checked_at"))
    age = state.age_seconds(checked)
    return {"checked_at": checked, "report_age_seconds": age,
            "report_stale": age is None or age > REPORT_STALE_SECONDS}


# --- documents ----------------------------------------------------------------------------------------

def health_document(state: OpsState) -> dict:
    report = state.report()
    components = _components(report)
    overall = report.get("overall") if report.get("overall") in model.OVERALL_STATES else "unknown"
    counts: dict = {}
    for item in components:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {**_report_meta(state, report), "overall": overall, "ready": report.get("ready") is True,
            "status_counts": counts,
            "attention": [{"component": c["component"], "status": c["status"], "code": c["code"]}
                          for c in components if c["status"] not in (model.OK, model.DISABLED)]}


def components_document(state: OpsState) -> dict:
    report = state.report()
    return {**_report_meta(state, report), "components": _components(report)}


def incidents_document(state: OpsState, limit: int) -> dict:
    alert_state = state.alert_state()
    incidents = []
    for incident_id, incident in dict(alert_state.get("incidents") or {}).items():
        if not isinstance(incident, dict) or not HEX32.fullmatch(str(incident_id)):
            continue
        rules = [r for r in incident.get("rules", []) if isinstance(r, str) and model.CODE.fullmatch(r)]
        incidents.append({"incident": incident_id,
                          "state": incident.get("state") if incident.get("state") in ("open", "resolved") else None,
                          "group": incident.get("group") if model.CODE.fullmatch(str(incident.get("group"))) else None,
                          "opened_at": _stamp(incident.get("opened_at")),
                          "resolved_at": _stamp(incident.get("resolved_at")), "rules": rules})
    open_first = sorted((i for i in incidents if i["state"] == "open"), key=lambda i: i["opened_at"] or "",
                        reverse=True)
    resolved = sorted((i for i in incidents if i["state"] == "resolved"),
                      key=lambda i: i["resolved_at"] or "", reverse=True)
    active = sorted(rule for rule, entry in dict(alert_state.get("alerts") or {}).items()
                    if isinstance(entry, dict) and entry.get("active") and model.CODE.fullmatch(str(rule)))
    pending = len(alert_state.get("pending") or [])
    return {"open": open_first[:limit], "recently_resolved": resolved[:limit], "active_rules": active,
            "notifications_pending": pending, "notifications_dropped": int(alert_state.get("dropped", 0) or 0),
            "delivery_failures": int(alert_state.get("delivery_failures", 0) or 0)}


def events_document(state: OpsState, limit: int) -> dict:
    return {"events": [event.as_dict() for event in state.events(limit)]}


def finance_document(state: OpsState) -> dict:
    report = state.report()
    finance = _by_name(report).get("finance")
    if finance is None:
        return {**_report_meta(state, report), "status": "unknown", "code": "finance_not_checked",
                "detail": ADMIN_DETAIL}
    facts = {k: finance["facts"][k] for k in FINANCE_FACTS if k in finance["facts"]}
    return {**_report_meta(state, report), "status": finance["status"], "code": finance["code"],
            "safeguards": facts, "detail": ADMIN_DETAIL}


def provider_cost_document(state: OpsState) -> dict:
    report = state.report()
    finance = _by_name(report).get("finance") or {"facts": {}, "code": "finance_not_checked"}
    facts = finance["facts"]
    anomaly = finance["code"] == "provider_cost_anomaly" or bool(facts.get("latch_count"))
    return {**_report_meta(state, report), "anomaly": anomaly,
            "provider_near_ceiling_count": facts.get("provider_near_ceiling_count"),
            "scope_near_ceiling_count": facts.get("scope_near_ceiling_count"),
            "account_near_ceiling_count": facts.get("account_near_ceiling_count"),
            "latch_count": facts.get("latch_count"), "detail": ADMIN_DETAIL["anomalies"]}


SPENDING_KEYS = ("financial_safeguards", "provider_attempt_ceilings", "account_attempt_limits")
SPENDING_EVIDENCE = ("current", "stale", "absent", "unreadable", "invalid", "not_published", "unidentified")


def spending_document(state: OpsState) -> dict:
    """What the serving process itself published about its spending controls (kalillac_ops.collect
    .spending_evidence), re-validated. Control values appear only with evidence "current"; the owner
    dashboard (kalillac_admin.spending.serving_evidence) also requires report_stale false."""
    report = state.report()
    meta = {**_report_meta(state, report), "detail": ADMIN_DETAIL["spending_hold"]}
    found = report.get("spending_controls")
    if not isinstance(found, dict):
        return {**meta, "evidence": "not_collected"}
    evidence = found.get("evidence") if found.get("evidence") in SPENDING_EVIDENCE else "invalid"
    if evidence != "current":
        return {**meta, "evidence": evidence}
    release, deployment = found.get("release"), found.get("deployment")
    values = {key: found.get(key) for key in SPENDING_KEYS}
    if not (isinstance(release, str) and re.fullmatch(r"[0-9a-f]{40}", release)
            and isinstance(deployment, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", deployment)
            and _stamp(found.get("written_at")) is not None
            and all(value in ("enforced", "off") for value in values.values())):
        return {**meta, "evidence": "invalid"}
    return {**meta, "evidence": "current", "written_at": found["written_at"], "release": release,
            "deployment": deployment, **values}


def _single(state: OpsState, name: str) -> dict:
    report = state.report()
    found = _by_name(report).get(name)
    if found is None:
        return {**_report_meta(state, report), "status": "unknown", "code": f"{name}_not_checked", "facts": {}}
    return {**_report_meta(state, report), "status": found["status"], "code": found["code"], "facts": found["facts"]}


def backup_document(state: OpsState) -> dict:
    return _single(state, "backup")


def recovery_document(state: OpsState) -> dict:
    return _single(state, "recovery")


def encryption_document(state: OpsState) -> dict:
    return _single(state, "encryption")


def admin_actions_document(state: OpsState) -> dict:
    report = state.report()
    activity = report.get("admin_activity")
    if not isinstance(activity, dict):
        return {**_report_meta(state, report), "unavailable": "not_collected", "detail": ADMIN_DETAIL["audit"]}
    if "unavailable" in activity:
        code_ = activity["unavailable"] if model.CODE.fullmatch(str(activity["unavailable"])) else "not_collected"
        return {**_report_meta(state, report), "unavailable": code_, "detail": ADMIN_DETAIL["audit"]}
    counts = {}
    for action, outcomes in dict(activity.get("by_action") or {}).items():
        if not model.CODE.fullmatch(str(action)) or not isinstance(outcomes, dict):
            continue
        counts[action] = {o: int(n) for o, n in outcomes.items()
                          if model.CODE.fullmatch(str(o)) and isinstance(n, int) and n >= 0}
    return {**_report_meta(state, report), "window_hours": int(activity.get("window_hours", 24)),
            "by_action": counts, "detail": ADMIN_DETAIL["audit"]}


def release_document(state: OpsState) -> dict:
    report = state.report()
    identity = dict(report.get("identity") or {})
    release = identity.get("release")
    deployment = identity.get("deployment")
    deployment_component = _by_name(report).get("deployment") or {"status": "unknown", "code": "not_checked"}
    schema = _by_name(report).get("schema") or {"status": "unknown", "code": "not_checked"}
    return {**_report_meta(state, report),
            "release": release if isinstance(release, str) and re.fullmatch(r"[0-9a-f]{40}", release) else None,
            "deployment": deployment if isinstance(deployment, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", deployment) else None,
            "deployment_status": {"status": deployment_component["status"], "code": deployment_component["code"]},
            "schema_status": {"status": schema["status"], "code": schema["code"]},
            "overall": report.get("overall") if report.get("overall") in model.OVERALL_STATES else "unknown"}


# --- authorization and the HTTP surface ----------------------------------------------------------------

def token_authorizer(token_sha256_hex: str) -> Callable[[str | None], bool]:
    """Bearer-token check against a SHA-256 digest (the token itself is never stored). The ops token is
    separate from the admin token: it can read this API and nothing else."""
    if not re.fullmatch(r"[0-9a-f]{64}", token_sha256_hex or ""):
        raise ValueError("token digest must be 64 lowercase hex")
    expected = bytes.fromhex(token_sha256_hex)

    def authorized(header: str | None) -> bool:
        if not header or not header.startswith("Bearer ") or len(header) > 512:
            return False
        presented = hashlib.sha256(header[7:].encode("utf-8", "replace")).digest()
        return hmac.compare_digest(presented, expected)
    return authorized


ROUTES = {
    "/health": lambda s, n: health_document(s),
    "/components": lambda s, n: components_document(s),
    "/incidents": lambda s, n: incidents_document(s, n or 50),
    "/events": lambda s, n: events_document(s, n or 100),
    "/finance": lambda s, n: finance_document(s),
    "/provider-cost": lambda s, n: provider_cost_document(s),
    "/spending": lambda s, n: spending_document(s),
    "/backup": lambda s, n: backup_document(s),
    "/recovery": lambda s, n: recovery_document(s),
    "/encryption": lambda s, n: encryption_document(s),
    "/admin-actions": lambda s, n: admin_actions_document(s),
    "/release": lambda s, n: release_document(s),
}
LIMITS = {"/incidents": 100, "/events": 200}


def handle(state: OpsState, authorized: Callable[[str | None], bool], method: str, path: str,
           query: dict, authorization: str | None) -> tuple[int, dict]:
    """(status, body) for one request. Framework-free so it can be mounted anywhere and tested alone."""
    if not authorized(authorization):
        return 401, {"error": "unauthorized"}
    if not path.startswith(PREFIX):
        return 404, {"error": "not_found"}
    route = path[len(PREFIX):]
    build = ROUTES.get(route)
    if build is None:
        return 404, {"error": "not_found"}
    if method != "GET":
        return 405, {"error": "method_not_allowed"}
    if set(query) - ({"limit"} if route in LIMITS else set()):
        return 400, {"error": "invalid_request"}
    limit = None
    if "limit" in query:
        raw = query["limit"]
        if not raw.isdigit() or not 1 <= int(raw) <= LIMITS[route]:
            return 400, {"error": "invalid_limit"}
        limit = int(raw)
    try:
        return 200, build(state, limit)
    except Unavailable as missing:
        return 503, {"error": missing.code}
    except Exception:
        return 500, {"error": "internal_error"}


def build_ops_app(state: OpsState, authorized: Callable[[str | None], bool]):
    """A minimal ASGI application serving `handle` (no FastAPI routing, no OpenAPI, no docs)."""
    import json
    from urllib.parse import parse_qsl

    async def app(scope, receive, send):
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        if scope["type"] != "http":
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        pairs = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        query = dict(pairs) if len({k for k, _ in pairs}) == len(pairs) else {"duplicate": ""}
        import anyio
        status, body = await anyio.to_thread.run_sync(
            handle, state, authorized, scope.get("method", ""), scope.get("path", ""), query,
            headers.get("authorization"))
        payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"cache-control", b"no-store"),
                                (b"x-content-type-options", b"nosniff"),
                                (b"content-length", str(len(payload)).encode())]})
        await send({"type": "http.response.body", "body": payload})
    return app
