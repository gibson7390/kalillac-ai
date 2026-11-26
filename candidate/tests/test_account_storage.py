"""Phase 4C.3 workstream A: GET /api/account/storage, the account's storage as its file quota counts it.

The quota (FileStore.put) counts what is physically in the owner's folder, expired files awaiting cleanup included,
and on POSIX reclaims abandoned partial uploads before it checks. The report is FileStore.usage, taken under the same
owner lock by the same rules, so the decisive property is agreement: remaining_bytes and files_remaining are exactly
what the next upload can still take. The page's old figure (the sum of the listed, available files) is shown to differ
where it must.

Synthetic owners and bytes only; no provider, no database except for the files-off fallback route (SQLite)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
import uuid

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kalillac_accounts.auth import RequestRejected
from kalillac_accounts.expected_account import ExpectedAccountMiddleware
from kalillac_accounts.usage import STORAGE_NOT_OFFERED, build_storage_unavailable_router
from kalillac_files import store as store_module
from kalillac_files.router import FileAccount, FileService, build_files_router, build_storage_router
from kalillac_files.store import FileStore, QuotaExceeded

NOW = datetime(2026, 11, 26, 15, 30, tzinfo=timezone.utc)
LIMIT_BYTES, LIMIT_FILES = 1000, 4                  # Small synthetic quotas, so the edges are cheap to reach.
ACCOUNTS = {"paid-a": FileAccount("owner-a", True), "paid-b": FileAccount("owner-b", True),
            "free-c": FileAccount("owner-c", False)}
FIELDS = {"status", "used_bytes", "limit_bytes", "reserved_bytes", "remaining_bytes", "files_used", "files_limit",
          "files_reserved", "files_remaining", "expired_files", "expired_bytes", "can_add"}
FILE_ID = "A" * 22


class Files:
    def __init__(self, tmp_path, tier="paid"):
        self.now = NOW
        self.store = FileStore(tmp_path / "files", max_owner_bytes=LIMIT_BYTES, max_owner_files=LIMIT_FILES,
                               retention=timedelta(days=30), clock=lambda: self.now)
        self.authentications = 0

        async def authenticate(request):
            self.authentications += 1
            cookie = request.cookies.get("session", "")
            if cookie == "changed":                         # The request expects another account (409).
                raise RequestRejected(409, "account_changed")
            return ACCOUNTS.get(cookie)
        self.service = FileService(store=self.store, authenticate=authenticate, call_model=lambda items: None,
                                   required_tier=tier)
        api = FastAPI()
        api.include_router(build_files_router(service=self.service))
        api.include_router(build_storage_router(service=self.service))
        self.client = TestClient(api)

    def put(self, owner, size, name="f.txt"):
        return self.store.put(owner, b"x" * size, name, "text/plain", "uploaded")

    def report(self, cookie="paid-a", path="/api/account/storage"):
        response = self.client.get(path, headers={"cookie": f"session={cookie}"})
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        return response.json()

    def folder(self, owner):
        return self.store._folder(owner)


@pytest.fixture
def files(tmp_path):
    f = Files(tmp_path)
    try:
        yield f
    finally:
        f.client.close()


def accepts(files, owner, size):
    """Whether the quota takes one more file of `size` bytes now (stored, then removed again)."""
    try:
        record = files.put(owner, size)
    except QuotaExceeded:
        return False
    files.store.delete(owner, record.file_id)
    return True


def assert_agrees(files, owner, found):
    """remaining_* is exactly what put() still takes."""
    if found["files_remaining"] == 0:
        assert not accepts(files, owner, 1)
        return
    if found["remaining_bytes"] > 0:
        assert accepts(files, owner, found["remaining_bytes"])
    assert not accepts(files, owner, found["remaining_bytes"] + 1)


# --- the contract ------------------------------------------------------------------------------------------------

def test_an_account_without_files_has_its_whole_quota_and_nothing_is_created(files):
    found = files.report()
    assert found == {"status": "active", "used_bytes": 0, "limit_bytes": LIMIT_BYTES, "reserved_bytes": 0,
                     "remaining_bytes": LIMIT_BYTES, "files_used": 0, "files_limit": LIMIT_FILES,
                     "files_reserved": 0, "files_remaining": LIMIT_FILES, "expired_files": 0, "expired_bytes": 0,
                     "can_add": True}
    assert not files.folder("owner-a").exists()              # Read-only: no owner folder is made.


def test_stored_files_are_counted_as_the_quota_counts_them(files):
    files.put("owner-a", 300)
    files.put("owner-a", 200)
    found = files.report()
    assert (found["used_bytes"], found["files_used"], found["remaining_bytes"], found["files_remaining"]) == \
        (500, 2, 500, 2)
    assert set(found) == FIELDS
    assert_agrees(files, "owner-a", found)
    files.put("owner-a", 500)
    found = files.report()
    assert (found["used_bytes"], found["remaining_bytes"], found["files_remaining"]) == (1000, 0, 1)
    assert_agrees(files, "owner-a", found)


def test_the_file_count_quota_is_reported_and_agrees(files):
    for _ in range(LIMIT_FILES):
        files.put("owner-a", 10)
    found = files.report()
    assert (found["files_used"], found["files_remaining"], found["remaining_bytes"]) == (4, 0, 960)
    with pytest.raises(QuotaExceeded) as full:
        files.put("owner-a", 1)
    assert full.value.code == "file_count_quota_exceeded"
    assert_agrees(files, "owner-a", found)


def test_expired_files_awaiting_cleanup_still_count_and_are_named(files):
    """The page's old figure summed the available files it lists: it missed what the quota still counts."""
    files.put("owner-a", 400)
    files.now += timedelta(days=20)
    files.put("owner-a", 100)
    files.now += timedelta(days=15)                          # The first file has expired; cleanup has not run.
    listed = files.client.get("/api/files", headers={"cookie": "session=paid-a"}).json()["files"]
    available = sum(item["size"] for item in listed if item["available"])
    assert available == 100
    found = files.report()
    assert (found["used_bytes"], found["files_used"], found["expired_files"], found["expired_bytes"]) == \
        (500, 2, 1, 400)
    assert found["remaining_bytes"] == 500
    assert_agrees(files, "owner-a", found)
    files.store.purge()                                      # Once cleanup has removed it, it no longer counts.
    found = files.report()
    assert (found["used_bytes"], found["files_used"], found["expired_files"], found["expired_bytes"]) == (100, 1, 0, 0)


@pytest.mark.skipif(not store_module._FLOCK, reason="POSIX flock: uploads serialized across processes")
def test_abandoned_partial_uploads_are_neither_used_nor_reserved_where_uploads_reclaim_them(files):
    files.put("owner-a", 300)
    folder = files.folder("owner-a")
    (folder / (FILE_ID + ".bin")).write_bytes(b"y" * 250)              # Data whose record was never written.
    (folder / ("B" * 22 + ".bin.0123456789ab.tmp")).write_bytes(b"z" * 100)   # An interrupted temporary.
    found = files.report()
    assert (found["used_bytes"], found["files_used"], found["reserved_bytes"], found["files_reserved"]) == \
        (300, 1, 0, 0)
    assert (folder / (FILE_ID + ".bin")).exists()             # Read-only: the report reclaims nothing...
    assert_agrees(files, "owner-a", found)                    # ...but the next upload does, as reported.


def test_without_cross_process_locking_uncommitted_uploads_are_reserved_not_used(files, monkeypatch):
    """Without flock the quota counts what it cannot prove abandoned (an upload may still run in another process):
    reported as reserved, never also as used, and remaining agrees with put()."""
    monkeypatch.setattr(store_module, "_FLOCK", False)
    files.put("owner-a", 300)
    folder = files.folder("owner-a")
    (folder / (FILE_ID + ".bin")).write_bytes(b"y" * 250)
    (folder / ("B" * 22 + ".bin.0123456789ab.tmp")).write_bytes(b"z" * 100)
    found = files.report()
    assert (found["used_bytes"], found["files_used"], found["reserved_bytes"], found["files_reserved"]) == \
        (300, 1, 350, 2)
    assert (found["remaining_bytes"], found["files_remaining"]) == (350, 1)
    assert_agrees(files, "owner-a", found)


def test_a_record_that_cannot_be_read_still_counts_as_the_quota_counts_it(files):
    files.put("owner-a", 100)
    folder = files.folder("owner-a")
    (folder / (FILE_ID + ".bin")).write_bytes(b"y" * 50)
    (folder / (FILE_ID + ".json")).write_text("{not a record", encoding="utf-8")
    found = files.report()
    assert (found["used_bytes"], found["files_used"], found["expired_files"]) == (150, 2, 0)
    assert_agrees(files, "owner-a", found)


# --- access ------------------------------------------------------------------------------------------------------

def test_each_account_sees_only_its_own_storage(files):
    files.put("owner-a", 300)
    files.put("owner-b", 700)
    files.put("owner-b", 100)
    assert files.report("paid-a")["used_bytes"] == 300
    assert (files.report("paid-b")["used_bytes"], files.report("paid-b")["files_used"]) == (800, 2)
    # Nothing in the request can name another owner.
    response = files.client.get("/api/account/storage?owner=owner-b", headers={"cookie": "session=paid-a"})
    assert (response.status_code, response.json()) == (400, {"error": "query_not_allowed"})


def test_signed_out_and_another_expected_account_are_refused_before_anything_is_read(files, monkeypatch):
    measured = []
    original = files.store.usage
    monkeypatch.setattr(files.store, "usage", lambda owner: measured.append(owner) or original(owner))
    response = files.client.get("/api/account/storage", headers={"cookie": "session=nobody"})
    assert (response.status_code, response.json()) == (401, {"error": "not_authenticated"})
    response = files.client.get("/api/account/storage")
    assert response.status_code == 401
    response = files.client.get("/api/account/storage", headers={"cookie": "session=changed"})
    assert (response.status_code, response.json()) == (409, {"error": "account_changed"})
    assert measured == []
    files.report()
    assert measured == ["owner-a"]


def test_a_free_account_where_files_need_premium_still_sees_what_it_stores(tmp_path):
    files = Files(tmp_path, tier="paid")
    try:
        files.put("owner-c", 200)                              # Stored while it was Premium.
        found = files.report("free-c")
        assert (found["used_bytes"], found["can_add"]) == (200, False)
    finally:
        files.client.close()
    files = Files(tmp_path / "any", tier="any")
    try:
        assert files.report("free-c")["can_add"] is True
    finally:
        files.client.close()


def test_a_store_that_cannot_be_read_is_reported_unavailable_not_empty(files, monkeypatch):
    def failing(owner):
        raise PermissionError("synthetic")
    monkeypatch.setattr(files.store, "usage", failing)
    response = files.client.get("/api/account/storage", headers={"cookie": "session=paid-a"})
    assert (response.status_code, response.json()) == (503, {"error": "storage_unavailable"})
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_only_get_reaches_the_report(files, method):
    response = files.client.request(method, "/api/account/storage", headers={"cookie": "session=paid-a"})
    assert response.status_code == 405 and files.authentications == 0


# --- a deployment without files ----------------------------------------------------------------------------------

def test_without_file_storage_the_route_says_so_with_no_figures(tmp_path):
    from test_account_allowance import COOKIE, HEADER, SETTINGS, World
    w = World(tmp_path)
    try:
        alice = w.account("alice")
        api = FastAPI()
        api.include_router(build_storage_unavailable_router(session_factory=lambda: w.factory, settings=SETTINGS,
                                                            clock=lambda: w.now))
        with TestClient(ExpectedAccountMiddleware(api), base_url="https://testserver") as client:
            cookie = {"Cookie": f"{COOKIE}={w.tokens[alice]}"}
            client.cookies.clear()
            found = client.get("/api/account/storage", headers=cookie)
            assert found.status_code == 200 and found.headers["cache-control"] == "no-store"
            assert found.json() == STORAGE_NOT_OFFERED and set(found.json()) == FIELDS
            assert found.json()["status"] == "not_offered" and found.json()["used_bytes"] is None
            client.cookies.clear()
            assert client.get("/api/account/storage").status_code == 401
            client.cookies.clear()
            refused = client.get("/api/account/storage", headers={**cookie, HEADER: str(uuid.uuid4())})
            assert (refused.status_code, refused.json()) == (409, {"error": "account_changed"})
    finally:
        w.client.close()
        w.engine.dispose()


@pytest.mark.parametrize("files_on", [False, True], ids=["files-off", "files-on"])
def test_the_application_mounts_exactly_one_storage_route(tmp_path, files_on):
    """Files on: the files package's report; files off (accounts on): the explicit not-offered answer."""
    import subprocess
    import sys
    if files_on:
        for name in ("typst", "docx", "pptx", "openpyxl"):
            pytest.importorskip(name)
    candidate = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # Told apart by behaviour (the application nests its routers): the files package refuses a query string before
    # anything else (400 query_not_allowed); the files-off answer authenticates first (401 without a session).
    script = ("import sys;sys.path.insert(0,'tests');"
              "from registration_startup_test_support import install_unactivated_schema;install_unactivated_schema();"
              "import app_fastapi_candidate as a;from fastapi.testclient import TestClient;"
              "c=TestClient(a.api, base_url='https://testserver');r=c.get('/api/account/storage?probe=1');"
              "print(r.status_code, r.json()['error'])")
    env = {k: v for k, v in os.environ.items() if not k.startswith("KALILLAC_")}
    env.update({"GROQ_API_KEY": "test-not-real", "KALILLAC_SITE_ORIGIN": "https://kalillac.ai",
                "KALILLAC_DB_ENABLED": "true", "KALILLAC_ACCOUNTS_ENABLED": "true",
                "KALILLAC_DATABASE_URL": "postgresql+psycopg://user:pw@unreachable.invalid/kalillac"})
    if files_on:
        env.update({"KALILLAC_FILES_ENABLED": "true", "KALILLAC_FILES_ROOT": str(tmp_path / "files")})
    result = subprocess.run([sys.executable, "-c", script], cwd=candidate, env=env, capture_output=True, text=True,
                            timeout=120)
    assert result.returncode == 0, result.stderr
    expected = "400 query_not_allowed" if files_on else "401 not_authenticated"
    assert result.stdout.strip().splitlines()[-1] == expected
