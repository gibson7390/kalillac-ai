"""Account data keys: startup checks, the first key (ND-4), lifecycle-checked access, authenticated readback, the cache.

Rules this module keeps, each tested:

* **One path to a new wrap.** A DEK is wrapped only through a wrap ticket of this process's authority. The ticket is
  consumed before the seal and before the database is asked to store anything, and is never refunded: a refused,
  lost or repeated provisioning still counts. A key that already exists is never re-wrapped to be used.
* **The accepted transaction semantics (kalillac_keys.owned).** Every call is one owned transaction on the governed
  engine, under one absolute deadline fixed before acquisition and the caller's cancellation, both enforced at every
  command admission including the warm-up and the root COMMIT. A result is used only after COMMIT was acknowledged;
  a failure before COMMIT was admitted is a known rollback or refusal; after it, `KeyOutcomeUnknown`.
* **The database decides, on every use.** Every path to a key, the first key, an existing key, a historical version
  and the write version, starts with `ensure_account_key`, which takes the service gate, then the account row
  (shared, held until the transaction ends) and decides the account's lifecycle: not found, deletion pending,
  suspended and inactive are refused. The key row used is read in that same transaction, after that decision, so
  what is authenticated is exactly the state that was admitted (for a concurrent first key: the winner's).
* **Authenticated readback.** A key is returned only after its stored wrap authenticated under the keyring's KEK for
  exactly this deployment, account and version. A key this call created is also compared with what it wrapped.
* **The cache decides nothing.** It holds unwrapped material bound to the exact stored wrap it came from, and is
  consulted only after the database admitted the use and returned that wrap. It is evicted on a refusal, a changed
  generation, and the events the serving process performs (deletion request, sign-out, session revocation, password
  change: the router calls `evict`). Correctness never depends on it.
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
from dataclasses import dataclass

import kalillac_encryption_foundation as _foundation

from .errors import KeyOutcomeUnknown, KeyStartupRefused, KeyUnavailable, POLICY_REFUSALS
from .owned import DEFAULT_SECONDS, deadline_after, run

CACHE_ENTRIES = 512
CACHE_BYTES = 1024 * 1024
CACHE_IDLE_SECONDS = 600.0
_ENTRY_BYTES = 512                         # a conservative charge per cached key object
STARTUP_SECONDS = 20.0
ENSURE_OUTCOMES = frozenset({"provisioned", "exists", "no_key", "kek_not_active", "invalid"}) | POLICY_REFUSALS

_ENSURE = ("SELECT outcome, dek_version, key_state_generation"
           " FROM kalillac.ensure_account_key(:u, :k, :e, :n, :w)")
_STATE = "SELECT write_dek_version, key_state_generation FROM kalillac.account_key_state WHERE user_id = :u"
_KEY = ("SELECT state, kek_version, wrap_epoch, wrap_nonce, wrapped_dek FROM kalillac.account_data_keys"
        " WHERE user_id = :u AND dek_version = :v")


@dataclass(frozen=True)
class KeyState:
    """An account's key state as the database held it when its use was admitted: never an authority by itself."""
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
    """The process's account-key service. Built once at startup; never built or activated from a request.

    `engine` is a governed engine logged in as `login`, the runtime role (kalillac_db.governed.create_owned_engine)."""

    def __init__(self, keyring, process, engine, *, login: str, clock=time.monotonic, random=os.urandom,
                 timeout: float = DEFAULT_SECONDS) -> None:
        self._keyring = keyring
        self._process = process
        self._engine = engine
        self._login = login
        self._clock = clock
        self._random = random
        self._timeout = float(timeout)
        self._cache = _Cache(clock)

    def __repr__(self) -> str:
        return "AccountKeys()"

    # -- transactions ------------------------------------------------------------------------------------------------
    def _run(self, work, *, deadline=None, cancelled=None, read_only=False):
        """work(session) in one owned transaction under one absolute deadline (fixed here, before acquisition, unless
        the caller fixed it earlier)."""
        if deadline is None:
            deadline = deadline_after(self._timeout, self._clock)
        return run(self._engine, work, deadline=deadline, cancelled=cancelled, read_only=read_only, clock=self._clock)

    # -- startup (specification 4.2; fatal on any failure) -------------------------------------------------------------
    def startup_checks(self, *, deadline=None) -> None:
        """Checks 4 to 7 and 9 against the database, the catalog and the foundation; 1 to 3 were made when the
        keyring was parsed. Check 8 (the activation receipt) belongs to the activation stage: no content-encryption
        activation exists yet, so there is nothing for a receipt to agree with. Also: the session is the runtime
        login, the S4 catalog and effective rights are exactly the reviewed ones (kalillac_keys.schema), and the
        service gate answers for this login."""
        from sqlalchemy import text
        from .schema import verify_key_schema
        try:
            _foundation.self_test()                 # 9: RFC and golden known-answer vectors, on this exact image
        except Exception:
            raise KeyStartupRefused("known_answer_failed") from None

        def checks(session):
            verify_key_schema(session, gated_executor=True, login=self._login)
            deployment = session.execute(text(
                "SELECT deployment_id FROM kalillac.content_deployment WHERE singleton")).all()
            if len(deployment) != 1:
                raise KeyStartupRefused("deployment_uninitialized")
            if deployment[0][0] != self._keyring.deployment_id:                               # 4
                raise KeyStartupRefused("deployment_mismatch")
            instance = session.execute(text("SELECT database_instance_id FROM"
                                            " kalillac.account_registration_activation WHERE singleton_id = 1")).all()
            if len(instance) != 1 or instance[0][0] != self._keyring.database_instance_id:     # 5
                raise KeyStartupRefused("database_instance_mismatch")
            registered = {row[0]: (bytes(row[1]), row[2]) for row in session.execute(text(
                "SELECT kek_version, kcv, state FROM kalillac.content_key_versions")).all()}
            for version, material in self._keyring.keks.items():                              # 6
                stored = registered.get(version)
                kcv = _foundation.key_check_value(material, self._keyring.deployment_id, version)
                if stored is None or not hmac.compare_digest(stored[0], kcv):
                    raise KeyStartupRefused("kcv_mismatch")
            active = sorted(version for version, (_kcv, state) in registered.items() if state == "active")
            if active != [self._keyring.active_kek]:
                raise KeyStartupRefused("active_kek_mismatch")
            referenced = {row[0] for row in session.execute(text(
                "SELECT DISTINCT kek_version FROM kalillac.account_data_keys WHERE wrapped_dek IS NOT NULL")).all()}
            if not referenced <= set(self._keyring.keks):                                     # 7
                raise KeyStartupRefused("referenced_kek_missing")
            # The gate answers for this login (a shared row lock, released when this transaction ends).
            session.execute(text("SELECT kalillac.service_gate_shared()"))
        try:
            self._run(checks, deadline=deadline if deadline is not None else deadline_after(STARTUP_SECONDS,
                                                                                           self._clock))
        except KeyStartupRefused:
            raise
        except (KeyUnavailable, KeyOutcomeUnknown):
            raise KeyStartupRefused("key_state_unreadable") from None

    # -- the lifecycle-checked access ---------------------------------------------------------------------------------
    def _admitted(self, user_id, version_of, *, deadline, cancelled):
        """One transaction: ensure_account_key in check mode (gate, account lifecycle, key state), then the key row
        `version_of(state)` names, read after that decision. Returns (outcome, KeyState or None, row or None)."""
        from sqlalchemy import text

        def work(session):
            found = session.execute(text(_ENSURE), {"u": user_id, "k": None, "e": None, "n": None, "w": None}).all()
            if len(found) != 1 or found[0][0] not in ENSURE_OUTCOMES:
                raise KeyUnavailable("key_function_invalid")
            outcome, version, generation = found[0]
            if outcome != "exists":
                return outcome, None, None
            state = _state(user_id, version, generation)
            wanted = version_of(state)
            row = session.execute(text(_KEY), {"u": user_id, "v": wanted}).all()
            return outcome, state, (wanted, row)
        outcome, state, row = self._run(work, deadline=deadline, cancelled=cancelled)
        if outcome in POLICY_REFUSALS:
            self._cache.evict(user_id)
            raise KeyUnavailable(outcome)
        return outcome, state, row

    def state(self, user_id, *, deadline=None, cancelled=None) -> KeyState | None:
        """The account's committed key state after the lifecycle decision, or None when it has no key yet."""
        user_id = _account(user_id)
        outcome, state, _row = self._admitted(user_id, lambda s: s.write_dek_version, deadline=deadline,
                                              cancelled=cancelled)
        if outcome == "no_key":
            return None
        if outcome != "exists":
            raise KeyUnavailable("key_function_invalid")
        return state

    def read_key(self, user_id, dek_version, *, deadline=None, cancelled=None) -> bytes:
        """A readable or writable version's DEK for decryption: admitted by the lifecycle decision, authenticated, and
        never a retired one. No ticket is taken."""
        user_id = _account(user_id)
        if type(dek_version) is not int or dek_version < 1:
            raise KeyUnavailable("invalid_version")
        outcome, _state, row = self._admitted(user_id, lambda s: dek_version, deadline=deadline, cancelled=cancelled)
        if outcome == "no_key":
            raise KeyUnavailable("no_key_state")
        return self._authenticate(user_id, row, writable=False)

    def write_key(self, user_id, *, expected_generation=None, deadline=None, cancelled=None) -> tuple[KeyState, bytes]:
        """The current write version and its DEK. KeyUnavailable("no_key_state") when the account has no key (the
        caller provisions with ensure() and retries once); "stale_generation" when the caller's generation is not
        the committed one; "stale_key_state" when the named version is no longer the writable key."""
        user_id = _account(user_id)
        outcome, state, row = self._admitted(user_id, lambda s: s.write_dek_version, deadline=deadline,
                                             cancelled=cancelled)
        if outcome == "no_key":
            raise KeyUnavailable("no_key_state")
        if expected_generation is not None and expected_generation != state.key_state_generation:
            self._cache.evict(user_id)
            raise KeyUnavailable("stale_generation")
        return state, self._authenticate(user_id, row, writable=True)

    def _authenticate(self, user_id, row, *, writable: bool) -> bytes:
        """The material of the admitted row: from the cache only if bound to exactly this stored wrap, otherwise
        unwrapped and authenticated now."""
        dek_version, found = row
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
            raise KeyUnavailable("wrap_unavailable", retryable=True) from None

    # -- the first key (ND-4) ------------------------------------------------------------------------------------------
    def ensure(self, user_id, *, deadline=None, cancelled=None) -> KeyState:
        """The account's key state, giving it its first key when it has none, after the database admitted the account's
        lifecycle in every branch. Idempotent and safe to repeat after any failure: concurrent callers converge on one
        key, and an existing key is authenticated and reused, never replaced. One deadline covers the whole call."""
        return self.provision(user_id, deadline=deadline, cancelled=cancelled)[1]

    def provision(self, user_id, *, deadline=None, cancelled=None) -> tuple[str, KeyState]:
        """ensure(), also saying what happened: ("provisioned", state) when this call's key is the account's first key,
        ("exists", state) when a key already existed or a concurrent caller's won (authenticated either way)."""
        from sqlalchemy import text
        user_id = _account(user_id)
        if deadline is None:
            deadline = deadline_after(self._timeout, self._clock)
        outcome, state, row = self._admitted(user_id, lambda s: s.write_dek_version, deadline=deadline,
                                             cancelled=cancelled)
        if outcome == "exists":
            self._authenticate(user_id, row, writable=True)
            return "exists", state
        if outcome != "no_key":
            raise KeyUnavailable("key_function_invalid" if outcome not in ("kek_not_active", "invalid") else outcome)
        try:
            candidate = self._random(32)
        except Exception:
            raise KeyUnavailable("randomness_unavailable", retryable=True) from None
        if type(candidate) is not bytes or len(candidate) != 32:
            raise KeyUnavailable("randomness_unavailable", retryable=True)
        # Counted here, before the seal and before the database is asked to store it: never refunded.
        wrapped = self.wrap(user_id, 1, candidate)

        def provision(session):
            found = session.execute(text(_ENSURE), {"u": user_id, "k": wrapped.kek_version, "e": wrapped.wrap_epoch,
                                                    "n": wrapped.wrap_nonce, "w": wrapped.wrapped_dek}).all()
            if len(found) != 1 or found[0][0] not in ENSURE_OUTCOMES:
                raise KeyUnavailable("key_function_invalid")
            outcome, version, generation = found[0]
            if outcome not in ("provisioned", "exists"):
                return outcome, None, None
            # The authoritative key: this caller's, or a concurrent winner's, read after the lifecycle decision.
            return outcome, _state(user_id, version, generation), (version, session.execute(
                text(_KEY), {"u": user_id, "v": version}).all())
        outcome, state, row = self._run(provision, deadline=deadline, cancelled=cancelled)
        if outcome in POLICY_REFUSALS:
            self._cache.evict(user_id)
            raise KeyUnavailable(outcome)
        if outcome not in ("provisioned", "exists"):
            raise KeyUnavailable(outcome if outcome in ("kek_not_active", "invalid") else "key_function_invalid")
        material = self._authenticate(user_id, row, writable=True)
        if outcome == "provisioned" and not hmac.compare_digest(material, candidate):
            self._cache.evict(user_id)
            raise KeyUnavailable("readback_mismatch")
        return outcome, state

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


def _state(user_id, version, generation) -> KeyState:
    if type(version) is not int or type(generation) is not int or version < 1 or generation < 1:
        raise KeyUnavailable("key_state_invalid")
    return KeyState(user_id, version, generation)


def _account(user_id) -> uuid.UUID:
    if type(user_id) is not uuid.UUID:
        raise KeyUnavailable("invalid_account")
    return user_id
