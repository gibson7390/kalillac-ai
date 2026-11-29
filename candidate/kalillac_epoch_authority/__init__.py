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
  is reused. Tickets issued in the parent are refused in the child.
* EP-6 A ticket is an immutable, uncopyable, single-use permission for exactly one seal. Its key is never exposed;
  the ticket itself calls the foundation's ``seal_record`` / ``wrap_dek`` / ``seal_file``. Each request's inputs are
  frozen once (identifiers canonicalized by the foundation's own ``uuid16``, parent key material copied, the KEK
  version as an exact ``str``); validation, the counted identity and the derivation all use those same immutable
  values, so a caller's mutable buffer changing during a request cannot move a use to a key it was not counted for.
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

Not claimed: protection against hostile code in this process, uniqueness of random epochs beyond their 128-bit
collision bound, or any bound across processes other than that each process has its own epochs.
"""
from __future__ import annotations

import os
import threading
import weakref

import kalillac_encryption_foundation as _ef
from kalillac_encryption_foundation.encoding import uuid16 as _uuid16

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


def _frozen_uuid(value) -> bytes:
    # The foundation's own validation and canonical form (exactly 16 immutable bytes); InvalidInput("uuid") otherwise.
    return bytes(_uuid16(value))


def _frozen_material(value):
    # bytes or bytearray (what the foundation accepts as parent key material) is copied once; anything else is passed
    # on unchanged, so that the foundation refuses it exactly as before.
    return bytes(value) if isinstance(value, (bytes, bytearray)) else value


def _frozen_text(value):
    # An exact, immutable str with the same value; a non-str is passed on for the foundation to refuse.
    return str.__str__(value) if isinstance(value, str) else value


class EpochAuthority:
    """One process's epochs and usage counters. ``cap`` may be lowered for tests only; ``random`` is the epoch
    source (``os.urandom`` in production). The process authority is ``process_authority()``."""

    def __init__(self, *, cap: int = CAP, random=os.urandom) -> None:
        if type(cap) is not int or not 1 <= cap <= CAP:
            raise ValueError("cap")
        _require_process(_STATE_PID)              # no new authority in a process forked without the hook
        self._cap = cap
        self._random = random
        self._lock = threading.Lock()
        self._pid = os.getpid()
        self._generation = 1
        self._epoch = _draw_epoch(random)          # BudgetUnavailable: no authority exists
        self._counts: dict = {}                    # epoch-key identity -> uses, for the current epoch only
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
        _require_process(self._pid)
        with self._lock:
            return self._epoch

    # -- fork --
    def _reset_in_child(self) -> None:
        """After fork, in the child (single-threaded): fresh lock, fresh epoch, empty counters (EP-5)."""
        self._lock = threading.Lock()
        self._pid = os.getpid()
        self._counts = {}
        self._generation += 1
        try:
            self._epoch = _draw_epoch(self._random)
        except BudgetUnavailable:
            self._epoch = None                     # every later request retries the draw, or refuses

    # -- counting (EP-3, EP-4) --
    def _admit_locked(self) -> bytes:
        # Under self._lock: this process has an epoch, or one is drawn now, or nothing is admitted (EP-1, EP-8).
        if self._epoch is None:
            self._epoch = _draw_epoch(self._random)
        return self._epoch

    def _consume(self, identity: tuple) -> tuple[bytes, int]:
        # Forked without the hook having run (for example a native fork): this process's epoch and counters are the
        # parent's copies, so no epoch can be safely established here.
        _require_process(self._pid)
        with self._lock:
            self._admit_locked()
            used = self._counts.get(identity, 0)
            if used >= self._cap:
                epoch = _draw_epoch(self._random)  # raises before anything changes
                self._epoch, self._counts, self._generation = epoch, {}, self._generation + 1
                used = 0
            self._counts[identity] = used + 1
            return self._epoch, used + 1

    # -- tickets (EP-6) --
    def record_ticket(self, dek: bytes, deployment_id, account_id, dek_version: int) -> "RecordTicket":
        """A permission for one KR3 seal under the current record epoch key of (deployment, account, version)."""
        dek, dep, acct = _frozen_material(dek), _frozen_uuid(deployment_id), _frozen_uuid(account_id)
        _ef.derive_record_key(dek, dep, acct, dek_version, _ZERO_EPOCH)       # validate; consumes nothing
        identity = ("record", dep, acct, dek_version)
        epoch, sequence = self._consume(identity)
        key = _ef.derive_record_key(dek, dep, acct, dek_version, epoch)       # the same frozen values that were counted
        return RecordTicket(key, epoch, sequence, self._pid)

    def wrap_ticket(self, kek: bytes, deployment_id, kek_version: str) -> "WrapTicket":
        """A permission for one DEK wrap (or rewrap) under the current wrap epoch key of (deployment, KEK version)."""
        kek, dep, version = _frozen_material(kek), _frozen_uuid(deployment_id), _frozen_text(kek_version)
        _ef.derive_wrap_key(kek, dep, version, _ZERO_EPOCH)                   # validate; consumes nothing
        identity = ("wrap", dep, version)
        epoch, sequence = self._consume(identity)
        key = _ef.derive_wrap_key(kek, dep, version, epoch)                   # the same frozen values that were counted
        return WrapTicket(key, epoch, sequence, self._pid)

    def file_ticket(self, dek: bytes, deployment_id, account_id, dek_version: int) -> "FileTicket":
        """A permission for one KF2 seal. KF2 has no epoch; each seal draws a fresh generation, so its one-time
        file key is used once by construction (EP-3). The ticket still allows exactly one seal. It is admitted exactly
        where record and wrap tickets are: in this process, with an epoch (EP-1, EP-8); it consumes no counter."""
        dek, dep, acct = _frozen_material(dek), _frozen_uuid(deployment_id), _frozen_uuid(account_id)
        master = _ef.derive_file_master(dek, dep, acct, dek_version)          # validates
        _require_process(self._pid)
        with self._lock:
            self._admit_locked()
        return FileTicket(master, self._pid)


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
        return self._secret


class RecordTicket(_Ticket):
    __slots__ = ()

    def seal_record(self, purpose_code: int, context: dict, value) -> bytes:
        return _ef.seal_record(self._spend(), purpose_code, context, value)


class WrapTicket(_Ticket):
    __slots__ = ()

    def wrap_dek(self, account_id, dek_version: int, dek: bytes):
        return _ef.wrap_dek(self._spend(), account_id, dek_version, dek)


class FileTicket(_Ticket):
    __slots__ = ()

    def __init__(self, master, pid) -> None:
        super().__init__(master, None, None, pid)

    def seal_file(self, file_id: str, plaintext: bytes) -> bytes:
        return _ef.seal_file(self._spend(), file_id, plaintext)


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
    # A supported (Python-level) fork: the child is single-threaded here. Fresh module lock, every authority reset
    # (the process authority is one of them), and only then is this process recorded as the state's owner.
    global _PROCESS_LOCK, _STATE_PID
    _PROCESS_LOCK = threading.Lock()
    for authority in list(_LIVE):
        authority._reset_in_child()
    _STATE_PID = os.getpid()


# Where the platform forks (POSIX), a child would otherwise inherit this process's epochs, counters and locks.
# Where it cannot (Windows), every child process is a fresh interpreter that creates its own authority, so there
# is nothing to reset.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
