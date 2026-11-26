"""Account personalization (Phase 4C.2): the signed-in account's display name, read, assigned and changed.

Authorization. The account is always the one the request's own session belongs to; no account id is ever taken
from a request. Each operation runs in one transaction that first authorizes that session and then reads or
writes the profile of exactly that account:
  * V1 account-security mode: V1-01's original-session authorization (resolve the session's exact binding,
    then authorize it, which locks the account row and refuses an ended, revoked, expired, quarantined,
    unverified or inactive account), as Spaces does for its writes. Reads that change nothing use the V1
    authorized read itself.
  * Legacy mode: the signed-in-user lookup (a live, unrevoked, unexpired session of an active account), with the
    account row locked before a write.
A session that ends while a request is in flight therefore cannot change, or be shown, a profile afterwards: the
write commits only under a live authorization, and the account lock serializes it against sign-out-everywhere,
password changes and deletion requests.

Saves and suggestions are limited per account (ProfileLimiter), in this process, like the sign-in limiter
(the application runs one worker). Saving the name an account already has writes nothing.

Privacy. Nothing here logs a name, an email or an account id: a failure prints one fixed line. The profile is
never read by the chat pipeline and never sent to an AI or search provider.
"""
from __future__ import annotations

from collections import OrderedDict, deque
from datetime import datetime, timezone
import threading
import time
from typing import Any, Callable

from sqlalchemy import text

from .auth import RequestRejected, authorize_original_identity, resolve_original_identity
from .expected_account import refuse_unexpected_account
from .profile_names import generate_display_name

UNAVAILABLE_LINE = "ACCOUNT_PROFILE_UNAVAILABLE"


class ProfileUnavailable(RuntimeError):
    """The database or the authorization could not answer. Carries no detail."""


class ProfileBusy(RuntimeError):
    """Too many saves or suggestions for this account just now."""

    def __init__(self, retry_after: int):
        super().__init__("busy")
        self.retry_after = retry_after


class ProfileLimiter:
    """At most `limits[kind]` operations of each kind per account in any `window` seconds. Memory is bounded:
    accounts idle for a whole window are forgotten first, then the least recently seen."""

    def __init__(self, limits: dict[str, int] | None = None, window: float = 600.0, max_accounts: int = 10_000,
                 clock: Callable[[], float] = time.monotonic):
        self.limits = dict(limits or {"save": 10, "suggest": 60, "preferences": 30})
        self.window = window
        self.max_accounts = max_accounts
        self.clock = clock
        self._seen: OrderedDict[tuple[str, Any], deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def admit(self, kind: str, account: Any) -> None:
        """Counts one operation, or raises ProfileBusy with the seconds until one is allowed again."""
        now = self.clock()
        with self._lock:
            key = (kind, account)
            times = self._seen.pop(key, None) or deque()
            while times and times[0] <= now - self.window:
                times.popleft()
            if len(times) >= self.limits[kind]:
                self._seen[key] = times
                raise ProfileBusy(max(1, int(times[0] + self.window - now) + 1))
            times.append(now)
            self._seen[key] = times
            if len(self._seen) > self.max_accounts:
                for stale in [k for k, v in self._seen.items() if not v or v[-1] <= now - self.window]:
                    del self._seen[stale]
                while len(self._seen) > self.max_accounts:
                    self._seen.popitem(last=False)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ProfileAccess:
    """The profile operations of one application. session_factory returns the sessionmaker; v1_security is set
    in V1 account-security mode (then PostgreSQL is required, as for every V1 route)."""

    def __init__(self, session_factory, v1_security=None, limiter: ProfileLimiter | None = None,
                 clock: Callable[[], datetime] = _now, generate: Callable[..., str] = generate_display_name):
        self.session_factory = session_factory
        self.v1_security = v1_security
        self.limiter = limiter if limiter is not None else ProfileLimiter()
        self.clock = clock
        self.generate = generate

    # --- transactions -----------------------------------------------------------------------------------------

    def _authorized(self, token_hash: str, work: Callable[[Any, Any], Any]) -> Any:
        """work(session, account_id) in one transaction that has just authorized the session (and locked the
        account row). Raises RequestRejected, ProfileBusy or ProfileUnavailable."""
        from kalillac_db.repositories.accounts import AccountAuthorizationUnavailable, get_signed_in_user
        from kalillac_db.repositories.billing import lock_account
        factory = self.session_factory()
        if factory is None:
            raise ProfileUnavailable()
        try:
            with factory() as session:
                with session.begin():
                    if self.v1_security is not None:
                        if session.get_bind().dialect.name != "postgresql":
                            raise ProfileUnavailable()
                        session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                        session.execute(text("SET LOCAL lock_timeout = '3s'"))
                        session.execute(text("SET LOCAL statement_timeout = '3s'"))
                        identity = resolve_original_identity(session, token_hash)
                        if identity is None:
                            raise RequestRejected(401, "not_authenticated")
                        refuse_unexpected_account(identity.user_id)
                        account_id = authorize_original_identity(session, identity).id
                    else:
                        user = get_signed_in_user(session, token_hash, self.clock())
                        if user is None:
                            raise RequestRejected(401, "not_authenticated")
                        refuse_unexpected_account(user.id)
                        account_id = user.id
                        if not lock_account(session, account_id):
                            raise RequestRejected(401, "not_authenticated")
                    return work(session, account_id)
        except (RequestRejected, ProfileBusy, ProfileUnavailable):
            raise
        except AccountAuthorizationUnavailable:
            raise ProfileUnavailable() from None
        except Exception:
            print(UNAVAILABLE_LINE)
            raise ProfileUnavailable() from None

    async def _read(self, token_hash: str, work: Callable[[Any, Any], Any]) -> Any:
        """work(session, account_id) inside an authorized read that writes nothing."""
        if self.v1_security is not None:
            from .v1_security import V1SecurityUnavailable
            try:
                return await self.v1_security.read_async(token_hash, lambda session, account: work(session, account.id))
            except RequestRejected:
                raise
            except V1SecurityUnavailable:
                raise ProfileUnavailable() from None
        from starlette.concurrency import run_in_threadpool
        return await run_in_threadpool(self._authorized, token_hash, work)

    # --- operations ---------------------------------------------------------------------------------------------

    def assign_at_sign_in(self, token_hash: str) -> None:
        """Gives the account of a session that has just been issued a generated name, if it has none yet (every
        account registered since 0028: registration itself writes identity only). Its own transaction, under the
        new session's authorization; GET /me stays a read. Never fails the sign-in: a failure prints one fixed
        line, and the account is greeted without a name until a later sign-in names it. Synchronous."""
        from kalillac_db.repositories.profiles import assign_display_name
        try:
            self._authorized(token_hash, lambda session, account_id: assign_display_name(
                session, account_id, self.generate(), self.clock()))
        except Exception:
            print(UNAVAILABLE_LINE)

    def save(self, token_hash: str, name: str) -> str:
        """Stores a validated name for the session's account and returns it. Synchronous (run in a thread)."""
        from kalillac_db.repositories.profiles import read_display_name, save_display_name

        def work(session, account_id):
            self.limiter.admit("save", account_id)
            if read_display_name(session, account_id) == name:
                return name
            return save_display_name(session, account_id, name, self.clock())
        return self._authorized(token_hash, work)

    def save_preferences(self, token_hash: str, changes: dict) -> dict:
        """Stores already-validated preference changes (Phase 4C.3: reasoning_mode, response_length) for the
        session's own account, under the same authorization as a name change, and returns all its preferences.
        Saving the values the account already has writes nothing. Synchronous (run in a thread)."""
        from kalillac_db.repositories.profiles import read_preferences, save_preferences

        def work(session, account_id):
            self.limiter.admit("preferences", account_id)
            current = read_preferences(session, account_id)
            if all(current.get(key) == value for key, value in changes.items()):
                return current
            return save_preferences(session, account_id, changes, self.clock(), self.generate())
        return self._authorized(token_hash, work)

    async def suggestion(self, token_hash: str) -> str:
        """A generated name for the session's account, different from its current one. Nothing is stored."""
        from kalillac_db.repositories.profiles import read_display_name
        # Counted after the read: the V1 read reports anything raised inside it as unavailable.
        account_id, current = await self._read(
            token_hash, lambda session, account_id: (account_id, read_display_name(session, account_id)))
        self.limiter.admit("suggest", account_id)
        return self.generate(avoid=current)
