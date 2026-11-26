"""Request-local daily quotas. No provider calls, transcripts or request IDs."""
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select, text
from starlette.concurrency import run_in_threadpool
from kalillac_db.engine import get_session_factory
from kalillac_db.repositories.accounts import get_signed_in_user
from kalillac_db.repositories.entitlements import get_entitlement
from kalillac_db.repositories.quota import (
    QuotaError, QuotaBusy, QuotaIdentityInvalid, QuotaUnavailable,
    lock_account, reserve_slot, complete_slot, release_slot, record_sent_slot, matching_slot, utc,
)
from kalillac_routing.request_budget import RequestBudgetError
from .entitlements import effective_entitlement
from .router import load_account_settings
from .tokens import hash_session_token
# Shared with the anonymous allowance; re-exported for existing importers.
from .quota_runtime import QuotaAction, QuotaResponse  # noqa: F401

RESERVATION_TTL = timedelta(minutes=15)


@dataclass(frozen=True)
class Admission:
    user_id: object = None
    reservation: object = None


def _sqlstate(exc):
    """The driver's five-character SQLSTATE, or "none": never a message, SQL or parameter."""
    code = getattr(getattr(exc, "orig", None), "sqlstate", None)
    return code if type(code) is str and len(code) == 5 and code.isascii() and code.isalnum() else "none"


class QuotaAccountRefused(QuotaError):
    """V1 refused the account itself (403 account_unavailable or email_verification_required)."""

    def __init__(self, status_code, code):
        super().__init__(code)
        self.status_code, self.code = status_code, code


def _v1_identity(session, token_hash):
    """The account id V1-01 authorizes for token_hash, inside the quota's own transaction.

    authorize_original_identity locks the account row FOR UPDATE, so it is this transaction's first lock
    on that row; the quota's KEY SHARE lock that follows is weaker and never waits to upgrade (the same
    order as a Space save, A10). A live, unexpired, unrevoked original session of an active, verified,
    unquarantined account, inside its session epoch; anything else refuses the reservation."""
    from .auth import RequestRejected, authorize_original_identity, resolve_original_identity
    from kalillac_db.repositories.accounts import AccountAuthorizationUnavailable
    identity = resolve_original_identity(session, token_hash)
    if identity is None:
        raise QuotaIdentityInvalid()
    try:
        account = authorize_original_identity(session, identity)
    except RequestRejected as rejected:
        if rejected.status == 401:
            raise QuotaIdentityInvalid() from None
        raise QuotaAccountRefused(rejected.status, rejected.code) from None
    except AccountAuthorizationUnavailable:
        raise QuotaUnavailable() from None
    return account.id


class UsageQuota:
    def __init__(self, limits, session_factory=get_session_factory, settings=None, clock=None, ttl=RESERVATION_TTL,
                 v1=False):
        """v1=True (V1 account security on): a reservation is admitted only through V1-01's authorization
        of the cookie's original session, never the legacy session lookup."""
        if ttl.total_seconds() <= 0:
            raise ValueError("Reservation lifetime must be positive.")
        if type(v1) is not bool:
            raise ValueError("v1 must be a bool.")
        self.limits, self._factory = limits, session_factory
        self.settings, self._clock, self.ttl = settings or load_account_settings(), clock, ttl
        self._v1 = v1

    def new_request(self):
        return QuotaRequest(self)

    def _now(self, session):
        if self._clock is not None:
            return utc(self._clock())
        if session.get_bind().dialect.name == "postgresql":
            return utc(session.scalar(select(func.clock_timestamp())))
        return datetime.now(timezone.utc)

    def _tier_limit(self, session, user_id, now):
        """(paid, limit): the account's effective entitlement at `now` and the daily limit admission applies."""
        return self._tier_limit_for(get_entitlement(session, user_id), now)

    def _tier_limit_for(self, entitlement, now):
        """(paid, limit) for a stored entitlement (a row, a snapshot of its tier and expiry, or None), by the one rule
        admission and reporting share (effective_entitlement)."""
        access = effective_entitlement(entitlement, now)
        paid = bool(access.higher_usage_access)
        return paid, self.limits.paid_daily_chats if paid else self.limits.free_daily_chats

    def _limit(self, session, user_id, now):
        return self._tier_limit(session, user_id, now)[1]

    def allowance(self, session, user_id):
        """The account's daily response allowance as admission enforces it at this instant, for reporting
        (GET /api/account/usage). Read-only: no lock, no lease expired, nothing written. Same clock (_now: the
        database's on PostgreSQL), same day rule (the UTC day), same limit (_limit's effective entitlement) and the
        same counts as reserve_slot / ensure_capacity (allowance_snapshot), so it cannot disagree with enforcement:

            used      = settled responses + responses prepared without confirmed delivery (never refunded)
            reserved  = unexpired in-flight requests admitted today (released if they fail, are cancelled or expire)
            remaining = max(0, limit - used - reserved): admission refuses once used + reserved reaches the limit
            resets_at = the next 00:00 UTC

        Failed and cancelled requests release their lease and count nothing; their provider expense, if any, is
        accounted separately (kalillac_finance) and is not a customer allowance.

        Coherence (ACCOUNTING-CONSISTENCY-01): the entitlement the limit comes from, the counts and the day's totals
        are read in one statement (allowance_snapshot), so they describe one moment on every path, with or without
        the account lock (the legacy session path has none). A membership change committed while the report runs is
        wholly in it or wholly out of it. "usage" is that statement's daily row, for GET /api/account/usage."""
        from kalillac_db.repositories import quota as repository
        now = self._now(session)
        day = now.date()
        counted = repository.allowance_snapshot(session, user_id, day, now)
        paid, limit = self._tier_limit_for(counted.entitlement, now)
        midnight = datetime(day.year, day.month, day.day, tzinfo=timezone.utc) + timedelta(days=1)
        return {
            "day": day,
            "usage": {"successful_chats": counted.completed, "request_chars": counted.request_chars,
                      "response_chars": counted.response_chars},
            "allowance": {
                "limit": limit,
                "used": counted.charged,
                "reserved": counted.pending,
                "remaining": max(0, limit - counted.charged - counted.pending),
                "resets_at": midnight.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tier": "paid" if paid else "free",
            },
        }

    def _transaction(self, operation):
        try:
            factory = self._factory()
            if factory is None:
                raise QuotaUnavailable()
            with factory() as session, session.begin():
                if session.get_bind().dialect.name == "postgresql":
                    # Fresh snapshots after the account lock are required even
                    # if the database's default isolation is REPEATABLE READ.
                    session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                    # Per-transaction bounds, not changes to server settings.
                    session.execute(text("SET LOCAL lock_timeout = '3s'"))
                    session.execute(text("SET LOCAL statement_timeout = '3s'"))
                elif session.get_bind().dialect.name != "sqlite":
                    raise QuotaUnavailable()
                return operation(session)
        except (QuotaError, RequestBudgetError):
            raise
        except Exception as exc:
            print(f"WARN: USAGE_QUOTA_DATABASE_FAILED {type(exc).__name__} sqlstate={_sqlstate(exc)}")
            raise QuotaUnavailable() from None

    def reserve(self, token_hash, request):
        if token_hash is None:
            return Admission()  # Genuine anonymous: no DB or entitlement work.
        def operation(session):
            request.ensure_open()
            if self._v1:
                user_id = _v1_identity(session, token_hash)
            else:
                user = get_signed_in_user(session, token_hash, self._now(session))
                if user is None:
                    raise QuotaIdentityInvalid()
                user_id = user.id
            # A request naming another account than its session's (X-Kalillac-Account) reserves nothing: refused
            # here, in the same transaction, before the account lock or any slot (expected_account.py).
            from .auth import RequestRejected
            from .expected_account import refuse_unexpected_account
            try:
                refuse_unexpected_account(user_id)
            except RequestRejected as refused:
                raise QuotaAccountRefused(refused.status, refused.code) from None
            lock_account(session, user_id)
            now = self._now(session)
            limit = self._limit(session, user_id, now)
            ttl = self.ttl
            if request.budget is not None:
                ttl = max(ttl, timedelta(seconds=max(0, request.budget.deadline - time.monotonic()) + 5))
            lease = reserve_slot(session, user_id, now.date(), limit, now, ttl)
            request.ensure_open()
            return Admission(user_id, lease)
        return self._transaction(operation)

    def validate(self, admission, request):
        def operation(session):
            request.ensure_open()
            lock_account(session, admission.user_id)
            row = matching_slot(session, admission.reservation)
            if row is None or row.state != "pending" or utc(row.expires_at) <= self._now(session):
                raise QuotaUnavailable()
            request.ensure_open()
        return self._transaction(operation)

    def complete(self, admission, request):
        def operation(session):
            request.ensure_open()
            lock_account(session, admission.user_id)
            now = self._now(session)
            day = complete_slot(session, admission.reservation, now, self._limit(session, admission.user_id, now))
            request.ensure_open()
            return day
        return self._transaction(operation)

    def record_sent(self, admission):
        def operation(session):
            lock_account(session, admission.user_id)
            return record_sent_slot(session, admission.reservation)
        return self._transaction(operation)

    def release(self, admission):
        def operation(session):
            lock_account(session, admission.user_id)
            release_slot(session, admission.reservation)
        return self._transaction(operation)

    # In-transaction settlement, for a caller that delivers by committing
    # (a saved Space exchange): the charge is written in the caller's own
    # transaction, so it is durable exactly when what it pays for is. The
    # caller takes the account lock first, before its other row locks.
    def lock_for_settlement(self, session, admission):
        lock_account(session, admission.user_id)

    def settle_in_transaction(self, session, admission):
        now = self._now(session)
        complete_slot(session, admission.reservation, now, self._limit(session, admission.user_id, now))
        return record_sent_slot(session, admission.reservation)


class QuotaRequest:
    """Only existing account identity, lease, counts and cancellation state.

    A late database worker owns cleanup when the handler has already stopped.
    Cleanup is idempotent and fenced against reuse; it never invokes providers.
    """
    def __init__(self, service):
        self.service, self.admission = service, None
        self.budget, self.disconnected = None, None
        self.request_chars = 0
        self._lock = threading.Lock()
        self._closed = self._accepted = self._in_work = self._cleanup_claimed = False

    def ensure_open(self):
        if self._closed:
            raise QuotaUnavailable()
        if self.budget is not None:
            self.budget.ensure_open()

    def _run(self, operation):
        with self._lock:
            self._in_work = True
        try:
            return operation()
        finally:
            with self._lock:
                self._in_work = False
                cleanup = self._claim_cleanup()
            if cleanup:
                self.cleanup()

    def _claim_cleanup(self):
        if self._closed and not self._accepted and not self._cleanup_claimed and self.admission is not None and self.admission.reservation is not None:
            self._cleanup_claimed = True
            return True
        return False

    def is_anonymous(self, request):
        return not request.cookies.get(self.service.settings.cookie_name)

    async def resolve_request_account(self, request):
        token = request.cookies.get(self.service.settings.cookie_name)
        if not token:
            self.admission = Admission()
            return None
        digest = hash_session_token(token)
        del token
        def work():
            admission = self.service.reserve(digest, self)
            with self._lock:
                self.admission = admission
            return admission.user_id
        return await run_in_threadpool(self._run, work)

    def before_work(self):
        if self.admission is not None and self.admission.reservation is not None:
            self._run(lambda: self.service.validate(self.admission, self))

    async def complete(self):
        return await run_in_threadpool(self._run, lambda: self.service.complete(self.admission, self))

    async def record_sent(self):
        # The body is already sent. Like the original after-response meter,
        # this must not be cancelled just because the generation budget ended.
        return await run_in_threadpool(self._run, lambda: self.service.record_sent(self.admission))

    def close(self, accepted):
        with self._lock:
            self._closed, self._accepted = True, accepted
            return self._claim_cleanup() if not self._in_work else False

    def cleanup(self):
        try:
            self.service.release(self.admission)
        except Exception as exc:
            # Pending leases remain charged until lazy expiry recovery.
            # Ready/uncertain delivery stays charged, never free usage.
            print(f"WARN: USAGE_QUOTA_RELEASE_FAILED {type(exc).__name__}")
