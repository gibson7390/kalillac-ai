"""S3 epoch authority under real threads and real processes (EP-1, EP-4, EP-5) and the process lifecycle boundary
(S3-L).

Forks happen only where the approved contract supports them - before activation - and every process creation
attempted after activation (fork, vfork and every non-thread clone alike) must be refused in the calling process (no
child ever exists). Helpers - the real file worker among them - start through the process broker, a fresh image
started before activation, and are exercised here end to end. The defence-in-depth
process bindings are also exercised by simulated process changes (os.getpid reporting another process). The fork
cases need os.fork (native-fork and boundary cases also need Linux on x86_64 or aarch64) and run on the Linux CI job;
elsewhere they are skipped and reported. Every child is bounded by a deadline and reaped. Synthetic keys only.
"""
from __future__ import annotations

import collections
import contextlib
import ctypes
import errno
import inspect
import io
import json
import multiprocessing
import os
import platform
import select
import signal
import socket
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

import kalillac_encryption_foundation as ef
import kalillac_epoch_authority as ea
import kalillac_process_broker as pb
from test_epoch_authority_tickets import (ACCT, DEK, DEP, EPOCHS, FILE_ID, IDS, KEK, abandon_thread, authenticating,
                                          count_completed_aead, counter, isolate_tests)

needs_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is not available on this platform")
BOUNDARY_PLATFORM = sys.platform.startswith("linux") and platform.machine() in ("x86_64", "aarch64")
needs_boundary = pytest.mark.skipif(not BOUNDARY_PLATFORM,
                                    reason="the S3-L kernel boundary is established on Linux x86_64 / aarch64 only")
CANDIDATE = Path(ea.__file__).resolve().parents[1]


def accounts(n):
    return [f"S3-ACCOUNT-{i:05d}".encode() for i in range(n)]


# ---------------------------------------------------------------- real threads

def test_real_thread_contention_never_exceeds_the_cap_per_epoch_key():
    authority = ea.EpochAuthority(cap=37)
    accts = accounts(3)
    issued, errors = [], []
    start = threading.Barrier(16)

    def work(index):
        try:
            start.wait(timeout=10)
            for i in range(300):
                acct = accts[(index + i) % 3]
                ticket = authority.record_ticket(DEK, DEP, acct, 1)
                issued.append((acct, ticket.epoch, ticket.sequence))
        except Exception as error:                      # noqa: BLE001 - recorded and asserted below
            errors.append(repr(error))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors and len(issued) == 16 * 300
    groups = collections.defaultdict(list)
    for acct, epoch, sequence in issued:
        groups[(acct, epoch)].append(sequence)
    assert max(len(v) for v in groups.values()) <= 37
    for sequences in groups.values():
        assert sorted(sequences) == list(range(1, len(sequences) + 1))   # each count issued exactly once


def test_a_deterministic_race_at_the_cap_cannot_issue_an_extra_ticket():
    """Thread A is paused inside the counter read at cap - 1. With the authority's lock, thread B cannot enter until
    A has consumed the last use, so B rolls over. Without the lock (the mutation control), both read cap - 1 and
    both are issued the last use."""
    cap = 10
    authority = ea.EpochAuthority(cap=cap, random=counter(EPOCHS))
    for _ in range(cap - 1):
        authority.record_ticket(DEK, DEP, ACCT, 1)
    barrier = threading.Barrier(2)

    class GateDict(dict):
        def get(self, key, default=None):
            value = super().get(key, default)
            if value == cap - 1:
                try:
                    barrier.wait(timeout=1.0)
                except threading.BrokenBarrierError:
                    pass
            return value

    authority._budget.counts = GateDict(authority._budget.counts)
    results = []
    threads = [threading.Thread(target=lambda: results.append(authority.record_ticket(DEK, DEP, ACCT, 1)))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    per_epoch = collections.Counter(t.epoch for t in results)
    assert len(results) == 2
    uses_of_first_epoch = (cap - 1) + per_epoch[EPOCHS[0]]
    assert uses_of_first_epoch <= cap
    assert sorted((t.epoch, t.sequence) for t in results) == [(EPOCHS[0], cap), (EPOCHS[1], 1)]


def test_concurrent_seals_from_threads_all_authenticate():
    authority = ea.EpochAuthority(cap=5)
    blobs, errors = [], []

    def work(i):
        try:
            blobs.append((i, authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, f"N{i}")))
        except Exception as error:                      # noqa: BLE001
            errors.append(repr(error))

    threads = [threading.Thread(target=work, args=(i,)) for i in range(40)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert not errors
    assert all(ef.open_record_with_dek(b, DEK, DEP, ACCT, 0x0601, {}) == f"N{i}" for i, b in blobs)
    per_epoch = collections.Counter(ef.parse_kr3(b, 0x0601).epoch for _, b in blobs)
    assert max(per_epoch.values()) <= 5 and len(per_epoch) == 8


# ---------------------------------------------------------------- helpers: processes, duplication, simulation

def _in_child(fn, timeout=5, fork=None):
    """Run fn() in a forked child and return its JSON result (only before activation: the supported topology). The
    child reports and exits with os._exit, so no pytest state runs in it. Bounded twice: an alarm in the child, and a
    deadline in the parent after which the child is killed and {"ok": False, "error": "deadline"} is returned. The
    child is reaped in every case."""
    read, write = os.pipe()
    pid = (fork or os.fork)()
    assert pid >= 0, "the fork was refused: _in_child is only for processes that are not yet activated"
    if pid == 0:                                         # child
        try:
            os.close(read)
            signal.alarm(timeout + 2)
            try:
                payload = {"ok": True, "value": fn()}
            except BaseException as error:               # noqa: BLE001 - reported to the parent
                payload = {"ok": False, "error": type(error).__name__, "code": getattr(error, "code", None)}
            os.write(write, json.dumps(payload).encode())
        finally:
            os._exit(0)
    os.close(write)
    data, deadline, status = b"", time.monotonic() + timeout, None
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([read], [], [], remaining)[0]:
                os.kill(pid, signal.SIGKILL)
                return {"ok": False, "error": "deadline"}
            chunk = os.read(read, 65536)
            if not chunk:
                break
            data += chunk
    finally:
        os.close(read)
        _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child status {status}"
    return json.loads(data)


needs_native_fork = pytest.mark.skipif(not BOUNDARY_PLATFORM,
                                       reason="a native fork through libc is exercised on Linux x86_64 / aarch64 only")


def _native_fork():
    """libc fork() called directly, so Python's fork hooks do not run (S3-2)."""
    fork = ctypes.PyDLL(None).fork
    fork.argtypes, fork.restype = [], ctypes.c_int
    return fork()


_ABI = {"x86_64": {"fork": 57, "vfork": 58, "clone": 56, "clone3": 435},
        "aarch64": {"fork": None, "vfork": None, "clone": 220, "clone3": 435}}
_SIGCHLD = 17
_CLONE_VM, _CLONE_VFORK = 0x100, 0x4000
_PR_SET_DUMPABLE = 4


class _CloneArgs(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("flags", "pidfd", "child_tid", "parent_tid", "exit_signal", "stack",
                                                    "stack_size", "tls", "set_tid", "set_tid_size", "cgroup")]


def _raw(number, *args):
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long
    ctypes.set_errno(0)
    result = libc.syscall(ctypes.c_long(number), *args)
    return result, ctypes.get_errno()


def _duplication(method):
    """One attempt to duplicate this process. ("created", None) if a child came to exist (it exits at once and is
    reaped), else ("refused", errno). No attempt can block: refusals are immediate."""
    def reap(pid):
        if pid == 0:
            os._exit(0)
        os.waitpid(pid, 0)
        return ("created", None)

    try:
        if method == "os_fork":
            return reap(os.fork())
        if method == "libc_fork":
            libc = ctypes.CDLL(None, use_errno=True)
            ctypes.set_errno(0)
            pid = libc.fork()
            return reap(pid) if pid >= 0 else ("refused", ctypes.get_errno())
        if method in ("raw_fork", "x32_fork", "raw_clone", "raw_clone3"):
            abi = _ABI[platform.machine()]
            if method == "raw_fork":
                result, code = _raw(abi["fork"])
            elif method == "x32_fork":                      # the same request through the x32 ABI's numbering
                result, code = _raw(abi["fork"] | 0x40000000)
            elif method == "raw_clone":
                result, code = _raw(abi["clone"], ctypes.c_ulong(_SIGCHLD), ctypes.c_ulong(0), ctypes.c_ulong(0),
                                    ctypes.c_ulong(0), ctypes.c_ulong(0))
            else:
                args = _CloneArgs(exit_signal=_SIGCHLD)
                result, code = _raw(abi["clone3"], ctypes.byref(args), ctypes.c_size_t(ctypes.sizeof(args)))
            return reap(result) if result >= 0 else ("refused", code)
        if method == "multiprocessing_fork":
            process = multiprocessing.get_context("fork").Process(target=os._exit, args=(0,))
            process.start()
            process.join(10)
            return ("created", None)
        if method == "subprocess_preexec_fn":
            subprocess.run([sys.executable, "-c", "pass"], preexec_fn=lambda: None, timeout=30, check=False)
            return ("created", None)
        if method == "subprocess":                          # CPython: vfork() (fork() if refused), then exec
            subprocess.run([sys.executable, "-I", "-c", "pass"], timeout=30, check=False)
            return ("created", None)
        if method == "posix_spawn":                         # glibc: clone3, then clone(CLONE_VM | CLONE_VFORK)
            pid = os.posix_spawn(sys.executable, [sys.executable, "-I", "-c", "pass"], {})
            os.waitpid(pid, 0)
            return ("created", None)
        if method == "multiprocessing_spawn":
            process = multiprocessing.get_context("spawn").Process(target=time.sleep, args=(0,))
            process.start()
            process.join(60)
            return ("created", None)
        if method == "raw_vfork_form":
            # Exactly the vfork form glibc uses (CLONE_VM | CLONE_VFORK | SIGCHLD), safely: the child gets its own
            # zeroed stack, so should the form ever be allowed it faults at its first instruction (no core dump: the
            # process is made non-dumpable first) and never runs code of this process. x86_64 return semantics.
            libc = ctypes.CDLL(None, use_errno=True)
            libc.prctl(ctypes.c_int(_PR_SET_DUMPABLE), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0),
                       ctypes.c_ulong(0))
            stack = ctypes.create_string_buffer(1 << 16)
            top = (ctypes.addressof(stack) + (1 << 16) - 256) & ~0xF
            result, code = _raw(_ABI[platform.machine()]["clone"], ctypes.c_ulong(_CLONE_VM | _CLONE_VFORK | _SIGCHLD),
                                ctypes.c_ulong(top), ctypes.c_ulong(0), ctypes.c_ulong(0), ctypes.c_ulong(0))
            if result > 0:
                os.waitpid(result, 0)
                return ("created", None)
            return ("refused", code)
    except OSError as error:
        return ("refused", error.errno)
    raise AssertionError(method)


@contextlib.contextmanager
def _as_process(pid):
    """Simulates a process change (defence-in-depth checks): os.getpid reports `pid` until the block ends."""
    real = os.getpid
    os.getpid = lambda: pid
    try:
        yield
    finally:
        os.getpid = real


def _bounded(call, timeout=2.0):
    """call() in a worker thread: ("done", value) or ("blocked", None) if it is still waiting at the deadline (an
    inherited lock taken). Exceptions from the authority are reported by their code."""
    box = {}

    def work():
        try:
            box["value"] = call()
        except (ea.BudgetUnavailable, ea.TicketRefused) as error:
            box["value"] = error.code

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        abandon_thread(thread)                   # deliberately left waiting on the lock it proves is held
        return ("blocked", None)
    return ("done", box.get("value"))


def _outcome(call):
    try:
        return call()
    except (ea.BudgetUnavailable, ea.TicketRefused) as error:
        return error.code
    except KeyboardInterrupt:
        return "interrupted"


# ---------------------------------------------------------------- supported: forks before activation (EP-1, EP-5)

@needs_boundary
def test_a_forked_child_gets_a_fresh_epoch_and_empty_counters():
    """Supported topology: a process forks before activation; the child activates on its own (a fresh epoch, empty
    counters), and so does the parent afterwards, unaffected. Once the parent is active, a further fork is refused."""
    assert not ea.lifecycle_established()
    child = _in_child(lambda: (lambda a: [a.current_epoch().hex(), a.record_ticket(DEK, DEP, ACCT, 1).sequence,
                                          ea.lifecycle_established()])(ea.EpochAuthority(cap=10)))
    assert child["ok"], child
    authority = ea.EpochAuthority(cap=10)
    parent = [authority.record_ticket(DEK, DEP, ACCT, 1) for _ in range(3)]
    epoch_hex, sequence, established = child["value"]
    assert sequence == 1 and established is True and bytes.fromhex(epoch_hex) != parent[0].epoch
    assert [t.sequence for t in parent] == [1, 2, 3] and authority.record_ticket(DEK, DEP, ACCT, 1).sequence == 4
    assert _duplication("os_fork") == ("refused", errno.EPERM)


@needs_boundary
# Forking while another thread holds the locks is the scenario under test; Python's warning about forking a
# multi-threaded process is therefore expected here.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_lock_held_in_the_parent_at_fork_time_is_not_inherited():
    """Before activation another thread of the parent holds the activation and process-authority locks (as while it
    activates) when the process forks: the child's own activation and process authority never wait for them."""
    held, release = threading.Event(), threading.Event()

    def hold():
        with ea._ACTIVATION_LOCK, ea._PROCESS_LOCK:
            held.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)
    try:
        child = _in_child(lambda: [ea.EpochAuthority(cap=10).record_ticket(DEK, DEP, ACCT, 1).sequence,
                                   ea.process_authority().record_ticket(DEK, DEP, ACCT, 1).sequence], timeout=3)
    finally:
        release.set()
        holder.join(timeout=5)
    assert child == {"ok": True, "value": [1, 1]}


@needs_boundary
def test_a_parent_ticket_is_refused_in_the_child_even_while_its_lock_is_held():
    """After activation no child can exist: forking with a ticket's lock held is refused in the parent (Python and
    native), so nothing ever waits on that lock. Defence in depth, simulated: in any other process the ticket is
    refused before its lock is touched, held or not. The ticket still seals exactly once in its own process."""
    authority = ea.EpochAuthority(cap=10)
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)
    busy = authority.record_ticket(DEK, DEP, ACCT, 1)
    busy._lock.acquire()                                  # held across the attempts
    try:
        duplicated = [_duplication("os_fork"), _duplication("libc_fork")]
        with _as_process(os.getpid() + 1):
            refused = _bounded(lambda: ticket.seal_record(0x0601, {}, "Name"))
            refused_busy = _bounded(lambda: busy.seal_record(0x0601, {}, "Name"))
    finally:
        busy._lock.release()
    assert duplicated == [("refused", errno.EPERM)] * 2
    assert refused == refused_busy == ("done", "foreign_process")
    assert ef.open_record_with_dek(ticket.seal_record(0x0601, {}, "Name"), DEK, DEP, ACCT, 0x0601, {}) == "Name"


@needs_boundary
def test_the_process_authority_is_reset_in_the_child():
    """A child forked before activation creates its own process authority (activating itself); the parent's, created
    afterwards, is a different one with a different epoch. Once activated, the parent cannot fork it away."""
    child = _in_child(lambda: [ea.process_authority() is ea.process_authority(),
                               ea.process_authority().current_epoch().hex(), ea.lifecycle_established()])
    parent = ea.process_authority()
    assert child["ok"] and child["value"][0] is True and child["value"][2] is True
    assert bytes.fromhex(child["value"][1]) != parent.current_epoch() and ea.lifecycle_established()
    assert _duplication("os_fork") == ("refused", errno.EPERM)


@needs_boundary
def test_concurrent_processes_have_disjoint_epochs():
    epochs = set()
    for _ in range(3):                                   # workers forked before activation, each activating itself
        child = _in_child(lambda: ea.EpochAuthority(cap=10).record_ticket(DEK, DEP, ACCT, 1).epoch.hex())
        epochs.add(child["value"])
    epochs.add(ea.EpochAuthority(cap=10).current_epoch().hex())
    assert len(epochs) == 4


@needs_boundary
def test_rng_failure_in_the_child_refuses_until_an_epoch_can_be_drawn():
    """A child forked before activation whose epoch source fails: activation completes, the draw is refused
    (epoch_unavailable) and nothing is created; once the source recovers the child's authority is admitted."""
    healthy = [False]

    def random(n):
        if not healthy[0]:
            raise OSError("synthetic RNG failure")
        return os.urandom(n)

    def child():
        refused = _outcome(lambda: ea.EpochAuthority(cap=10, random=random) and "admitted")
        established = ea.lifecycle_established()
        healthy[0] = True
        return [refused, established, ea.EpochAuthority(cap=10, random=random).record_ticket(DEK, DEP, ACCT, 1).sequence]

    assert _in_child(child) == {"ok": True, "value": ["epoch_unavailable", True, 1]}


# ---------------------------------------------------------------- frozen inputs and single use under real threads

@pytest.mark.parametrize("kind", ["record", "wrap"])
def test_concurrent_identifier_changes_never_exceed_the_cap_on_actual_outputs(kind):
    """S3-1 under contention: eight issuers share one bytearray identifier that a ninth thread keeps switching
    between A and B. Every output must authenticate under exactly one identity, and per actual key (identity and
    the epoch in the output) at most cap = 3 outputs exist, each with its own counted sequence."""
    authority = ea.EpochAuthority(cap=3)
    shared, stop, errors, issued = bytearray(IDS[0]), threading.Event(), [], []
    start = threading.Barrier(9)

    def switch():
        start.wait(timeout=10)
        i = 0
        while not stop.is_set():
            shared[:] = IDS[i % 2]
            i += 1

    def issue():
        try:
            start.wait(timeout=10)
            for i in range(60):
                if kind == "record":
                    t = authority.record_ticket(DEK, DEP, shared, 1)
                    issued.append((t.sequence, t.seal_record(0x0601, {}, f"N{i}")))
                else:
                    t = authority.wrap_ticket(KEK, shared, "kek-v1")
                    issued.append((t.sequence, t.wrap_dek(ACCT, 1, DEK)))
        except Exception as error:                      # noqa: BLE001 - recorded and asserted below
            errors.append(repr(error))

    threads = [threading.Thread(target=switch)] + [threading.Thread(target=issue) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads[1:]:
        t.join(timeout=60)
    stop.set()
    threads[0].join(timeout=10)
    assert not errors and len(issued) == 8 * 60
    candidates = ({"A": (DEK, DEP, IDS[0]), "B": (DEK, DEP, IDS[1])} if kind == "record"
                  else {"A": (KEK, IDS[0], ACCT), "B": (KEK, IDS[1], ACCT)})
    groups = collections.defaultdict(list)
    for sequence, output in issued:
        under = authenticating(kind, output, candidates)
        assert len(under) == 1
        epoch = ef.parse_kr3(output, 0x0601).epoch if kind == "record" else output.wrap_epoch
        groups[(under[0], epoch)].append(sequence)
    assert max(len(v) for v in groups.values()) <= 3
    assert all(sorted(v) == list(range(1, len(v) + 1)) for v in groups.values())


def test_one_ticket_seals_once_even_when_two_threads_race_to_spend_it():
    """The first spender is paused between the 'already spent?' check and marking the ticket spent; the second
    tries meanwhile. With the ticket's lock the second cannot pass until the first has marked it, so exactly one
    authenticated output exists and the other attempt is refused."""
    ticket = ea.EpochAuthority(cap=1).record_ticket(DEK, DEP, ACCT, 1)
    spend = ea._Ticket._spend
    lines, first_line = inspect.getsourcelines(spend)
    mark = first_line + next(i for i, line in enumerate(lines) if '"_spent", True' in line)
    paused, release, outcomes = threading.Event(), threading.Event(), {}

    def attempt(name, traced):
        def local(frame, event, arg):
            if event == "line" and frame.f_lineno == mark:
                paused.set()
                release.wait(5)
            return local
        if traced:
            sys.settrace(lambda frame, event, arg: local if frame.f_code is spend.__code__ else None)
        try:
            outcomes[name] = ticket.seal_record(0x0601, {}, name)
        except ea.TicketRefused as error:
            outcomes[name] = error.code
        finally:
            sys.settrace(None)

    first = threading.Thread(target=attempt, args=("first", True))
    first.start()
    assert paused.wait(5)
    second = threading.Thread(target=attempt, args=("second", False))
    second.start()
    second.join(timeout=1.0)
    second_finished_while_first_paused = not second.is_alive()
    release.set()
    first.join(timeout=10)
    second.join(timeout=10)
    assert not second_finished_while_first_paused
    sealed = [v for v in outcomes.values() if isinstance(v, bytes)]
    assert len(sealed) == 1 and sorted(v for v in outcomes.values() if isinstance(v, str)) == ["spent"]
    assert ef.open_record_with_dek(sealed[0], DEK, DEP, ACCT, 0x0601, {}) == "first"


# ---------------------------------------------------------------- unsupported (native) fork: refused before any lock

@needs_native_fork
@pytest.mark.parametrize("module_lock", ["held", "free"])
def test_a_native_fork_is_refused_by_the_process_accessor_before_its_lock(module_lock):
    """S3-2, before activation (the only time a native fork can succeed): after a fork that bypassed the hook the
    production accessor refuses before acquiring the inherited module lock (held: no deadlock; free: no authority
    created, no activation). After activation, the native fork itself is refused by the kernel."""
    def child():
        try:
            ea.process_authority()
            outcome = "admitted"
        except ea.BudgetUnavailable as error:
            outcome = error.code
        return [outcome, ea._PROCESS is None, ea.lifecycle_established()]

    lock = ea._PROCESS_LOCK
    if module_lock == "held":
        lock.acquire()
    try:
        result = _in_child(child, timeout=3, fork=_native_fork)
    finally:
        if module_lock == "held":
            lock.release()
    assert result == {"ok": True, "value": ["process_changed", True, False]}
    singleton = ea.process_authority()                                      # the parent is unaffected
    assert ea.process_authority() is singleton and ea.lifecycle_established()
    assert _duplication("libc_fork") == ("refused", errno.EPERM)


@needs_native_fork
@pytest.mark.parametrize("locks", ["held", "free"])
def test_a_native_fork_refuses_every_admission_path_before_any_inherited_lock(locks):
    """After activation a native fork is refused by the kernel with every lock held or free (no child, nothing
    waits). Defence in depth, simulated: in any other process every admission path, the epoch diagnostic, a new
    authority and an inherited ticket refuse before any lock."""
    authority = ea.EpochAuthority(cap=10)
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)

    def child():
        outcomes = {}
        for name, call in (("record", lambda: authority.record_ticket(DEK, DEP, ACCT, 1)),
                           ("wrap", lambda: authority.wrap_ticket(KEK, DEP, "kek-v1")),
                           ("file", lambda: authority.file_ticket(DEK, DEP, ACCT, 1)),
                           ("epoch", authority.current_epoch),
                           ("new_authority", lambda: ea.EpochAuthority(cap=10)),
                           ("inherited_ticket", lambda: ticket.seal_record(0x0601, {}, "Name"))):
            status, value = _bounded(call)
            outcomes[name] = "blocked" if status == "blocked" else (value if isinstance(value, str) else "admitted")
        return outcomes

    held = [authority._lock, ticket._lock, ea._PROCESS_LOCK, ea._ACTIVATION_LOCK] if locks == "held" else []
    for lock in held:
        lock.acquire()
    try:
        native = _duplication("libc_fork")
        with _as_process(os.getpid() + 1):
            result = child()
    finally:
        for lock in reversed(held):
            lock.release()
    assert native == ("refused", errno.EPERM)
    assert result == {"record": "process_changed", "wrap": "process_changed", "file": "process_changed",
                      "epoch": "process_changed", "new_authority": "process_changed",
                      "inherited_ticket": "foreign_process"}
    assert ef.open_record_with_dek(ticket.seal_record(0x0601, {}, "Name"), DEK, DEP, ACCT, 0x0601, {}) == "Name"


# ---------------------------------------------------------------- supported fork: locks held, failed child entropy

@needs_boundary
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_supported_fork_with_the_module_lock_held_resets_the_process_authority():
    """Before activation another thread holds the process-authority lock when the process forks: the child's own
    process authority is created (fresh lock), with its own epoch; the parent's, created afterwards, is another."""
    held, release = threading.Event(), threading.Event()

    def hold():
        with ea._PROCESS_LOCK:
            held.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)
    try:
        child = _in_child(lambda: [ea.process_authority() is ea.process_authority(),
                                   ea.process_authority().current_epoch().hex(),
                                   ea.process_authority().record_ticket(DEK, DEP, ACCT, 1).sequence], timeout=3)
    finally:
        release.set()
        holder.join(timeout=5)
    assert child["ok"], child
    same, epoch_hex, sequence = child["value"]
    parent = ea.process_authority()
    assert same is True and sequence == 1 and bytes.fromhex(epoch_hex) != parent.current_epoch()


@needs_boundary
def test_a_failed_child_epoch_draw_refuses_records_wraps_and_files_until_an_epoch_is_drawn():
    """S3-3. A child forked before activation whose epoch source fails: no authority is created, and an authority
    holding no epoch refuses every admission path (KF2 file tickets included); once a draw succeeds, record, wrap and
    file sealing are admitted under the child's own epoch."""
    recovered = [False]

    def random(n):
        if not recovered[0]:
            raise OSError("synthetic child epoch source unavailable")
        return os.urandom(n)

    def child():
        seen = {"construct": _outcome(lambda: ea.EpochAuthority(cap=10, random=random) and "admitted")}
        recovered[0] = True
        authority = ea.EpochAuthority(cap=10, random=random)
        recovered[0] = False
        authority._budget = None                                         # holding no epoch
        seen["epoch_missing"] = authority.current_epoch() is None
        for name, call in (("record", lambda: authority.record_ticket(DEK, DEP, ACCT, 1)),
                           ("wrap", lambda: authority.wrap_ticket(KEK, DEP, "kek-v1")),
                           ("file", lambda: authority.file_ticket(DEK, DEP, ACCT, 1))):
            seen[name] = _outcome(lambda: call() and "admitted")
        recovered[0] = True
        record = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "Child")
        wrapped = authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
        blob = authority.file_ticket(DEK, DEP, ACCT, 1).seal_file(FILE_ID, b"Child file")
        generation = ef.parse_kf2_header(blob, len(blob)).generation
        epoch = authority.current_epoch()
        seen["after_recovery"] = [
            ef.open_record_with_dek(record, DEK, DEP, ACCT, 0x0601, {}) == "Child",
            ef.unwrap_dek(wrapped, KEK, DEP, ACCT, 1) == DEK,
            ef.open_file(blob, ef.derive_file_master(DEK, DEP, ACCT, 1), FILE_ID,
                         expected_generation=generation) == b"Child file",
            ef.parse_kr3(record, 0x0601).epoch == epoch == wrapped.wrap_epoch,
            ea.lifecycle_established()]
        return seen

    assert _in_child(child) == {"ok": True, "value": {
        "construct": "epoch_unavailable", "epoch_missing": True, "record": "epoch_unavailable",
        "wrap": "epoch_unavailable", "file": "epoch_unavailable", "after_recovery": [True] * 5}}


# ---------------------------------------------------------------- interrupted child initialization (B1)

def _traced_fork(k, state, locks):
    """os.fork() while holding `locks` (as the parent's other threads might), with a trace that raises
    KeyboardInterrupt at the k-th line event executed by the fork hook in the child (k = 0: count only). `state`
    receives, in the child, the number of line events and where the interruption landed."""
    hook, parent = ea._after_fork_in_child.__code__, os.getpid()
    state.update(active=False, n=0, fired=None)

    def local(frame, event, arg):
        if event == "line" and state["active"] and os.getpid() != parent:
            state["n"] += 1
            if state["n"] == k:
                state["fired"] = f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}:{frame.f_code.co_name}"
                sys.settrace(None)
                raise KeyboardInterrupt("synthetic interruption of the child reset")
        if event == "return" and frame.f_code is hook:
            state["active"] = False
        return local

    def global_trace(frame, event, arg):
        if frame.f_code is hook:
            state["active"] = True
            return local
        return local if state["active"] else None

    def fork():
        for lock in locks:
            lock.acquire()
        sys.settrace(global_trace)
        try:
            return os.fork()
        finally:
            sys.settrace(None)
            if os.getpid() == parent:                      # in the child they stay held, as inherited
                for lock in reversed(locks):
                    lock.release()
    return fork


@needs_boundary
def test_an_interruption_at_any_point_of_the_child_reset_never_makes_inherited_state_usable():
    """B1, for the supported fork (before activation). The parent holds its activation and process-authority locks
    at the fork, as threads activating it might. The fork hook is interrupted at every line event it executes in the
    child, one child per boundary. In every child the inherited locks are never waited on: the process authority and
    a new authority are either refused (process_changed: the child still names the parent) or created with the
    child's own boundary established; nothing blocks. The parent, activated afterwards, is unaffected."""
    def observe(state):
        def child():
            view = {"at": state["fired"], "events": state["n"]}
            for name, call in (("accessor", ea.process_authority), ("authority", lambda: ea.EpochAuthority(cap=10))):
                status, value = _bounded(call)
                view[name] = "blocked" if status == "blocked" else (value if isinstance(value, str) else "admitted")
            view["established"] = ea.lifecycle_established()
            view["fork_after"] = list(_duplication("os_fork")) if view["established"] else None
            return view
        return child

    def run(k):
        state = {}
        return _in_child(observe(state), timeout=6, fork=_traced_fork(k, state, [ea._ACTIVATION_LOCK, ea._PROCESS_LOCK]))

    calibration = run(0)
    assert calibration["ok"], calibration
    total = calibration["value"]["events"]
    assert total >= 3                                        # the trace saw the hook run in the child
    views, problems = [calibration["value"]], []
    for k in range(1, total + 1):
        if len(problems) >= 3:
            break
        result = run(k)
        if not result["ok"]:
            problems.append((k, result))
            continue
        v = result["value"]
        views.append(v)
        bad = [n for n in ("accessor", "authority") if v[n] not in ("admitted", "process_changed")]
        if v["established"] and v["fork_after"] != ["refused", errno.EPERM]:
            bad.append("boundary")
        if bad:
            problems.append((k, v["at"], bad))
    assert problems == []
    outcomes = {v["authority"] for v in views}
    assert outcomes == {"admitted", "process_changed"}          # both sides were exercised
    parent = ea.EpochAuthority(cap=10)
    assert parent.record_ticket(DEK, DEP, ACCT, 1).sequence == 1 and _duplication("os_fork") == ("refused", errno.EPERM)


@needs_boundary
def test_an_interrupted_child_epoch_draw_never_reuses_the_parents_epoch():
    """B1, the reproduced schedule, before activation: a child's first epoch draw raises KeyboardInterrupt. Nothing is
    admitted while the source keeps being interrupted (the boundary is already established); once it recovers, record,
    wrap and file sealing are admitted under a fresh child epoch, never the parent's (verified on the outputs)."""
    parent, healthy = os.getpid(), [False]

    def source(n):
        if os.getpid() == parent:
            return EPOCHS[31]
        if not healthy[0]:
            raise KeyboardInterrupt("synthetic interruption of the child's epoch draw")
        return os.urandom(n)

    def child():
        seen = {"first": _outcome(lambda: ea.EpochAuthority(cap=1, random=source) and "admitted"),
                "established": ea.lifecycle_established()}
        healthy[0] = True
        authority = ea.EpochAuthority(cap=1, random=source)
        record = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "Child")
        wrapped = authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
        blob = authority.file_ticket(DEK, DEP, ACCT, 1).seal_file(FILE_ID, b"Child file")
        generation = ef.parse_kf2_header(blob, len(blob)).generation
        seen["after_recovery"] = [
            ef.open_record_with_dek(record, DEK, DEP, ACCT, 0x0601, {}) == "Child",
            ef.unwrap_dek(wrapped, KEK, DEP, ACCT, 1) == DEK,
            ef.open_file(blob, ef.derive_file_master(DEK, DEP, ACCT, 1), FILE_ID,
                         expected_generation=generation) == b"Child file",
            ef.parse_kr3(record, 0x0601).epoch == wrapped.wrap_epoch,
            ef.parse_kr3(record, 0x0601).epoch != EPOCHS[31]]
        return seen

    result = _in_child(child)
    authority = ea.EpochAuthority(cap=1, random=source)
    assert authority.current_epoch() == EPOCHS[31]
    assert result == {"ok": True, "value": {"first": "interrupted", "established": True, "after_recovery": [True] * 5}}


# ---------------------------------------------------------------- the operation lifecycle under real forks (S3-L)

def _fork_at(k, operation):
    """Run operation() with a trace that raises SIGUSR1 at its k-th line event inside the authority module; the
    signal handler attempts a Python fork while the operation is in progress (k = 0: count only), and carries on if
    it is refused, as a well-behaved caller would. Returns (operation result or ["refused", code], fork outcome,
    line events seen)."""
    authority_file, state = ea.__file__, {"n": 0, "fork": None}

    def handler(signum, frame):
        try:
            pid = os.fork()
        except OSError as error:
            state["fork"] = ["refused", error.errno]
            return
        if pid == 0:
            os._exit(0)                                     # a child must never exist; if it does, it ends at once
        os.waitpid(pid, 0)
        state["fork"] = ["created", None]

    def local(frame, event, arg):
        if event == "line" and state["fork"] is None:
            state["n"] += 1
            if state["n"] == k:
                signal.raise_signal(signal.SIGUSR1)
        return local

    def global_trace(frame, event, arg):
        return local if frame.f_code.co_filename == authority_file else None

    previous = signal.signal(signal.SIGUSR1, handler)
    sys.settrace(global_trace)
    try:
        try:
            result = operation()
        except (ea.TicketRefused, ea.BudgetUnavailable) as error:
            result = ["refused", error.code]
    finally:
        sys.settrace(None)
        signal.signal(signal.SIGUSR1, previous)
    return result, state["fork"], state["n"]


def _sealed(kind, ticket, ident=None):
    """["sealed", epoch hex or None, output hex] on an output proven to authenticate, or ["refused", code]."""
    ident = ident or ACCT
    try:
        if kind == "record":
            out = ticket.seal_record(0x0601, {}, "N")
            assert ef.open_record_with_dek(out, DEK, DEP, ident, 0x0601, {}) == "N"
            return ["sealed", ef.parse_kr3(out, 0x0601).epoch.hex(), out.hex()]
        if kind == "wrap":
            out = ticket.wrap_dek(ACCT, 1, DEK)
            assert ef.unwrap_dek(out, KEK, ident if ident != ACCT else DEP, ACCT, 1) == DEK
            return ["sealed", out.wrap_epoch.hex(), (out.wrap_nonce + out.wrapped_dek).hex()]
        out = ticket.seal_file(FILE_ID, b"F")
        generation = ef.parse_kf2_header(out, len(out)).generation
        master = ef.derive_file_master(DEK, DEP, ACCT, 1)
        assert ef.open_file(out, master, FILE_ID, expected_generation=generation) == b"F"
        return ["sealed", None, out.hex()]
    except (ea.TicketRefused, ea.BudgetUnavailable) as error:
        return ["refused", error.code]


def _issued(authority, kind, ident=None):
    ident = ident or ACCT
    if kind == "record":
        return authority.record_ticket(DEK, DEP, ident, 1)
    if kind == "wrap":
        return authority.wrap_ticket(KEK, ident if ident != ACCT else DEP, "kek-v1")
    return authority.file_ticket(DEK, DEP, ACCT, 1)


@needs_boundary
@pytest.mark.parametrize("kind", ["record", "wrap", "file"])
def test_a_fork_during_issuance_never_transfers_the_reservation_or_readiness_decision(kind):
    """Lifecycle: a real signal handler attempts a fork at every line event of the issuance (entry, validation and
    snapshots, readiness, reservation, epoch and counter selection, ticket construction), cap 1. Every attempt is
    refused in the issuing process (EPERM): no child exists to receive the reservation or readiness decision. The
    issuance always completes, and its ticket seals exactly once."""
    def run(k):
        authority = ea.EpochAuthority(cap=1)
        result, fork, events = _fork_at(k, lambda: _issued(authority, kind))
        sealed = _sealed(kind, result) if not isinstance(result, list) else result
        return sealed, fork, events

    total = run(0)[2]
    assert total >= 10
    problems = []
    for k in range(1, total + 1):
        sealed, fork, _ = run(k)
        if fork != ["refused", errno.EPERM]:
            problems.append((k, "fork not refused", fork))
        if sealed[0] != "sealed":
            problems.append((k, "issuance did not complete", sealed))
    assert problems == []


@needs_boundary
@pytest.mark.parametrize("kind", ["record", "wrap", "file"])
def test_a_fork_during_sealing_never_publishes_a_second_encryption(kind, monkeypatch):
    """Lifecycle, findings A and B: a real signal handler attempts a fork at every line event of the seal (ticket
    consumption, encryption, result publication). Every attempt is refused (EPERM); completed AEAD computations,
    counted at the foundation's primitive, are exactly one per seal, all in this process, each returned once.
    Defence in depth, simulated at every line of the spend, the seal call and the publication: once the process
    reports another identity, nothing is returned there, and no encryption is computed unless the change came after
    the ticket's final spend check."""
    log = count_completed_aead(monkeypatch)

    def run(k):
        ticket = _issued(ea.EpochAuthority(cap=1), kind)
        before = len(log)
        result, fork, events = _fork_at(k, lambda: _sealed(kind, ticket))
        return result, fork, events, len(log) - before

    total = run(0)[2]
    assert total >= 5
    problems = []
    for k in range(1, total + 1):
        result, fork, _, computed = run(k)
        if fork != ["refused", errno.EPERM]:
            problems.append((k, "fork not refused", fork))
        if result[0] != "sealed" or computed != 1:
            problems.append((k, "not exactly one computation returned once", result[0], computed))
    assert problems == [] and {pid for pid, _, _ in log} == {os.getpid()}

    method = {"record": ea.RecordTicket.seal_record, "wrap": ea.WrapTicket.wrap_dek, "file": ea.FileTicket.seal_file}[kind]
    codes = {ea._Ticket._spend.__code__: "spend", ea._Ticket._published.__code__: "published", method.__code__: "seal"}
    final_check = next(i for i, line in enumerate(inspect.getsourcelines(ea._Ticket._spend)[0])
                       if "return self._secret" in line) + inspect.getsourcelines(ea._Ticket._spend)[1]

    def simulated(k):
        ticket, before, state = _issued(ea.EpochAuthority(cap=1), kind), len(log), {"n": 0, "at": None}
        real = os.getpid

        def local(frame, event, arg):
            if event == "line" and state["at"] is None:
                state["n"] += 1
                if state["n"] == k:
                    state["at"] = (codes[frame.f_code], frame.f_lineno)
                    os.getpid = lambda: real() + 1
            return local

        sys.settrace(lambda frame, event, arg: local if frame.f_code in codes else None)
        try:
            outcome = _outcome(lambda: method(ticket, *({"record": (0x0601, {}, "N"), "wrap": (ACCT, 1, DEK),
                                                          "file": (FILE_ID, b"F")}[kind])) and "returned")
        finally:
            sys.settrace(None)
            os.getpid = real
        return outcome, state, len(log) - before

    sim_problems, k = [], 1
    while True:
        outcome, state, computed = simulated(k)
        if state["at"] is None:
            break
        where, line = state["at"]
        early = where == "spend" and line < final_check
        if outcome == "returned" and not (where == "published" or where == "seal"):
            sim_problems.append((k, state["at"], "returned in another process"))
        if early and computed:
            sim_problems.append((k, state["at"], "computed after a change before the final spend check"))
        if computed > 1:
            sim_problems.append((k, state["at"], "more than one computation"))
        k += 1
    assert k > 5 and sim_problems == []


@needs_boundary
@pytest.mark.parametrize("kind", ["record", "wrap"])
def test_a_fork_inside_the_epoch_source_never_publishes_a_usable_budget(kind):
    """Lifecycle, finding C: the epoch source is caller code. During a roll-over at cap 1 it draws a value and then
    tries to fork: refused (EPERM), so the roll-over completes in the one process and its budget names that process.
    Defence in depth, simulated: if the process reported another identity when the draw returns, the resumed
    operation is refused and publishes nothing; the authority stays usable in its own process (second identity and
    the resumed identity both seal under its own epochs)."""
    mode, forked = ["off"], {"fork": None}

    def source(n):
        value = os.urandom(n)
        if mode[0] == "fork":
            mode[0] = "off"
            try:
                pid = os.fork()
                if pid == 0:
                    os._exit(0)
                os.waitpid(pid, 0)
                forked["fork"] = ["created", None]
            except OSError as error:
                forked["fork"] = ["refused", error.errno]
        elif mode[0] == "other":
            mode[0] = "off"
            real = os.getpid
            os.getpid = lambda: real() + 1
            forked["restore"] = real
        return value

    authority = ea.EpochAuthority(cap=1, random=source)
    assert _sealed(kind, _issued(authority, kind))[0] == "sealed"
    mode[0] = "fork"                                                   # cap reached: the roll-over draws and forks
    resumed = _sealed(kind, _issued(authority, kind))
    assert forked["fork"] == ["refused", errno.EPERM] and resumed[0] == "sealed"
    assert authority._budget.pid == os.getpid() and authority.current_epoch().hex() == resumed[1]
    before = (authority._budget, dict(authority._budget.counts))
    mode[0] = "other"                                                  # the next roll-over returns "elsewhere"
    try:
        simulated = _outcome(lambda: _issued(authority, kind) and "issued")
    finally:
        os.getpid = forked.pop("restore", os.getpid)
    assert simulated == "process_changed"
    assert authority._budget is before[0] and authority._budget.counts == before[1]     # nothing published
    again = _sealed(kind, _issued(authority, kind))
    second = _sealed(kind, _issued(authority, kind, IDS[1]), IDS[1])
    assert again[0] == second[0] == "sealed" and again[1] != resumed[1]


# ---------------------------------------------------------------- S3-L: the lifecycle boundary itself

DUPLICATIONS = ["os_fork", "libc_fork", "raw_fork", "x32_fork", "raw_clone", "raw_clone3", "multiprocessing_fork",
                "subprocess_preexec_fn",
                # the vfork routes: every child of this process, even one that would only exec, is refused
                "subprocess", "posix_spawn", "multiprocessing_spawn", "raw_vfork_form"]

# SECCOMP_RET_ALLOW, and SECCOMP_RET_ERRNO with Linux's EPERM (1) and ENOSYS (38): the kernel's values, whatever
# platform evaluates the program (the host's errno module differs on Windows)
_ALLOW, _DENY, _NOT_IMPLEMENTED = 0x7FFF0000, 0x00050000 | 1, 0x00050000 | 38
_THREAD_FLAGS = 0x3D0F00          # glibc's pthread_create: VM|FS|FILES|SIGHAND|THREAD|SYSVSEM|SETTLS|PARENT/CHILD_TID
_VFORK_FORM = _CLONE_VM | _CLONE_VFORK | _SIGCHLD
# (architecture, system call, clone flags) -> the program's verdict, per supported machine
_VERDICTS = {
    "x86_64": [((0xC000003E, 57, 0), _DENY), ((0xC000003E, 58, 0), _DENY), ((0xC000003E, 56, _SIGCHLD), _DENY),
               ((0xC000003E, 56, _VFORK_FORM), _DENY), ((0xC000003E, 56, _CLONE_VM | _CLONE_VFORK), _DENY),
               ((0xC000003E, 56, _CLONE_VM | _SIGCHLD), _DENY), ((0xC000003E, 56, 0x800), _DENY),
               ((0xC000003E, 56, _THREAD_FLAGS), _ALLOW), ((0xC000003E, 56, _THREAD_FLAGS | 1 << 32), _DENY),
               ((0xC000003E, 435, 0), _NOT_IMPLEMENTED), ((0xC000003E, 0, 0), _ALLOW), ((0xC000003E, 59, 0), _ALLOW),
               ((0xC000003E, 317, 0), _ALLOW), ((0xC000003E, 57 | 0x40000000, 0), _DENY),
               ((0xC000003E, 0x40000000, 0), _DENY), ((0x40000003, 2, 0), _DENY), ((0x40000003, 3, 0), _DENY)],
    "aarch64": [((0xC00000B7, 220, _SIGCHLD), _DENY), ((0xC00000B7, 220, _VFORK_FORM), _DENY),
                ((0xC00000B7, 220, 0x800), _DENY), ((0xC00000B7, 220, _THREAD_FLAGS), _ALLOW),
                ((0xC00000B7, 220, _THREAD_FLAGS | 1 << 32), _DENY), ((0xC00000B7, 435, 0), _NOT_IMPLEMENTED),
                ((0xC00000B7, 63, 0), _ALLOW), ((0xC00000B7, 221, 0), _ALLOW), ((0xC00000B7, 57, 0), _ALLOW),
                ((0x40000028, 2, 0), _DENY), ((0x40000028, 120, _THREAD_FLAGS), _DENY)],
}


def _verdict(program, arch, nr, flags):
    """Runs the classic-BPF program over a struct seccomp_data, as the kernel does (the four opcodes it uses)."""
    words = {0: nr, 4: arch, 16: flags & 0xFFFFFFFF, 20: flags >> 32}
    pc = accumulator = 0
    for _ in range(len(program)):
        code, true, false, k = program[pc]
        if code == 0x06:
            return k
        if code == 0x20:
            accumulator, pc = words[k], pc + 1
            continue
        taken = {0x15: accumulator == k, 0x35: accumulator >= k, 0x45: bool(accumulator & k)}[code]
        pc += 1 + (true if taken else false)
    raise AssertionError("the program did not return")


@pytest.mark.parametrize("machine", sorted(_VERDICTS))
def test_the_boundary_program_allows_threads_and_refuses_every_other_process_creation(machine):
    """The installed program itself, evaluated instruction by instruction for each supported machine (so aarch64 is
    checked here too): threads and every unrelated call are allowed; fork, vfork, the vfork form of clone, every
    other non-thread clone, clone flags beyond 32 bits, the x32 numbering and every other ABI are refused (EPERM);
    clone3 answers ENOSYS."""
    program = ea._boundary_program(ea._KERNEL_ABI[machine])
    assert all(0 <= at + 1 + max(t, f) < len(program) for at, (code, t, f, _) in enumerate(program) if code != 0x06)
    assert [(case, _verdict(program, *case)) for case, _ in _VERDICTS[machine]] == _VERDICTS[machine]


@needs_boundary
def test_activation_establishes_the_boundary_before_the_first_epoch_is_drawn():
    """The first epoch of a process is drawn only once its boundary is established and in effect, including the
    process's no-new-privileges flag."""
    seen = []

    def source(n):
        seen.append((ea.lifecycle_established(), _duplication("os_fork")))
        return os.urandom(n)

    assert not ea.lifecycle_established() and _duplication("os_fork") == ("created", None)   # dormant: forks allowed
    ea.EpochAuthority(cap=10, random=source)
    assert seen == [(True, ("refused", errno.EPERM))]
    with open("/proc/self/status", encoding="ascii") as status:
        assert [line.split()[1] for line in status if line.startswith("NoNewPrivs:")] == ["1"]


@needs_boundary
@pytest.mark.parametrize("case", ["other_system", "other_machine", "filter_unavailable", "not_in_effect"])
def test_activation_fails_closed_before_any_draw_where_the_boundary_cannot_be_established(case, monkeypatch):
    """Unsupported topology fails closed before activation: where the boundary cannot be established and verified,
    constructing an authority (and the process accessor) refuses with lifecycle_unenforced, the epoch source is never
    called, nothing is created, and the process stays dormant."""
    draws = []
    real = os.uname()
    if case == "other_system":
        monkeypatch.setattr(os, "uname", lambda: types.SimpleNamespace(sysname="Darwin", machine=real.machine))
    elif case == "other_machine":
        monkeypatch.setattr(os, "uname", lambda: types.SimpleNamespace(sysname="Linux", machine="riscv64"))
    elif case == "filter_unavailable":
        monkeypatch.setattr(ea.ctypes, "CDLL", lambda *a, **k: (_ for _ in ()).throw(OSError("synthetic: no libc")))
    else:
        monkeypatch.setattr(ea, "_duplication_refused", lambda libc, abi: False)

    def source(n):
        draws.append(n)
        return os.urandom(n)

    for attempt in (lambda: ea.EpochAuthority(cap=10, random=source), ea.process_authority):
        with pytest.raises(ea.BudgetUnavailable, match="lifecycle_unenforced"):
            attempt()
    assert draws == [] and ea._PROCESS is None and not ea.lifecycle_established()
    if case != "not_in_effect":
        assert _duplication("os_fork") == ("created", None)                # nothing was established silently


@needs_boundary
def test_an_interrupted_activation_never_draws_an_epoch_without_the_boundary():
    """Interrupted initialization: activation is interrupted (KeyboardInterrupt) at every line event it executes, one
    fresh dormant process per boundary. No epoch is ever drawn before the boundary is in effect; the process is
    either still dormant or established; a retry then activates it, and duplication is refused."""
    codes = {f.__code__ for f in (ea._activate, ea._establish_boundary, ea._boundary_program, ea._duplication_refused)}

    def attempt(k):
        def child():
            state, draws = {"n": 0, "at": None}, []

            def source(n):
                draws.append([ea.lifecycle_established(), _duplication("os_fork")[0]])
                return os.urandom(n)

            def local(frame, event, arg):
                if event == "line" and state["at"] is None:
                    state["n"] += 1
                    if state["n"] == k:
                        state["at"] = f"{frame.f_code.co_name}:{frame.f_lineno}"
                        sys.settrace(None)
                        raise KeyboardInterrupt("synthetic interruption of the activation")
                return local

            sys.settrace(lambda frame, event, arg: local if frame.f_code in codes else None)
            try:
                first = _outcome(lambda: ea.EpochAuthority(cap=10, random=source) and "admitted")
            finally:
                sys.settrace(None)
            after_interruption = ea.lifecycle_established()
            retry = _outcome(lambda: ea.EpochAuthority(cap=10, random=source) and "admitted")
            return {"events": state["n"], "at": state["at"], "first": first, "established_after": after_interruption,
                    "retry": retry, "draws": draws, "fork_after_retry": list(_duplication("os_fork"))}
        return _in_child(child, timeout=10)

    calibration = attempt(0)
    assert calibration["ok"], calibration
    total = calibration["value"]["events"]
    assert total >= 20
    problems = []
    for k in range(1, total + 1):
        if len(problems) >= 3:
            break
        result = attempt(k)
        if not result["ok"]:
            problems.append((k, result))
            continue
        v = result["value"]
        if any(draw != [True, "refused"] for draw in v["draws"]):
            problems.append((k, v["at"], "an epoch was drawn without the boundary", v["draws"]))
        if v["retry"] != "admitted" or v["fork_after_retry"] != ["refused", errno.EPERM]:
            problems.append((k, v["at"], "no recovery", v["retry"], v["fork_after_retry"]))
        if v["first"] not in ("interrupted", "admitted"):
            problems.append((k, v["at"], "unexpected outcome", v["first"]))
    assert problems == []


@needs_boundary
def test_concurrent_first_constructions_activate_once_and_never_draw_before_the_boundary():
    """Eight threads construct the process's first authorities at once: one activation (one filter installed), and
    every draw sees the boundary in effect."""
    draws, start, errors = [], threading.Barrier(8), []

    def source(n):
        draws.append(ea.lifecycle_established())
        return os.urandom(n)

    def construct():
        try:
            start.wait(timeout=10)
            ea.EpochAuthority(cap=10, random=source)
        except Exception as error:                                  # noqa: BLE001 - asserted below
            errors.append(repr(error))

    def filters():
        with open("/proc/self/status", encoding="ascii") as status:
            return [int(line.split()[1]) for line in status if line.startswith("Seccomp_filters:")]

    before = filters()                                           # a container may already apply its own filter
    threads = [threading.Thread(target=construct) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    after = filters()
    assert not errors and draws == [True] * 8 and len(before) == len(after) == 1 and after[0] == before[0] + 1


@needs_boundary
@pytest.mark.parametrize("method", DUPLICATIONS)
def test_after_activation_every_process_duplication_is_refused_in_the_caller(method):
    """Native and Python process creation alike: after activation, no request can create a process, including the
    vfork routes CPython (subprocess, multiprocessing's spawn) and glibc (posix_spawn) use for fresh images. The
    refusal happens in the caller (EPERM; clone3 ENOSYS); no child ever exists."""
    if method in ("raw_fork", "x32_fork") and _ABI[platform.machine()]["fork"] is None:
        pytest.skip("this machine has no fork system call (and no x32 ABI)")
    if method == "raw_vfork_form" and platform.machine() != "x86_64":
        pytest.skip("the safe raw vfork-form request relies on x86_64 return semantics")
    ea.EpochAuthority(cap=10)
    assert ea.lifecycle_established()
    assert _duplication(method) == ("refused", errno.ENOSYS if method == "raw_clone3" else errno.EPERM)


@needs_boundary
def test_a_thread_started_before_activation_cannot_duplicate_the_process_after_it():
    """The boundary applies to every thread of the process, including threads that already existed at activation."""
    go, result = threading.Event(), {}

    def worker():
        go.wait(timeout=10)
        result["fork"] = _duplication("os_fork")

    thread = threading.Thread(target=worker)
    thread.start()
    ea.EpochAuthority(cap=10)
    go.set()
    thread.join(timeout=10)
    assert result == {"fork": ("refused", errno.EPERM)}


@needs_boundary
@pytest.mark.parametrize("start", ["thread", "subprocess", "posix_spawn", "multiprocessing_spawn"])
def test_after_activation_threads_and_fresh_program_images_still_start(start):
    """Supported after activation: threads in the process, and fresh program images through the process broker
    started before activation (S3-L helper path). The same image requested directly (subprocess, posix_spawn,
    multiprocessing's spawn start method) is refused in the caller: the process itself creates no child."""
    broker = None if start == "thread" else pb.start()
    try:
        ea.EpochAuthority(cap=10)
        if start == "thread":
            ran = []
            thread = threading.Thread(target=lambda: ran.append(threading.get_native_id()))
            thread.start()
            thread.join(timeout=10)
            assert len(ran) == 1
            return
        assert _duplication(start) == ("refused", errno.EPERM)
        code, out = _brokered(broker, [sys.executable, "-I", "-c", "print('fresh image')"])
        assert (code, out.strip()) == (0, b"fresh image")
    finally:
        if broker is not None:
            broker.close()


def _brokered(broker, args, data=b"", env=None, timeout=60):
    """One helper through the broker: (exit status, standard output)."""
    process = broker.popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           env=env, cwd=None)
    try:
        process.stdin.write(data)
        process.stdin.close()
        out = process.stdout.read()
        return process.wait(timeout), out
    finally:
        process.stdout.close()


_FRESH = """
import json, os, sys
sys.path.insert(0, sys.argv[1])
import kalillac_encryption_foundation as ef
import kalillac_epoch_authority as ea
dek, kek, dep, acct = (bytes.fromhex(v) for v in sys.argv[2:6])
mode = sys.argv[6]
with open("/proc/self/status", encoding="ascii") as status:
    fields = dict(line.split(":", 1) for line in status)
out = {"established_before": ea.lifecycle_established(), "no_new_privs": int(fields["NoNewPrivs"]),
       "filters_at_start": int(fields.get("Seccomp_filters", "0"))}
if mode == "read":
    history = json.loads(sys.argv[7])
    out["read"] = [ef.open_record_with_dek(bytes.fromhex(history["record"]), dek, dep, acct, 0x0601, {}),
                   ef.unwrap_dek(ef.WrappedDek("kek-v1", bytes.fromhex(history["wrap_epoch"]),
                                               bytes.fromhex(history["wrap_nonce"]), bytes.fromhex(history["wrapped"])),
                                 kek, dep, acct, 1).hex()]
if mode == "service":                       # a service start: its broker first, then activation, then real work
    import kalillac_process_broker as pb
    from kalillac_files import worker
    spec = json.loads(sys.argv[7])
    broker = pb.start()
authority = ea.EpochAuthority(cap=10)
record = authority.record_ticket(dek, dep, acct, 1).seal_record(0x0601, {}, "fresh")
wrapped = authority.wrap_ticket(kek, dep, "kek-v1").wrap_dek(acct, 1, dek)
out.update(established=ea.lifecycle_established(), epoch=authority.current_epoch().hex(), record=record.hex(),
           wrap_epoch=wrapped.wrap_epoch.hex(), wrap_nonce=wrapped.wrap_nonce.hex(), wrapped=wrapped.wrapped_dek.hex())
if mode == "service":
    try:
        worker.run_generate(spec, "md")
        out["direct_worker"] = "generated"
    except worker.WorkerError as error:
        out["direct_worker"] = error.code
    worker.subprocess = broker.subprocess_interface()
    generated = worker.run_generate(spec, "md")
    out["brokered_worker"] = [generated.filename, generated.data.decode("utf-8")]
    out["broker_exit"] = broker.close()
try:
    pid = os.fork()
    if pid == 0:
        os._exit(0)
    os.waitpid(pid, 0)
    out["fork"] = "created"
except OSError as error:
    out["fork"] = error.errno
print(json.dumps(out))
"""


def _fresh_args(mode, *extra):
    return [sys.executable, "-I", "-B", "-c", _FRESH, str(CANDIDATE), DEK.hex(), KEK.hex(), DEP.hex(), ACCT.hex(), mode,
            *extra]


def _fresh(mode, *extra, timeout=60):
    done = subprocess.run(_fresh_args(mode, *extra), capture_output=True, text=True, timeout=timeout)
    assert done.returncode == 0, done.stderr[-2000:]
    return json.loads(done.stdout)


def _seccomp_filters(pid="self"):
    with open(f"/proc/{pid}/status", encoding="ascii") as status:
        fields = dict(line.split(":", 1) for line in status)
    return int(fields.get("Seccomp_filters", "0")), int(fields["NoNewPrivs"])


@needs_boundary
def test_a_fresh_interpreter_started_by_an_activated_process_activates_its_own_authority():
    """A fresh interpreter started after activation (the helper path, through the broker) inherits no boundary and
    no authority: it starts dormant with no-new-privileges, activates its own authority with its own epoch, seals,
    and then cannot duplicate itself either; its output opens here."""
    broker = pb.start()
    try:
        filters_before, _ = _seccomp_filters()          # a container may already apply its own filter
        authority = ea.EpochAuthority(cap=10)
        code, out = _brokered(broker, _fresh_args("seal"))
        assert code == 0, out[-2000:]
        child = json.loads(out)
    finally:
        broker.close()
    assert child["established_before"] is False and child["filters_at_start"] == filters_before
    assert child["no_new_privs"] == 1 and child["established"] is True and child["fork"] == errno.EPERM
    assert bytes.fromhex(child["epoch"]) != authority.current_epoch()
    assert ef.open_record_with_dek(bytes.fromhex(child["record"]), DEK, DEP, ACCT, 0x0601, {}) == "fresh"


@needs_boundary
def test_a_service_restart_is_a_fresh_process_that_reads_history_without_tickets():
    """A restart is a new process: the first service process seals and ends; the restarted one, started fresh,
    reads that history without any ticket, activates its own authority with a new epoch, and seals. History also
    opens in this process, which never activates (reading needs no authority)."""
    first = _fresh("seal")
    history = {name: first[name] for name in ("record", "wrap_epoch", "wrap_nonce", "wrapped")}
    second = _fresh("read", json.dumps(history))
    assert second["read"] == ["fresh", DEK.hex()] and second["established"] and second["epoch"] != first["epoch"]
    assert ef.open_record_with_dek(bytes.fromhex(first["record"]), DEK, DEP, ACCT, 0x0601, {}) == "fresh"
    assert not ea.lifecycle_established()


# ---------------------------------------------------------------- S3-L: the helper-process broker

DOCUMENT = {"title": "Quarterly Review", "blocks": [
    {"type": "heading", "level": 1, "text": "Summary"}, {"type": "paragraph", "text": "Revenue grew 12%."},
    {"type": "list", "ordered": False, "items": ["One", "Two"]},
    {"type": "table", "header": ["Item", "Q1"], "rows": [["Coffee", "1,200"]]}]}
WORKER_FORMATS = ["md", "txt"]                  # the formats whose generation needs no optional document library
_ECHO = "import sys; data = sys.stdin.buffer.read(); sys.stdout.buffer.write(data[::-1]); sys.exit(len(data) % 7)"
_WAIT_FOR_EOF = "import sys; sys.stdout.write('started'); sys.stdout.flush(); sys.stdin.read()"


def _gone(pid, timeout=10.0):
    """True once the process no longer runs (it does not exist, or only its exit status remains). Checked at least
    once, even with a zero timeout."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with open(f"/proc/{pid}/stat", encoding="ascii") as stat:
                if stat.read().rsplit(")", 1)[1].split()[0] in ("Z", "X"):
                    return True
        except (FileNotFoundError, ProcessLookupError):      # gone (between open and read: ESRCH)
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)


@needs_boundary
def test_the_broker_starts_only_before_activation_and_fails_closed_afterwards():
    """The broker is a fresh image started before activation; after activation this process cannot create it (the
    kernel refuses) and start() fails closed with BrokerUnavailable, an OSError, creating nothing."""
    broker = pb.start()
    assert broker.close() == 0
    ea.EpochAuthority(cap=10)
    with pytest.raises(pb.BrokerUnavailable, match="not_started") as refused:
        pb.start()
    assert isinstance(refused.value, OSError) and refused.value.code == "not_started"


@needs_boundary
def test_a_broker_that_cannot_start_or_confirm_readiness_fails_closed():
    """No usable broker, no helper: an interpreter that cannot be started, or a program that never confirms
    readiness and no-new-privileges, is refused at start."""
    with pytest.raises(pb.BrokerUnavailable, match="not_started"):
        pb.start(python="/nonexistent/kalillac-python")
    with pytest.raises(pb.BrokerUnavailable, match="not_ready"):
        pb.start(python="/bin/true", timeout=20)


@needs_boundary
def test_brokered_helpers_exchange_data_and_report_exit_status_kill_and_timeout():
    """The documented subprocess subset, after activation: pipes in both directions, the real exit status, wait with
    a deadline (TimeoutExpired), and kill (the helper ends by SIGKILL)."""
    broker = pb.start()
    try:
        ea.EpochAuthority(cap=10)
        code, out = _brokered(broker, [sys.executable, "-I", "-c", _ECHO], b"abcdefghij")
        assert (code, out) == (10 % 7, b"jihgfedcba")
        process = broker.popen([sys.executable, "-I", "-c", _WAIT_FOR_EOF], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=None, cwd=None)
        assert process.stdout.read(7) == b"started" and process.poll() is None
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0.2)
        process.kill()
        assert process.wait(timeout=30) == -signal.SIGKILL and _gone(process.pid)
        process.stdin.close()
        process.stdout.close()
        quiet = broker.popen([sys.executable, "-I", "-c", "pass"], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=None, cwd=None)
        assert quiet.stdin is None and quiet.stdout is None and quiet.wait(timeout=30) == 0
    finally:
        broker.close()


@needs_boundary
def test_the_broker_refuses_every_request_outside_the_documented_subset():
    """Anything outside the documented subset is refused, never approximated: an inheritable descriptor set, captured
    standard error, a pre-exec function or any other option, or a malformed command."""
    broker = pb.start()
    try:
        ea.EpochAuthority(cap=10)
        interface, plain = broker.subprocess_interface(), {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE}
        for args, options, error in (
                ([sys.executable, "-c", "pass"], {**plain, "stderr": subprocess.PIPE}, ValueError),
                ([sys.executable, "-c", "pass"], {**plain, "stderr": subprocess.DEVNULL, "close_fds": False},
                 ValueError),
                ([sys.executable, "-c", "pass"], {**plain, "stderr": subprocess.DEVNULL, "preexec_fn": print},
                 TypeError),
                ([sys.executable, "-c", "pass"], {**plain, "stderr": subprocess.DEVNULL, "shell": True}, TypeError),
                (f"{sys.executable} -c pass", {**plain, "stderr": subprocess.DEVNULL}, ValueError),
                ([sys.executable, "-c", "pass"], {**plain, "stderr": subprocess.DEVNULL, "env": {"A": 1}}, ValueError)):
            with pytest.raises(error):
                interface.Popen(args, **options)
        assert _brokered(broker, [sys.executable, "-I", "-c", "pass"]) == (0, b"")     # still serving
    finally:
        broker.close()


@needs_boundary
def test_brokered_helpers_run_concurrently():
    """Sixteen threads of an activated process start helpers through one broker at once; every helper gets its own
    input back and its own exit status."""
    broker = pb.start()
    results, errors, start = {}, [], threading.Barrier(16)
    try:
        ea.EpochAuthority(cap=10)

        def work(index):
            try:
                start.wait(timeout=10)
                for round_ in range(3):
                    data = f"helper-{index}-{round_}-".encode() * (index + 1)
                    results[(index, round_)] = (_brokered(broker, [sys.executable, "-I", "-c", _ECHO], data),
                                                (len(data) % 7, data[::-1]))
            except Exception as error:                                  # noqa: BLE001 - asserted below
                errors.append(repr(error))

        threads = [threading.Thread(target=work, args=(i,)) for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=120)
    finally:
        broker.close()
    assert errors == [] and len(results) == 48 and all(got == expected for got, expected in results.values())


@needs_boundary
def test_the_broker_and_its_helpers_hold_no_privileges_and_nothing_of_this_process():
    """Least privilege: the broker and every helper run with no-new-privileges; a helper starts from a fresh image
    with exactly the environment it was given, only its three standard descriptors, and no filter of this process
    (the broker was started before activation)."""
    filters_before, _ = _seccomp_filters()
    broker = pb.start()
    try:
        ea.EpochAuthority(cap=10)
        assert _seccomp_filters()[0] == filters_before + 1 and _seccomp_filters(broker.pid) == (filters_before, 1)
        probe = ("import json, os; status = dict(l.split(':', 1) for l in open('/proc/self/status'));"
                 "print(json.dumps([int(status['NoNewPrivs']), int(status.get('Seccomp_filters', '0')),"
                 " sorted(int(fd) for fd in os.listdir('/proc/self/fd')), dict(os.environ)]))")
        code, out = _brokered(broker, [sys.executable, "-I", "-c", probe], env={"KALILLAC_HELPER": "1"})
        no_new_privs, filters, fds, environment = json.loads(out)
        assert code == 0 and no_new_privs == 1 and filters == filters_before
        assert fds[:3] == [0, 1, 2] and len(fds) == 4                    # the fourth: the listing's own descriptor
        assert {k: v for k, v in environment.items() if k != "LC_CTYPE"} == {"KALILLAC_HELPER": "1"}
    finally:
        broker.close()


@needs_boundary
def test_a_lost_broker_fails_closed():
    """A broker that goes away (killed here) is never replaced silently: the helper whose status can no longer be
    learned reports a failure status, every further launch is refused with BrokerUnavailable, and the file worker
    reports worker_failed. The orphaned helper ends when its pipes close."""
    from kalillac_files import worker
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    process = broker.popen([sys.executable, "-I", "-c", _WAIT_FOR_EOF], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, env=None, cwd=None)
    assert process.stdout.read(7) == b"started"
    os.kill(broker.pid, signal.SIGKILL)
    assert process.wait(timeout=10) == pb._LOST and broker.lost
    with pytest.raises(pb.BrokerUnavailable, match="lost"):
        broker.popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, env=None, cwd=None)
    worker.subprocess = broker.subprocess_interface()
    with pytest.raises(worker.WorkerError, match="worker_failed"):
        worker.run_generate(DOCUMENT, "md")
    process.stdin.close()
    process.stdout.close()
    assert _gone(process.pid)
    broker.close()


@needs_boundary
def test_closing_the_broker_ends_every_helper_it_started():
    """When the encrypting process closes the broker (or exits), the broker kills and reaps every helper it started
    and exits; nothing it started outlives it."""
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    helpers = [broker.popen([sys.executable, "-I", "-c", _WAIT_FOR_EOF], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, env=None, cwd=None) for _ in range(3)]
    assert [h.stdout.read(7) for h in helpers] == [b"started"] * 3
    assert broker.close() == 0 and _gone(broker.pid)
    assert all(h.wait(timeout=10) is not None and _gone(h.pid) for h in helpers)
    with pytest.raises(pb.BrokerUnavailable):
        broker.popen([sys.executable, "-c", "pass"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.DEVNULL, env=None, cwd=None)


# ---------------------------------------------------------------- S3-L: broker request and helper ownership

_MARK = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(float(sys.argv[2]))"


def _descriptors():
    return len(os.listdir("/proc/self/fd"))


def _marker(path):
    """(pid, still running) of a marker helper, or None if it never ran."""
    if not path.exists() or not path.read_text():
        return None
    pid = int(path.read_text())
    return pid, not _gone(pid, timeout=0.0)


def _settled(broker, timeout=10.0):
    """The broker's resources once every request and helper has been retired (or as they are at the timeout)."""
    deadline = time.monotonic() + timeout
    while True:
        resources = broker.resources()
        if (resources["requests"], resources["children"], resources["held_descriptors"]) == (0, 0, 0) \
                or time.monotonic() >= deadline:
            return resources
        time.sleep(0.02)


@contextlib.contextmanager
def _paused(broker):
    """The broker process is stopped for the duration (SIGSTOP), and always resumed."""
    os.kill(broker.pid, signal.SIGSTOP)
    try:
        yield
    finally:
        os.kill(broker.pid, signal.SIGCONT)


@needs_boundary
def test_repeated_brokered_requests_retire_every_record_and_descriptor():
    """Twelve sequential launches with pipes, after activation: each request record is retired with its reply and each
    helper's record with its exit, so nothing accumulates; every transferred descriptor is owned by the caller's file
    objects and gone once they are closed; after close the broker is reaped and only this process's own descriptors
    remain."""
    baseline = _descriptors()
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    for i in range(12):
        code, out = _brokered(broker, [sys.executable, "-I", "-c", _ECHO], f"request {i}".encode())
        assert (code, out) == (len(f"request {i}") % 7, f"request {i}".encode()[::-1])
        assert broker.resources()["requests"] == 0
    assert {k: v for k, v in _settled(broker).items() if k != "broker_running"} == {
        "requests": 0, "children": 0, "held_descriptors": 0, "lost": False, "closing": False}
    assert _descriptors() == baseline + 1                       # the control socket
    assert broker.close() == 0 and broker.resources()["broker_running"] is False
    assert _descriptors() == baseline and broker.stats["completed"] == 12


def _hold_replies(broker, release):
    """Holds every launch reply in the broker's reader until `release` is set; returns an event set once a held reply
    has been decided. The reply itself is real and unchanged."""
    real, decided = broker._deliver, threading.Event()

    def deliver(ident, message, fds):
        if "pid" in message:
            release.wait(10)
            try:
                return real(ident, message, fds)
            finally:
                decided.set()
        return real(ident, message, fds)
    broker._deliver = deliver
    return decided


class _Gate:
    """Wraps a request's event: after the caller's wait returns (as it would), `after` runs before the caller takes
    its decision - a deterministic stand-in for a scheduler delay at that exact point."""

    def __init__(self, real, after):
        self.real, self.after = real, after

    def wait(self, timeout=None):
        result = self.real.wait(timeout)
        self.after()
        return result

    def set(self):
        self.real.set()

    def is_set(self):
        return self.real.is_set()


@contextlib.contextmanager
def _gated_requests(after):
    real = pb._Request

    class Request(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.event = _Gate(self.event, after)

    pb._Request = Request
    try:
        yield
    finally:
        pb._Request = real


@needs_boundary
def test_a_late_reply_is_accounted_for_and_never_leaves_a_helper_or_a_descriptor(tmp_path):
    """Deadline and late reply, after activation. (1) The broker is paused past a launch's deadline: the caller gets
    BrokerUnavailable("timeout") at its deadline, and the resumed broker refuses the expired request, so the helper
    never runs. (2) The broker answers, but its reply is held back until after the caller's deadline: the caller
    gets "timeout", and the late reply is accounted for - its two descriptors are closed at once and its helper,
    still owned, is killed and its exit collected."""
    baseline = _descriptors()
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    expired = tmp_path / "expired"
    with _paused(broker):
        began = time.monotonic()
        with pytest.raises(pb.BrokerUnavailable, match="timeout"):
            broker.popen([sys.executable, "-I", "-c", _MARK, str(expired), "20"], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=None, cwd=None, timeout=0.3)
        assert time.monotonic() - began < 1.0
    assert _settled(broker)["requests"] == 0
    assert (broker.stats["late_replies"], broker.stats["late_descriptors_closed"],
            broker.stats["late_helpers_killed"]) == (1, 0, 0)  # the broker's "expired" answer, accounted for
    time.sleep(0.2)
    assert _marker(expired) is None                             # refused by the broker: it never ran

    late, release = tmp_path / "late", threading.Event()
    held = _hold_replies(broker, release)                       # the reply waits until the caller has given up
    with pytest.raises(pb.BrokerUnavailable, match="timeout"):
        broker.popen([sys.executable, "-I", "-c", _MARK, str(late), "20"], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=None, cwd=None, timeout=0.3)
    release.set()
    assert held.wait(5)
    resources = _settled(broker)
    assert (resources["requests"], resources["children"], resources["held_descriptors"]) == (0, 0, 0)
    assert (broker.stats["late_replies"], broker.stats["late_descriptors_closed"],
            broker.stats["late_helpers_killed"]) == (2, 2, 1)
    marker = _marker(late)
    assert marker is None or marker[1] is False                 # killed (it may not even have started)
    assert _descriptors() == baseline + 1
    assert broker.close() == 0 and _descriptors() == baseline


@needs_boundary
def test_blocked_communication_never_holds_a_caller_past_its_deadline():
    """Eight launches while the broker is paused and its channel fills up: every caller returns at its own deadline
    (BrokerUnavailable("timeout")), none waits on the blocked channel; once resumed, the broker refuses the expired
    requests, every record is retired and close is clean."""
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    results, threads = {}, []

    def launch(i):
        began = time.monotonic()
        try:
            broker.popen([sys.executable, "-I", "-c", "pass", "x" * 100_000], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=None, cwd=None, timeout=0.4)
            results[i] = ("started", time.monotonic() - began)
        except pb.BrokerUnavailable as error:
            results[i] = (error.code, time.monotonic() - began)

    with _paused(broker):
        for i in range(8):
            threads.append(threading.Thread(target=launch, args=(i,)))
            threads[-1].start()
        until = time.monotonic() + 3.0                              # one bound for all eight
        for thread in threads:
            thread.join(max(0.0, until - time.monotonic()))
        returned = {i: (code, round(seconds, 2)) for i, (code, seconds) in results.items()}
    for thread in threads:                                          # resumed: every caller has returned
        thread.join(30)
    assert len(returned) == 8 and all(code == "timeout" and seconds < 1.0 for code, seconds in returned.values()), \
        returned
    assert _settled(broker)["requests"] == 0
    assert broker.close() == 0 and broker.resources()["broker_running"] is False


@needs_boundary
def test_closing_with_a_launch_pending_cancels_it_and_ends_every_helper(tmp_path):
    """Ordinary close while a helper runs and another launch is queued in the paused broker: close refuses new
    launches at once, cancels the queued one (BrokerUnavailable("closed")), and returns 0 once the resumed broker has
    started, killed and reaped every helper - including the one it created for the cancelled launch - and exited."""
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    first = tmp_path / "first"
    running = broker.popen([sys.executable, "-I", "-c", _MARK, str(first), "20"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=None, cwd=None)
    deadline = time.monotonic() + 10
    while _marker(first) is None and time.monotonic() < deadline:
        time.sleep(0.02)
    box, queued = {}, tmp_path / "queued"

    def launch():
        try:
            broker.popen([sys.executable, "-I", "-c", _MARK, str(queued), "20"], stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=None, cwd=None, timeout=10)
            box["queued"] = "started"
        except pb.BrokerUnavailable as error:
            box["queued"] = error.code

    def close():
        box["close"] = broker.close()

    os.kill(broker.pid, signal.SIGSTOP)
    try:
        launcher = threading.Thread(target=launch)
        launcher.start()
        time.sleep(0.15)
        closer = threading.Thread(target=close)
        closer.start()
        time.sleep(0.15)
        began = time.monotonic()
        with pytest.raises(pb.BrokerUnavailable, match="closed"):
            broker.popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=None, cwd=None)
        assert time.monotonic() - began < 0.2                   # refused at admission, not after waiting
        launcher.join(5)
    finally:
        os.kill(broker.pid, signal.SIGCONT)
    closer.join(40)
    assert box == {"queued": "closed", "close": 0}
    assert running.wait(5) == -signal.SIGKILL and _gone(_marker(first)[0])
    time.sleep(0.5)
    marker = _marker(queued)
    assert marker is None or marker[1] is False
    resources = broker.resources()
    assert (resources["requests"], resources["children"], resources["held_descriptors"],
            resources["broker_running"]) == (0, 0, 0, False)


@needs_boundary
def test_concurrent_and_repeated_close_are_safe():
    """Four threads close the broker at once, and it is closed again afterwards: one shutdown, one status for every
    caller, nothing raised, and no launch admitted afterwards."""
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    statuses, errors = [], []

    def close():
        try:
            statuses.append(broker.close())
        except Exception as error:                                  # noqa: BLE001 - asserted below
            errors.append(repr(error))

    threads = [threading.Thread(target=close) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(40)
    assert errors == [] and statuses == [0, 0, 0, 0] and broker.close() == 0
    with pytest.raises(pb.BrokerUnavailable, match="closed"):
        broker.popen([sys.executable, "-c", "pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, env=None, cwd=None)


@needs_boundary
def test_the_broker_ends_and_reaps_a_helper_whose_reply_cannot_be_sent(monkeypatch):
    """Channel failure inside the broker, deterministically: the broker's service runs here (a dormant process),
    its peer sends one launch and goes away before the reply. The helper is registered before its reply is sent, so
    when that send fails the broker still kills and reaps it, and its service ends with status 1."""
    created = []
    real_popen = subprocess.Popen

    def recording(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        created.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", recording)
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    outcome = {}

    def serve():
        try:
            pb._serve(theirs.detach())
        except SystemExit as stop:
            outcome["status"] = stop.code

    service = threading.Thread(target=serve)
    service.start()
    assert json.loads(ours.recv(1 << 16))["ready"] is True
    ours.send(json.dumps({"op": "spawn", "id": 1, "args": [sys.executable, "-I", "-c", "import time; time.sleep(30)"],
                          "env": None, "cwd": None, "stdin": "pipe", "stdout": "pipe",
                          "deadline": time.monotonic() + 30}).encode())
    ours.close()                                                # gone before the reply can be delivered
    service.join(30)
    assert outcome == {"status": 1} and len(created) == 1
    assert created[0].returncode == -signal.SIGKILL and _gone(created[0].pid)


TRANSITIONS = ["observed_after_deadline", "cancelled_after_acceptance", "handoff_failure", "lost_after_acceptance",
               "handoff_wrapper_failure"]


@needs_boundary
@pytest.mark.parametrize("transition", TRANSITIONS)
def test_every_request_transition_ends_with_one_outcome_and_nothing_owned(transition, tmp_path, monkeypatch):
    """The request state machine at the transitions the independent review exercised, each made deterministic:
    observed_after_deadline - the reply is observed only after the caller's deadline (the caller's decision is held
      until then): it is never handed off; the caller gets "timeout" and the reply gets the late cleanup;
    cancelled_after_acceptance - the reply was accepted but close() begins before the caller takes it: the caller gets
      "closed", close releases the descriptors and the broker's shutdown ends the helper;
    handoff_failure - the second raw file cannot be constructed (its descriptor not yet owned by it): every
      descriptor and stream is released, the caller gets "handoff_failed", and the still-owned helper is killed and
      its record retired by its exit report;
    handoff_wrapper_failure - the raw file already owns the descriptor and its buffered wrapper fails: the raw file is
      closed and the descriptor is never closed again by number (released exactly once), same outcome otherwise;
    lost_after_acceptance - the broker dies between acceptance and handoff: the caller gets "lost" and the loss
      transition releases the descriptors (the orphaned helper is the documented abrupt-death limitation; ended here).
    In every case: exactly one outcome, no record or descriptor left, and the helper does not keep running."""
    baseline = _descriptors()
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    marker = tmp_path / "helper"
    args = [sys.executable, "-I", "-c", _MARK, str(marker), "20"]
    if transition == "observed_after_deadline":
        release = threading.Event()
        decided = _hold_replies(broker, release)
        hooks = _gated_requests(lambda: (release.set(), decided.wait(5)))
        timeout, expected = 0.3, "timeout"
    elif transition == "cancelled_after_acceptance":
        closer = threading.Thread(target=broker.close)

        def begin_close():
            closer.start()
            while not broker.resources()["closing"]:
                time.sleep(0.005)
        hooks, timeout, expected = _gated_requests(begin_close), 10, "closed"
    elif transition == "handoff_failure":                       # the second raw file is refused: fd not yet owned
        real_fileio, calls = io.FileIO, []

        def fileio(fd, *a, **k):
            calls.append(fd)
            if len(calls) == 2:
                raise OSError(errno.EMFILE, "synthetic: no stream")
            return real_fileio(fd, *a, **k)
        monkeypatch.setattr(io, "FileIO", fileio)
        hooks, timeout, expected = contextlib.nullcontext(), 10, "handoff_failed"
    elif transition == "handoff_wrapper_failure":               # the raw file owns the fd; its wrapper fails
        owned, closes, real_close = {}, [], os.close

        def reader(raw, *a, **k):
            owned["fd"] = raw.fileno()
            raise OSError(errno.ENOMEM, "synthetic: no buffer")

        def close(fd):
            closes.append(fd)
            return real_close(fd)
        monkeypatch.setattr(io, "BufferedReader", reader)
        monkeypatch.setattr(os, "close", close)
        hooks, timeout, expected = contextlib.nullcontext(), 10, "handoff_failed"
    else:
        def lose():
            os.kill(broker.pid, signal.SIGKILL)
            while not broker.lost:
                time.sleep(0.005)
        hooks, timeout, expected = _gated_requests(lose), 10, "lost"
    pids, deliver = [], broker._deliver

    def recording(ident, message, fds):                         # the helper's pid, from the real reply
        if "pid" in message:
            pids.append(message["pid"])
        return deliver(ident, message, fds)
    broker._deliver = recording
    with hooks, pytest.raises(pb.BrokerUnavailable) as refused:
        broker.popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=None,
                     cwd=None, timeout=timeout)
    monkeypatch.undo()
    assert refused.value.code == expected and len(pids) == 1
    if transition == "lost_after_acceptance":
        with contextlib.suppress(ProcessLookupError):
            os.kill(pids[0], signal.SIGKILL)                    # L-B1: abrupt broker death orphans its helper
    if transition == "cancelled_after_acceptance":
        closer.join(30)
    if transition == "handoff_wrapper_failure":                 # released exactly once - by its raw file
        with pytest.raises(OSError):
            os.fstat(owned["fd"])                               # closed ...
        assert owned["fd"] not in closes                        # ... and never closed a second time by number
    resources = _settled(broker)
    assert (resources["requests"], resources["children"], resources["held_descriptors"]) == (0, 0, 0), resources
    assert _gone(pids[0])
    status = broker.close()
    assert status == (-signal.SIGKILL if transition == "lost_after_acceptance" else 0)
    assert _descriptors() == baseline


_UNUSABLE_TIMEOUTS = [float("inf"), float("-inf"), float("nan"), 0, -1, 3600.5, 10 ** 1000, True, "1", None]


@needs_boundary
def test_unusable_timeouts_are_refused_before_anything_is_registered():
    """Admission: a launch timeout must be a finite int or float in (0, 3600] s. Every other value - infinite,
    not-a-number, zero, negative, too large, bool, text, None - is refused with ValueError before any record, helper
    record or descriptor exists; close() and start() refuse them likewise; and the same broker then serves a normal
    launch and closes cleanly."""
    baseline = _descriptors()
    for value in (float("inf"), 10 ** 1000):
        with pytest.raises(ValueError):
            pb.start(timeout=value)
    assert _descriptors() == baseline                           # nothing started, nothing opened
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    for value in _UNUSABLE_TIMEOUTS:
        with pytest.raises(ValueError):
            broker.popen([sys.executable, "-I", "-c", "pass"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, env=None, cwd=None, timeout=value)
        assert _owned(broker) == (0, 0, 0), value
    for value in (float("nan"), 10 ** 1000):
        with pytest.raises(ValueError):
            broker.close(timeout=value)
    assert broker.resources()["closing"] is False
    assert _brokered(broker, [sys.executable, "-I", "-c", "pass"]) == (0, b"")
    assert _owned(_settled_broker(broker)) == (0, 0, 0) and broker.stats["admitted"] == 1
    assert broker.close() == 0 and _descriptors() == baseline


STARTUP_FAILURES = ["process_not_started", "reader_not_started", "not_ready", "interrupted_before_ready"]


@needs_boundary
@pytest.mark.parametrize("failure", STARTUP_FAILURES)
def test_every_startup_failure_releases_what_it_acquired(failure, monkeypatch):
    """Broker startup is one acquisition. At each boundary where it can fail - the broker process cannot be started,
    its reader thread cannot be started, it never confirms readiness, or the readiness wait is interrupted - start()
    reports the failure truthfully (BrokerUnavailable not_started / not_ready, or the interruption itself), the
    channel is closed (descriptors back to the baseline) and every broker process it created has been reaped. A
    healthy start then works."""
    created, real_popen = [], subprocess.Popen

    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        created.append(process)
        return process

    baseline = _descriptors()
    monkeypatch.setattr(subprocess, "Popen", popen)
    options = {}
    if failure == "process_not_started":
        options, raised, code = {"python": "/nonexistent/kalillac-python"}, pb.BrokerUnavailable, "not_started"
    elif failure == "reader_not_started":
        real_start = threading.Thread.start

        def start(thread, *args, **kwargs):
            if thread.name == "kalillac-process-broker":
                raise RuntimeError("can't start new thread")
            return real_start(thread, *args, **kwargs)
        monkeypatch.setattr(threading.Thread, "start", start)
        raised, code = pb.BrokerUnavailable, "not_started"
    elif failure == "not_ready":
        options, raised, code = {"python": "/bin/true", "timeout": 20}, pb.BrokerUnavailable, "not_ready"
    else:
        def interrupted(self, timeout):
            raise KeyboardInterrupt
        monkeypatch.setattr(pb.Broker, "_ready", interrupted)
        raised, code = KeyboardInterrupt, None
    with pytest.raises(raised) as refused:
        pb.start(**options)
    monkeypatch.undo()
    assert code is None or refused.value.code == code
    if failure == "reader_not_started":
        assert isinstance(refused.value.__cause__, RuntimeError)
    assert [p.poll() is not None for p in created] == [True] * len(created)   # every created broker reaped
    assert _descriptors() == baseline
    healthy = pb.start()
    assert healthy.close() == 0 and _descriptors() == baseline


def _owned(broker):
    resources = broker.resources()
    return resources["requests"], resources["children"], resources["held_descriptors"]


def _settled_broker(broker):
    _settled(broker)
    return broker


FAILURES = ["submission_failure", "interrupted_while_pending", "interrupted_after_acceptance"]


@contextlib.contextmanager
def _interrupting_requests(interrupt):
    """A request's wait is interrupted at once, before any reply could arrive."""
    real = pb._Request

    class Request(real):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.event = types.SimpleNamespace(wait=lambda timeout=None: interrupt(), set=self.event.set,
                                               is_set=self.event.is_set)

    pb._Request = Request
    try:
        yield
    finally:
        pb._Request = real


@needs_boundary
@pytest.mark.parametrize("failure", FAILURES)
def test_a_failure_during_submission_or_waiting_leaves_nothing_owned(failure, monkeypatch):
    """Failures inside a launch after admission: an unexpected exception while submitting (nothing was sent: the
    records are retired), and an interruption while waiting - before any reply (the request is given up and its
    reply gets the late cleanup) or after the reply was accepted (its descriptors are closed and the still-owned
    helper is killed). The exception reaches the caller unchanged, nothing stays owned, no descriptor is left, and
    the same broker then serves a normal launch."""
    baseline = _descriptors()
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    args = [sys.executable, "-I", "-c", "import time; time.sleep(20)"]
    pids, deliver = [], broker._deliver

    def recording(ident, message, fds):
        if "pid" in message:
            pids.append(message["pid"])
        return deliver(ident, message, fds)
    broker._deliver = recording
    if failure == "submission_failure":
        def send(data, deadline):
            raise RuntimeError("synthetic submission failure")
        monkeypatch.setattr(broker, "_send", send)
        hooks, raised = contextlib.nullcontext(), RuntimeError
    elif failure == "interrupted_while_pending":
        def interrupt_at_once():
            os.kill(broker.pid, signal.SIGSTOP)                     # no reply before the interruption ...
            raise KeyboardInterrupt
        hooks, raised = _interrupting_requests(interrupt_at_once), KeyboardInterrupt
    else:
        def interrupt():
            raise KeyboardInterrupt
        hooks, raised = _gated_requests(interrupt), KeyboardInterrupt
    with hooks, pytest.raises(raised):
        broker.popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=None,
                     cwd=None, timeout=10)
    monkeypatch.undo()
    if failure == "interrupted_while_pending":
        os.kill(broker.pid, signal.SIGCONT)                     # ... which then arrives late
    assert _owned(_settled_broker(broker)) == (0, 0, 0)
    assert all(_gone(pid) for pid in pids)
    assert _brokered(broker, [sys.executable, "-I", "-c", "pass"]) == (0, b"")
    assert broker.close() == 0 and _descriptors() == baseline


@needs_boundary
def test_shutdown_delivers_the_exit_report_of_a_helper_reaped_just_before_it(monkeypatch):
    """Shutdown completion, in place: a helper exits with status 23 and is reaped, but its exit report is held back
    until after an ordinary shutdown has been received on a healthy channel. The helper and its reaper stay owned
    until the report is resolved, so the service sends it - the peer receives exit 23 before end of file - and only
    then closes the channel and ends with status 0."""
    entered, release, real_send = threading.Event(), threading.Event(), pb._Service.send

    def send(self, message, fds=()):
        if message.get("event") == "exit":
            entered.set()
            release.wait(5)
        return real_send(self, message, fds)

    monkeypatch.setattr(pb._Service, "send", send)
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    outcome = {}

    def serve():
        try:
            pb._serve(theirs.detach())
        except SystemExit as stop:
            outcome["status"] = stop.code

    service = threading.Thread(target=serve)
    service.start()
    assert json.loads(ours.recv(1 << 16))["ready"] is True
    ours.send(json.dumps({"op": "spawn", "id": 1, "args": [sys.executable, "-I", "-c", "raise SystemExit(23)"],
                          "env": None, "cwd": None, "stdin": "devnull", "stdout": "devnull",
                          "deadline": time.monotonic() + 30}).encode())
    assert entered.wait(10)                                     # reaped; its report is in flight
    assert set(pb._SERVICE.children) == {1} and set(pb._SERVICE.reapers) == {1}   # still accounted for
    ours.send(b'{"op": "shutdown", "id": 0}')
    time.sleep(0.3)
    release.set()
    received = []
    ours.settimeout(15)
    while True:
        data = ours.recv(1 << 16)
        if not data:
            break
        received.append(json.loads(data))
    service.join(15)
    ours.close()
    assert [m for m in received if m.get("event") == "exit"] == [{"event": "exit", "id": 1, "returncode": 23}]
    assert outcome == {"status": 0} and pb._SERVICE.children == {} and pb._SERVICE.reapers == {}


@needs_boundary
def test_completed_reapers_and_helpers_are_retired_during_service():
    """The broker's own state stays bounded during service: after sixteen helpers have run and been reported, the
    service (run in place) holds no helper record and no reaper - only live helpers are retained - and it still ends
    cleanly with status 0."""
    ours, theirs = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    outcome = {}

    def serve():
        try:
            pb._serve(theirs.detach())
        except SystemExit as stop:
            outcome["status"] = stop.code

    service = threading.Thread(target=serve)
    service.start()
    assert json.loads(ours.recv(1 << 16))["ready"] is True
    for ident in range(1, 17):
        ours.send(json.dumps({"op": "spawn", "id": ident, "args": [sys.executable, "-I", "-c", "pass"], "env": None,
                              "cwd": None, "stdin": "devnull", "stdout": "devnull",
                              "deadline": time.monotonic() + 30}).encode())
        while json.loads(ours.recv(1 << 16)) != {"event": "exit", "id": ident, "returncode": 0}:
            pass
    deadline = time.monotonic() + 5
    while (pb._SERVICE.children or pb._SERVICE.reapers) and time.monotonic() < deadline:
        time.sleep(0.01)
    retained = (len(pb._SERVICE.children), len(pb._SERVICE.reapers))
    ours.send(b'{"op": "shutdown", "id": 0}')
    service.join(30)
    ours.close()
    assert retained == (0, 0) and outcome == {"status": 0}


@needs_boundary
def test_a_close_caller_whose_wait_ends_first_gets_a_timeout_and_completion_is_shared():
    """Concurrent close with different deadlines: while the first close is still in progress (the broker paused), a
    second caller's 0.1 s wait ends with TimeoutError - never an unset result; once complete, the first caller, a
    later caller and a concurrent group all get the same integer status."""
    broker = pb.start()
    ea.EpochAuthority(cap=10)
    results = {}
    with _paused(broker):
        first = threading.Thread(target=lambda: results.__setitem__("first", broker.close(timeout=10)))
        first.start()
        time.sleep(0.2)
        with pytest.raises(TimeoutError):
            broker.close(timeout=0.1)
    first.join(30)
    later = []
    group = [threading.Thread(target=lambda: later.append(broker.close(timeout=5))) for _ in range(3)]
    for thread in group:
        thread.start()
    for thread in group:
        thread.join(30)
    assert results == {"first": 0} and later == [0, 0, 0] and broker.close() == 0


# ---------------------------------------------------------------- S3-L: the actual file worker

@needs_boundary
@pytest.mark.parametrize("fmt", WORKER_FORMATS)
def test_the_actual_file_worker_generates_through_the_broker_after_activation(fmt):
    """The real document worker (kalillac_files.worker, unchanged) after activation: started directly it fails
    closed (worker_failed: the kernel refuses its child); bound to the broker it generates exactly what it
    generated before activation."""
    from kalillac_files import worker
    reference = worker.run_generate(DOCUMENT, fmt)                  # before activation: the worker's own path
    broker = pb.start()
    try:
        ea.EpochAuthority(cap=10)
        with pytest.raises(worker.WorkerError, match="worker_failed"):
            worker.run_generate(DOCUMENT, fmt)
        worker.subprocess = broker.subprocess_interface()
        generated = worker.run_generate(DOCUMENT, fmt)
    finally:
        broker.close()
    assert (generated.filename, generated.media_type, generated.data) == (reference.filename, reference.media_type,
                                                                           reference.data)
    assert b"Quarterly Review" in generated.data and b"Revenue grew 12%." in generated.data


@needs_boundary
def test_the_actual_file_worker_runs_concurrently_with_sealing_and_recovers_from_timeouts():
    """Normal concurrency in an activated process: the worker's two concurrent slots generate repeatedly through
    the broker while other threads seal under the cap; a generation that exceeds its deadline is killed and
    reported as a timeout, and the worker keeps generating afterwards."""
    from kalillac_files import worker
    reference = worker.run_generate(DOCUMENT, "md")
    broker = pb.start()
    generated, sealed, errors, start = [], [], [], threading.Barrier(4)
    try:
        authority = ea.EpochAuthority(cap=1000)
        worker.subprocess = broker.subprocess_interface()

        def generate():
            try:
                start.wait(timeout=10)
                for _ in range(3):
                    generated.append(worker.run_generate(DOCUMENT, "md").data)
            except Exception as error:                                  # noqa: BLE001 - asserted below
                errors.append(repr(error))

        def seal():
            try:
                start.wait(timeout=10)
                for i in range(100):
                    sealed.append(authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, f"r{i}"))
            except Exception as error:                                  # noqa: BLE001 - asserted below
                errors.append(repr(error))

        threads = [threading.Thread(target=t) for t in (generate, generate, seal, seal)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=300)
        with pytest.raises(worker.WorkerError, match="timeout"):
            worker.run_generate(DOCUMENT, "md", timeout_seconds=0.001)
        after = worker.run_generate(DOCUMENT, "md").data
    finally:
        broker.close()
    assert errors == [] and generated == [reference.data] * 6 and after == reference.data
    assert len(sealed) == 200 and len(set(sealed)) == 200
    assert all(ef.open_record_with_dek(record, DEK, DEP, ACCT, 0x0601, {}).startswith("r") for record in sealed)


@needs_boundary
def test_a_restarted_service_starts_its_broker_activates_and_generates_documents():
    """Fresh start and restart with the real worker: each service process starts its broker before activation,
    activates its own authority, finds the direct worker path refused (worker_failed), generates through the broker,
    and closes it cleanly; the second start reads nothing from the first."""
    spec = json.dumps(DOCUMENT)
    first, second = _fresh("service", spec), _fresh("service", spec)
    for run in (first, second):
        assert run["established_before"] is False and run["established"] is True and run["fork"] == errno.EPERM
        assert run["direct_worker"] == "worker_failed" and run["broker_exit"] == 0
        assert run["brokered_worker"][0].endswith(".md") and "Quarterly Review" in run["brokered_worker"][1]
    assert first["brokered_worker"] == second["brokered_worker"] and first["epoch"] != second["epoch"]


@needs_boundary
def test_historical_reads_need_no_ticket_and_no_activation():
    """Outputs sealed by an activated process (a child forked before activation) are opened here without tickets;
    this process never activates and can still fork (it is dormant)."""
    def child():
        authority = ea.EpochAuthority(cap=10)
        record = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "history")
        wrapped = authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
        blob = authority.file_ticket(DEK, DEP, ACCT, 1).seal_file(FILE_ID, b"history file")
        return [record.hex(), wrapped.wrap_epoch.hex(), wrapped.wrap_nonce.hex(), wrapped.wrapped_dek.hex(), blob.hex()]

    result = _in_child(child)
    record, epoch, nonce, wrapped, blob = (bytes.fromhex(v) for v in result["value"])
    assert ef.open_record_with_dek(record, DEK, DEP, ACCT, 0x0601, {}) == "history"
    assert ef.unwrap_dek(ef.WrappedDek("kek-v1", epoch, nonce, wrapped), KEK, DEP, ACCT, 1) == DEK
    generation = ef.parse_kf2_header(blob, len(blob)).generation
    assert ef.open_file(blob, ef.derive_file_master(DEK, DEP, ACCT, 1), FILE_ID,
                        expected_generation=generation) == b"history file"
    assert not ea.lifecycle_established() and _duplication("os_fork") == ("created", None)


@needs_boundary
def test_a_child_of_an_activated_process_never_continues():
    """Defence in depth: should Python's fork hook ever run in a child of an activated process (the boundary makes
    that impossible), the child ends inside the hook (status 70) and never continues the parent's execution."""
    read, write = os.pipe()
    pid = os.fork()                                                  # before activation: allowed
    if pid == 0:
        try:
            os.close(read)
            ea._ACTIVE_PID = os.getppid()                            # as if the parent had been active at the fork
            ea._after_fork_in_child()
            os.write(write, b"continued")
        finally:
            os._exit(0)
    os.close(write)
    try:
        data = os.read(read, 64) if select.select([read], [], [], 10)[0] else b"deadline"
    finally:
        os.close(read)
        _, status = os.waitpid(pid, 0)
    assert data == b"" and os.WIFEXITED(status) and os.WEXITSTATUS(status) == 70


SCHEDULES = ["before_primitive-record", "before_primitive-wrap", "before_primitive-file", "before_return-record",
             "before_return-wrap", "before_return-file", "after_draw_check-record"]


@needs_boundary
@pytest.mark.parametrize("schedule", SCHEDULES)
def test_the_three_reproduced_schedules_are_refused_before_any_child_exists(schedule, monkeypatch):
    """The independently reproduced schedules, exactly: a real SIGUSR1 handler forks just before the encryption
    primitive (after the final spend check: finding A), just before the sealed result is returned (after the
    publication check: finding B), or just before a roll-over draw returns (after its process check: finding C).
    Each fork is refused in the caller; there is exactly one completed AEAD and one returned output per exercised
    reservation, all in this process, and every budget names this process."""
    edge, kind = schedule.split("-")
    log = count_completed_aead(monkeypatch)
    authority = ea.EpochAuthority(cap=1)
    if edge == "after_draw_check":
        assert _sealed(kind, _issued(authority, kind))[0] == "sealed"            # the cap is reached
        function, needle = ea.EpochAuthority._drawn, "return budget"
        operation = lambda: _issued(authority, kind)                             # noqa: E731
    else:
        ticket = _issued(authority, kind)
        function, needle = ({"before_primitive": (ea._Ticket._spend, "return self._secret"),
                             "before_return": (ea._Ticket._published, "return output")})[edge]
        operation = lambda: _sealed(kind, ticket)                                # noqa: E731
    lines, first = inspect.getsourcelines(function)
    site = first + next(i for i, line in enumerate(lines) if needle in line)
    state = {}

    def handler(signum, frame):
        try:
            pid = os.fork()
            if pid == 0:
                os._exit(0)
            os.waitpid(pid, 0)
            state["fork"] = ["created", None]
        except OSError as error:
            state["fork"] = ["refused", error.errno]

    def trace(frame, event, arg):
        if event == "line" and frame.f_code is function.__code__ and frame.f_lineno == site and "fork" not in state:
            signal.raise_signal(signal.SIGUSR1)
        return trace

    before = len(log)
    previous = signal.signal(signal.SIGUSR1, handler)
    sys.settrace(trace)
    try:
        result = operation()
    finally:
        sys.settrace(None)
        signal.signal(signal.SIGUSR1, previous)
    assert state["fork"] == ["refused", errno.EPERM]
    if edge == "after_draw_check":
        assert authority._budget.pid == os.getpid() and result.epoch == authority.current_epoch()
        result = _sealed(kind, result)
    assert result[0] == "sealed" and len(log) - before == 1 and {pid for pid, _, _ in log} == {os.getpid()}


isolate_tests(globals())
