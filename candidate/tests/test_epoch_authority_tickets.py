"""S3 epoch and usage-budget authority: tickets, caps, roll-over, refusal and historical reads (EP-1 to EP-8).

Synthetic keys and identifiers only. Caps are lowered per test; the production cap is asserted separately.

Every S3 test that activates an authority runs in its own process (see isolate_tests below): activation installs
the process lifecycle boundary (S3-L), which cannot be removed, so the test runner itself never activates and every
test starts from a dormant process, exactly like a freshly started service.
"""
from __future__ import annotations

import collections
import copy
import functools
import gc
import hashlib
import importlib
import inspect
import json
import os
import pickle
import select
import signal
import sys
import threading
import time
import traceback
import uuid

import pytest

import kalillac_encryption_foundation as ef
import kalillac_epoch_authority as ea

TEST_PROCESS_DEADLINE = 180                                         # seconds; the longest sweep takes a few
REPORTING_FAILED = 75             # the child's exit status when anything fails during or after its final reporting
_ABANDONED = set()                # threads the running test explicitly leaves behind (child-local, see abandon_thread)


# The only reviewed places that may abandon a thread: the bounded lock probe of the concurrency tests, and the
# runner's own synthetic self-check. Any other caller is refused (and test_epoch_authority_isolation pins the call
# sites statically, so the exemption cannot spread unnoticed).
ABANDONMENT_SITES = frozenset({("test_epoch_authority_concurrency", "_bounded"),
                               ("test_epoch_authority_tickets", "_synthetic.<locals>.body")})


def abandon_thread(thread):
    """Declares that the running test deliberately leaves `thread` behind - the bounded probe that proves a lock is
    held. Only such threads may still be running when a test passes; every other thread the test started must have
    finished first (see _in_fresh_process). Refused (AssertionError) outside ABANDONMENT_SITES."""
    caller = sys._getframe(1)
    site = (caller.f_globals.get("__name__", "").rpartition(".")[2], caller.f_code.co_qualname)
    if site not in ABANDONMENT_SITES:
        raise AssertionError(f"thread abandonment is reserved for the reviewed lock probes, not {site}")
    _ABANDONED.add(thread)


class _ThreadLedger:
    """Every thread *successfully* started in the test's process after the test began (child-local):
    ``threading.Thread.start`` is wrapped so that a thread is recorded right after its start returns - in the thread
    that started it, before that thread can finish. A failed start raises and records nothing. There is no lock:
    ``list.append`` is atomic in CPython, so a dormant fork can never inherit a held ledger lock."""

    def __init__(self):
        self.started = []
        real_start, started = threading.Thread.start, self.started

        def start(thread, *args, **kwargs):
            real_start(thread, *args, **kwargs)                  # a failed start raises here: nothing recorded
            started.append(thread)                               # recorded before its starter can finish

        threading.Thread.start = start

    def settle(self, before, until):
        """The stable completion boundary. Repeats until one complete pass finds every known, non-abandoned thread
        finished (waiting for each until the monotonic time `until`) AND no thread recorded since the pass began;
        returns [] then, or the names of threads still running (or still being started) at `until`.

        Why nothing can escape: a thread can only be started by a running thread, which records it before it can
        finish itself, and which is itself known - recorded, or listed by threading.enumerate() from the moment it
        started. When such a pass completes, every known thread is finished and none was recorded meanwhile, so the
        only threads still running are the wrapper's own and explicitly abandoned ones.

        A thread still in startup - listed by threading.enumerate() (CPython's _limbo) but not yet joinable, whether
        or not its identity is published yet, for example because its starter's Thread.start() wait was interrupted
        - is unresolved work: it is waited for until it becomes joinable (its _started event, CPython 3.12) and then
        until it finishes, both within `until`; one still starting at `until` is reported, never ignored and never
        joined early. A refused start is neither recorded nor enumerated: a snapshot entry that has not started is
        re-checked against both while it is waited for, and retires once absent from both (CPython has removed the
        refused attempt); one still listed stays subject to the bound."""
        current = threading.current_thread()

        def finished(thread):
            while not thread._started.is_set():
                if thread not in self.started and thread not in threading.enumerate():
                    return True                                  # refused: CPython removed the attempt; nothing ran
                remaining = until - time.monotonic()
                if remaining <= 0:
                    return False                                 # still starting at the bound: unresolved
                thread._started.wait(min(remaining, 0.01))       # re-checked: a refusal sets no event
            thread.join(max(0.0, until - time.monotonic()))
            return not thread.is_alive()

        def known():
            return {t for t in self.started[:len(self.started)] + threading.enumerate()
                    if t not in before and t is not current and t not in _ABANDONED}

        while True:
            seen = len(self.started)
            pending = known()
            unfinished = sorted(thread.name for thread in pending if not finished(thread))
            if unfinished:
                return unfinished
            if len(self.started) == seen and not known() - pending:
                return []
            if time.monotonic() >= until:
                return ["(threads still being started)"]


def _wait_for_exit(pid, deadline):
    """(wait status, observed in time). The child's end counts only if it is observed at or before the monotonic
    `deadline`: an end observed later - even of a child that had in fact ended earlier - is (status, False), since
    success is never established after expiry. (None, False): still running at the deadline."""
    pause = 0.001
    while True:
        done, status = os.waitpid(pid, os.WNOHANG)
        observed = time.monotonic()
        if done:
            return status, observed <= deadline
        remaining = deadline - observed
        if remaining <= 0:
            return None, False
        time.sleep(min(pause, remaining))
        pause = min(pause * 2, 0.02)


def _in_fresh_process(function):
    """Runs one test in a child forked from the (never activated) test runner, so that the test's activation, and
    the boundary it installs, end with that child. Where os.fork does not exist (Windows) every process is a fresh
    interpreter and activation installs nothing, so the test runs in the runner itself.

    One absolute deadline (TEST_PROCESS_DEADLINE from the start) covers the whole result lifecycle. All of the
    following must hold for a pass (or a skip):
    * test-owned activity is complete: every thread the test started - including threads started by its helpers,
      recorded by the child's _ThreadLedger - has finished, unless the test explicitly abandoned it (abandon_thread);
      before reporting a pass or a skip the child settles them at a stable boundary (_ThreadLedger.settle) until
      shortly before the deadline, and any still running make the test fail ("unfinished helper activity");
    * no thread of the test raised an uncaught exception and no exception was raised unraisably - checked after that
      wait, so a failure in a helper that was still finishing is seen; the child records them itself, because
      pytest's capture lives in the runner, which never sees the child's threads;
    * the child writes exactly one result frame, carrying a token drawn for this run, with an outcome of passed,
      skipped or failed; anything else (no frame, a partial or malformed frame, another token, extra data) fails;
    * final reporting succeeds: should writing the frame fail, or any uncaught exception or new unfinished thread
      appear during or after it, the child ends with REPORTING_FAILED instead of 0 - its final reconciliation checks
      the threads first and the exceptions after them, so a helper ending during the check is counted;
    * the child's termination is observed within the same deadline: exit status 0 and no signal. A result received
      in time does not count if the child is still running at the deadline (it is then killed), and no observation
      made after the deadline counts, even of a child that had already ended.
    A reported failure is never downgraded; the reported outcome and the exit status must agree. The child is killed
    if needed and reaped in every case."""
    @functools.wraps(function)
    def run(*args, **kwargs):
        if not hasattr(os, "fork"):
            return function(*args, **kwargs)
        assert not ea.lifecycle_established(), "the test runner itself must never activate"
        token = os.urandom(16).hex()
        deadline = time.monotonic() + TEST_PROCESS_DEADLINE         # CLOCK_MONOTONIC: the same in the child
        read, write = os.pipe()
        pid = os.fork()
        if pid == 0:
            status = REPORTING_FAILED
            try:
                os.close(read)
                uncaught = []
                threading.excepthook = lambda hook: uncaught.append("".join(traceback.format_exception(
                    hook.exc_type, hook.exc_value, hook.exc_traceback)))
                sys.unraisablehook = lambda hook: uncaught.append(f"unraisable in {hook.object!r}: " + "".join(
                    traceback.format_exception(hook.exc_type, hook.exc_value, hook.exc_traceback)))
                before = set(threading.enumerate())
                ledger = _ThreadLedger()                             # records every thread the test starts
                try:
                    function(*args, **kwargs)
                    outcome, detail = "passed", ""
                except pytest.skip.Exception as error:
                    outcome, detail = "skipped", str(error)
                except BaseException:                                # noqa: BLE001 - reported to the runner
                    outcome, detail = "failed", traceback.format_exc()
                margin = min(5.0, TEST_PROCESS_DEADLINE * 0.2)
                # Only a pass or a skip waits for the test's own activity; a failure is already reported as one.
                unfinished = ledger.settle(before, deadline - margin) if outcome != "failed" else []
                if unfinished:
                    outcome, detail = "failed", f"unfinished helper activity in the test's process: {unfinished}"
                if uncaught and outcome != "failed":
                    outcome, detail = "failed", "uncaught exception in the test's process:\n" + "\n".join(uncaught)
                seen = len(uncaught)
                data = json.dumps({"token": token, "outcome": outcome, "detail": detail}).encode()
                while data:
                    data = data[os.write(write, data):]
                os.close(write)
                # Final reconciliation at the stable boundary, threads first: a helper that finishes - or starts
                # another - during this check is seen by the ledger, and any exception it raised is recorded before
                # it finished, so the comparison below sees it.
                unfinished = ledger.settle(before, 0.0)
                if not unfinished and len(uncaught) == seen:
                    status = 0
            finally:
                os._exit(status)
        os.close(write)
        chunks, expired = [], False
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not select.select([read], [], [], remaining)[0]:
                    expired = True
                    break
                chunk = os.read(read, 1 << 16)
                if not chunk:
                    break
                chunks.append(chunk)
        finally:
            os.close(read)
            status, in_time = (None, False) if expired else _wait_for_exit(pid, deadline)
            if status is None:                                       # still running at the deadline
                os.kill(pid, signal.SIGKILL)
                _, status = os.waitpid(pid, 0)
            expired = not in_time                                    # no observation after the deadline counts
        clean = os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0
        try:
            frame = json.loads(b"".join(chunks))
            valid = (type(frame) is dict and set(frame) == {"token", "outcome", "detail"} and frame["token"] == token
                     and frame["outcome"] in ("passed", "skipped", "failed") and type(frame["detail"]) is str)
        except ValueError:
            frame, valid = None, False
        if valid and frame["outcome"] == "failed":
            pytest.fail(frame["detail"], pytrace=False)
        if expired:
            reported = f" (after reporting {frame['outcome']})" if valid else ""
            pytest.fail(f"the test process did not end within its deadline of {TEST_PROCESS_DEADLINE} s{reported}",
                        pytrace=False)
        if not valid:
            pytest.fail(f"the test process gave no valid result (wait status {status})", pytrace=False)
        if os.WIFEXITED(status) and os.WEXITSTATUS(status) == REPORTING_FAILED:
            pytest.fail(f"the test process reported {frame['outcome']} but failed during final reporting: an uncaught "
                        "exception or unfinished helper activity appeared while or after its result was written",
                        pytrace=False)
        if not clean:
            pytest.fail(f"the test process reported {frame['outcome']} but did not end cleanly (wait status {status})",
                        pytrace=False)
        if frame["outcome"] == "skipped":
            pytest.skip(frame["detail"])
    return run


def isolate_tests(namespace):
    """Wraps every test function of a module (identities, parameters and fixtures unchanged)."""
    for name, value in list(namespace.items()):
        if name.startswith("test_") and inspect.isfunction(value):
            namespace[name] = _in_fresh_process(value)


# Actual completed AEAD computations, counted at the foundation's primitive (independently of what the public API
# returns), with the process and a fingerprint of the key used.
AEAD_MODULES = ("kr3", "wrap", "kf2")


def count_completed_aead(monkeypatch):
    log = []
    for name in AEAD_MODULES:
        module = importlib.import_module(ef.__name__ + "." + name)
        real = module.aead_seal_with_nonce

        def completed(key, nonce, plaintext, aad, _real=real, _name=name):
            output = _real(key, nonce, plaintext, aad)
            log.append((os.getpid(), _name, hashlib.sha256(bytes(key)).hexdigest()))
            return output
        monkeypatch.setattr(module, "aead_seal_with_nonce", completed)
    return log


def _k(label: str) -> bytes:
    return hashlib.sha256(f"KALILLAC SYNTHETIC TEST KEY - NOT A REAL KEY - s3 {label}".encode()).digest()


DEK, DEK2, KEK = _k("dek"), _k("dek2"), _k("kek")
DEP, ACCT, ACCT2 = b"S3-DEPLOYMENT-01", b"S3-ACCOUNT-00001", b"S3-ACCOUNT-00002"
FILE_ID = "UzMtRklMRS1JRC0wMDAwMQ"
CONV = b"S3-CONVERSATION1"


def counter(values):
    """A deterministic epoch source for tests: each call returns the next 16-byte value."""
    it = iter(values)

    def random(n):
        return next(it)
    return random


EPOCHS = [bytes([i]) * 16 for i in range(1, 60)]


# ---------------------------------------------------------------- EP-2, EP-6: keys only through tickets

def test_record_ticket_seals_with_the_current_epoch_and_history_opens_without_a_ticket():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    ticket = authority.record_ticket(DEK, DEP, ACCT, 3)
    blob = ticket.seal_record(0x0601, {}, "Synthetic Name")
    header = ef.parse_kr3(blob, 0x0601)
    assert (header.epoch, header.dek_version, ticket.epoch, ticket.sequence) == (EPOCHS[0], 3, EPOCHS[0], 1)
    assert ef.open_record_with_dek(blob, DEK, DEP, ACCT, 0x0601, {}) == "Synthetic Name"


def test_metadata_purpose_0x0701_is_counted_under_the_same_record_epoch_key():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    first = authority.record_ticket(DEK, DEP, ACCT, 1)
    blob = first.seal_record(0x0701, {"file_id": FILE_ID, "generation": b"S3-GENERATION-01"}, b"{}")
    second = authority.record_ticket(DEK, DEP, ACCT, 1)
    assert (first.sequence, second.sequence) == (1, 2)
    assert ef.open_record_with_dek(blob, DEK, DEP, ACCT, 0x0701,
                                   {"file_id": FILE_ID, "generation": b"S3-GENERATION-01"}) == b"{}"


def test_wrap_ticket_writes_its_epoch_into_wrap_epoch_and_unwraps():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    ticket = authority.wrap_ticket(KEK, DEP, "kek-v1")
    wrapped = ticket.wrap_dek(ACCT, 1, DEK)
    assert wrapped.wrap_epoch == ticket.epoch == EPOCHS[0]
    assert ef.unwrap_dek(wrapped, KEK, DEP, ACCT, 1) == DEK


def test_rewrap_under_a_new_kek_version_is_its_own_epoch_key():
    authority = ea.EpochAuthority(cap=2, random=counter(EPOCHS))
    v1 = [authority.wrap_ticket(KEK, DEP, "kek-v1") for _ in range(2)]
    v2 = authority.wrap_ticket(_k("kek2"), DEP, "kek-v2")          # rewrap target: a separate counter
    assert [t.sequence for t in v1] == [1, 2] and v2.sequence == 1 and v2.epoch == EPOCHS[0]
    rewrapped = v2.wrap_dek(ACCT, 1, DEK)
    assert ef.unwrap_dek(rewrapped, _k("kek2"), DEP, ACCT, 1) == DEK


def test_file_ticket_allows_exactly_one_kf2_seal_with_a_fresh_generation():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    blobs = [authority.file_ticket(DEK, DEP, ACCT, 1).seal_file(FILE_ID, b"synthetic body") for _ in range(3)]
    master = ef.derive_file_master(DEK, DEP, ACCT, 1)
    generations = {ef.parse_kf2_header(b, len(b)).generation for b in blobs}
    assert len(generations) == 3
    assert all(ef.open_file(b, master, FILE_ID, expected_generation=b[9:25]) == b"synthetic body" for b in blobs)
    ticket = authority.file_ticket(DEK, DEP, ACCT, 1)
    ticket.seal_file(FILE_ID, b"x")
    with pytest.raises(ea.TicketRefused, match="spent"):
        ticket.seal_file(FILE_ID, b"x")


def test_tickets_never_expose_their_key():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)
    public = {name for name in dir(ticket) if not name.startswith("_")}
    assert public == {"epoch", "sequence", "spent", "seal_record"}
    assert DEK.hex() not in repr(ticket) and "redacted" not in repr(ticket)


# ---------------------------------------------------------------- EP-4: consumed before the seal, never refunded

def test_a_ticket_is_counted_when_issued_even_if_never_used():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    authority.record_ticket(DEK, DEP, ACCT, 1)
    authority.record_ticket(DEK, DEP, ACCT, 1)
    assert authority.record_ticket(DEK, DEP, ACCT, 1).sequence == 3


def test_a_failed_seal_spends_the_ticket_and_refunds_nothing():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)
    with pytest.raises(ef.InvalidInput):
        ticket.seal_record(0x0601, {}, "")                         # display name below its bound
    assert ticket.spent
    with pytest.raises(ea.TicketRefused, match="spent"):
        ticket.seal_record(0x0601, {}, "Name")
    assert authority.record_ticket(DEK, DEP, ACCT, 1).sequence == 2


def test_a_ticket_is_single_use():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)
    ticket.seal_record(0x0601, {}, "Name")
    with pytest.raises(ea.TicketRefused, match="spent"):
        ticket.seal_record(0x0601, {}, "Name")
    wrap = authority.wrap_ticket(KEK, DEP, "kek-v1")
    wrap.wrap_dek(ACCT, 1, DEK)
    with pytest.raises(ea.TicketRefused, match="spent"):
        wrap.wrap_dek(ACCT, 1, DEK)


def test_invalid_requests_consume_nothing():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    for bad in (lambda: authority.record_ticket(DEK, DEP, ACCT, 0), lambda: authority.record_ticket(b"short", DEP, ACCT, 1),
                lambda: authority.record_ticket(DEK, b"short", ACCT, 1), lambda: authority.wrap_ticket(KEK, DEP, "kek-v0")):
        with pytest.raises(ef.InvalidInput):
            bad()
    assert authority.record_ticket(DEK, DEP, ACCT, 1).sequence == 1
    assert authority.wrap_ticket(KEK, DEP, "kek-v1").sequence == 1


def test_counters_do_not_depend_on_ticket_or_key_lifetime():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    for _ in range(4):
        authority.record_ticket(DEK, DEP, ACCT, 1)
    gc.collect()
    assert authority.record_ticket(DEK, DEP, ACCT, 1).sequence == 5


def test_identities_are_normalized_so_a_uuid_and_its_bytes_share_one_counter():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    authority.record_ticket(DEK, uuid.UUID(bytes=DEP), uuid.UUID(bytes=ACCT), 1)
    assert authority.record_ticket(DEK, DEP, ACCT, 1).sequence == 2


def test_distinct_identities_have_distinct_counters():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    seqs = [authority.record_ticket(DEK, DEP, ACCT, 1).sequence, authority.record_ticket(DEK, DEP, ACCT2, 1).sequence,
            authority.record_ticket(DEK, DEP, ACCT, 2).sequence, authority.record_ticket(DEK, b"S3-DEPLOYMENT-02", ACCT, 1).sequence,
            authority.wrap_ticket(KEK, DEP, "kek-v1").sequence]
    assert seqs == [1, 1, 1, 1, 1]


# ---------------------------------------------------------------- EP-1, EP-3: cap and roll-over

def test_the_cap_rolls_the_process_over_to_a_new_epoch():
    authority = ea.EpochAuthority(cap=3, random=counter(EPOCHS))
    tickets = [authority.record_ticket(DEK, DEP, ACCT, 1) for _ in range(7)]
    assert [(t.epoch, t.sequence) for t in tickets] == [
        (EPOCHS[0], 1), (EPOCHS[0], 2), (EPOCHS[0], 3), (EPOCHS[1], 1), (EPOCHS[1], 2), (EPOCHS[1], 3), (EPOCHS[2], 1)]
    blobs = [t.seal_record(0x0601, {}, f"Name {i}") for i, t in enumerate(tickets)]
    assert [ef.open_record_with_dek(b, DEK, DEP, ACCT, 0x0601, {}) for b in blobs] == [f"Name {i}" for i in range(7)]


def test_roll_over_applies_to_every_key_of_the_process():
    authority = ea.EpochAuthority(cap=2, random=counter(EPOCHS))
    authority.wrap_ticket(KEK, DEP, "kek-v1")
    for _ in range(3):
        authority.record_ticket(DEK, DEP, ACCT, 1)              # the third rolls the epoch
    after = authority.wrap_ticket(KEK, DEP, "kek-v1")
    assert (after.epoch, after.sequence) == (EPOCHS[1], 1)


def test_the_production_cap_is_two_to_the_32():
    assert ea.CAP == 2 ** 32 and ea.EpochAuthority().cap == 2 ** 32


@pytest.mark.parametrize("cap", [0, -1, 2 ** 32 + 1, True, 1.0, "10"])
def test_invalid_caps_are_refused(cap):
    with pytest.raises(ValueError):
        ea.EpochAuthority(cap=cap)


# ---------------------------------------------------------------- EP-8: refusal only when no epoch can be drawn

def _failing(n):
    raise OSError("synthetic RNG failure")


@pytest.mark.parametrize("random", [_failing, lambda n: b"short", lambda n: None, lambda n: bytearray(16)])
def test_no_authority_without_an_epoch(random):
    with pytest.raises(ea.BudgetUnavailable) as excinfo:
        ea.EpochAuthority(cap=2, random=random)
    assert excinfo.value.code == "epoch_unavailable"


def test_rng_failure_at_roll_over_refuses_and_changes_nothing():
    draws = iter([EPOCHS[0], OSError("synthetic"), EPOCHS[1]])

    def random(n):
        value = next(draws)
        if isinstance(value, Exception):
            raise value
        return value

    authority = ea.EpochAuthority(cap=2, random=random)
    authority.record_ticket(DEK, DEP, ACCT, 1)
    authority.record_ticket(DEK, DEP, ACCT, 1)
    with pytest.raises(ea.BudgetUnavailable, match="epoch_unavailable"):
        authority.record_ticket(DEK, DEP, ACCT, 1)
    assert authority.current_epoch() == EPOCHS[0]
    retried = authority.record_ticket(DEK, DEP, ACCT, 1)            # the next request draws again
    assert (retried.epoch, retried.sequence) == (EPOCHS[1], 1)


def test_a_process_forked_without_the_hook_is_refused():
    authority = ea.EpochAuthority(cap=2, random=counter(EPOCHS))
    authority._pid = -1                                              # simulates a fork the hook did not see
    with pytest.raises(ea.BudgetUnavailable, match="process_changed"):
        authority.record_ticket(DEK, DEP, ACCT, 1)
    with pytest.raises(ea.BudgetUnavailable, match="process_changed"):
        authority.file_ticket(DEK, DEP, ACCT, 1)


# ---------------------------------------------------------------- immutability and copies

def test_tickets_are_immutable_and_cannot_be_copied():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)
    for action in (lambda: setattr(ticket, "_spent", False), lambda: setattr(ticket, "_secret", None),
                   lambda: delattr(ticket, "_spent")):
        with pytest.raises(AttributeError, match="ticket_immutable"):
            action()
    for action in (lambda: copy.copy(ticket), lambda: copy.deepcopy(ticket), lambda: pickle.dumps(ticket)):
        with pytest.raises(TypeError, match="ticket_not_copyable"):
            action()


def test_the_authority_cannot_be_copied():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    for action in (lambda: copy.copy(authority), lambda: copy.deepcopy(authority), lambda: pickle.dumps(authority)):
        with pytest.raises(TypeError, match="authority_not_copyable"):
            action()


# ---------------------------------------------------------------- EP-7: restart, restore, history

def test_history_stays_readable_across_epochs_restarts_and_wraps():
    first = ea.EpochAuthority(cap=2, random=counter(EPOCHS))
    old = [first.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0201, {"conversation_id": CONV}, f"T{i}") for i in range(5)]
    old_wrap = first.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
    restarted = ea.EpochAuthority(cap=2, random=counter(EPOCHS[20:]))   # a new process: new epochs, nothing restored
    new = restarted.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0201, {"conversation_id": CONV}, "T5")
    assert {ef.parse_kr3(b, 0x0201).epoch for b in old} == {EPOCHS[0], EPOCHS[1], EPOCHS[2]}
    assert ef.parse_kr3(new, 0x0201).epoch == EPOCHS[20]
    assert [ef.open_record_with_dek(b, DEK, DEP, ACCT, 0x0201, {"conversation_id": CONV}) for b in old + [new]] == \
        [f"T{i}" for i in range(6)]
    assert ef.unwrap_dek(old_wrap, KEK, DEP, ACCT, 1) == DEK


def test_a_missing_or_wrong_parent_key_cannot_read_history():
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    blob = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "Name")
    with pytest.raises(ef.IntegrityFailure):
        ef.open_record_with_dek(blob, DEK2, DEP, ACCT, 0x0601, {})


def test_the_process_authority_is_one_per_process_with_the_production_cap():
    first, second = ea.process_authority(), ea.process_authority()
    assert first is second and first.cap == 2 ** 32 and len(first.current_epoch()) == 16


# ---------------------------------------------------------------- frozen inputs: what is counted is what is used

IDS = (b"S3-IDENTIFIER-AA", b"S3-IDENTIFIER-BB", b"S3-IDENTIFIER-CC")
MATERIALS = (DEK, DEK2, _k("third parent"))
FROZEN_CASES = ["record-deployment", "record-account", "record-dek", "wrap-deployment", "wrap-kek"]


def issue_while_the_counter_waits(authority, issue, shared, replacement):
    """Issue in a worker that is held at the authority's lock after it has entered _consume (so after the counted
    identity is fixed), change the caller's buffer while it waits, then let it finish."""
    entered, box = threading.Event(), {}

    def worker():
        def trace(frame, event, arg):
            if event == "call" and frame.f_code is ea.EpochAuthority._consume.__code__:
                entered.set()
            return None
        sys.settrace(trace)
        try:
            box["ticket"] = issue()
        finally:
            sys.settrace(None)

    with authority._lock:
        thread = threading.Thread(target=worker)
        thread.start()
        assert entered.wait(5)
        shared[:] = replacement
    thread.join(10)
    return box["ticket"]


def authenticating(kind, output, candidates):
    """Ground truth from the output itself: the candidate identities under which it actually authenticates."""
    names = []
    for name, (parent, dep, acct) in candidates.items():
        try:
            if kind == "record":
                ef.open_record_with_dek(output, parent, dep, acct, 0x0601, {})
            else:
                assert ef.unwrap_dek(output, parent, dep, ACCT, 1) == DEK
            names.append(name)
        except ef.IntegrityFailure:
            pass
    return names


def output_epoch(kind, output):
    return ef.parse_kr3(output, 0x0601).epoch if kind == "record" else output.wrap_epoch


@pytest.mark.parametrize("case", FROZEN_CASES)
def test_an_input_changed_during_reservation_is_used_exactly_as_it_was_counted(case):
    """S3-1. The caller's identifier (or parent key) is a bytearray that changes while the request waits inside the
    counter, and again after the ticket is issued. The ticket must seal under the value it was validated and counted
    for, so each actual key (recovered by opening the outputs) is used at most cap = 1 times per epoch."""
    kind, field = case.split("-")
    authority = ea.EpochAuthority(cap=1, random=counter(EPOCHS))
    values = MATERIALS if field in ("dek", "kek") else IDS
    shared = bytearray(values[0])
    parent = KEK if kind == "wrap" else DEK

    def request(value):
        if kind == "record":
            return authority.record_ticket(*{"deployment": (DEK, value, ACCT), "account": (DEK, DEP, value),
                                             "dek": (value, DEP, ACCT)}[field], 1)
        return authority.wrap_ticket(*{"deployment": (KEK, value), "kek": (value, DEP)}[field], "kek-v1")

    first = issue_while_the_counter_waits(authority, lambda: request(shared), shared, values[1])
    second = request(values[1])
    shared[:] = values[2]                                      # after issue, before the seal: no effect either
    outputs = [t.seal_record(0x0601, {}, "Name") if kind == "record" else t.wrap_dek(ACCT, 1, DEK)
               for t in (first, second)]

    def candidate(value):
        if field in ("dek", "kek"):
            return (value, DEP, ACCT)
        return (parent, value, ACCT) if field == "deployment" else (parent, DEP, value)

    candidates = {name: candidate(v) for name, v in zip("ABC", values)}
    under = [authenticating(kind, o, candidates) for o in outputs]
    assert under == [["A"], ["B"]]
    uses = collections.Counter((u[0], output_epoch(kind, o)) for u, o in zip(under, outputs))
    assert max(uses.values()) == 1 == authority.cap


@pytest.mark.parametrize("kind", ["record", "wrap"])
def test_at_cap_one_every_use_has_its_own_epoch_on_the_actual_outputs(kind):
    authority = ea.EpochAuthority(cap=1, random=counter(EPOCHS))
    tickets = [authority.record_ticket(DEK, DEP, ACCT, 1) if kind == "record"
               else authority.wrap_ticket(KEK, DEP, "kek-v1") for _ in range(5)]
    outputs = [t.seal_record(0x0601, {}, f"N{i}") if kind == "record" else t.wrap_dek(ACCT, 1, DEK)
               for i, t in enumerate(tickets)]
    assert [output_epoch(kind, o) for o in outputs] == EPOCHS[:5]
    assert [t.sequence for t in tickets] == [1] * 5
    if kind == "record":
        assert [ef.open_record_with_dek(o, DEK, DEP, ACCT, 0x0601, {}) for o in outputs] == [f"N{i}" for i in range(5)]
    else:
        assert all(ef.unwrap_dek(o, KEK, DEP, ACCT, 1) == DEK for o in outputs)


def test_an_interruption_after_sealing_consumes_the_use_and_the_ticket(monkeypatch):
    """The AEAD ran and its output exists, then the call was interrupted: the use stays counted, the ticket stays
    spent (no retry of the same ticket), and the next ticket at cap 1 is in a fresh epoch."""
    authority = ea.EpochAuthority(cap=1, random=counter(EPOCHS))
    ticket = authority.record_ticket(DEK, DEP, ACCT, 1)
    real, produced = ef.seal_record, []

    def interrupted(*args):
        produced.append(real(*args))
        raise RuntimeError("synthetic interruption after sealing")

    monkeypatch.setattr(ef, "seal_record", interrupted)
    with pytest.raises(RuntimeError):
        ticket.seal_record(0x0601, {}, "Sealed then interrupted")
    monkeypatch.undo()
    with pytest.raises(ea.TicketRefused, match="spent"):
        ticket.seal_record(0x0601, {}, "Retry")
    after = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "Next")
    assert ef.open_record_with_dek(produced[0], DEK, DEP, ACCT, 0x0601, {}) == "Sealed then interrupted"
    assert (ef.parse_kr3(produced[0], 0x0601).epoch, ef.parse_kr3(after, 0x0601).epoch) == (EPOCHS[0], EPOCHS[1])


def test_no_ticket_of_any_kind_is_issued_while_no_epoch_can_be_drawn():
    """S3-3, on every platform: an authority holding no epoch (its budget discarded, as the readiness rule must
    handle wherever that state could arise) with a failing epoch source. Record, wrap and KF2 file tickets all refuse;
    once a draw succeeds, all three are admitted under the new epoch."""
    source, healthy = iter(EPOCHS), [True]

    def random(n):
        if not healthy[0]:
            raise OSError("synthetic epoch source unavailable")
        return next(source)

    authority = ea.EpochAuthority(cap=10, random=random)
    healthy[0] = False
    authority._budget = None                                         # no epoch: the next request must draw one
    assert authority.current_epoch() is None
    for issue in (lambda: authority.record_ticket(DEK, DEP, ACCT, 1), lambda: authority.wrap_ticket(KEK, DEP, "kek-v1"),
                  lambda: authority.file_ticket(DEK, DEP, ACCT, 1)):
        with pytest.raises(ea.BudgetUnavailable, match="epoch_unavailable"):
            issue()
    healthy[0] = True
    record = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "Recovered")
    wrapped = authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
    blob = authority.file_ticket(DEK, DEP, ACCT, 1).seal_file(FILE_ID, b"Recovered file")
    assert authority.current_epoch() == EPOCHS[1] == ef.parse_kr3(record, 0x0601).epoch == wrapped.wrap_epoch
    assert ef.open_record_with_dek(record, DEK, DEP, ACCT, 0x0601, {}) == "Recovered"
    master = ef.derive_file_master(DEK, DEP, ACCT, 1)
    generation = ef.parse_kf2_header(blob, len(blob)).generation
    assert ef.open_file(blob, master, FILE_ID, expected_generation=generation) == b"Recovered file"


# ---------------------------------------------------------------- the input boundary (B2): exact forms only

class ShortBytesConvertingToAKey(bytes):
    """The independently found case: one real byte, but bytes() of it gives a valid 32-byte key."""

    def __bytes__(self):
        return DEK


class PlainBytesSubclass(bytes):
    pass


class BytearrayConvertingToOtherBytes(bytearray):
    def __bytes__(self):
        return DEK2


class IdentifierConvertingToAnother(bytes):
    def __bytes__(self):
        return b"S3-CONVERTED-ID!"


class UUIDSubclass(uuid.UUID):
    pass


class TextSubclass(str):
    pass


# (path, field, value, refusal code, does the foundation itself refuse this value?)
UNSUPPORTED = {
    "record-dek-short_subclass_converting": ("record", "dek", ShortBytesConvertingToAKey(b"x"), "key_length", True),
    "wrap-kek-short_subclass_converting": ("wrap", "kek", ShortBytesConvertingToAKey(b"x"), "key_length", True),
    "file-dek-short_subclass_converting": ("file", "dek", ShortBytesConvertingToAKey(b"x"), "key_length", True),
    "record-dek-plain_bytes_subclass": ("record", "dek", PlainBytesSubclass(DEK), "key_length", False),
    "wrap-kek-bytearray_subclass_converting": ("wrap", "kek", BytearrayConvertingToOtherBytes(KEK), "key_length", False),
    "file-dek-memoryview": ("file", "dek", memoryview(DEK), "key_length", True),
    "record-deployment-bytes_subclass_converting": ("record", "deployment", IdentifierConvertingToAnother(DEP), "uuid", False),
    "record-account-uuid_subclass": ("record", "account", UUIDSubclass(bytes=ACCT), "uuid", False),
    "wrap-deployment-uuid_text": ("wrap", "deployment", str(uuid.UUID(bytes=DEP)), "uuid", True),
    "file-account-bytes_subclass_converting": ("file", "account", IdentifierConvertingToAnother(ACCT), "uuid", False),
    "wrap-kek_version-text_subclass": ("wrap", "kek_version", TextSubclass("kek-v1"), "kek_version", False),
}


def _request(authority, path, field, value):
    if path == "record":
        args = {"dek": (value, DEP, ACCT), "deployment": (DEK, value, ACCT), "account": (DEK, DEP, value)}[field]
        return authority.record_ticket(*args, 1)
    if path == "file":
        args = {"dek": (value, DEP, ACCT), "deployment": (DEK, value, ACCT), "account": (DEK, DEP, value)}[field]
        return authority.file_ticket(*args, 1)
    args = {"kek": (value, DEP, "kek-v1"), "deployment": (KEK, value, "kek-v1"), "kek_version": (KEK, DEP, value)}[field]
    return authority.wrap_ticket(*args)


def _foundation(path, field, value):
    if path == "wrap":
        args = {"kek": (value, DEP, "kek-v1"), "deployment": (KEK, value, "kek-v1"), "kek_version": (KEK, DEP, value)}[field]
        return lambda: ef.derive_wrap_key(*args, EPOCHS[0])
    args = {"dek": (value, DEP, ACCT), "deployment": (DEK, value, ACCT), "account": (DEK, DEP, value)}[field]
    return (lambda: ef.derive_record_key(*args, 1, EPOCHS[0])) if path == "record" else (
        lambda: ef.derive_file_master(*args, 1))


@pytest.mark.parametrize("case", sorted(UNSUPPORTED))
def test_unsupported_input_forms_are_refused_before_anything_is_counted(case):
    """B2. Only exact bytes, bytearray, uuid.UUID and str are frozen; a subclass (which can convert itself into other
    bytes) or any other form is refused with the foundation's code for that field, never converted. Where the
    foundation itself refuses the value, the codes are identical; nothing is consumed either way."""
    path, field, value, code, foundation_refuses = UNSUPPORTED[case]
    authority = ea.EpochAuthority(cap=1, random=counter(EPOCHS))
    with pytest.raises(ef.InvalidInput) as refused:
        _request(authority, path, field, value)
    assert refused.value.code == code
    if foundation_refuses:
        with pytest.raises(ef.InvalidInput) as direct:
            _foundation(path, field, value)()
        assert direct.value.code == code
    else:
        _foundation(path, field, value)()          # a subclass the foundation accepts: the authority is stricter
    if path != "file":                             # nothing was counted: the canonical request is still the first
        first = _request(authority, path, "deployment", DEP)
        assert (first.epoch, first.sequence) == (EPOCHS[0], 1)


SUPPORTED_FORMS = {
    "exact_bytes": (DEK, KEK, DEP, ACCT),
    "exact_bytearray": (bytearray(DEK), bytearray(KEK), bytearray(DEP), bytearray(ACCT)),
    "exact_uuid": (DEK, KEK, uuid.UUID(bytes=DEP), uuid.UUID(bytes=ACCT)),
    "mixed": (bytearray(DEK), KEK, uuid.UUID(bytes=DEP), bytearray(ACCT)),
}


@pytest.mark.parametrize("form", sorted(SUPPORTED_FORMS))
def test_supported_input_forms_are_frozen_and_their_outputs_authenticate(form):
    """B2 positive: each supported form is admitted on every path, frozen, counted under its canonical identity
    (shared with the plain bytes form) and its outputs authenticate under the canonical values."""
    dek, kek, dep, acct = SUPPORTED_FORMS[form]
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    record = authority.record_ticket(dek, dep, acct, 1)
    wrap = authority.wrap_ticket(kek, dep, "kek-v1")
    blob = authority.file_ticket(dek, dep, acct, 1).seal_file(FILE_ID, b"supported")
    for buffer in (dek, kek, dep, acct):            # changing a caller's bytearray afterwards changes nothing
        if isinstance(buffer, bytearray):
            buffer[:] = bytes(len(buffer))
    assert ef.open_record_with_dek(record.seal_record(0x0601, {}, "N"), DEK, DEP, ACCT, 0x0601, {}) == "N"
    assert ef.unwrap_dek(wrap.wrap_dek(ACCT, 1, DEK), KEK, DEP, ACCT, 1) == DEK
    generation = ef.parse_kf2_header(blob, len(blob)).generation
    master = ef.derive_file_master(DEK, DEP, ACCT, 1)
    assert ef.open_file(blob, master, FILE_ID, expected_generation=generation) == b"supported"
    assert authority.record_ticket(DEK, DEP, ACCT, 1).sequence == 2
    assert authority.wrap_ticket(KEK, DEP, "kek-v1").sequence == 2


def test_a_budget_drawn_in_another_process_is_never_used():
    """B1, on every platform: an epoch counts as this process's only if this process drew it. A budget that names
    another process is never used by any admission path, whatever else was reset; the diagnostic reports no epoch."""
    authority = ea.EpochAuthority(cap=10, random=counter(EPOCHS))
    authority._budget = ea._Budget(EPOCHS[0], os.getpid() + 1)
    for issue in (lambda: authority.record_ticket(DEK, DEP, ACCT, 1), lambda: authority.wrap_ticket(KEK, DEP, "kek-v1"),
                  lambda: authority.file_ticket(DEK, DEP, ACCT, 1)):
        with pytest.raises(ea.BudgetUnavailable, match="process_changed"):
            issue()
    assert authority.current_epoch() is None


# ---------------------------------------------------------------- the operation lifecycle (simulated on every platform)

def _issue_kind(authority, kind):
    if kind == "record":
        return authority.record_ticket(DEK, DEP, ACCT, 1)
    if kind == "wrap":
        return authority.wrap_ticket(KEK, DEP, "kek-v1")
    return authority.file_ticket(DEK, DEP, ACCT, 1)


def _seal_kind(kind, ticket):
    """Seal with the ticket and prove the output authenticates; returns the output's epoch (None for KF2)."""
    if kind == "record":
        out = ticket.seal_record(0x0601, {}, "N")
        assert ef.open_record_with_dek(out, DEK, DEP, ACCT, 0x0601, {}) == "N"
        return ef.parse_kr3(out, 0x0601).epoch
    if kind == "wrap":
        out = ticket.wrap_dek(ACCT, 1, DEK)
        assert ef.unwrap_dek(out, KEK, DEP, ACCT, 1) == DEK
        return out.wrap_epoch
    out = ticket.seal_file(FILE_ID, b"F")
    generation = ef.parse_kf2_header(out, len(out)).generation
    assert ef.open_file(out, ef.derive_file_master(DEK, DEP, ACCT, 1), FILE_ID, expected_generation=generation) == b"F"
    return None


@pytest.mark.parametrize("kind", ["record", "wrap", "file"])
def test_an_operation_keeps_its_originating_process_across_a_transition(kind, monkeypatch):
    """Lifecycle (defence in depth), simulated on every platform: right after the reservation (record, wrap) or the
    readiness decision (file), the process changes - os.getpid reports another process, as it would in a child that
    S3-L makes impossible. The ticket the operation then constructs must name the reserving process: refused where
    the process reports another identity, usable back in the reserving process (actual output)."""
    authority = ea.EpochAuthority(cap=1, random=counter(EPOCHS))
    other = os.getpid() + 1
    name = "_admit_locked" if kind == "file" else "_consume"
    original = getattr(ea.EpochAuthority, name)

    def then_transition(self, *args):
        result = original(self, *args)
        monkeypatch.setattr(os, "getpid", lambda: other)
        return result

    monkeypatch.setattr(ea.EpochAuthority, name, then_transition)
    ticket = _issue_kind(authority, kind)
    with pytest.raises(ea.TicketRefused, match="foreign_process"):
        _seal_kind(kind, ticket)
    monkeypatch.undo()                                       # back in the reserving process
    epoch = _seal_kind(kind, ticket)
    assert epoch == (None if kind == "file" else EPOCHS[0])


@pytest.mark.parametrize("kind", ["record", "wrap", "file"])
def test_a_result_is_published_only_in_the_process_that_reserved_it(kind, monkeypatch):
    """Lifecycle, simulated on every platform: the process changes after the ticket was spent, while the encryption
    runs. The result is not returned there, and the ticket stays spent: there is no second use anywhere."""
    authority = ea.EpochAuthority(cap=1, random=counter(EPOCHS))
    ticket = _issue_kind(authority, kind)
    other = os.getpid() + 1
    name = {"record": "seal_record", "wrap": "wrap_dek", "file": "seal_file"}[kind]
    real = getattr(ef, name)

    def encrypt_then_transition(*args):
        output = real(*args)
        monkeypatch.setattr(os, "getpid", lambda: other)
        return output

    monkeypatch.setattr(ef, name, encrypt_then_transition)
    with pytest.raises(ea.TicketRefused, match="foreign_process"):
        _seal_kind(kind, ticket)
    monkeypatch.undo()
    assert ticket.spent
    with pytest.raises(ea.TicketRefused, match="spent"):
        _seal_kind(kind, ticket)


# ---------------------------------------------------------------- actual AEAD computations at cap one (finding A)

@pytest.mark.parametrize("kind", ["record", "wrap", "file"])
def test_cap_one_counts_exactly_one_completed_aead_per_exercised_reservation(kind, monkeypatch):
    """At cap 1, sequential and concurrent reservations (roll-overs included): every completed AEAD computation is
    counted at the foundation's primitive, separately from what the API returns. Exactly one completed computation
    exists per successfully exercised reservation, each one returned exactly once, all in this process; a
    reservation whose seal fails or is never exercised has none; no record or wrap key computes twice."""
    log = count_completed_aead(monkeypatch)
    authority = ea.EpochAuthority(cap=1)
    returned, errors = [], []

    def exercise():
        returned.append(_seal_kind(kind, _issue_kind(authority, kind)))    # the output's epoch (None for KF2)

    for _ in range(6):
        exercise()
    unexercised = [_issue_kind(authority, kind) for _ in range(3)]          # reserved, never sealed
    failing = _issue_kind(authority, kind)
    with pytest.raises((ef.InvalidInput, TypeError)):
        if kind == "record":
            failing.seal_record(0x0601, {}, "")                               # rejected before any AEAD
        elif kind == "wrap":
            failing.wrap_dek(ACCT, 1, b"short")
        else:
            failing.seal_file("not a file id", b"x")
    threads, start = [], threading.Barrier(8)

    def concurrent():
        try:
            start.wait(timeout=10)
            for _ in range(5):
                exercise()
        except Exception as error:                                          # noqa: BLE001 - asserted below
            errors.append(repr(error))

    threads = [threading.Thread(target=concurrent) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors and len(returned) == 6 + 8 * 5
    assert len(log) == len(returned)                                       # exactly one computation per exercised use
    assert {pid for pid, _, _ in log} == {os.getpid()}
    assert all(not t.spent for t in unexercised) and failing.spent
    if kind != "file":                                                      # cap 1: no record or wrap key computes twice
        keys = collections.Counter(fingerprint for _, _, fingerprint in log)
        assert max(keys.values()) == 1 and len(set(returned)) == len(returned)   # and every output has its own epoch


# ---------------------------------------------------------------- the isolated test runner's own result integrity

def _synthetic(case):
    """A synthetic test body for each outcome the isolated runner must report faithfully."""
    def body():
        if case == "failed":
            raise AssertionError("synthetic failure")
        if case == "skipped":
            pytest.skip("synthetic skip")
        if case == "thread_exception":                       # an uncaught exception in a helper thread
            helper = threading.Thread(target=lambda: 1 / 0)
            helper.start()
            helper.join()
        if case == "unraisable":                             # an exception Python can only report, never raise
            class Finalizer:
                def __del__(self):
                    raise RuntimeError("synthetic unraisable")
            Finalizer()
            gc.collect()
        if case in ("abnormal_exit", "skipped_abnormal_exit"):   # a valid frame, then exit status 73
            real_exit = os._exit
            os._exit = lambda status: real_exit(73)
            if case == "skipped_abnormal_exit":
                pytest.skip("synthetic skip")
        if case == "killed":                                 # ends before any result is written
            os.kill(os.getpid(), signal.SIGKILL)
        if case == "deadline":
            time.sleep(10)
        if case == "late_exit":                              # a valid frame, the pipe closed, then exit 0 too late
            real_exit = os._exit
            os._exit = lambda status: (time.sleep(5), real_exit(status))
        if case == "helper_failure_during_reporting":        # a helper fails while the result is being written
            real_write = os.write

            def write(fd, data):
                os.write = real_write
                helper = threading.Thread(target=lambda: 1 / 0)
                helper.start()
                helper.join()
                return real_write(fd, data)
            os.write = write
        if case == "reporting_raises":                       # writing the result itself fails
            def write(fd, data):
                raise OSError(5, "synthetic write failure")
            os.write = write
        if case == "unfinished_helper":                      # a helper thread still running when the test returns
            threading.Thread(target=time.sleep, args=(10,), daemon=True).start()
        if case == "abandoned_helper":                       # the same, explicitly abandoned by the test
            helper = threading.Thread(target=time.sleep, args=(10,), daemon=True)
            helper.start()
            abandon_thread(helper)
        if case == "helper_failure_at_final_check":          # a helper fails during the final thread check
            real_enumerate, real_write, state = threading.enumerate, os.write, {"written": False, "fired": False}

            def write(fd, data):
                state["written"] = True
                return real_write(fd, data)

            def enumerate_():
                if state["written"] and not state["fired"]:
                    state["fired"] = True
                    helper = threading.Thread(target=lambda: 1 / 0)
                    helper.start()
                    helper.join()
                return real_enumerate()
            os.write, threading.enumerate = write, enumerate_
        if case == "unauthorized_abandonment":               # abandonment requested outside the reviewed sites
            _unreviewed_abandonment()
        if case in ("descendant_at_final_check", "descendant_at_final_check_skipped"):
            _descendant_at_final_check()
            if case.endswith("_skipped"):
                pytest.skip("synthetic skip")
        if case == "handled_start_failure":                  # a failed thread start the test handles, then a healthy one
            _handled_start_failure()
        if case == "fork_while_threads_start":               # a dormant fork while another thread keeps starting threads
            _fork_while_threads_start()
        if case in ("start_before_identity", "start_before_identity_skipped"):
            _interrupted_start("_set_ident", 5.0)            # still starting, identity unpublished, at the deadline
            if case.endswith("_skipped"):
                pytest.skip("synthetic skip")
        if case == "identity_before_joinable":               # identity published, joinable shortly after: completes
            _interrupted_start("_set_tstate_lock", 0.4)
        if case == "refused_start_during_snapshot":          # a start refused right after the runner's snapshot
            _refused_during_snapshot()
    return body


def _refused_during_snapshot():
    """A helper's Thread.start() attempt is held inside CPython's native start call (already listed as starting); the
    runner's own thread snapshot is taken, and right after it the native start is refused with the ordinary
    RuntimeError. The helper handles it and ends: CPython removes the attempt and no target ever runs."""
    release = threading.Event()
    real_start_new_thread, real_enumerate = threading._start_new_thread, threading.enumerate

    def held_then_refused(*args, **kwargs):
        release.wait(5)
        raise RuntimeError("can't start new thread")

    def starter():
        attempt = threading.Thread(target=lambda: None, name="refused-attempt")
        threading._start_new_thread = held_then_refused
        try:
            attempt.start()
        except RuntimeError:
            pass
        finally:
            threading._start_new_thread = real_start_new_thread

    def enumerate_():
        snapshot = real_enumerate()
        if not release.is_set() and any(t.name == "refused-attempt" for t in snapshot):
            release.set()                                    # refused just after this snapshot was taken
        return snapshot

    threading.Thread(target=starter, name="refusing-starter").start()
    while not any(t.name == "refused-attempt" for t in real_enumerate()):
        time.sleep(0.001)
    threading.enumerate = enumerate_


class _StartInterrupted(Exception):
    pass


def _interrupted_start(pause_in, hold_seconds):
    """Pauses the next thread's bootstrap inside one of CPython 3.12's own startup steps (`pause_in`) for
    `hold_seconds`, interrupts the starter's Thread.start() wait with a timer signal, and handles the interruption -
    leaving a genuinely started thread that is still in startup when the test returns."""
    real = getattr(threading.Thread, pause_in)

    def paused(thread):
        if thread.name == "synthetic-starting":
            time.sleep(hold_seconds)
        return real(thread)

    def interrupt(signum, frame):
        raise _StartInterrupted

    setattr(threading.Thread, pause_in, paused)
    previous = signal.signal(signal.SIGALRM, interrupt)
    try:
        signal.setitimer(signal.ITIMER_REAL, 0.15)
        try:
            threading.Thread(target=lambda: None, name="synthetic-starting").start()
        except _StartInterrupted:
            pass
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def _handled_start_failure():
    real, state = threading._start_new_thread, {"failed": False}

    def start_new_thread(*args, **kwargs):
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("can't start new thread")
        return real(*args, **kwargs)
    threading._start_new_thread = start_new_thread
    try:
        threading.Thread(target=lambda: None).start()
    except RuntimeError:
        pass
    finally:
        threading._start_new_thread = real
    healthy = threading.Thread(target=lambda: None)
    healthy.start()
    healthy.join()


def _fork_while_threads_start():
    stop = threading.Event()

    def starter():                                           # registration activity at the moment of the fork
        while not stop.is_set():
            short = threading.Thread(target=lambda: None)
            short.start()
            short.join()

    busy = threading.Thread(target=starter)
    busy.start()
    time.sleep(0.05)
    read, write = os.pipe()
    pid = os.fork()                                          # a supported dormant fork
    if pid == 0:
        try:
            os.close(read)
            child = threading.Thread(target=lambda: None)
            child.start()
            child.join(2)
            os.write(write, b"ok" if not child.is_alive() else b"stuck")
        finally:
            os._exit(0)
    os.close(write)
    data = os.read(read, 8) if select.select([read], [], [], 2)[0] else b""
    os.close(read)
    if not data:
        os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    stop.set()
    busy.join(5)
    assert data == b"ok", "the forked child could not start and join a thread"


def _descendant_at_final_check():
    """At the final check, a helper that is in the check's thread snapshot starts another helper (still running) and
    then finishes - the descendant appears in no snapshot."""
    real_enumerate, real_write, state = threading.enumerate, os.write, {"written": False, "fired": False}

    def write(fd, data):
        state["written"] = True
        return real_write(fd, data)

    def enumerate_():
        if state["written"] and not state["fired"]:
            state["fired"] = True
            go = threading.Event()

            def parent():
                go.wait(5)
                threading.Thread(target=time.sleep, args=(3,), daemon=True).start()

            first = threading.Thread(target=parent, daemon=True)
            first.start()
            snapshot = real_enumerate()                      # contains `first`, not its descendant
            go.set()
            first.join(5)
            return snapshot
        return real_enumerate()
    os.write, threading.enumerate = write, enumerate_


def _unreviewed_abandonment():
    helper = threading.Thread(target=time.sleep, args=(10,), daemon=True)
    helper.start()
    abandon_thread(helper)


def _late_observation(monkeypatch):
    """The runner's first poll of the ended child is scheduled after the deadline (as a loaded scheduler might)."""
    real_waitpid, state = os.waitpid, {"delayed": False}

    def waitpid(pid, options):
        if options & os.WNOHANG and not state["delayed"]:
            state["delayed"] = True
            time.sleep(TEST_PROCESS_DEADLINE + 0.3)
        return real_waitpid(pid, options)
    monkeypatch.setattr(os, "waitpid", waitpid)


RUNNER_CASES = [("passed", "passed", ""), ("failed", "failed", "synthetic failure"), ("skipped", "skipped", "synthetic skip"),
                ("thread_exception", "failed", "uncaught exception"), ("unraisable", "failed", "unraisable"),
                ("abnormal_exit", "failed", "did not end cleanly"),
                ("skipped_abnormal_exit", "failed", "did not end cleanly"), ("killed", "failed", "no valid result"),
                ("deadline", "failed", "did not end within its deadline"),
                ("late_exit", "failed", "did not end within its deadline of 1.0 s (after reporting passed)"),
                ("helper_failure_during_reporting", "failed", "failed during final reporting"),
                ("reporting_raises", "failed", "no valid result"),
                ("unfinished_helper", "failed", "unfinished helper activity in the test's process"),
                ("abandoned_helper", "passed", ""),
                ("late_observation", "failed", "did not end within its deadline of 1.0 s (after reporting passed)"),
                ("helper_failure_at_final_check", "failed", "failed during final reporting"),
                ("unauthorized_abandonment", "failed", "reserved for the reviewed lock probes"),
                ("descendant_at_final_check", "failed", "failed during final reporting"),
                ("descendant_at_final_check_skipped", "failed", "failed during final reporting"),
                ("handled_start_failure", "passed", ""), ("fork_while_threads_start", "passed", ""),
                ("start_before_identity", "failed", "unfinished helper activity in the test's process"),
                ("start_before_identity_skipped", "failed", "unfinished helper activity in the test's process"),
                ("identity_before_joinable", "passed", ""), ("refused_start_during_snapshot", "passed", "")]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="the isolated runner forks only where os.fork exists")
@pytest.mark.parametrize("case, expected, reason", RUNNER_CASES, ids=[c[0] for c in RUNNER_CASES])
def test_the_isolated_test_runner_reports_every_outcome_faithfully(case, expected, reason, monkeypatch):
    """Result and completion integrity of the runner every S3 test uses: a pass needs a valid result AND completed
    test-owned activity AND no uncaught exception in any of its threads, including during final reporting, AND the
    child's verified clean end within the same deadline. The independently demonstrated false passes (an uncaught
    helper-thread exception; a pass frame followed by exit status 73; a helper failure during final reporting; a
    clean exit after the result pipe closed but after the deadline) must fail, as must an unraisable exception, a
    skip followed by an abnormal end, a failure to write the result, a helper left running, a process killed before
    reporting and one that exceeds the deadline; so must a child whose end is only observed after the deadline, a
    helper failing during the final thread check, and abandonment requested outside the reviewed sites. A real pass,
    a real failure, a real skip and an explicitly abandoned helper keep their outcome. The deadline is 1 s here."""
    monkeypatch.setattr(sys.modules[__name__], "TEST_PROCESS_DEADLINE", 1.0)
    if case == "late_observation":
        _late_observation(monkeypatch)
    try:
        _in_fresh_process(_synthetic(case))()
        seen, message = "passed", ""
    except pytest.fail.Exception as error:
        seen, message = "failed", str(error)
    except pytest.skip.Exception as error:
        seen, message = "skipped", str(error)
    assert (seen, reason in message) == (expected, True), (seen, message[:500])


isolate_tests(globals())
