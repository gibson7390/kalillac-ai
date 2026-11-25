"""The account a request expects (Phase 4C.2 account-request ownership).

A page that shows one account's information can ask the server to act or answer for that account only: it sends
the account id it established from GET /api/account/me in one request header,

    X-Kalillac-Account: <account id>

and the server compares it with the account of the session the request presents, at the moment it resolves that
session (inside the read or transaction it performs anyway, so no further database read). If they differ, the
request is refused before any work, with 409 {"error": "account_changed"}: nothing is read for the page and nothing
changes. The page then asks again who is signed in.

The header never grants anything. The session cookie alone authenticates; ownership checks are unchanged. A
request without the header behaves exactly as before (the chat, older pages). A header that cannot name an account
(malformed, or sent more than once) is refused the same way as a different account: the request expected something
the session is not.

ExpectedAccountMiddleware reads the raw header list once per HTTP request (never the body, the cookie or the
database) and keeps the value for that request only, in a context variable. anyio's worker threads copy the
context, so the account checks that run in a thread see it too.
"""
from __future__ import annotations

from contextvars import ContextVar
import re
from typing import Any

HEADER = b"x-kalillac-account"
ACCOUNT_CHANGED = "account_changed"
_ACCOUNT_ID = re.compile(rb"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class _Unreadable:
    def __repr__(self) -> str:
        return "<unreadable expected account>"


UNREADABLE = _Unreadable()
_expected: ContextVar[object] = ContextVar("kalillac_expected_account", default=None)


def expected_from_headers(raw_headers: Any) -> object:
    """None (no header), the account id as text, or UNREADABLE (sent twice, or not an account id)."""
    values = [value for name, value in raw_headers if name.lower() == HEADER]
    if not values:
        return None
    if len(values) != 1 or _ACCOUNT_ID.fullmatch(values[0]) is None:
        return UNREADABLE
    return values[0].decode("ascii")


def expected_account() -> object:
    """This request's expectation (see expected_from_headers)."""
    return _expected.get()


def refuse_unexpected_account(account_id: Any) -> None:
    """Raises RequestRejected(409, account_changed) when this request expects another account than account_id,
    the session's own. Call it right after the session's account is resolved, before any work."""
    expected = _expected.get()
    if expected is None:
        return
    if expected is UNREADABLE or expected != str(account_id):
        from .auth import RequestRejected
        raise RequestRejected(409, ACCOUNT_CHANGED)


class ExpectedAccountMiddleware:
    """Pure ASGI: keeps the request's expected account for the duration of that request."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        token = _expected.set(expected_from_headers(scope.get("headers", [])))
        try:
            await self.app(scope, receive, send)
        finally:
            _expected.reset(token)
