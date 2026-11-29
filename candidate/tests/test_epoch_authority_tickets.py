"""S3 epoch and usage-budget authority: tickets, caps, roll-over, refusal and historical reads (EP-1 to EP-8).

Synthetic keys and identifiers only. Caps are lowered per test; the production cap is asserted separately.
"""
from __future__ import annotations

import copy
import gc
import hashlib
import pickle
import uuid

import pytest

import kalillac_encryption_foundation as ef
import kalillac_epoch_authority as ea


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
