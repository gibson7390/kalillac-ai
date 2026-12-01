"""Account data keys: startup checks, the first key (ND-4), authenticated readback and the key cache.

Rules this module keeps, each tested:

* **One path to a new wrap.** A DEK is wrapped only through a wrap ticket of this process's authority. The ticket is
  consumed before the seal and before the database is asked anything, and is never refunded: a refused, lost or
  repeated provisioning still counts.
* **Owned transactions.** Every call opens its own connection, refuses an ambient transaction, runs at Read Committed
  with bounded lock and statement time, and reports an outcome only after the server confirmed COMMIT. A failure
  before COMMIT was sent is a known rollback (`KeyUnavailable`); a failure at or after it is `KeyOutcomeUnknown`, and
  nothing is assumed. A read-only transaction ends by ROLLBACK. A failed connection is discarded, not pooled.
* **The database decides, every time.** Which version is the write version, whether a version is still readable and
  under which wrap it is stored are read from the database on every use. The cache holds unwrapped material only,
  bound to the exact stored wrap it came from; a changed, rewrapped or retired row is never served from it, so no
  result depends on the cache (it only saves an unwrap).
* **Authenticated readback.** A key is returned only after its stored wrap authenticated under the keyring's KEK for
  exactly this deployment, account and version. A key this call created is additionally compared with what it wrapped.
* **Historical reads need no ticket.** Unwrapping derives the wrap key from the epoch stored with the row.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass

import kalillac_encryption_foundation as _foundation

from .errors import KeyOutcomeUnknown, KeyStartupRefused, KeyUnavailable

CACHE_ENTRIES = 512
CACHE_BYTES = 1024 * 1024
CACHE_IDLE_SECONDS = 600.0
_ENTRY_BYTES = 512                         # a conservative charge per cached key object
LOCK_TIMEOUT = "3s"
STATEMENT_TIMEOUT = "5s"
ENSURE_REFUSALS = frozenset({"account_not_found", "deletion_pending", "kek_not_active", "invalid"})
ENSURE_OUTCOMES = frozenset({"provisioned", "exists"}) | ENSURE_REFUSALS

_ENSURE = ("SELECT outcome, dek_version, key_state_generation"
           " FROM kalillac.ensure_account_key(:u, :k, :e, :n, :w)")
_STATE = "SELECT write_dek_version, key_state_generation FROM kalillac.account_key_state WHERE user_id = :u"
_KEY = ("SELECT state, kek_version, wrap_epoch, wrap_nonce, wrapped_dek FROM kalillac.account_data_keys"
        " WHERE user_id = :u AND dek_version = :v")


@dataclass(frozen=True)
class KeyState:
    """An account's key state as the database held it when read: never an authority by itself."""
    user_id: uuid.UUID
    write_dek_version: int
    key_state_generation: int


class _Cache:
    """(account, DEK version) -> material, bound to the stored wrap it was unwrapped from. Bounded in entries, bytes
    and idle time. It is an optimization only: every lookup is given the wrap the database holds now."""

    def __init__(self, clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._entries: OrderedDict = OrderedDict()

    def get(self, key, binding):
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            material, bound, used = entry
            if bound != binding or self._clock() - used > CACHE_IDLE_SECONDS:
                del self._entries[key]
                return None
            self._entries[key] = (material, bound, self._clock())
            self._entries.move_to_end(key)
            return material

    def put(self, key, binding, material) -> None:
        with self._lock:
            self._entries[key] = (material, binding, self._clock())
            self._entries.move_to_end(key)
            while len(self._entries) > CACHE_ENTRIES or len(self._entries) * _ENTRY_BYTES > CACHE_BYTES:
                self._entries.popitem(last=False)

    def evict(self, user_id=None) -> None:
        with self._lock:
            if user_id is None:
                self._entries.clear()
            else:
                for key in [k for k in self._entries if k[0] == user_id]:
                    del self._entries[key]

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


class AccountKeys:
    """The process's account-key service. Built once at startup; never built or activated from a request."""

    def __init__(self, keyring, process, session_factory, *, clock=time.monotonic, random=os.urandom) -> None:
        self._keyring = keyring
        self._process = process
        self._factory = session_factory
        self._random = random
        self._cache = _Cache(clock)

    def __repr__(self) -> str:
        return "AccountKeys()"

    # -- transactions ------------------------------------------------------------------------------------------------
    @contextmanager
    def _owned(self, *, read_only: bool, discard: bool = False):
        from sqlalchemy import text
        session = self._factory()
        sent = False
        try:
            if session.in_transaction() or session.new or session.dirty or session.deleted:
                raise KeyUnavailable("ambient_transaction")
            session.begin()
            if session.get_bind().dialect.name != "postgresql":
                raise KeyUnavailable("unsupported_database")
            session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED" + (", READ ONLY" if read_only else "")))
            session.execute(text("SET LOCAL lock_timeout = '" + LOCK_TIMEOUT + "'"))
            session.execute(text("SET LOCAL statement_timeout = '" + STATEMENT_TIMEOUT + "'"))
            session.execute(text("SET LOCAL idle_in_transaction_session_timeout = '10s'"))
            yield session
            if read_only or discard:
                session.rollback()                  # a transaction that only read (or only probed) ends by ROLLBACK
            else:
                sent = True                         # the phase mark: from here the outcome may be unknown
                session.commit()
        except (KeyUnavailable, KeyOutcomeUnknown, KeyStartupRefused):
            self._discard(session)
            raise
        except BaseException:
            self._discard(session)
            if sent:
                raise KeyOutcomeUnknown("commit_unknown") from None
            raise KeyUnavailable("database_unavailable") from None
        finally:
            session.close()

    @staticmethod
    def _discard(session) -> None:
        # Never return a connection in an unknown protocol state to the pool.
        try:
            session.invalidate()
        except Exception:
            pass

    # -- startup (specification 4.2; fatal on any failure) -------------------------------------------------------------
    def startup_checks(self) -> None:
        """Checks 4 to 7 and 9 against the database, the catalog and the foundation; 1 to 3 were made when the
        keyring was parsed. Check 8 (the activation receipt) belongs to the activation stage: no content-encryption
        activation exists yet, so there is nothing for a receipt to agree with."""
        from sqlalchemy import text
        from .schema import verify_key_schema
        try:
            _foundation.self_test()                 # 9: RFC and golden known-answer vectors, on this exact image
        except Exception:
            raise KeyStartupRefused("known_answer_failed") from None
        try:
            with self._owned(read_only=True) as session:
                verify_key_schema(session)
                deployment = session.execute(text(
                    "SELECT deployment_id FROM kalillac.content_deployment WHERE singleton")).all()
                if len(deployment) != 1:
                    raise KeyStartupRefused("deployment_uninitialized")
                if deployment[0][0] != self._keyring.deployment_id:                           # 4
                    raise KeyStartupRefused("deployment_mismatch")
                instance = session.execute(text("SELECT database_instance_id FROM"
                                                " kalillac.account_registration_activation WHERE singleton_id = 1")).all()
                if len(instance) != 1 or instance[0][0] != self._keyring.database_instance_id:  # 5
                    raise KeyStartupRefused("database_instance_mismatch")
                registered = {row[0]: (bytes(row[1]), row[2]) for row in session.execute(text(
                    "SELECT kek_version, kcv, state FROM kalillac.content_key_versions")).all()}
                for version, material in self._keyring.keks.items():                          # 6
                    stored = registered.get(version)
                    kcv = _foundation.key_check_value(material, self._keyring.deployment_id, version)
                    if stored is None or not hmac.compare_digest(stored[0], kcv):
                        raise KeyStartupRefused("kcv_mismatch")
                active = sorted(version for version, (_kcv, state) in registered.items() if state == "active")
                if active != [self._keyring.active_kek]:
                    raise KeyStartupRefused("active_kek_mismatch")
                referenced = {row[0] for row in session.execute(text(
                    "SELECT DISTINCT kek_version FROM kalillac.account_data_keys WHERE wrapped_dek IS NOT NULL")).all()}
                if not referenced <= set(self._keyring.keks):                                 # 7
                    raise KeyStartupRefused("referenced_kek_missing")
            # The gate answers for this role: taken shared once (a row lock, so not in the read-only transaction
            # above) and released by the rollback.
            with self._owned(read_only=False, discard=True) as session:
                session.execute(text("SELECT kalillac.service_gate_shared()"))
        except KeyStartupRefused:
            raise
        except Exception:
            raise KeyStartupRefused("key_state_unreadable") from None

    # -- reads (the database decides; no ticket) -----------------------------------------------------------------------
    def state(self, user_id, *, session=None) -> KeyState | None:
        """The account's committed key state, or None when it has no key yet."""
        from sqlalchemy import text
        user_id = _account(user_id)
        if session is not None:
            found = session.execute(text(_STATE), {"u": user_id}).all()
        else:
            with self._owned(read_only=True) as own:
                found = own.execute(text(_STATE), {"u": user_id}).all()
        if not found:
            return None
        if len(found) != 1 or type(found[0][0]) is not int or type(found[0][1]) is not int:
            raise KeyUnavailable("key_state_invalid")
        return KeyState(user_id, found[0][0], found[0][1])

    def _material(self, user_id, dek_version, *, session=None, writable=False) -> bytes:
        from sqlalchemy import text
        if type(dek_version) is not int or dek_version < 1:
            raise KeyUnavailable("invalid_version")
        parameters = {"u": user_id, "v": dek_version}
        if session is not None:
            found = session.execute(text(_KEY), parameters).all()
        else:
            with self._owned(read_only=True) as own:
                found = own.execute(text(_KEY), parameters).all()
        if len(found) != 1:
            self._cache.evict(user_id)
            raise KeyUnavailable("key_missing")
        state, kek_version, epoch, nonce, wrapped = found[0]
        if state == "retired" or wrapped is None:
            self._cache.evict(user_id)
            raise KeyUnavailable("key_retired")
        if state not in ("writable", "readable") or (writable and state != "writable"):
            self._cache.evict(user_id)
            raise KeyUnavailable("stale_key_state")
        epoch, nonce, wrapped = bytes(epoch), bytes(nonce), bytes(wrapped)
        binding = hashlib.sha256(b"\x00".join((kek_version.encode(), epoch, nonce, wrapped))).digest()
        cached = self._cache.get((user_id, dek_version), binding)
        if cached is not None:
            return cached
        try:
            kek = self._keyring.kek(kek_version)
        except KeyStartupRefused:
            raise KeyUnavailable("kek_missing") from None
        try:
            material = _foundation.unwrap_dek(_foundation.WrappedDek(kek_version, epoch, nonce, wrapped), kek,
                                              self._keyring.deployment_id, user_id, dek_version)
        except _foundation.FoundationError:
            raise KeyUnavailable("key_integrity") from None
        self._cache.put((user_id, dek_version), binding, material)
        return material

    def read_key(self, user_id, dek_version, *, session=None) -> bytes:
        """A readable or writable version's DEK for decryption: authenticated, and never a retired one."""
        return self._material(_account(user_id), dek_version, session=session)

    def write_key(self, user_id, *, expected_generation=None, session=None) -> tuple[KeyState, bytes]:
        """The current write version and its DEK. KeyUnavailable("no_key_state") when the account has no key (the
        caller provisions with ensure() and retries once); "stale_generation" when the caller's generation is not
        the committed one; "stale_key_state" when the named version is no longer the writable key."""
        user_id = _account(user_id)
        state = self.state(user_id, session=session)
        if state is None:
            raise KeyUnavailable("no_key_state")
        if expected_generation is not None and expected_generation != state.key_state_generation:
            self._cache.evict(user_id)
            raise KeyUnavailable("stale_generation")
        return state, self._material(user_id, state.write_dek_version, session=session, writable=True)

    # -- new wraps: one ticket each ------------------------------------------------------------------------------------
    def wrap(self, user_id, dek_version, material):
        """The stored form of one data key for (account, version) under the keyring's active KEK and this process's
        current wrap epoch: the single place a new wrap is made. One wrap ticket is counted before the seal and
        never refunded, whatever becomes of the result (the first key, a rotation's next version, a rewrap)."""
        user_id = _account(user_id)
        try:
            if type(material) is not bytes or len(material) != 32:
                raise KeyUnavailable("invalid_key_material")
            version = self._keyring.active_kek
            ticket = self._process.wrap_ticket(self._keyring.kek(version), self._keyring.deployment_id, version)
            return ticket.wrap_dek(user_id, dek_version, material)
        except KeyUnavailable:
            raise
        except Exception:
            raise KeyUnavailable("wrap_unavailable") from None

    # -- the first key (ND-4) ------------------------------------------------------------------------------------------
    def ensure(self, user_id) -> KeyState:
        """The account's key state, giving it its first key when it has none. Idempotent and safe to repeat after any
        failure: concurrent callers converge on one key, and an existing key is verified and reused, never replaced."""
        from sqlalchemy import text
        user_id = _account(user_id)
        state, candidate = self.state(user_id), None
        if state is None:
            try:
                candidate = self._random(32)
            except Exception:
                raise KeyUnavailable("randomness_unavailable") from None
            if type(candidate) is not bytes or len(candidate) != 32:
                raise KeyUnavailable("randomness_unavailable")
            # Counted here, before the seal and before the database is asked: never refunded.
            wrapped = self.wrap(user_id, 1, candidate)
            with self._owned(read_only=False) as session:
                found = session.execute(text(_ENSURE), {"u": user_id, "k": wrapped.kek_version, "e": wrapped.wrap_epoch,
                                                        "n": wrapped.wrap_nonce, "w": wrapped.wrapped_dek}).all()
                if len(found) != 1 or found[0][0] not in ENSURE_OUTCOMES:
                    raise KeyUnavailable("key_function_invalid")
                outcome = found[0][0]
            # Confirmed COMMIT. A refusal wrote nothing.
            if outcome in ENSURE_REFUSALS:
                raise KeyUnavailable(outcome)
            if outcome != "provisioned":
                candidate = None                    # a concurrent caller's key is the authority; ours is discarded
            state = self.state(user_id)
            if state is None:
                raise KeyUnavailable("key_state_missing")
        material = self._material(user_id, state.write_dek_version, writable=True)
        if candidate is not None and not hmac.compare_digest(material, candidate):
            self._cache.evict(user_id)
            raise KeyUnavailable("readback_mismatch")
        return state

    # -- cache control -------------------------------------------------------------------------------------------------
    def evict(self, user_id=None) -> None:
        """On key-state change, account deletion, quarantine or session revocation (or everything)."""
        self._cache.evict(None if user_id is None else _account(user_id))

    def cached(self) -> int:
        return len(self._cache)


def keyring_check_values(keyring) -> dict:
    """{KEK version: its 16-byte key check value} for this keyring and deployment: what an operator registers in
    content_key_versions, and what startup compares. A check value identifies a key; it is not key material."""
    return {version: _foundation.key_check_value(material, keyring.deployment_id, version)
            for version, material in keyring.keks.items()}


def _account(user_id) -> uuid.UUID:
    if type(user_id) is not uuid.UUID:
        raise KeyUnavailable("invalid_account")
    return user_id
