"""S3 epoch authority under real threads and real forks (EP-1, EP-4, EP-5).

The fork cases need os.fork and run on the Linux CI job; on platforms without fork they are skipped and reported.
Synthetic keys only.
"""
from __future__ import annotations

import collections
import json
import os
import signal
import threading

import pytest

import kalillac_encryption_foundation as ef
import kalillac_epoch_authority as ea
from test_epoch_authority_tickets import ACCT, DEK, DEP, EPOCHS, counter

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

    authority._counts = GateDict(authority._counts)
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

def _in_child(fn, timeout=5):
    """Run fn() in a forked child and return its JSON result. The child reports and exits with os._exit, so no
    pytest state runs in it; an alarm turns a deadlock into a reported failure."""
    read, write = os.pipe()
    pid = os.fork()
    if pid == 0:                                         # child
        os.close(read)
        signal.alarm(timeout)
        try:
            payload = {"ok": True, "value": fn()}
        except BaseException as error:                   # noqa: BLE001 - reported to the parent
            payload = {"ok": False, "error": type(error).__name__, "code": getattr(error, "code", None)}
        os.write(write, json.dumps(payload).encode())
        os._exit(0)
    os.close(write)
    data = b""
    while chunk := os.read(read, 65536):
        data += chunk
    os.close(read)
    _, status = os.waitpid(pid, 0)
    assert os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0, f"child status {status}"
    return json.loads(data)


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
