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

A page that shows NO account (the chat of a visitor who is not signed in) may send the literal value instead:

    X-Kalillac-Account: anonymous

Any live session that request presents is then refused the same way (409 account_changed): an anonymous visitor's
message or file must not become a signed-in account's because another window signed in meanwhile. Without a
session (or with one that is not live) such a request is handled exactly as without the header. Owner-approved
2026-11-25 (Phase 4C.2 chat account binding).

A request that expects an ACCOUNT (an id, or a value that cannot be read) but presents no live session is never run
anonymously instead: the routes that would otherwise serve it anonymously (the chat) refuse it
(expects_an_account(), kalillac_accounts.paid_access.chat_account).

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


class _Anonymous:
    def __repr__(self) -> str:
        return "<anonymous expected>"


ANONYMOUS = _Anonymous()
_ANONYMOUS_VALUE = b"anonymous"
_expected: ContextVar[object] = ContextVar("kalillac_expected_account", default=None)


def expected_from_headers(raw_headers: Any) -> object:
    """None (no header), the account id as text, ANONYMOUS (exactly "anonymous"), or UNREADABLE (sent twice, or
    neither an account id nor "anonymous")."""
    values = [value for name, value in raw_headers if name.lower() == HEADER]
    if not values:
        return None
    if len(values) != 1:
        return UNREADABLE
    if values[0] == _ANONYMOUS_VALUE:
        return ANONYMOUS
    if _ACCOUNT_ID.fullmatch(values[0]) is None:
        return UNREADABLE
    return values[0].decode("ascii")


def expected_account() -> object:
    """This request's expectation (see expected_from_headers)."""
    return _expected.get()


def expects_an_account() -> bool:
    """Whether this request expects a signed-in account (an id, or a value that cannot be read): it must then never
    be served anonymously instead. False without the header and for ANONYMOUS."""
    expected = _expected.get()
    return expected is not None and expected is not ANONYMOUS


def refuse_unexpected_account(account_id: Any) -> None:
    """Raises RequestRejected(409, account_changed) when this request expects another account than account_id,
    the session's own, or expects no account at all (ANONYMOUS). Call it right after the session's account is
    resolved, before any work."""
    expected = _expected.get()
    if expected is None:
        return
    if expected is UNREADABLE or expected is ANONYMOUS or expected != str(account_id):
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
