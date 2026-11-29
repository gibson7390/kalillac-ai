"""S3 epoch authority under real threads and real forks (EP-1, EP-4, EP-5).

The fork cases need os.fork (the native-fork cases also need Linux libc) and run on the Linux CI job; on platforms
without them they are skipped and reported. Every child is bounded by a deadline and reaped.
Synthetic keys only.
"""
from __future__ import annotations

import collections
import ctypes
import inspect
import json
import os
import select
import signal
import sys
import threading
import time

import pytest

import kalillac_encryption_foundation as ef
import kalillac_epoch_authority as ea
from test_epoch_authority_tickets import ACCT, DEK, DEP, EPOCHS, FILE_ID, IDS, KEK, authenticating, counter

needs_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is not available on this platform")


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


# ---------------------------------------------------------------- real forks

def _in_child(fn, timeout=5, fork=None):
    """Run fn() in a forked child and return its JSON result. The child reports and exits with os._exit, so no
    pytest state runs in it. Bounded twice: an alarm in the child, and a deadline in the parent after which the
    child is killed and {"ok": False, "error": "deadline"} is returned. The child is reaped in every case."""
    read, write = os.pipe()
    pid = (fork or os.fork)()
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


needs_native_fork = pytest.mark.skipif(not sys.platform.startswith("linux"),
                                       reason="a native fork through libc is exercised on Linux only")


def _native_fork():
    """libc fork() called directly, so Python's fork hooks do not run: the unsupported transition (S3-2)."""
    fork = ctypes.PyDLL(None).fork
    fork.argtypes, fork.restype = [], ctypes.c_int
    return fork()


@needs_fork
def test_a_forked_child_gets_a_fresh_epoch_and_empty_counters():
    authority = ea.EpochAuthority(cap=10)
    parent = [authority.record_ticket(DEK, DEP, ACCT, 1) for _ in range(3)]
    child = _in_child(lambda: (lambda t: [t.epoch.hex(), t.sequence])(authority.record_ticket(DEK, DEP, ACCT, 1)))
    assert child["ok"]
    epoch_hex, sequence = child["value"]
    assert sequence == 1 and bytes.fromhex(epoch_hex) != parent[0].epoch
    after = authority.record_ticket(DEK, DEP, ACCT, 1)
    assert (after.epoch, after.sequence) == (parent[0].epoch, 4)          # the parent is unaffected


@needs_fork
# Forking while another thread holds the lock is the scenario under test (EP-5); Python's warning about forking a
# multi-threaded process is therefore expected here and only here.
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_lock_held_in_the_parent_at_fork_time_is_not_inherited():
    authority = ea.EpochAuthority(cap=10)
    held, release = threading.Event(), threading.Event()

    def hold():
        with authority._lock:
            held.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)
    try:
        child = _in_child(lambda: authority.record_ticket(DEK, DEP, ACCT, 1).sequence, timeout=3)
    finally:
        release.set()
        holder.join(timeout=5)
    assert child == {"ok": True, "value": 1}


@needs_fork
def test_a_parent_ticket_is_refused_in_the_child_even_while_its_lock_is_held():
    authority = ea.EpochAuthority(cap=10)
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)
    busy = authority.record_ticket(DEK, DEP, ACCT, 1)
    busy._lock.acquire()                                  # held across the fork
    try:
        refused = _in_child(lambda: ticket.seal_record(0x0601, {}, "Name"))
        refused_busy = _in_child(lambda: busy.seal_record(0x0601, {}, "Name"), timeout=3)
    finally:
        busy._lock.release()
    assert refused == {"ok": False, "error": "TicketRefused", "code": "foreign_process"}
    assert refused_busy == {"ok": False, "error": "TicketRefused", "code": "foreign_process"}
    assert ef.open_record_with_dek(ticket.seal_record(0x0601, {}, "Name"), DEK, DEP, ACCT, 0x0601, {}) == "Name"


@needs_fork
def test_the_process_authority_is_reset_in_the_child():
    parent = ea.process_authority()
    parent_epoch = parent.current_epoch()
    child = _in_child(lambda: [ea.process_authority() is parent, ea.process_authority().current_epoch().hex()])
    assert child["ok"] and child["value"][0] is True and bytes.fromhex(child["value"][1]) != parent_epoch
    assert ea.process_authority().current_epoch() == parent_epoch


@needs_fork
def test_concurrent_processes_have_disjoint_epochs():
    authority = ea.EpochAuthority(cap=10)
    epochs = {authority.current_epoch().hex()}
    for _ in range(3):
        child = _in_child(lambda: authority.record_ticket(DEK, DEP, ACCT, 1).epoch.hex())
        epochs.add(child["value"])
    assert len(epochs) == 4


@needs_fork
def test_rng_failure_in_the_child_refuses_until_an_epoch_can_be_drawn():
    draws = iter([EPOCHS[0]])

    def random(n):
        return next(draws)                                # exhausted after the parent's draw: the child's fails

    authority = ea.EpochAuthority(cap=10, random=random)
    child = _in_child(lambda: authority.record_ticket(DEK, DEP, ACCT, 1).sequence)
    assert child == {"ok": False, "error": "BudgetUnavailable", "code": "epoch_unavailable"}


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
    """S3-2. After a fork that bypassed the hook, the production accessor refuses before acquiring the inherited
    module lock (held: no deadlock; free: no silently created second authority)."""
    singleton = ea.process_authority()

    def child():
        try:
            ea.process_authority()
            outcome = "admitted"
        except ea.BudgetUnavailable as error:
            outcome = error.code
        return [outcome, ea._PROCESS is singleton]

    lock = ea._PROCESS_LOCK
    if module_lock == "held":
        lock.acquire()
    try:
        result = _in_child(child, timeout=3, fork=_native_fork)
    finally:
        if module_lock == "held":
            lock.release()
    assert result == {"ok": True, "value": ["process_changed", True]}
    assert ea.process_authority() is singleton                              # the parent is unaffected


@needs_native_fork
@pytest.mark.parametrize("locks", ["held", "free"])
def test_a_native_fork_refuses_every_admission_path_before_any_inherited_lock(locks):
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
            try:
                call()
                outcomes[name] = "admitted"
            except (ea.BudgetUnavailable, ea.TicketRefused) as error:
                outcomes[name] = error.code
        return outcomes

    held = [authority._lock, ticket._lock, ea._PROCESS_LOCK] if locks == "held" else []
    for lock in held:
        lock.acquire()
    try:
        result = _in_child(child, timeout=3, fork=_native_fork)
    finally:
        for lock in reversed(held):
            lock.release()
    assert result == {"ok": True, "value": {"record": "process_changed", "wrap": "process_changed",
                                            "file": "process_changed", "epoch": "process_changed",
                                            "new_authority": "process_changed", "inherited_ticket": "foreign_process"}}
    assert ef.open_record_with_dek(ticket.seal_record(0x0601, {}, "Name"), DEK, DEP, ACCT, 0x0601, {}) == "Name"


# ---------------------------------------------------------------- supported fork: locks held, failed child entropy

@needs_fork
@pytest.mark.filterwarnings("ignore:This process .* is multi-threaded:DeprecationWarning")
def test_a_supported_fork_with_the_module_lock_held_resets_the_process_authority():
    parent = ea.process_authority()
    parent_epoch = parent.current_epoch()
    held, release = threading.Event(), threading.Event()

    def hold():
        with ea._PROCESS_LOCK:
            held.set()
            release.wait(timeout=10)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(timeout=5)
    try:
        child = _in_child(lambda: [ea.process_authority() is parent, ea.process_authority().current_epoch().hex(),
                                   ea.process_authority().record_ticket(DEK, DEP, ACCT, 1).sequence], timeout=3)
    finally:
        release.set()
        holder.join(timeout=5)
    assert child["ok"], child
    same, epoch_hex, sequence = child["value"]
    assert same is True and sequence == 1 and bytes.fromhex(epoch_hex) != parent_epoch
    assert ea.process_authority() is parent and parent.current_epoch() == parent_epoch


@needs_fork
def test_a_failed_child_epoch_draw_refuses_records_wraps_and_files_until_an_epoch_is_drawn():
    """S3-3. The child's epoch source fails: every admission path refuses (KF2 file tickets included), the inherited
    ticket is refused, and once a draw succeeds record, wrap and file sealing are admitted under the child's epoch."""
    parent, recovered = os.getpid(), [False]

    def random(n):
        if os.getpid() != parent and not recovered[0]:
            raise OSError("synthetic child epoch source unavailable")
        return os.urandom(n)

    authority = ea.EpochAuthority(cap=10, random=random)
    inherited = authority.record_ticket(DEK, DEP, ACCT, 1)

    def child():
        seen = {"epoch_missing": authority.current_epoch() is None}
        for name, call in (("record", lambda: authority.record_ticket(DEK, DEP, ACCT, 1)),
                           ("wrap", lambda: authority.wrap_ticket(KEK, DEP, "kek-v1")),
                           ("file", lambda: authority.file_ticket(DEK, DEP, ACCT, 1)),
                           ("inherited_ticket", lambda: inherited.seal_record(0x0601, {}, "Name"))):
            try:
                call()
                seen[name] = "admitted"
            except (ea.BudgetUnavailable, ea.TicketRefused) as error:
                seen[name] = error.code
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
            epoch != inherited.epoch]
        return seen

    assert _in_child(child) == {"ok": True, "value": {
        "epoch_missing": True, "record": "epoch_unavailable", "wrap": "epoch_unavailable", "file": "epoch_unavailable",
        "inherited_ticket": "foreign_process", "after_recovery": [True] * 5}}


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


def _outcome(call):
    try:
        return call()
    except (ea.BudgetUnavailable, ea.TicketRefused) as error:
        return error.code
    except KeyboardInterrupt:
        return "interrupted"


@needs_fork
def test_an_interruption_at_any_point_of_the_child_reset_never_makes_inherited_state_usable():
    """B1. The parent uses its record and wrap keys once each at cap 1, then forks while holding the authority's,
    the process authority's and the module lock. The fork hook is interrupted at every line event it executes in the
    child, one child per boundary. In every child: each authority either still names the parent's process or is
    quiesced (fresh lock, no inherited budget); no record, wrap or process-authority output is under the parent's
    epoch (that would be a second use at cap 1, checked on the actual outputs); a file ticket is only ever admitted
    with an epoch of the child; the inherited ticket is refused; nothing blocks."""
    parent = os.getpid()

    def source(n):
        return EPOCHS[30] if os.getpid() == parent else os.urandom(n)

    authority = ea.EpochAuthority(cap=1, random=source)
    process = ea.process_authority()
    authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "parent")
    authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
    process_epoch = ef.parse_kr3(process.record_ticket(DEK, DEP, IDS[2], 1).seal_record(0x0601, {}, "p"), 0x0601).epoch
    inherited = authority.record_ticket(DEK, DEP, IDS[0], 1)
    inherited_locks = {"authority": authority._lock, "process": process._lock}

    def observe(state):
        def child():
            view = {"at": state["fired"], "events": state["n"]}
            for name, a in (("authority", authority), ("process", process)):
                if a._pid != os.getpid():
                    view[name] = "names_parent"
                else:
                    clean = a._lock is not inherited_locks[name] and (a._budget is None or a._budget.pid == os.getpid())
                    view[name] = "quiesced" if clean else "INHERITED_STATE_USABLE"

            def record():
                blob = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "child")
                assert ef.open_record_with_dek(blob, DEK, DEP, ACCT, 0x0601, {}) == "child"
                return "PARENT_EPOCH" if ef.parse_kr3(blob, 0x0601).epoch == EPOCHS[30] else "fresh"

            def wrap():
                wrapped = authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
                assert ef.unwrap_dek(wrapped, KEK, DEP, ACCT, 1) == DEK
                return "PARENT_EPOCH" if wrapped.wrap_epoch == EPOCHS[30] else "fresh"

            def file():
                authority.file_ticket(DEK, DEP, ACCT, 1).seal_file(FILE_ID, b"child")
                epoch = authority.current_epoch()
                return "PARENT_EPOCH" if epoch == EPOCHS[30] or epoch is None else "fresh"

            def accessor():
                blob = ea.process_authority().record_ticket(DEK, DEP, IDS[2], 1).seal_record(0x0601, {}, "child")
                return "PARENT_EPOCH" if ef.parse_kr3(blob, 0x0601).epoch == process_epoch else "fresh"

            for name, call in (("record", record), ("wrap", wrap), ("file", file), ("accessor", accessor),
                               ("inherited", lambda: inherited.seal_record(0x0601, {}, "x") and "SPENT")):
                view[name] = _outcome(call)
            return view
        return child

    def run(k):
        state = {}
        fork = _traced_fork(k, state, [authority._lock, process._lock, ea._PROCESS_LOCK])
        return _in_child(observe(state), timeout=3, fork=fork)

    calibration = run(0)
    assert calibration["ok"], calibration
    total = calibration["value"]["events"]
    assert total >= 10                                       # the trace saw the hook run in the child
    views, problems = [calibration["value"]], []
    for k in range(1, total + 1):
        if len(problems) >= 3:                               # enough to fail: a broken reset need not pay every deadline
            break
        result = run(k)
        if not result["ok"]:
            problems.append((k, result))
            continue
        v = result["value"]
        views.append(v)
        bad = [n for n in ("record", "wrap", "file", "accessor") if v[n] == "PARENT_EPOCH"]
        bad += [n for n in ("authority", "process") if v[n] == "INHERITED_STATE_USABLE"]
        bad += [] if v["inherited"] == "foreign_process" else ["inherited"]
        if bad:
            problems.append((k, v["at"], bad))
    assert problems == []
    outcomes = {v["record"] for v in views}
    assert "fresh" in outcomes and outcomes & {"process_changed", "epoch_unavailable"}   # both sides were exercised


@needs_fork
def test_an_interrupted_child_epoch_draw_never_reuses_the_parents_epoch():
    """B1, the independently reproduced schedule: the child's epoch draw raises KeyboardInterrupt inside the fork
    hook (which Python then ignores). The parent's keys are used once each at cap 1 and its locks are held at the
    fork. While the source keeps being interrupted nothing is admitted; once it recovers, record, wrap and file
    sealing are admitted under a fresh child epoch, verified on the actual outputs."""
    parent, healthy = os.getpid(), [False]

    def source(n):
        if os.getpid() == parent:
            return EPOCHS[31]
        if not healthy[0]:
            raise KeyboardInterrupt("synthetic interruption of the child's epoch draw")
        return os.urandom(n)

    authority = ea.EpochAuthority(cap=1, random=source)
    authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "parent")
    authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
    inherited = authority.record_ticket(DEK, DEP, IDS[0], 1)

    def child():
        seen = {"epoch": authority.current_epoch()}
        for name, call in (("record", lambda: authority.record_ticket(DEK, DEP, ACCT, 1)),
                           ("wrap", lambda: authority.wrap_ticket(KEK, DEP, "kek-v1")),
                           ("file", lambda: authority.file_ticket(DEK, DEP, ACCT, 1)),
                           ("inherited", lambda: inherited.seal_record(0x0601, {}, "x"))):
            seen[name] = _outcome(lambda: call() and "admitted")
        healthy[0] = True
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
            epoch not in (None, EPOCHS[31])]
        return seen

    with authority._lock, ea._PROCESS_LOCK:
        result = _in_child(child)
    assert result == {"ok": True, "value": {"epoch": None, "record": "interrupted", "wrap": "interrupted",
                                            "file": "interrupted", "inherited": "foreign_process",
                                            "after_recovery": [True] * 5}}


# ---------------------------------------------------------------- the operation lifecycle under real forks

def _fork_at(k, operation):
    """Run operation() with a trace that raises SIGUSR1 at its k-th line event inside the authority module; the
    signal handler forks - a supported Python fork while the operation is in progress (k = 0: count only).
    Returns (operation result or ["refused", code], child pid or None, line events seen)."""
    authority_file, state = ea.__file__, {"n": 0, "pid": None}

    def handler(signum, frame):
        state["pid"] = os.fork()

    def local(frame, event, arg):
        if event == "line" and state["pid"] is None:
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
    return result, state["pid"], state["n"]


def _split_at(k, operation, child_view, parent_view):
    """_fork_at, then both processes look at the result; the child reports through a pipe within a deadline and is
    reaped in every case."""
    read, write = os.pipe()
    result, pid, events = _fork_at(k, operation)
    if pid == 0:
        try:
            os.close(read)
            signal.alarm(4)
            os.write(write, json.dumps(child_view(result)).encode())
        finally:
            os._exit(0)
    os.close(write)
    parent = parent_view(result)
    if pid is None:
        os.close(read)
        return {"forked": False, "events": events, "parent": parent}
    try:
        if not select.select([read], [], [], 5.0)[0]:
            os.kill(pid, signal.SIGKILL)
            child = {"deadline": True}
        else:
            data = os.read(read, 1 << 20)
            child = json.loads(data) if data else {"no_observation": True}
    finally:
        os.close(read)
        os.waitpid(pid, 0)
    return {"forked": True, "parent": parent, "child": child}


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


@needs_fork
@pytest.mark.parametrize("kind", ["record", "wrap", "file"])
def test_a_fork_during_issuance_never_transfers_the_reservation_or_readiness_decision(kind):
    """Lifecycle: a real signal handler forks at every line event of the issuance (entry, validation and snapshots,
    readiness, reservation, epoch and counter selection, ticket construction), one child per boundary, cap 1. The
    parent always completes. The child may only ever seal under an operation it began itself: never a second output
    under the parent's key and epoch, and never a KF2 file (its epoch source always fails, so it has no readiness)."""
    parent_pid = os.getpid()

    def source(n):
        if kind == "file" and os.getpid() != parent_pid:
            raise OSError("synthetic: the child's epoch source is unavailable")
        return os.urandom(n)

    def run(k):
        authority = ea.EpochAuthority(cap=1, random=source)

        def view(ticket):
            return ["not_issued", ticket[1]] if isinstance(ticket, list) else _sealed(kind, ticket)
        return _split_at(k, lambda: _issued(authority, kind), view, view)

    total = run(0)["events"]
    assert total >= 10
    problems = []
    for k in range(1, total + 1):
        if len(problems) >= 3:
            break
        r = run(k)
        parent, child = r["parent"], r.get("child")
        if not r["forked"] or not isinstance(child, list):
            problems.append((k, "no observation", r))
        elif parent[0] != "sealed":
            problems.append((k, "parent did not complete", parent))
        elif kind == "file" and child[0] == "sealed":
            problems.append((k, "the child sealed a file without readiness of its own"))
        elif kind != "file" and child[0] == "sealed" and child[1] == parent[1]:
            problems.append((k, "two outputs under one key and epoch at cap 1"))
    assert problems == []


@needs_fork
@pytest.mark.parametrize("kind", ["record", "wrap", "file"])
def test_a_fork_during_sealing_never_publishes_a_second_encryption(kind, monkeypatch):
    """Lifecycle: a real signal handler forks at every line event of the seal (ticket consumption, encryption,
    result publication), one child per boundary. The child never returns an output other than a byte-identical copy
    of the parent's single encryption (a fork after publication). An encryption computed in the child is never
    published, and the window in which the child can compute one at all is a single boundary."""
    parent_pid, computed = os.getpid(), {"in_child": 0}
    name = {"record": "seal_record", "wrap": "wrap_dek", "file": "seal_file"}[kind]
    real = getattr(ef, name)

    def counted(*args):
        if os.getpid() != parent_pid:
            computed["in_child"] += 1
        return real(*args)

    monkeypatch.setattr(ef, name, counted)

    def run(k):
        ticket = _issued(ea.EpochAuthority(cap=1), kind)
        return _split_at(k, lambda: _sealed(kind, ticket), lambda res: [res, computed["in_child"]], lambda res: res)

    total = run(0)["events"]
    assert total >= 5
    problems, computed_in_child = [], []
    for k in range(1, total + 1):
        if len(problems) >= 3:
            break
        r = run(k)
        parent, child = r["parent"], r.get("child")
        if not r["forked"] or not isinstance(child, list):
            problems.append((k, "no observation", r))
            continue
        result, child_encryptions = child
        if parent[0] != "sealed":
            problems.append((k, "parent did not complete", parent))
        elif result[0] == "sealed" and result[2] != parent[2]:
            problems.append((k, "the child published a second encryption"))
        if result[0] == "refused" and child_encryptions:
            computed_in_child.append(k)
    assert problems == [] and len(computed_in_child) <= 1


@needs_fork
@pytest.mark.parametrize("kind", ["record", "wrap"])
def test_a_fork_inside_the_epoch_source_never_publishes_a_usable_budget(kind):
    """Lifecycle: the epoch source is caller code. Here it draws a value and then forks during a roll-over at cap 1,
    so both processes hold the same new epoch bytes. In the child the resumed operation is refused and publishes
    nothing, so the child's authority stays usable and draws its own epoch; no key and epoch is used in both
    processes (actual outputs, second identity), and the parent completes normally."""
    armed, forked = [False], {"pid": None}

    def source(n):
        value = os.urandom(n)
        if armed[0]:
            armed[0] = False
            forked["pid"] = os.fork()
        return value

    authority = ea.EpochAuthority(cap=1, random=source)
    assert _sealed(kind, _issued(authority, kind))[0] == "sealed"
    armed[0] = True
    read, write = os.pipe()
    try:
        ticket, outcome = _issued(authority, kind), "issued"           # cap reached: the roll-over draws and forks
    except (ea.BudgetUnavailable, ea.TicketRefused) as error:
        ticket, outcome = None, error.code
    if forked["pid"] == 0:
        try:
            os.close(read)
            signal.alarm(4)
            view = {"resumed": outcome, "second": _sealed(kind, _issued(authority, kind, IDS[1]), IDS[1])}
            os.write(write, json.dumps(view).encode())
        finally:
            os._exit(0)
    os.close(write)
    parent = {"resumed": outcome, "resumed_seal": _sealed(kind, ticket) if ticket else None,
              "second": _sealed(kind, _issued(authority, kind, IDS[1]), IDS[1])}
    try:
        child = json.loads(os.read(read, 1 << 20) or b"{}") if select.select([read], [], [], 5.0)[0] else {"deadline": True}
        if child.get("deadline"):
            os.kill(forked["pid"], signal.SIGKILL)
    finally:
        os.close(read)
        os.waitpid(forked["pid"], 0)
    assert parent["resumed"] == "issued" and parent["resumed_seal"][0] == "sealed"
    assert child.get("resumed") == "process_changed"
    assert child["second"][0] == parent["second"][0] == "sealed"
    assert child["second"][1] != parent["second"][1]
