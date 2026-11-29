"""Process key epochs and the cryptographic usage-budget authority (Phase 4C.3B stage S3). DORMANT.

No application module imports this package (its isolation test asserts it). It activates nothing and persists
nothing. It is the single path through which later stages obtain keys for **new** encryption:

* EP-1 Every process draws a 16-byte epoch (``os.urandom``) when its authority is created, again in every forked
  child (``os.register_at_fork(after_in_child=...)``), and again whenever an epoch key reaches its cap.
* EP-2 Record and wrap keys for new encryption are derived with the current epoch through the accepted foundation
  (``derive_record_key`` / ``derive_wrap_key``), so the epoch reaches each KR3 header and each wrap's ``wrap_epoch``.
* EP-3 Caps: 2**32 encryptions per record epoch key (deployment x account x DEK version x epoch) and per wrap epoch
  key (deployment x KEK version x epoch). A one-time file key is used once by construction (KF2 draws a fresh
  generation for every seal); a file ticket still permits exactly one seal.
* EP-4 The usage counter lives only in this process's memory, behind one lock; it is consumed when a ticket is
  issued, before any seal, and never refunded. It is keyed by the epoch key's identity, never by a key or ticket
  object, so no cache eviction or garbage collection can reset it.
* EP-5 In a forked child every authority gets a fresh lock, a fresh epoch and empty counters; no parent lock state
  is reused. Tickets issued in the parent are refused in the child. An epoch, the process that drew it and its
  counters form one budget, published and discarded together; an epoch is used only by the process that drew it,
  and the child discards the inherited budget before anything fallible, so an interrupted reset can never make the
  parent's epoch usable again (readiness is an epoch of this process, never the process identity alone).
* EP-6 A ticket is an immutable, uncopyable, single-use permission for exactly one seal. Its key is never exposed;
  the ticket itself calls the foundation's ``seal_record`` / ``wrap_dek`` / ``seal_file``. Each request's inputs are
  frozen once, and only from exact built-in forms (``bytes``, ``bytearray``, ``uuid.UUID``, ``str``; any subclass or
  other form is refused, never converted); validation by the foundation, the counted identity and the derivation all
  use those same immutable values, so a caller's mutable buffer changing during a request cannot move a use to a key
  it was not counted for, and no value is admitted that the foundation would refuse.
* EP-7 Nothing is stored: a restart, restore or crash simply yields a new process with a new epoch. Historical
  ciphertext stays readable, because its header names its epoch (opening needs no ticket).
* EP-8 ``BudgetUnavailable`` is raised only when an epoch cannot be drawn (the RNG failed, or this process's epoch
  cannot be established because it was forked without the hook running). Every admission path (record, wrap and
  KF2 file tickets) refuses while this process has no epoch.

Process transitions. Supported: a Python-level fork (``os.fork`` and everything built on it), which runs the
registered hook, and a fresh interpreter (spawn, forkserver, exec, Windows), which imports this module anew. A fork
that bypasses Python's fork hooks (for example a native ``fork`` called through ctypes or a C extension) is not
supported: the module records the process its locks and authorities belong to, and every entry point (the process
accessor, constructing an authority, issuing any ticket, spending a ticket, the epoch diagnostic) compares it with
the current process **before** touching any inherited lock, and refuses (``process_changed`` / ``foreign_process``)
permanently in that process. Nothing is reset or created on that path.

Operation lifecycle. An operation (issuing a ticket, or sealing with one) belongs to the process it began in: the
process is taken once, at entry, and every later step is bound to it rather than to the authority's current state -
the readiness decision, any budget it draws (a draw that returns in another process publishes nothing), the
reservation, the ticket (tagged with the reservation's process, never re-tagged), spending the ticket, and returning
the sealed result. A supported fork while an operation is in progress (for example from a signal handler, or inside
the epoch source) therefore never transfers it: in the child the resumed operation is refused (``process_changed`` /
``foreign_process``) and nothing it produces is returned there, while the parent completes it normally. Stated limit:
if the fork lands after the ticket was spent and before the encryption primitive returns, the child may compute that
one encryption, but its result is discarded inside the call and never published; only results returned by the
reserving process are counted uses. Forking from code that runs inside an authority call is not a supported way to
create workers (see the S3 lifecycle contract in the stage evidence).

Not claimed: protection against hostile code in this process, uniqueness of random epochs beyond their 128-bit
collision bound, or any bound across processes other than that each process has its own epochs.
"""
from __future__ import annotations

import os
import threading
import uuid
import weakref

import kalillac_encryption_foundation as _ef
from kalillac_encryption_foundation.encoding import uuid16 as _uuid16
from kalillac_encryption_foundation.keys import check_dek_version as _check_dek_version

CAP = 2 ** 32
EPOCH_BYTES = 16
_ZERO_EPOCH = bytes(EPOCH_BYTES)

__all__ = ["CAP", "EPOCH_BYTES", "BudgetUnavailable", "TicketRefused", "EpochAuthority", "RecordTicket",
           "WrapTicket", "FileTicket", "process_authority"]


class BudgetUnavailable(Exception):
    """No epoch can be drawn (EP-8). ``code`` is a fixed, content-free identifier."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class TicketRefused(Exception):
    """A ticket cannot be used: already spent, or issued in another process."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _draw_epoch(random) -> bytes:
    value = None
    try:
        value = random(EPOCH_BYTES)
    except Exception:
        value = None
    if type(value) is not bytes or len(value) != EPOCH_BYTES:
        raise BudgetUnavailable("epoch_unavailable")
    return value


_LIVE: "weakref.WeakSet[EpochAuthority]" = weakref.WeakSet()
# The process this module's locks, process authority and authorities belong to. Only the fork hook changes it.
_STATE_PID = os.getpid()


def _require_process(pid: int) -> None:
    # Always before any lock: after a fork the hook did not see, an inherited lock may be held forever by a thread
    # that does not exist in this process.
    if os.getpid() != pid:
        raise BudgetUnavailable("process_changed")


# -- the input boundary (EP-6). Admissibility is decided on the caller's value itself, before anything is copied:
# only the exact built-in forms below are frozen, and none of them can run user code while being copied. Any other
# form (a subclass of bytes, bytearray, str or UUID, a memoryview, text where bytes are due, ...) is refused with the
# foundation's own code for that field, never converted. The frozen values are then validated by the foundation
# itself, and only those values are counted and derived from.

def _frozen_uuid(value) -> bytes:
    if type(value) is uuid.UUID:
        return value.bytes
    if type(value) is bytes or type(value) is bytearray:
        return _uuid16(value)                       # the foundation's own length rule; a copy of a bytearray
    raise _ef.InvalidInput("uuid")


def _frozen_material(value) -> bytes:
    if type(value) is bytes:
        return value
    if type(value) is bytearray:
        return bytes(value)                         # one copy; the foundation checks its length
    raise _ef.InvalidInput("key_length")


def _frozen_text(value) -> str:
    if type(value) is str:
        return value
    raise _ef.InvalidInput("kek_version")


class _Budget:
    """One epoch's budget: the epoch, the process that drew it, and the usage counters of that epoch. They are
    created, published and discarded together (a single attribute holds them), so counters can never be reset while
    an epoch is kept, and an epoch is only ever used by the process that drew it."""

    __slots__ = ("epoch", "pid", "counts")

    def __init__(self, epoch: bytes, pid: int) -> None:
        self.epoch = epoch
        self.pid = pid
        self.counts: dict = {}                     # epoch-key identity -> uses under this epoch


class EpochAuthority:
    """One process's epochs and usage counters. ``cap`` may be lowered for tests only; ``random`` is the epoch
    source (``os.urandom`` in production). The process authority is ``process_authority()``."""

    def __init__(self, *, cap: int = CAP, random=os.urandom) -> None:
        if type(cap) is not int or not 1 <= cap <= CAP:
            raise ValueError("cap")
        origin = os.getpid()                       # the process this construction belongs to, for its whole lifetime
        _require_process(_STATE_PID)              # no new authority in a process forked without the hook
        self._cap = cap
        self._random = random
        self._lock = threading.Lock()
        self._generation = 1
        self._budget: _Budget | None = _Budget(_draw_epoch(random), origin)   # BudgetUnavailable: none exists
        self._pid = origin
        _LIVE.add(self)

    # A copy would hold a second counter for the same epoch keys (EP-4: the counter cannot be copied).
    def __copy__(self):
        raise TypeError("authority_not_copyable")

    def __deepcopy__(self, memo):
        raise TypeError("authority_not_copyable")

    def __reduce_ex__(self, protocol):
        raise TypeError("authority_not_copyable")

    # -- diagnostics (epochs are public: they are written into every header) --
    @property
    def cap(self) -> int:
        return self._cap

    def current_epoch(self) -> bytes | None:
        """This process's current epoch, or None while it has none (never an epoch drawn by another process)."""
        _require_process(self._pid)
        with self._lock:
            budget = self._budget
            return budget.epoch if budget is not None and budget.pid == os.getpid() else None

    # -- fork (EP-1, EP-5). Two steps, so that an interruption at any point leaves a state that cannot encrypt
    # anything with inherited material: the infallible quiesce for every authority first, the fallible draws last.
    def _quiesce_in_child(self) -> None:
        """In a child after a supported fork. Until the last statement this authority still names the parent's
        process and refuses every request; the inherited epoch and its counters are discarded first, so no later
        statement (and no interruption between them) can make them usable here."""
        self._budget = None
        self._lock = threading.Lock()
        self._generation += 1
        self._pid = os.getpid()

    def _draw_in_child(self) -> None:
        """The child's own epoch. Published only once drawn and checked; if the draw fails or is interrupted the
        authority simply has no epoch, and the next request draws one or refuses (EP-1, EP-8)."""
        try:
            budget = _Budget(_draw_epoch(self._random), os.getpid())
        except BudgetUnavailable:
            return
        self._budget = budget

    # -- the operation lifecycle (EP-5). Every operation takes its originating process once, at entry, and binds
    # everything it decides, reserves, publishes or constructs to it: the readiness decision, a budget it draws, the
    # reservation, the ticket. Nothing an operation began is ever re-tagged with a later process's identity, so a
    # process transition in the middle of an operation cannot transfer it (see the module docstring).
    def _require_origin(self, origin: int) -> None:
        # Before any lock: the operation is still in the process it began in, and this authority belongs to it.
        # (An authority forked without the hook still names the parent: refused here, before its inherited lock.)
        if self._pid != origin or os.getpid() != origin:
            raise BudgetUnavailable("process_changed")

    def _drawn(self, origin: int) -> _Budget:
        # A fresh budget for the operation's own process. The epoch source is caller code and may run anything,
        # including a fork: a draw that returns in another process publishes nothing.
        budget = _Budget(_draw_epoch(self._random), origin)
        if os.getpid() != origin:
            raise BudgetUnavailable("process_changed")
        return budget

    # -- counting (EP-3, EP-4) --
    def _admit_locked(self, origin: int) -> _Budget:
        # Under self._lock. Readiness for every admission path (record, wrap, file): an epoch drawn by the
        # operation's own process, or one drawn now. An epoch of any other process is never used (EP-5).
        budget = self._budget
        if budget is None:
            budget = self._drawn(origin)
            self._budget = budget
        elif budget.pid != origin:
            raise BudgetUnavailable("process_changed")
        return budget

    def _consume(self, identity: tuple, origin: int) -> tuple[bytes, int]:
        # Forked without the hook having run (for example a native fork): this process's epoch and counters are the
        # parent's copies, so no epoch can be safely established here.
        self._require_origin(origin)
        with self._lock:
            budget = self._admit_locked(origin)
            used = budget.counts.get(identity, 0)
            if used >= self._cap:
                budget = self._drawn(origin)       # raises before anything changes
                self._budget = budget
                self._generation += 1
                used = 0
            budget.counts[identity] = used + 1
            return budget.epoch, used + 1

    # -- tickets (EP-6). Fields are frozen in the order the foundation validates them, so the first error reported
    # for a request is the one the foundation itself would report.
    def record_ticket(self, dek: bytes, deployment_id, account_id, dek_version: int) -> "RecordTicket":
        """A permission for one KR3 seal under the current record epoch key of (deployment, account, version)."""
        origin = os.getpid()                                                  # this operation's process, throughout
        dep, acct = _frozen_uuid(deployment_id), _frozen_uuid(account_id)
        _check_dek_version(dek_version)
        dek = _frozen_material(dek)
        _ef.derive_record_key(dek, dep, acct, dek_version, _ZERO_EPOCH)       # validate; consumes nothing
        identity = ("record", dep, acct, dek_version)
        epoch, sequence = self._consume(identity, origin)
        key = _ef.derive_record_key(dek, dep, acct, dek_version, epoch)       # the same frozen values that were counted
        return RecordTicket(key, epoch, sequence, origin)                     # the reservation's process, not the current one

    def wrap_ticket(self, kek: bytes, deployment_id, kek_version: str) -> "WrapTicket":
        """A permission for one DEK wrap (or rewrap) under the current wrap epoch key of (deployment, KEK version)."""
        origin = os.getpid()                                                  # this operation's process, throughout
        dep = _frozen_uuid(deployment_id)
        kek = _frozen_material(kek)
        version = _frozen_text(kek_version)
        _ef.derive_wrap_key(kek, dep, version, _ZERO_EPOCH)                   # validate; consumes nothing
        identity = ("wrap", dep, version)
        epoch, sequence = self._consume(identity, origin)
        key = _ef.derive_wrap_key(kek, dep, version, epoch)                   # the same frozen values that were counted
        return WrapTicket(key, epoch, sequence, origin)                       # the reservation's process, not the current one

    def file_ticket(self, dek: bytes, deployment_id, account_id, dek_version: int) -> "FileTicket":
        """A permission for one KF2 seal. KF2 has no epoch; each seal draws a fresh generation, so its one-time
        file key is used once by construction (EP-3). The ticket still allows exactly one seal. It is admitted exactly
        where record and wrap tickets are: in this process, with an epoch (EP-1, EP-8); it consumes no counter."""
        origin = os.getpid()                                                  # this operation's process, throughout
        dep, acct = _frozen_uuid(deployment_id), _frozen_uuid(account_id)
        _check_dek_version(dek_version)
        dek = _frozen_material(dek)
        master = _ef.derive_file_master(dek, dep, acct, dek_version)          # validates
        self._require_origin(origin)
        with self._lock:
            self._admit_locked(origin)
        return FileTicket(master, origin)                                     # the readiness decision's process


class _Ticket:
    __slots__ = ("_secret", "_epoch", "_sequence", "_pid", "_spent", "_lock")

    def __init__(self, secret, epoch, sequence, pid) -> None:
        object.__setattr__(self, "_secret", secret)
        object.__setattr__(self, "_epoch", epoch)
        object.__setattr__(self, "_sequence", sequence)
        object.__setattr__(self, "_pid", pid)
        object.__setattr__(self, "_spent", False)
        object.__setattr__(self, "_lock", threading.Lock())

    def __setattr__(self, name, value):
        raise AttributeError("ticket_immutable")

    def __delattr__(self, name):
        raise AttributeError("ticket_immutable")

    def __copy__(self):
        raise TypeError("ticket_not_copyable")

    def __deepcopy__(self, memo):
        raise TypeError("ticket_not_copyable")

    def __reduce_ex__(self, protocol):
        raise TypeError("ticket_not_copyable")

    def __repr__(self) -> str:
        return f"{type(self).__name__}(<sequence {self._sequence}>)"

    @property
    def epoch(self) -> bytes | None:
        return self._epoch

    @property
    def sequence(self) -> int | None:
        return self._sequence

    @property
    def spent(self) -> bool:
        return self._spent

    def _spend(self):
        # The process check comes first: a ticket copied into a forked child may hold a lock that is never
        # released there, and must be refused without touching it.
        if os.getpid() != self._pid:
            raise TicketRefused("foreign_process")
        with self._lock:
            if self._spent:
                raise TicketRefused("spent")
            object.__setattr__(self, "_spent", True)   # spent before the seal: a failed seal is never retried
        # Checked again once spent: a fork while spending (after the check above) never hands the child the secret.
        if os.getpid() != self._pid:
            raise TicketRefused("foreign_process")
        return self._secret

    def _published(self, output):
        # Result publication: what was sealed with this ticket is returned only in the process that reserved it. A
        # fork after the ticket was spent therefore cannot hand the child a second encryption under the parent's
        # reservation (the child's computation, if it ran, is discarded here and never leaves this call).
        if os.getpid() != self._pid:
            raise TicketRefused("foreign_process")
        return output


class RecordTicket(_Ticket):
    __slots__ = ()

    def seal_record(self, purpose_code: int, context: dict, value) -> bytes:
        return self._published(_ef.seal_record(self._spend(), purpose_code, context, value))


class WrapTicket(_Ticket):
    __slots__ = ()

    def wrap_dek(self, account_id, dek_version: int, dek: bytes):
        return self._published(_ef.wrap_dek(self._spend(), account_id, dek_version, dek))


class FileTicket(_Ticket):
    __slots__ = ()

    def __init__(self, master, pid) -> None:
        super().__init__(master, None, None, pid)

    def seal_file(self, file_id: str, plaintext: bytes) -> bytes:
        return self._published(_ef.seal_file(self._spend(), file_id, plaintext))


_PROCESS: EpochAuthority | None = None
_PROCESS_LOCK = threading.Lock()


def process_authority() -> EpochAuthority:
    """This process's authority, created on first use with ``os.urandom`` and the 2**32 cap. In a process forked
    without the hook it refuses (``process_changed``) before touching the inherited module lock, and creates
    nothing."""
    global _PROCESS
    _require_process(_STATE_PID)
    with _PROCESS_LOCK:
        if _PROCESS is None:
            _PROCESS = EpochAuthority()
        return _PROCESS


def _after_fork_in_child() -> None:
    # A supported (Python-level) fork: the child is single-threaded here. First every authority is quiesced (its
    # inherited epoch and counters discarded, a fresh lock, only then this process's identity), then the module lock
    # is replaced, then this process is recorded as the state's owner, and only after all of that are the fallible
    # epoch draws made. An interruption anywhere leaves each authority either still naming the parent's process (so
    # it refuses) or quiesced with no epoch (so the next request draws one or refuses); the process accessor stays
    # refused until the module lock has been replaced.
    global _PROCESS_LOCK, _STATE_PID
    authorities = list(_LIVE)
    for authority in authorities:
        authority._quiesce_in_child()
    _PROCESS_LOCK = threading.Lock()
    _STATE_PID = os.getpid()
    for authority in authorities:
        authority._draw_in_child()


# Where the platform forks (POSIX), a child would otherwise inherit this process's epochs, counters and locks.
# Where it cannot (Windows), every child process is a fresh interpreter that creates its own authority, so there
# is nothing to reset.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
