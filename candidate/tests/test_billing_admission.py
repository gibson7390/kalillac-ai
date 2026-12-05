"""A4: billing exhaustion cannot block sign-in (kalillac_billing.deadlines.run_billing).

Billing's HTTP work runs on threads of its own, admitted up to BILLING_ADMISSION_SLOTS and never drawn from the
default threadpool limiter that starlette's run_in_threadpool (sign-in and every other account route) uses.
Past the slots a billing request is refused at once, without a thread and without anything sent. Here the
default threadpool is cut to a single thread: if billing used it, a billing request hanging on Stripe would
hold that thread and sign-in would wait behind it. Synthetic SQLite and a fake gateway; no network.
"""
from __future__ import annotations

import threading

import anyio
import anyio.to_thread
import pytest

import kalillac_billing.deadlines as deadlines
from kalillac_billing.gateway import BillingProviderError, BillingRequestRefused


@pytest.fixture
def release():
    gate = threading.Event()
    yield gate
    gate.set()                                     # Never leave a worker blocked.


def test_billing_admission_refuses_at_once_and_never_takes_the_shared_threadpool(monkeypatch, release):
    monkeypatch.setattr(deadlines, "_ADMISSION", threading.BoundedSemaphore(2))
    held = []

    async def main():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1     # Sign-in's whole threadpool.
        async with anyio.create_task_group() as group:
            async def hold():
                held.append(await deadlines.run_billing(lambda: release.wait(10)))

            group.start_soon(hold)
            group.start_soon(hold)
            await anyio.sleep(0.3)                                  # Both billing operations hang on "Stripe".
            ran = []
            with pytest.raises(deadlines.BillingAdmissionRefused) as refused:
                await deadlines.run_billing(lambda: ran.append(1))
            assert ran == []                                        # Never started: nothing sent.
            assert isinstance(refused.value, BillingRequestRefused) and isinstance(refused.value, BillingProviderError)
            with anyio.fail_after(5):                               # The shared threadpool still serves at once.
                assert await anyio.to_thread.run_sync(lambda: "signed in") == "signed in"
            release.set()
        assert held == [True, True]
        assert await deadlines.run_billing(lambda: "admitted again") == "admitted again"   # Slots came back.

    anyio.run(main)


def test_a_slot_is_kept_until_its_thread_has_finished(monkeypatch, release):
    # A cancelled request (a client that went away) still waits for its thread: the slots bound real threads.
    monkeypatch.setattr(deadlines, "_ADMISSION", threading.BoundedSemaphore(1))

    async def main():
        with anyio.move_on_after(0.2):
            await deadlines.run_billing(lambda: release.wait(0.6))
        assert deadlines._ADMISSION.acquire(blocking=False)
        deadlines._ADMISSION.release()

    anyio.run(main)


def test_billing_exhaustion_through_the_real_routes_does_not_block_sign_in(monkeypatch, release, tmp_path):
    fastapi = pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient

    from account_test_db import make_session_factory, make_sqlite_file_engine
    from kalillac_accounts.router import build_account_router
    from kalillac_billing.router import build_billing_router
    from kalillac_db.models import Base
    from test_billing import CONFIG, COOKIE, PASSWORD, SETTINGS, FakeGateway

    monkeypatch.setattr(deadlines, "_ADMISSION", threading.BoundedSemaphore(2))
    engine = make_sqlite_file_engine(str(tmp_path))
    Base.metadata.create_all(engine)
    db = make_session_factory(engine)
    gateway = FakeGateway(hold_create=release)
    app = fastapi.FastAPI()
    app.include_router(build_account_router(session_factory=lambda: db, settings=SETTINGS))
    app.include_router(build_billing_router(config=CONFIG, settings=SETTINGS, gateway=gateway,
                                            session_factory=lambda: db))

    async def one_thread():
        anyio.to_thread.current_default_thread_limiter().total_tokens = 1

    def call(results, method, path, **kwargs):
        results.append(client.request(method, path, **kwargs))

    try:
        with TestClient(app, base_url="https://testserver") as client:
            tokens = []
            for n in range(3):
                email = f"person{n}@example.com"
                assert client.post("/api/account/register", json={"email": email, "password": PASSWORD}).status_code == 201
                tokens.append(client.post("/api/account/login", json={"email": email, "password": PASSWORD}).cookies[COOKIE])
                client.cookies.clear()
            client.portal.call(one_thread)

            # Two Checkouts hang inside Stripe's create: billing's two admission slots are taken.
            hanging, threads = [], []
            for n in range(2):
                thread = threading.Thread(target=call, args=(hanging, "POST", "/api/account/billing/checkout"),
                                          kwargs={"headers": {"Cookie": f"{COOKIE}={tokens[n]}"}}, daemon=True)
                thread.start()
                threads.append(thread)
                for _ in range(200):
                    if len(gateway.checkout_calls) > n:
                        break
                    threading.Event().wait(0.05)
                assert len(gateway.checkout_calls) == n + 1

            # A third billing request is refused at once and sends nothing.
            third = client.post("/api/account/billing/checkout", headers={"Cookie": f"{COOKIE}={tokens[2]}"})
            assert (third.status_code, third.json()) == (503, {"error": "billing_busy"})
            assert len(gateway.checkout_calls) == 2

            # Sign-in still answers, on the single shared thread billing never took.
            signed = []
            thread = threading.Thread(target=call, args=(signed, "POST", "/api/account/login"),
                                      kwargs={"json": {"email": "person2@example.com", "password": PASSWORD}},
                                      daemon=True)
            thread.start()
            thread.join(15)
            assert signed and signed[0].status_code == 200

            release.set()
            for thread in threads:
                thread.join(15)
            assert [response.status_code for response in hanging] == [200, 200]
    finally:
        release.set()
        engine.dispose()
