"""Process key epochs and the cryptographic usage-budget authority (Phase 4C.3B stage S3). DORMANT.

No application module imports this package (its isolation test asserts it). It activates nothing and persists
nothing. It is the single path through which later stages obtain keys for **new** encryption:

* EP-1 Every process draws a 16-byte epoch (``os.urandom``) when its authority is created - always after that
  process's lifecycle boundary is established (S3-L below) - and again whenever an epoch key reaches its cap.
* EP-2 Record and wrap keys for new encryption are derived with the current epoch through the accepted foundation
  (``derive_record_key`` / ``derive_wrap_key``), so the epoch reaches each KR3 header and each wrap's ``wrap_epoch``.
* EP-3 Caps: 2**32 encryptions per record epoch key (deployment x account x DEK version x epoch) and per wrap epoch
  key (deployment x KEK version x epoch). A one-time file key is used once by construction (KF2 draws a fresh
  generation for every seal); a file ticket still permits exactly one seal.
* EP-4 The usage counter lives only in this process's memory, behind one lock; it is consumed when a ticket is
  issued, before any seal, and never refunded. It is keyed by the epoch key's identity, never by a key or ticket
  object, so no cache eviction or garbage collection can reset it.
* EP-5 An epoch, the process that drew it and its counters form one budget, used only by the process that drew it.
  No other process ever holds a copy of an active budget: after activation this process cannot be duplicated (S3-L).
* EP-6 A ticket is an immutable, uncopyable, single-use permission for exactly one seal. Its key is never exposed;
  the ticket itself calls the foundation's ``seal_record`` / ``wrap_dek`` / ``seal_file``. Each request's inputs are
  frozen once, and only from exact built-in forms (``bytes``, ``bytearray``, ``uuid.UUID``, ``str``; any subclass or
  other form is refused, never converted); validation by the foundation, the counted identity and the derivation all
  use those same immutable values, so a caller's mutable buffer changing during a request cannot move a use to a key
  it was not counted for, and no value is admitted that the foundation would refuse.
* EP-7 Nothing is stored: a restart, restore or crash simply yields a new process with a new epoch. Historical
  ciphertext stays readable, because its header names its epoch (opening needs no ticket).
* EP-8 ``BudgetUnavailable`` is raised only when an epoch cannot be drawn: the RNG failed (``epoch_unavailable``),
  this process's lifecycle boundary cannot be established (``lifecycle_unenforced``), or the process is not the one
  this module's state belongs to (``process_changed``). Every admission path refuses while this process has no epoch.

S3-L, the process lifecycle boundary (the approved contract: a process may fork before its cryptographic authority is
activated, or start a fresh interpreter that activates its own authority; active authority is never inherited into
a continuing child execution; an unsupported topology fails closed before activation). Activation happens once per
process, inside the construction of its first authority, **before** that process's first epoch is drawn. It
establishes and then verifies a kernel boundary (a seccomp filter on Linux x86_64 and aarch64, applied to every
thread of the process and inherited by every image it later executes) under which the process can still create
threads, but no process of any kind: ``fork``, ``vfork``, every ``clone`` without ``CLONE_THREAD`` (the vfork form
included) and ``clone3`` fail in the calling process (EPERM / ENOSYS) - whether requested by ``os.fork``,
``subprocess``, ``os.posix_spawn``, ``multiprocessing``, ``ctypes``, a C extension or a raw system call, and whether
from a thread, a signal handler, a callback or the epoch source. No child of an activated process therefore exists,
not even one that runs before an exec: no code ever executes as a child in this process's address space, so nothing
can resume an operation that was in progress (a reservation, an encryption, a result being returned, a roll-over),
and there is nothing to detect or discard afterwards. Activation also sets the process's no-new-privileges flag
(required for an unprivileged filter). Helper processes (the file-generation worker is one) are started by a
separate, non-encrypting broker that is itself a fresh interpreter started before activation
(``kalillac_process_broker``); without it a helper launch fails closed.

Refused before activation (nothing is drawn, counted or created): a platform where the boundary cannot be
established and verified (``lifecycle_unenforced``: any operating system other than Linux on x86_64 / aarch64; a
kernel or container that refuses the filter); a process forked before activation without Python's fork hooks
(``process_changed``: its module state names the parent, and every entry point checks that before any lock). Windows
has no process duplication at all (every child is a fresh interpreter), so activation there establishes nothing.

Defence in depth (kept from the accepted design, no longer the boundary): every operation still takes its
originating process at entry and binds its readiness decision, any budget it draws, its reservation, its ticket,
the spend and the returned result to it; a ticket refuses use in any other process. Should Python's fork hook ever
run in a child of an activated process (which the boundary makes impossible), it ends that child at once.

Not claimed (outside the enforceable boundary): protection against hostile code running inside this process (it
could read keys from memory or change this module's state); what a different, unrestricted process (the broker
included) does on this process's behalf - always a separate program image, never a continuation of this one;
uniqueness of random epochs beyond their 128-bit collision bound; any bound across processes other than that each
process has its own epochs.
"""
from __future__ import annotations

import ctypes
import os
import threading
import uuid

import kalillac_encryption_foundation as _ef
from kalillac_encryption_foundation.encoding import uuid16 as _uuid16
from kalillac_encryption_foundation.keys import check_dek_version as _check_dek_version

CAP = 2 ** 32
EPOCH_BYTES = 16
_ZERO_EPOCH = bytes(EPOCH_BYTES)

__all__ = ["CAP", "EPOCH_BYTES", "BudgetUnavailable", "TicketRefused", "EpochAuthority", "RecordTicket",
           "WrapTicket", "FileTicket", "process_authority", "lifecycle_established"]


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


# The process this module's locks, process authority and authorities belong to. Only the fork hook changes it.
_STATE_PID = os.getpid()


def _require_process(pid: int) -> None:
    # Always before any lock: after a fork the hook did not see, an inherited lock may be held forever by a thread
    # that does not exist in this process.
    if os.getpid() != pid:
        raise BudgetUnavailable("process_changed")


# -- the process lifecycle boundary (S3-L). The kernel ABI of each supported machine: (audit architecture, the
# seccomp, clone and clone3 system call numbers, fork's and vfork's or None where the machine has no such call,
# whether a second (x32) system call ABI shares the architecture).
_KERNEL_ABI = {"x86_64": (0xC000003E, 317, 56, 435, 57, 58, True),
               "aarch64": (0xC00000B7, 277, 220, 435, None, None, False)}
_PR_SET_NO_NEW_PRIVS, _SECCOMP_SET_MODE_FILTER, _SECCOMP_FILTER_FLAG_TSYNC = 38, 1, 1
_CLONE_SIGHAND, _CLONE_THREAD = 0x800, 0x10000
_EPERM, _EINVAL, _ENOSYS = 1, 22, 38
_INHERITED_EXIT = 70            # how a child of an activated process would end, should one ever run Python code
_ACTIVE_PID: int | None = None  # the process whose boundary is established (set once in it, never cleared)
_ACTIVATION_LOCK = threading.Lock()


class _SockFilter(ctypes.Structure):
    _fields_ = [("code", ctypes.c_uint16), ("jt", ctypes.c_uint8), ("jf", ctypes.c_uint8), ("k", ctypes.c_uint32)]


class _SockFprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.POINTER(_SockFilter))]


def _boundary_program(abi) -> list:
    """The seccomp program (classic BPF over struct seccomp_data: nr at 0, arch at 4, args[0] at 16 and 20). Every
    other system call of the process is allowed; it never changes how existing images, threads or I/O behave."""
    audit, _seccomp, clone, clone3, fork, vfork, x32 = abi
    load, jeq, jge, jset, ret = 0x20, 0x15, 0x35, 0x45, 0x06
    program, jumps, labels = [], [], {}

    def emit(code, k, true=None, false=None):
        jumps.append((len(program), true, false))
        program.append([code, 0, 0, k])

    emit(load, 4)                                           # the calling ABI's architecture
    emit(jeq, audit, None, "deny")                          # any other ABI of this machine (i386 on x86_64): refused
    emit(load, 0)                                           # the system call number
    if x32:
        emit(jge, 0x40000000, "deny", None)                 # the x32 ABI's numbers: refused
    if fork is not None:
        emit(jeq, fork, "deny", None)                       # fork: refused
    if vfork is not None:
        emit(jeq, vfork, "deny", None)                      # vfork: refused (its child runs in this address space)
    emit(jeq, clone3, "enosys", None)                       # clone3: "not implemented" (its flags are not inspectable)
    emit(jeq, clone, None, "allow")
    emit(load, 20)                                          # clone's flags, high word: must be zero
    emit(jeq, 0, None, "deny")
    emit(load, 16)                                          # clone's flags, low word
    emit(jset, _CLONE_THREAD, "allow", "deny")              # a thread of this process; any other clone: refused
    labels["allow"] = len(program)
    program.append([ret, 0, 0, 0x7FFF0000])                 # SECCOMP_RET_ALLOW
    labels["deny"] = len(program)
    program.append([ret, 0, 0, 0x00050000 | _EPERM])        # SECCOMP_RET_ERRNO | EPERM
    labels["enosys"] = len(program)
    program.append([ret, 0, 0, 0x00050000 | _ENOSYS])       # SECCOMP_RET_ERRNO | ENOSYS
    for at, true, false in jumps:
        program[at][1] = 0 if true is None else labels[true] - at - 1
        program[at][2] = 0 if false is None else labels[false] - at - 1
    return program


def _duplication_refused(libc, abi) -> bool:
    """The boundary verified in effect, with a request that can never create a process: a non-thread clone whose
    flags the kernel itself rejects (CLONE_SIGHAND without CLONE_VM). Under the boundary it is refused (EPERM) before
    the kernel looks at it; without it the kernel answers EINVAL."""
    ctypes.set_errno(0)
    result = libc.syscall(ctypes.c_long(abi[2]), ctypes.c_ulong(_CLONE_SIGHAND), ctypes.c_ulong(0),
                          ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0))
    return result == -1 and ctypes.get_errno() == _EPERM


def _establish_boundary() -> None:
    """Establishes and verifies this process's boundary, or raises BudgetUnavailable("lifecycle_unenforced")."""
    if os.name == "nt":
        return                                              # Windows: no process duplication exists at all
    system = os.uname()
    abi = _KERNEL_ABI.get(system.machine) if system.sysname == "Linux" else None
    if abi is None:
        raise BudgetUnavailable("lifecycle_unenforced")
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.syscall.restype = ctypes.c_long
        libc.prctl.restype = ctypes.c_int
        instructions = _boundary_program(abi)
        table = (_SockFilter * len(instructions))(*(_SockFilter(*i) for i in instructions))
        program = _SockFprog(len(instructions), table)
        established = (libc.prctl(ctypes.c_int(_PR_SET_NO_NEW_PRIVS), ctypes.c_ulong(1), ctypes.c_ulong(0),
                                  ctypes.c_ulong(0), ctypes.c_ulong(0)) == 0
                       and libc.syscall(ctypes.c_long(abi[1]), ctypes.c_ulong(_SECCOMP_SET_MODE_FILTER),
                                        ctypes.c_ulong(_SECCOMP_FILTER_FLAG_TSYNC), ctypes.byref(program)) == 0
                       and _duplication_refused(libc, abi))
    except Exception:
        established = False
    if not established:
        raise BudgetUnavailable("lifecycle_unenforced")


def _activate(origin: int) -> None:
    """Once per process, before its first epoch is drawn. A process whose boundary cannot be established, or whose
    activation ends in a different process than it began in, refuses and draws nothing."""
    global _ACTIVE_PID
    if _ACTIVE_PID == origin:
        return
    with _ACTIVATION_LOCK:
        if _ACTIVE_PID is None:
            _establish_boundary()
            if os.getpid() != origin:                       # forked (before the boundary) while it was established
                raise BudgetUnavailable("process_changed")
            _ACTIVE_PID = origin
    if _ACTIVE_PID != origin:
        raise BudgetUnavailable("process_changed")


def lifecycle_established() -> bool:
    """Whether this process's lifecycle boundary is established (its authority may then draw epochs)."""
    return _ACTIVE_PID is not None and _ACTIVE_PID == os.getpid()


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
    source (``os.urandom`` in production). The process authority is ``process_authority()``. Constructing the first
    authority of a process activates that process (S3-L) before anything is drawn."""

    def __init__(self, *, cap: int = CAP, random=os.urandom) -> None:
        if type(cap) is not int or not 1 <= cap <= CAP:
            raise ValueError("cap")
        origin = os.getpid()                       # the process this construction belongs to, for its whole lifetime
        _require_process(_STATE_PID)              # no new authority in a process forked without the hook
        _activate(origin)                         # the lifecycle boundary, before any epoch is drawn (S3-L)
        self._cap = cap
        self._random = random
        self._lock = threading.Lock()
        self._generation = 1
        self._budget: _Budget | None = _Budget(_draw_epoch(random), origin)   # BudgetUnavailable: none exists
        self._pid = origin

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

    # -- the operation lifecycle (defence in depth, EP-5). Every operation takes its originating process once, at
    # entry, and binds everything it decides, reserves, publishes or constructs to it: the readiness decision, a
    # budget it draws, the reservation, the ticket. Under S3-L no other process can ever resume an operation; these
    # bindings additionally refuse any use in a process other than the one the operation began in.
    def _require_origin(self, origin: int) -> None:
        # Before any lock: the operation is still in the process it began in, and this authority belongs to it.
        # (An authority whose process changed without the hook still names the parent: refused here, before its lock.)
        if self._pid != origin or os.getpid() != origin:
            raise BudgetUnavailable("process_changed")

    def _drawn(self, origin: int) -> _Budget:
        # A fresh budget for the operation's own process. The epoch source is caller code and may run anything: a
        # draw that returns in another process publishes nothing.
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
        # The process check comes first: a ticket in a process other than the reserving one may hold a lock that is
        # never released there, and must be refused without touching it.
        if os.getpid() != self._pid:
            raise TicketRefused("foreign_process")
        with self._lock:
            if self._spent:
                raise TicketRefused("spent")
            object.__setattr__(self, "_spent", True)   # spent before the seal: a failed seal is never retried
        # Checked again once spent (defence in depth): the secret is only ever handed out in the reserving process.
        if os.getpid() != self._pid:
            raise TicketRefused("foreign_process")
        return self._secret

    def _published(self, output):
        # Result publication (defence in depth): what was sealed with this ticket is returned only in the process that
        # reserved it.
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
    """This process's authority, created on first use with ``os.urandom`` and the 2**32 cap (activating the process,
    S3-L). In a process forked without the hook it refuses (``process_changed``) before touching the inherited
    module lock, and creates nothing."""
    global _PROCESS
    _require_process(_STATE_PID)
    with _PROCESS_LOCK:
        if _PROCESS is None:
            _PROCESS = EpochAuthority()
        return _PROCESS


def _after_fork_in_child() -> None:
    # A supported (Python-level) fork happens before activation: the child is a new, dormant process that activates
    # on its own. Its module locks are replaced (another thread of the parent may have held them), then it is
    # recorded as the state's owner. After activation the boundary refuses every duplication of the process, so a
    # child of an activated process never exists; should this hook nevertheless run in one, it ends that child before
    # it can continue the parent's execution.
    global _PROCESS_LOCK, _STATE_PID, _ACTIVATION_LOCK
    if _ACTIVE_PID is not None:
        os._exit(_INHERITED_EXIT)
    _ACTIVATION_LOCK = threading.Lock()
    _PROCESS_LOCK = threading.Lock()
    _STATE_PID = os.getpid()


# Where the platform forks (POSIX), a child forked before activation would otherwise keep the parent's module locks
# and state owner. Where it cannot (Windows), every child process is a fresh interpreter, so there is nothing to do.
if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork_in_child)
