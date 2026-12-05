"""The private owner administration API (a separate FastAPI application; docs/OWNER_ADMIN_API.md).

It runs as its own process (tools/owner_admin_server.py), bound to loopback by default, with its own
database login, and is never mounted in the public application. Every request must carry the owner
bearer token (kalillac_admin.auth) and an allowed Host; every response is JSON with Cache-Control:
no-store. There is no OpenAPI or docs route.

Routine administration never reads saved work: no module of this package imports a conversation,
message, Space or file model or names their tables (tests/test_owner_admin.py checks the source and the
SQL actually executed). Lists carry ids and states, never an email; the single-account and single-request
views are the only ones with an email address or a customer's message.

Every mutating route requires an operation id and is recorded in the append-only audit
(kalillac_admin.actions): a repeated id is replayed, never applied twice, and an uncertain result is
reported as `outcome_unknown`, never as success.
"""
from __future__ import annotations

import base64
from datetime import date, datetime, timezone
import decimal
import json
import hashlib
import hmac
from pathlib import Path
import re
import unicodedata
import uuid

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response

from kalillac_db.models.admin_audit_event import ACTIONS as AUDIT_ACTIONS, TARGET_KINDS
from kalillac_db.models.support_request import CATEGORIES, NOTE_MAX, STATUSES
from kalillac_db.repositories import admin_audit, support_requests

from . import billing_cases, business, queries
from .actions import Auditor, OperationConflict, OperationInProgress, TargetNotFound
from .adapters import (CANCEL_COMPLETED, CLOSURE_COMPLETED, RECONCILE_COMPLETED, RESOLVE_COMPLETED, NotConfigured,
                       OperatorActions,
                       financial_limits, set_spending_hold, sqlstate)
from .auth import TokenVerifier
from .config import AdminSettings
from .spending import serving_evidence, spending_control, unverified

PREFIX = "/admin/v1"
MAX_BODY_BYTES = 16 * 1024
MAX_LIMIT = 200
# The fixed reason codes of the V1 operator tool (tools/v1_account_support.REASONS; kept equal by a test).
CLOSURE_REASONS = ("customer_request", "support_review", "abuse_report", "fraud_review", "security_incident",
                   "legal_request", "payment_dispute", "review_cleared")
SUBSCRIPTION_STATUSES = ("active", "trialing", "past_due", "canceled", "unpaid", "incomplete",
                         "incomplete_expired", "paused", "none")
SECURITY_HEADERS = [(b"cache-control", b"no-store"), (b"pragma", b"no-cache"),
                    (b"x-content-type-options", b"nosniff"), (b"x-frame-options", b"DENY"),
                    (b"referrer-policy", b"no-referrer"),
                    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'")]
# The private dashboard (docs/OWNER_DASHBOARD.md): three static files holding no data, served to an allowed
# Host without the bearer token (a browser cannot attach one to a page load). Every figure they show comes
# from the token-protected JSON routes, called by the page with the token the owner types; the page keeps
# it in memory only. Scripts, styles and requests are limited to this origin.
DASHBOARD_DIR = Path(__file__).resolve().parent / "dashboard"
DASHBOARD_ASSETS = {"/admin/dashboard": ("index.html", b"text/html; charset=utf-8"),
                    "/admin/dashboard/app.js": ("app.js", b"text/javascript; charset=utf-8"),
                    "/admin/dashboard/app.css": ("app.css", b"text/css; charset=utf-8")}
DASHBOARD_CSP = (b"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
                 b"base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
# Monitoring documents the dashboard may read through the ops API (kalillac_ops.api.ROUTES).
OPS_DOCUMENTS = ("health", "components", "incidents", "backup", "recovery", "encryption", "release")
OPS_TOKEN_HEADER = "x-kalillac-ops-token"
_OPS_TOKEN = re.compile(r"[\x21-\x7e]{16,256}")
OPS_MAX_BYTES = 256 * 1024
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# A Stripe Checkout Session id, as an operator copies it from the Stripe Dashboard.
_CHECKOUT_SESSION = re.compile(r"cs_(?:test|live)_[A-Za-z0-9]{8,200}")
# owner_report sections the overview shows. Saved work (Spaces, conversations, messages) is never read here.
OVERVIEW_SECTIONS = ("accounts", "plan", "subscriptions", "billing_cases", "usage", "anonymous", "support")


class ApiError(Exception):
    def __init__(self, status, code, headers=None):
        super().__init__(code)
        self.status, self.code, self.headers = status, code, headers or {}


def _default(value):
    if isinstance(value, datetime):
        return queries.iso(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (uuid.UUID, decimal.Decimal)):
        return str(value)
    if isinstance(value, (set, frozenset, tuple)):
        return list(value)
    raise TypeError("not serializable")


def json_response(content, status=200, headers=None):
    body = json.dumps(content, default=_default, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return Response(body, status_code=status, media_type="application/json", headers=headers)


def error_response(status, code, headers=None):
    return json_response({"error": code}, status, headers)


class AdminGuard:
    """Pure ASGI: an allowed Host and the owner token before any route, and the security headers on every
    response. A refused request reads no body and touches no database."""

    def __init__(self, app, *, verifier: TokenVerifier, allowed_hosts):
        self.app = app
        self.verifier = verifier
        self.allowed_hosts = frozenset(allowed_hosts)

    def _host_allowed(self, headers):
        hosts = [value for name, value in headers if name.lower() == b"host"]
        if len(hosts) != 1:
            return False
        try:
            host = hosts[0].decode("ascii").strip().lower()
        except UnicodeDecodeError:
            return False
        name = host.rsplit(":", 1)[0] if not host.endswith("]") and host.count(":") == 1 else host
        if name.startswith("[") and "]:" in name:
            name = name.split("]:", 1)[0] + "]"
        return name in self.allowed_hosts

    async def _asset(self, scope, receive, send, secured_send, asset):
        if scope.get("method") != "GET":
            await error_response(405, "method_not_allowed")(scope, receive, secured_send)
            return
        name, media = asset
        try:
            body = (DASHBOARD_DIR / name).read_bytes()
        except OSError:
            await error_response(404, "not_found")(scope, receive, secured_send)
            return
        headers = [(n, v) for n, v in SECURITY_HEADERS if n != b"content-security-policy"]
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", media), (b"content-length", str(len(body)).encode()),
                                (b"content-security-policy", DASHBOARD_CSP),
                                (b"cross-origin-opener-policy", b"same-origin"), *headers]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return
        if scope["type"] != "http":
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 1008})
            return

        async def secured_send(message):
            if message["type"] == "http.response.start":
                headers = [(n, v) for n, v in message.get("headers", [])
                           if n.lower() not in {name for name, _ in SECURITY_HEADERS}]
                message = {**message, "headers": headers + SECURITY_HEADERS}
            await send(message)

        headers = scope.get("headers", [])
        if not self._host_allowed(headers):
            await error_response(400, "host_not_allowed")(scope, receive, secured_send)
            return
        asset = DASHBOARD_ASSETS.get(scope.get("path", ""))
        if asset is not None:
            await self._asset(scope, receive, send, secured_send, asset)
            return
        values = [value for name, value in headers if name.lower() == b"authorization"]
        try:
            presented = values[0].decode("ascii") if len(values) == 1 else None
        except UnicodeDecodeError:
            presented = None
        if not self.verifier.verify(presented):
            await error_response(401, "not_authenticated", {"WWW-Authenticate": "Bearer"})(
                scope, receive, secured_send)
            return
        await self.app(scope, receive, secured_send)


# --- request parsing -----------------------------------------------------------------------------------


def _uuid(value, code="not_found", status=404):
    if not isinstance(value, str) or not _UUID.fullmatch(value):
        raise ApiError(status, code)
    return uuid.UUID(value)


def _params(request, allowed):
    found = {}
    for key, value in request.query_params.multi_items():
        if key not in allowed:
            raise ApiError(400, "unknown_parameter")
        if key in found:
            raise ApiError(400, "invalid_parameter")
        found[key] = value
    return found


def _limit(params):
    raw = params.get("limit", "50")
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_LIMIT:
        raise ApiError(422, "invalid_limit")
    return int(raw)


def _int(params, name, default, low, high):
    raw = params.get(name)
    if raw is None:
        return default
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise ApiError(422, "invalid_" + name)
    return int(raw)


def _choices(params, name, allowed):
    raw = params.get(name)
    if raw is None:
        return None
    values = raw.split(",")
    if not values or any(v not in allowed for v in values):
        raise ApiError(422, "invalid_" + name)
    return values


def _encode_cursor(cursor):
    if cursor is None:
        return None
    moment, row_id = cursor
    raw = f"{queries.iso(moment)}|{row_id}".encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(params, naive):
    raw = params.get("cursor")
    if raw is None:
        return None
    try:
        text = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("ascii")
        moment, row_id = text.split("|")
        moment = datetime.fromisoformat(moment)
        if naive:
            moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
        return moment, uuid.UUID(row_id)
    except Exception:
        raise ApiError(422, "invalid_cursor") from None


def _id_cursor(params):
    raw = params.get("cursor")
    return None if raw is None else _uuid(raw, "invalid_cursor", 422)


async def _body(request, required, optional=()):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise ApiError(415, "json_required")
    if request.url.query:
        raise ApiError(400, "query_not_allowed")
    length = request.headers.get("content-length")
    if length is not None and (not length.isdigit() or len(length) > 6 or int(length) > MAX_BODY_BYTES):
        raise ApiError(413, "body_too_large")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            raise ApiError(413, "body_too_large")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise ApiError(400, "invalid_json") from None
    required = set(required) | {"operation_id"}
    if not isinstance(body, dict) or not required <= set(body) <= required | set(optional):
        raise ApiError(400, "invalid_body")
    body["operation_id"] = _uuid(body["operation_id"], "invalid_operation_id", 422)
    return body


def _attempt_evidence(body):
    """(service evidence fields, the audit detail binding them to the operation id).

    The only evidence is a Checkout Session id for the exact attempt the operator reviewed (attempt_id); an
    operator statement that no session exists is not evidence and is refused (docs/COMMERCIAL_LIFECYCLE_DESIGN.md,
    A2)."""
    if body["kind"] != "provider_session":
        raise ApiError(422, "invalid_kind")
    if set(body) != {"operation_id", "kind", "session_id", "attempt_id"}:
        raise ApiError(400, "invalid_body")
    session_id = body["session_id"]
    if not isinstance(session_id, str) or not _CHECKOUT_SESSION.fullmatch(session_id):
        raise ApiError(422, "invalid_session_id")
    attempt_id = _uuid(body["attempt_id"], "invalid_attempt_id", 422)
    # The ids themselves are not stored in the audit record, only a digest that binds the operation to them.
    bound = f"{attempt_id}|{session_id}"
    return ({"kind": "provider_session", "session_id": session_id, "attempt_id": attempt_id},
            "session:" + hashlib.sha256(bound.encode()).hexdigest()[:40])


def subscription_binding(when, subscription_id):
    """A cancel operation's audit detail: the requested timing and a digest of the subscription it is bound to
    (never the id itself). At most 48 characters."""
    digest = hashlib.sha256(subscription_id.encode()).hexdigest()[:32] if subscription_id else "none"
    return f"{when}:{digest}"


def _note_text(value):
    if not isinstance(value, str):
        raise ApiError(422, "invalid_note")
    value = value.strip().replace("\r\n", "\n")
    if not 1 <= len(value) <= NOTE_MAX:
        raise ApiError(422, "invalid_note")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ApiError(422, "invalid_note") from None
    if any(c not in "\n\t" and unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn") for c in value):
        raise ApiError(422, "invalid_note")
    return value


# --- the application -----------------------------------------------------------------------------------


def _ops_fetch(url, token, timeout=3.0):
    """GET one monitoring document from the loopback ops API: (status, parsed JSON or None). No redirect is
    followed; the body is bounded."""
    import urllib.error
    import urllib.request

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None
    opener = urllib.request.build_opener(_NoRedirect, urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, headers={"Authorization": "Bearer " + token,
                                                   "Accept": "application/json"})
    try:
        with opener.open(request, timeout=timeout) as response:
            status, raw = response.status, response.read(OPS_MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        status, raw = error.code, b""
    if len(raw) > OPS_MAX_BYTES:
        return status, None
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, None


def build_admin_app(*, settings: AdminSettings, session_factory, billing=None, operator=None,
                    clock=None, ops_fetch=None):
    """settings: AdminSettings (the token digest, actor label, allowed hosts). session_factory: the
    administration login's sessionmaker. billing: adapters.BillingActions, or None when billing is not
    configured for this process. operator: adapters.OperatorActions (closure requests), or None.
    Hold mutations and their audit use the administration session in one transaction."""
    if not isinstance(settings, AdminSettings):
        raise TypeError("settings must be AdminSettings")
    verifier = TokenVerifier(settings.token_sha256)
    clock = clock or (lambda: datetime.now(timezone.utc))
    operator = operator if operator is not None else OperatorActions(None)
    ops_fetch = ops_fetch or _ops_fetch
    auditor = Auditor(session_factory, settings.actor, clock)

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, title="Kalillac owner administration")

    @app.exception_handler(ApiError)
    async def _api_error(request, error):
        return error_response(error.status, error.code, error.headers)

    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request, error):
        code = {404: "not_found", 405: "method_not_allowed"}.get(error.status_code, "invalid_request")
        return error_response(error.status_code, code)

    @app.exception_handler(Exception)
    async def _unexpected(request, error):
        return error_response(500, "internal_error")

    def naive():
        return session_factory.kw["bind"].dialect.name == "sqlite" if hasattr(session_factory, "kw") else False

    def read(work, factory=None, snapshot=True):
        """work(session) in one read-only snapshot; database failures become a fixed 503."""
        from sqlalchemy import text
        try:
            with (factory or session_factory)() as session, session.begin():
                if snapshot and session.get_bind().dialect.name == "postgresql":
                    session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                return work(session)
        except ApiError:
            raise
        except Exception as error:
            if sqlstate(error) == "42501":
                raise ApiError(503, "not_permitted_for_database_role") from None
            raise ApiError(503, "database_unavailable") from None

    def outstanding_reservations(session):
        """Reservations admitted and not yet settled or released: provider work that may still spend."""
        from sqlalchemy import func, select
        from kalillac_db.models import FinanceReservation as R
        count, amount, oldest = session.execute(select(
            func.count(), func.coalesce(func.sum(R.reserved_microusd), 0), func.min(R.created_at)
        ).where(R.state == "reserved")).one()
        return {"count": int(count), "microusd": int(amount),
                "oldest": oldest.isoformat() if oldest is not None else None}

    def section(session, work):
        """One part of a page in a savepoint: its value, or {"unavailable": fixed reason}."""
        try:
            with session.begin_nested():
                return work()
        except NotConfigured as missing:
            return {"unavailable": missing.code}
        except Exception as error:
            if sqlstate(error) == "42501":
                return {"unavailable": "not_permitted_for_database_role"}
            return {"unavailable": "not_readable"}

    def linked_subscription(account_id):
        """The account's linked Stripe subscription id now, or "" when none is linked."""
        from sqlalchemy import select
        from kalillac_db.models import AccountBilling
        return read(lambda s: s.scalar(select(AccountBilling.stripe_subscription_id)
                                       .where(AccountBilling.user_id == account_id))) or ""

    def account_exists(account_id):
        from sqlalchemy import select
        from kalillac_db.models import User
        return read(lambda s: s.scalar(select(User.id).where(User.id == account_id)) is not None)

    def run_action(work):
        try:
            return work()
        except OperationConflict:
            raise ApiError(409, "operation_id_reused") from None
        except OperationInProgress:
            raise ApiError(409, "operation_in_progress") from None
        except TargetNotFound:
            raise ApiError(404, "not_found") from None
        except NotConfigured as missing:
            raise ApiError(503, missing.code) from None
        except ApiError:
            raise
        except Exception as error:
            if sqlstate(error) == "42501":
                raise ApiError(503, "not_permitted_for_database_role") from None
            raise ApiError(503, "database_unavailable") from None

    # --- health and overview ---------------------------------------------------------------------------

    @app.get(PREFIX + "/health")
    def health(request: Request):
        _params(request, set())
        from sqlalchemy import text
        try:
            read(lambda s: s.execute(text("SELECT 1")).scalar_one())
            database = "ok"
        except ApiError:
            database = "unavailable"
        return json_response({"ok": database == "ok", "database": database, "billing_actions": billing is not None,
                              "closure_requests": operator.configured, "actor": settings.actor})

    @app.get(PREFIX + "/overview")
    def overview(request: Request):
        _params(request, set())
        import importlib
        report = importlib.import_module("tools.owner_report")
        now = clock()
        collected = read(lambda s: report.collect(s, now, OVERVIEW_SECTIONS))
        return json_response(report.as_json(collected, now))

    # --- subscriptions ---------------------------------------------------------------------------------

    @app.get(PREFIX + "/subscriptions/summary")
    def subscriptions_summary(request: Request):
        params = _params(request, {"expiring_days"})
        days = _int(params, "expiring_days", 7, 1, 90)
        now = clock()
        return json_response({"generated_at": now, **read(lambda s: queries.subscription_summary(s, now, days))})

    @app.get(PREFIX + "/subscriptions")
    def subscriptions(request: Request):
        params = _params(request, {"status", "cancel_scheduled", "limit", "cursor"})
        statuses = _choices(params, "status", SUBSCRIPTION_STATUSES)
        if statuses is not None and len(statuses) != 1:
            raise ApiError(422, "invalid_status")
        cancel = params.get("cancel_scheduled")
        if cancel not in (None, "true", "false"):
            raise ApiError(422, "invalid_cancel_scheduled")
        limit, after, now = _limit(params), _id_cursor(params), clock()
        items, cursor = read(lambda s: queries.subscription_list(
            s, now, status=statuses[0] if statuses else None,
            cancel_scheduled=None if cancel is None else cancel == "true", after=after, limit=limit))
        return json_response({"items": items, "next_cursor": None if cursor is None else str(cursor)})

    # --- accounts --------------------------------------------------------------------------------------

    @app.get(PREFIX + "/accounts/{account_id}")
    def account(account_id: str, request: Request):
        _params(request, set())
        account_id, now = _uuid(account_id), clock()
        found = read(lambda s: queries.account_detail(s, account_id, now))
        if found is None:
            raise ApiError(404, "not_found")
        return json_response(found)

    @app.post(PREFIX + "/accounts/{account_id}/reconcile")
    async def reconcile(account_id: str, request: Request):
        account_id = _uuid(account_id)
        body = await _body(request, ())
        if billing is None:
            raise ApiError(503, "not_configured")

        def work():
            if not account_exists(account_id):
                raise TargetNotFound()
            return auditor.external(operation_id=body["operation_id"], action="account_reconcile",
                                    target_kind="account", target_id=str(account_id), detail=None,
                                    completed=RECONCILE_COMPLETED,
                                    call=lambda: (billing.reconcile(account_id), {}))
        return json_response((await run_in_threadpool(run_action, work)).as_json())

    @app.post(PREFIX + "/accounts/{account_id}/checkout-attempt/resolve")
    async def resolve_checkout_attempt(account_id: str, request: Request):
        # Only for a Checkout attempt whose session was never recorded and that Stripe's own records could
        # not settle automatically (reconcile reports checkout_attempt_escalated or _unresolved). See
        # docs/OWNER_ADMIN_API.md and docs/COMMERCIAL_LIFECYCLE_DESIGN.md (A2).
        account_id = _uuid(account_id)
        body = await _body(request, ("kind", "session_id", "attempt_id"))
        evidence, detail = _attempt_evidence(body)
        if billing is None:
            raise ApiError(503, "not_configured")

        def work():
            if not account_exists(account_id):
                raise TargetNotFound()
            return auditor.external(operation_id=body["operation_id"], action="checkout_attempt_resolve",
                                    target_kind="account", target_id=str(account_id), detail=detail,
                                    completed=RESOLVE_COMPLETED,
                                    call=lambda: (billing.resolve_attempt(account_id, evidence), {}))
        return json_response((await run_in_threadpool(run_action, work)).as_json())

    @app.post(PREFIX + "/accounts/{account_id}/cancel-subscription")
    async def cancel_subscription(account_id: str, request: Request):
        account_id = _uuid(account_id)
        body = await _body(request, ("when",))
        if body["when"] not in ("period_end", "immediately"):
            raise ApiError(422, "invalid_when")
        if billing is None:
            raise ApiError(503, "not_configured")

        def work():
            if not account_exists(account_id):
                raise TargetNotFound()
            if not callable(getattr(billing.service(), "cancel_subscription", None)):
                raise NotConfigured("not_available")
            # A5: the operation is bound to the subscription linked when it is (re)issued. The audit detail
            # carries a digest of it, so a retry after the account's subscription was replaced no longer
            # matches the operation (operation_id_reused); and the service re-checks the same id under the
            # account lock before anything is sent (target_changed).
            bound = linked_subscription(account_id)

            def call():
                result = billing.cancel(account_id, at_period_end=body["when"] == "period_end",
                                        operation_id=body["operation_id"], expected_subscription_id=bound)
                return result.outcome, {"access_until": queries.iso(result.access_until)}

            return auditor.external(operation_id=body["operation_id"], action="subscription_cancel",
                                    target_kind="account", target_id=str(account_id),
                                    detail=subscription_binding(body["when"], bound),
                                    completed=CANCEL_COMPLETED, call=call)
        return json_response((await run_in_threadpool(run_action, work)).as_json())

    @app.post(PREFIX + "/accounts/{account_id}/request-closure")
    async def request_closure(account_id: str, request: Request):
        account_id = _uuid(account_id)
        body = await _body(request, ("reason",))
        if body["reason"] not in CLOSURE_REASONS:
            raise ApiError(422, "invalid_reason")
        if not operator.configured:
            raise ApiError(503, "not_configured")

        def work():
            if not account_exists(account_id):
                raise TargetNotFound()
            authority = operator.open()          # Verified before anything is recorded or called.
            def close():
                return operator.request_deletion(
                    authority, operation_id=body["operation_id"], account_id=account_id,
                )

            def call():
                from kalillac_billing.closure import close_without_provider, closure_refusal
                try:
                    if billing is None:
                        # No Stripe adapter here: only an account Stripe cannot know closes, under the
                        # billing gate; any other is refused (billing_unavailable), never closed on the
                        # database guard alone.
                        code, result = close_without_provider(account_id, close,
                                                              session_factory=session_factory)
                    else:
                        code, result = billing.confirmed_closure(account_id, body["operation_id"], close)
                except Exception:
                    code, result = "outcome_unknown", None
                if result is not None:
                    outcome, replayed = result
                else:
                    outcome, replayed = closure_refusal(code), False
                return outcome, {"billing_refresh": code, "authority_replayed": replayed}
            try:
                return auditor.external(operation_id=body["operation_id"], action="account_closure_request",
                                        target_kind="account", target_id=str(account_id), detail=body["reason"],
                                        completed=CLOSURE_COMPLETED, call=call)
            finally:
                dispose = getattr(authority, "dispose", None)
                if dispose is not None:
                    try:
                        dispose()
                    except Exception:
                        pass
        return json_response((await run_in_threadpool(run_action, work)).as_json())

    # --- closures --------------------------------------------------------------------------------------

    @app.get(PREFIX + "/closures")
    def closures(request: Request):
        params = _params(request, {"limit", "cursor"})
        limit, after, now = _limit(params), _id_cursor(params), clock()

        def work(s):
            items, cursor = queries.closures(s, now, after=after, limit=limit)
            requests, _ = support_requests.admin_list(
                s, statuses=("open", "in_progress", "waiting_on_customer"),
                categories=("account_closure", "billing_after_closure"), limit=MAX_LIMIT)
            return items, cursor, requests
        items, cursor, requests = read(work)
        return json_response({"items": items, "next_cursor": None if cursor is None else str(cursor),
                              "unresolved_closure_support_requests": requests})

    # --- finance, anomalies and the spending hold ----------------------------------------------------------

    def serving_controls(request):
        """The serving application's own spending controls, from the loopback ops API with the owner's ops token
        (kalillac_admin.spending.serving_evidence). Fetched before any database work; every failure is a reason
        code and makes the protection "unknown", never "enabled"."""
        if settings.ops_url is None:
            return unverified("ops_not_configured")
        tokens = request.headers.getlist(OPS_TOKEN_HEADER)
        if not tokens:
            return unverified("ops_token_not_supplied")
        if len(tokens) != 1 or not _OPS_TOKEN.fullmatch(tokens[0]):
            return unverified("ops_token_invalid")
        try:
            status, document = ops_fetch(f"{settings.ops_url}/ops/v1/spending", tokens[0])
        except Exception:
            return unverified("ops_unreachable")
        if status == 401:
            return unverified("ops_token_refused")
        if status != 200 or not isinstance(document, dict):
            return unverified("ops_unavailable")
        return serving_evidence(document, clock())

    def finance_section(session, now, serving):
        from kalillac_db.repositories import finance_admin, finance_spending_hold
        limits, state = financial_limits()

        def optional(name, *args, **kwargs):
            function = getattr(finance_admin, name, None)
            if function is None:
                raise NotConfigured("not_available")
            return function(session, now, *args, **kwargs)
        summary = section(session, lambda: finance_admin.summary(session, now, limits))
        hold = section(session, lambda: finance_spending_hold.status(session))
        return {"configuration": state,
                "summary": summary,
                "account_exposure": section(session, lambda: optional("account_exposure", limit=20)),
                "spending_hold": hold,
                "spending_control": spending_control(hold, serving, summary.get("outstanding"), state)}

    def snapshot_read(work):
        """work(session) in the finance ledger's own REPEATABLE READ, READ ONLY snapshot."""
        def run(session):
            from kalillac_db.repositories import finance_admin
            finance_admin.read_snapshot(session)
            return work(session)
        return read(run, snapshot=False)

    @app.get(PREFIX + "/finance")
    def finance(request: Request):
        _params(request, set())
        now = clock()
        serving = serving_controls(request)
        return json_response({"generated_at": now, **snapshot_read(lambda s: finance_section(s, now, serving))})

    @app.get(PREFIX + "/revenue")
    def revenue(request: Request):
        _params(request, set())
        now = clock()

        def work(session):
            from kalillac_db.repositories import finance_admin
            subscriptions = queries.subscription_summary(session, now)
            limits, _ = financial_limits()
            summary = section(session, lambda: finance_admin.summary(session, now, limits))
            return business.estimate(subscriptions["by_status"], subscriptions["cancel_scheduled"], summary,
                                     settings.plan_price_cents, now)
        return json_response({"generated_at": now, **snapshot_read(work)})

    # --- monitoring, through the ops API -----------------------------------------------------------------

    @app.get(PREFIX + "/operations/{name}")
    def operations(name: str, request: Request):
        _params(request, set())
        if name not in OPS_DOCUMENTS:
            raise ApiError(404, "not_found")
        if settings.ops_url is None:
            raise ApiError(503, "ops_not_configured")
        tokens = request.headers.getlist(OPS_TOKEN_HEADER)
        if len(tokens) != 1 or not _OPS_TOKEN.fullmatch(tokens[0]):
            raise ApiError(400, "ops_token_required")
        try:
            status, document = ops_fetch(f"{settings.ops_url}/ops/v1/{name}", tokens[0])
        except Exception:
            raise ApiError(503, "ops_unreachable") from None
        if status == 401:
            raise ApiError(502, "ops_token_refused")
        if status != 200 or not isinstance(document, dict):
            raise ApiError(502, "ops_unavailable")
        return json_response({"source": "ops", "document": document})

    @app.get(PREFIX + "/anomalies")
    def anomalies(request: Request):
        params = _params(request, {"past_due_days", "case_days", "support_days", "checkout_hours"})
        thresholds = {"past_due_days": _int(params, "past_due_days", 7, 1, 365),
                      "case_days": _int(params, "case_days", 7, 1, 365),
                      "support_days": _int(params, "support_days", 3, 1, 365),
                      "checkout_hours": _int(params, "checkout_hours", 24, 1, 720)}
        now = clock()
        sources = {}
        items = read(lambda s: queries.billing_anomalies(s, now, **thresholds))
        sources["billing"] = "ok"

        def finance_items(session):
            from kalillac_db.repositories import finance_admin
            function = getattr(finance_admin, "anomalies", None)
            if function is None:
                raise NotConfigured("not_available")
            limits, _ = financial_limits()
            return function(session, now, limits)
        try:
            found = snapshot_read(lambda s: section(s, lambda: finance_items(s)))
        except ApiError as error:
            found = {"unavailable": error.code}
        if isinstance(found, dict) and "unavailable" in found:
            sources["finance"] = found["unavailable"]
        else:
            sources["finance"] = "ok"
            for item in found:
                if isinstance(item, dict):
                    severity = item.get("severity")
                    items.append({**item, "source": "finance",
                                  "severity": severity if severity in queries.SEVERITIES else "info"})
        order = {severity: n for n, severity in enumerate(queries.SEVERITIES)}
        items.sort(key=lambda i: (order[i["severity"]], i["source"], str(i.get("kind"))))
        counts = {severity: sum(1 for i in items if i["severity"] == severity) for severity in queries.SEVERITIES}
        return json_response({"generated_at": now, "thresholds": thresholds, "sources": sources, "counts": counts,
                              "items": items})

    @app.get(PREFIX + "/spending-hold")
    def spending_hold(request: Request):
        _params(request, set())
        serving = serving_controls(request)

        def work(session):
            from kalillac_db.repositories import finance_spending_hold
            hold = section(session, lambda: finance_spending_hold.status(session, include_revision=True))
            pending = section(session, lambda: outstanding_reservations(session))
            return {**hold, "control": spending_control(hold, serving, pending, financial_limits()[1])}
        return json_response(read(work))

    def hold_route(paused):
        async def change(request: Request):
            body = await _body(request, ("expected_revision",))
            revision = body["expected_revision"]
            if type(revision) is not int or not 0 <= revision < 2 ** 63:
                raise ApiError(422, "invalid_hold_revision")
            action = "spending_pause" if paused else "spending_resume"

            def work():
                return auditor.local(
                    operation_id=body["operation_id"], action=action, target_kind="spending_hold", target_id=None,
                    detail=str(revision), completed=frozenset({"paused", "resumed", "unchanged"}),
                    work=lambda session: set_spending_hold(session, paused, revision, clock()),
                )
            return json_response((await run_in_threadpool(run_action, work)).as_json())
        return change

    app.post(PREFIX + "/spending-hold/pause")(hold_route(True))
    app.post(PREFIX + "/spending-hold/resume")(hold_route(False))

    # --- billing cases ---------------------------------------------------------------------------------

    @app.get(PREFIX + "/billing-cases")
    def cases(request: Request):
        params = _params(request, {"status", "limit", "cursor"})
        statuses = _choices(params, "status", (*billing_cases.REVIEW_STATUSES, "all"))
        if statuses == ["all"]:
            statuses = list(billing_cases.REVIEW_STATUSES)
        elif statuses is not None and "all" in statuses:
            raise ApiError(422, "invalid_status")
        limit, after = _limit(params), _decode_cursor(params, naive())
        items, cursor = read(lambda s: billing_cases.list_cases(s, statuses=statuses, after=after, limit=limit))
        return json_response({"items": items, "next_cursor": _encode_cursor(cursor)})

    @app.get(PREFIX + "/billing-cases/{case_id}")
    def case(case_id: str, request: Request):
        _params(request, set())
        case_id = _uuid(case_id)
        found = read(lambda s: billing_cases.show(s, case_id))
        if found is None:
            raise ApiError(404, "not_found")
        return json_response(found)

    def case_route(command):
        async def change(case_id: str, request: Request):
            case_id = _uuid(case_id)
            body = await _body(request, ())

            def apply(session):
                outcome = billing_cases.transition(session, case_id, command)
                if outcome == "not_found":
                    raise TargetNotFound()
                return outcome

            def work():
                return auditor.local(operation_id=body["operation_id"], action="billing_case_" + command,
                                     target_kind="billing_case", target_id=str(case_id), detail=None,
                                     completed=frozenset({billing_cases.TARGET[command]}), work=apply)
            return json_response((await run_in_threadpool(run_action, work)).as_json())
        return change

    for command in billing_cases.TRANSITIONS:
        app.post(PREFIX + "/billing-cases/{case_id}/" + command)(case_route(command))

    # --- support requests ------------------------------------------------------------------------------

    @app.get(PREFIX + "/support-requests")
    def support_list(request: Request):
        params = _params(request, {"status", "category", "account_id", "throttled", "limit", "cursor"})
        throttled = {None: None, "true": True, "false": False}.get(params.get("throttled"), ...)
        if throttled is ...:
            raise ApiError(422, "invalid_throttled")
        statuses = _choices(params, "status", STATUSES)
        categories = _choices(params, "category", CATEGORIES)
        account_id = None if "account_id" not in params else _uuid(params["account_id"], "invalid_account_id", 422)
        limit, before = _limit(params), _decode_cursor(params, naive())
        items, cursor = read(lambda s: support_requests.admin_list(
            s, statuses=statuses, categories=categories, account_id=account_id, throttled=throttled, before=before,
            limit=limit))
        return json_response({"items": items, "next_cursor": _encode_cursor(cursor)})

    @app.get(PREFIX + "/support-requests/{request_id}")
    def support_detail(request_id: str, request: Request):
        _params(request, set())
        request_id = _uuid(request_id)
        found = read(lambda s: support_requests.detail(s, request_id))
        if found is None:
            raise ApiError(404, "not_found")
        found["admin_actions"] = read(lambda s: admin_audit.recent(
            s, target_kind="support_request", target_id=str(request_id), limit=50))[0]
        return json_response(found)

    @app.post(PREFIX + "/support-requests/{request_id}/status")
    async def support_status(request_id: str, request: Request):
        request_id = _uuid(request_id)
        body = await _body(request, ("status",))
        if body["status"] not in STATUSES:
            raise ApiError(422, "invalid_status")

        def apply(session):
            outcome = support_requests.set_status(session, request_id, body["status"], clock())
            if outcome == "not_found":
                raise TargetNotFound()
            return outcome

        def work():
            return auditor.local(operation_id=body["operation_id"], action="support_status",
                                 target_kind="support_request", target_id=str(request_id), detail=body["status"],
                                 completed=frozenset({"updated", "unchanged"}), work=apply)
        return json_response((await run_in_threadpool(run_action, work)).as_json())

    @app.post(PREFIX + "/support-requests/{request_id}/notes")
    async def support_note(request_id: str, request: Request):
        request_id = _uuid(request_id)
        body = await _body(request, ("note",))
        note = _note_text(body["note"])
        fingerprint = base64.urlsafe_b64encode(hmac.digest(
            settings.token_sha256, body["operation_id"].bytes + body["note"].encode("utf-8"), hashlib.sha256,
        )).rstrip(b"=").decode("ascii")

        def apply(session):
            if support_requests.add_note(session, request_id, settings.actor, note, clock()) == "not_found":
                raise TargetNotFound()
            return "added"

        def work():
            # The operation-bound keyed digest verifies retries without storing the note.
            return auditor.local(operation_id=body["operation_id"], action="support_note",
                                 target_kind="support_request", target_id=str(request_id), detail=fingerprint,
                                 completed=frozenset({"added"}), work=apply)
        return json_response((await run_in_threadpool(run_action, work)).as_json())

    # --- audit -----------------------------------------------------------------------------------------

    @app.get(PREFIX + "/audit-events")
    def audit_events(request: Request):
        params = _params(request, {"target_kind", "target_id", "action", "limit", "cursor"})
        target_kind = params.get("target_kind")
        if target_kind is not None and target_kind not in TARGET_KINDS:
            raise ApiError(422, "invalid_target_kind")
        action = params.get("action")
        if action is not None and action not in AUDIT_ACTIONS:
            raise ApiError(422, "invalid_action")
        target_id = params.get("target_id")
        if target_id is not None:
            target_id = str(_uuid(target_id, "invalid_target_id", 422))
        limit, before = _limit(params), _decode_cursor(params, naive())
        items, cursor = read(lambda s: admin_audit.recent(s, target_kind=target_kind, target_id=target_id,
                                                          action=action, before=before, limit=limit))
        return json_response({"items": items, "next_cursor": _encode_cursor(cursor)})

    return AdminGuard(app, verifier=verifier, allowed_hosts=settings.allowed_hosts)
