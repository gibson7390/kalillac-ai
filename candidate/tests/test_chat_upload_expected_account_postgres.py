"""Phase 4C.2 chat account binding on disposable PostgreSQL 16, V1 mode: the chat's attachment upload
(POST /api/files) under a session the page does not expect stores nothing (409 account_changed, no write). The real
files and account routers behind ExpectedAccountMiddleware (test_expected_account_postgres's `pair`). Synthetic."""
# ruff: noqa: F811  (fixtures imported from other test modules are used as parameters)
from __future__ import annotations

import pytest

from kalillac_accounts.expected_account import ACCOUNT_CHANGED
from test_expected_account_postgres import HEADER, pair, snapshot  # noqa: F401
from test_v1_account_routes_postgres import writes  # noqa: F401
from test_v1_login_postgres import COOKIE, world  # noqa: F401


@pytest.mark.parametrize("expected", ["another-account", "anonymous"])
def test_a_chat_upload_for_another_or_no_account_stores_nothing(pair, expected):
    """The chat's attachment upload (POST /api/files) under a session the page does not expect."""
    w = pair
    before = snapshot(w)
    value = str(w.b) if expected == "another-account" else "anonymous"
    w.client.cookies.clear()
    response = w.client.post("/api/files", content=b"synthetic attachment",
                             headers={"Cookie": f"{COOKIE}={w.a_cookie}", HEADER: value,
                                      "Content-Type": "application/octet-stream", "X-Kalillac-Filename": "note.txt"})
    assert (response.status_code, response.json()) == (409, {"error": ACCOUNT_CHANGED})
    assert snapshot(w) == before and w.recorded() == []
