"""Customer support request routes (default off: KALILLAC_SUPPORT_ENABLED).

    POST /api/support/requests   a signed-in customer (account-linked, by the account cookie exactly as the
                                 account and billing routes resolve it) or a signed-out one (contact_email
                                 required: for example billing help after the account was closed)
    GET  /api/support/requests   the signed-in customer's own requests: category, status, subject, times.
                                 Never an internal note, never another account's request.

POST is in the unsafe-request inventory (kalillac_accounts.request_guard), so its query and Origin are checked
before this code runs. The body is JSON, at most MAX_BODY_BYTES, with exactly the keys category, subject and
message, plus contact_email (required when signed out, optional when signed in). The answer to an accepted
request is the same 202 whether or not the contact email belongs to an account: the signed-out path never
looks the address up. Limits: per client and per contact email (signed out), per client and per account
(signed in); see kalillac_support.rate_limit.

Nothing is logged but a fixed marker; never the subject, the message or the address.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import unicodedata

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from kalillac_accounts.auth import RequestRejected
from kalillac_accounts.rate_limit import client_identifier
from kalillac_accounts.router import load_account_settings, normalize_email
from kalillac_accounts.tokens import hash_session_token
from kalillac_db.engine import get_session_factory
from kalillac_db.models.support_request import BODY_MAX, CATEGORIES, SUBJECT_MAX
from kalillac_db.repositories import support_requests

from .rate_limit import SupportRateLimiter

PATH = "/api/support/requests"
MAX_BODY_BYTES = 32 * 1024
REQUIRED_FIELDS = frozenset({"category", "subject", "message"})
OPTIONAL_FIELDS = frozenset({"contact_email"})
LIST_LIMIT = 50
ENABLE_ENV = "KALILLAC_SUPPORT_ENABLED"


def support_enabled(environ) -> bool:
    return environ.get(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def utc_now():
    return datetime.now(timezone.utc)


def _response(status, content):
    return JSONResponse(content, status_code=status, headers={"Cache-Control": "no-store"})


def _error(status, code):
    return _response(status, {"error": code})


class _Invalid(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


async def _read_json(request):
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise _Invalid(415, "json_required")
    length = request.headers.get("content-length")
    if length is not None:
        if not length.isascii() or not length.isdigit():
            raise _Invalid(400, "invalid_body")
        trimmed = length.lstrip("0") or "0"
        if len(trimmed) > 6 or int(trimmed) > MAX_BODY_BYTES:
            raise _Invalid(413, "body_too_large")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > MAX_BODY_BYTES:
            raise _Invalid(413, "body_too_large")
        raw.extend(chunk)
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeDecodeError, RecursionError):
        raise _Invalid(400, "invalid_json") from None
    if not isinstance(body, dict) or not REQUIRED_FIELDS <= set(body) <= REQUIRED_FIELDS | OPTIONAL_FIELDS:
        raise _Invalid(400, "invalid_body")
    return body


def _text(value, maximum, *, multiline, code):
    """Trimmed, nonempty, at most `maximum` characters, valid UTF-8, no control or format characters
    (a newline and a tab are allowed in a multi-line field)."""
    if not isinstance(value, str):
        raise _Invalid(422, code)
    value = value.strip()
    if not 1 <= len(value) <= maximum:
        raise _Invalid(422, code)
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:               # A lone surrogate from a JSON escape.
        raise _Invalid(422, code) from None
    allowed = {"\n", "\r", "\t"} if multiline else set()
    for char in value:
        if char in allowed:
            continue
        if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co", "Cn") or char in "  ":
            raise _Invalid(422, code)
    return value.replace("\r\n", "\n").replace("\r", "\n") if multiline else value


def validate(body, *, signed_in):
    """(category, subject, message, contact_email or None), or _Invalid."""
    category = body["category"]
    if not isinstance(category, str) or category not in CATEGORIES:
        raise _Invalid(422, "invalid_category")
    subject = _text(body["subject"], SUBJECT_MAX, multiline=False, code="invalid_subject")
    message = _text(body["message"], BODY_MAX, multiline=True, code="invalid_message")
    contact = body.get("contact_email")
    if contact is None:
        if not signed_in:
            raise _Invalid(422, "contact_email_required")
    else:
        contact = normalize_email(contact)
        if contact is None:
            raise _Invalid(422, "invalid_email")
    return category, subject, message, contact


def build_support_router(*, settings=None, session_factory=get_session_factory, v1_security=None, limiter=None,
                         clock=utc_now):
    """session_factory: a provider of the runtime sessionmaker (as for every account router). v1_security
    (V1 account security on): the signed-in account comes from V1-01's authorized read of the cookie's
    original session, never the legacy lookup."""
    settings = settings or load_account_settings()
    limiter = limiter if limiter is not None else SupportRateLimiter()
    router = APIRouter()

    def factory():
        resolved = session_factory()
        if resolved is None:
            raise RuntimeError("Kalillac database support is disabled.")
        return resolved

    def client(request):
        return client_identifier(request.client.host if request.client else None, request.headers,
                                 settings.trust_cloudflare_client_ip)

    async def signed_in_account(request):
        """The signed-in account id; None when there is no valid session; raises RequestRejected for any
        other refusal (an expected-account mismatch, or 503 when authorization cannot be established)."""
        token = request.cookies.get(settings.cookie_name)
        if not token:
            return None
        token_hash = hash_session_token(token)
        if v1_security is not None:
            from kalillac_accounts.v1_security import V1SecurityUnavailable
            try:
                return await v1_security.read_async(token_hash, lambda session, account: account.id)
            except RequestRejected as rejected:
                if rejected.status == 401:
                    return None
                raise
            except V1SecurityUnavailable:
                raise RequestRejected(503, "account_unavailable") from None

        def run():
            from kalillac_accounts.expected_account import refuse_unexpected_account
            from kalillac_db.repositories.accounts import get_signed_in_user
            with factory()() as session, session.begin():
                user = get_signed_in_user(session, token_hash, clock())
                if user is None:
                    return None
                refuse_unexpected_account(user.id)
                return user.id
        return await run_in_threadpool(run)

    @router.post(PATH)
    async def create_request(request: Request):
        try:
            body = await _read_json(request)
            account_id = await signed_in_account(request)
            category, subject, message, contact = validate(body, signed_in=account_id is not None)
        except _Invalid as invalid:
            return _error(invalid.status, invalid.code)
        except RequestRejected as rejected:
            return _error(rejected.status, rejected.code)
        except Exception:
            print("SUPPORT_REQUEST_FAILED")
            return _error(503, "support_unavailable")

        if account_id is None:
            decision = limiter.signed_out(client(request), contact)
        else:
            decision = limiter.signed_in(client(request), account_id)
        if not decision.allowed:
            response = _error(429, "too_many_requests")
            response.headers["Retry-After"] = str(decision.retry_after_seconds)
            return response

        def store():
            with factory()() as session, session.begin():
                return support_requests.create(session, user_id=account_id, contact_email=contact,
                                               category=category, subject=subject, body=message, now=clock(),
                                               throttled=decision.throttled)
        try:
            await run_in_threadpool(store)
        except Exception:
            print("SUPPORT_REQUEST_FAILED")
            return _error(503, "support_unavailable")
        return _response(202, {"received": True})

    @router.get(PATH)
    async def list_requests(request: Request):
        try:
            account_id = await signed_in_account(request)
        except RequestRejected as rejected:
            return _error(rejected.status, rejected.code)
        except Exception:
            print("SUPPORT_LIST_FAILED")
            return _error(503, "support_unavailable")
        if account_id is None:
            return _error(401, "not_authenticated")

        def read():
            with factory()() as session, session.begin():
                return support_requests.list_own(session, account_id, LIST_LIMIT)
        try:
            items = await run_in_threadpool(read)
        except Exception:
            print("SUPPORT_LIST_FAILED")
            return _error(503, "support_unavailable")
        return _response(200, {"requests": items})

    return router
