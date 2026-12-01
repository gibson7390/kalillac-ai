"""The accepted resolution budget probes, ported to the real authority with real keys and real AES-256-GCM-SIV.

Source: encryption-architecture-resolution/probes/budget_restore_model.py (a model with SHA-256 key identities and a
toy cap of 10). Each probe below keeps its accepted name and meaning but counts actual encryptions under actual key
material. The model's "rejected" restorable-counter design is not ported: it was rejected and never implemented.
Synthetic keys only; cap 10 as in the model.
"""
from __future__ import annotations

import collections
import hashlib
import os

import pytest

import kalillac_encryption_foundation as ef
import kalillac_epoch_authority as ea
from test_epoch_authority_concurrency import _in_child, needs_boundary
from test_epoch_authority_tickets import ACCT, DEK, DEP, KEK, isolate_tests

CAP = 10


class Reality:
    """Ground truth: how often each actual key encrypted something. The key is recovered from the OUTPUT (the KR3
    header's epoch, the wrap's wrap_epoch), never from what the ticket claims, and is proven to be the key used by
    opening the output with it."""

    def __init__(self):
        self.uses = collections.Counter()

    def record(self, blob, dek_version=1):
        key = ef.derive_record_key(DEK, DEP, ACCT, dek_version, ef.parse_kr3(blob, 0x0601).epoch)
        ef.open_record(blob, key, 0x0601, {})                       # raises unless this key sealed it
        self.uses[hashlib.sha256(key.material).hexdigest()] += 1

    def wrap(self, wrapped, kek_version="kek-v1"):
        key = ef.derive_wrap_key(KEK, DEP, kek_version, wrapped.wrap_epoch)
        assert ef.unwrap_dek(wrapped, KEK, DEP, ACCT, 1) == DEK       # raises unless this wrap key sealed it
        self.uses[hashlib.sha256(key.material).hexdigest()] += 1


def seal_records(authority, reality, n, store):
    for i in range(n):
        blob = authority.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, f"N{len(store)}")
        store.append(blob)
        reality.record(blob)


def wrap_deks(authority, reality, n, store):
    for _ in range(n):
        wrapped = authority.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
        store.append(wrapped)
        reality.wrap(wrapped)


def test_corrected_no_key_exceeds_cap_across_restores():
    """Model: a restore cannot hand back an already used budget. Here each "restore" is a new process (a new
    authority); before each, the previous process used up to CAP - 2 encryptions of each kind."""
    reality, records, wraps = Reality(), [], []
    for _ in range(6):
        process = ea.EpochAuthority(cap=CAP)
        seal_records(process, reality, CAP - 2, records)
        wrap_deks(process, reality, CAP - 2, wraps)
    assert max(reality.uses.values()) <= CAP
    assert len(reality.uses) == 12


def test_corrected_distinct_epoch_keys_per_process():
    reality, records, wraps = Reality(), [], []
    epochs = set()
    for _ in range(6):
        process = ea.EpochAuthority(cap=CAP)
        epochs.add(process.current_epoch())
        seal_records(process, reality, 3, records)
        wrap_deks(process, reality, 3, wraps)
    assert len(epochs) == 6 and len(reality.uses) == 12


def test_corrected_cap_rolls_new_epoch_in_process():
    reality, records = Reality(), []
    process = ea.EpochAuthority(cap=CAP)
    seal_records(process, reality, 35, records)
    epochs = {ef.parse_kr3(b, 0x0601).epoch for b in records}
    assert (max(reality.uses.values()), len(epochs)) == (CAP, 4)


def test_corrected_historical_content_decryptable():
    reality, records, wraps = Reality(), [], []
    for _ in range(3):
        process = ea.EpochAuthority(cap=CAP)
        seal_records(process, reality, 12, records)
        wrap_deks(process, reality, 4, wraps)
    assert [ef.open_record_with_dek(b, DEK, DEP, ACCT, 0x0601, {}) for b in records] == [f"N{i}" for i in range(36)]
    assert all(ef.unwrap_dek(w, KEK, DEP, ACCT, 1) == DEK for w in wraps)


def test_corrected_missing_parent_not_decryptable():
    process = ea.EpochAuthority(cap=CAP)
    wrapped = process.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
    with pytest.raises(ef.IntegrityFailure):
        ef.unwrap_dek(wrapped, hashlib.sha256(b"KALILLAC SYNTHETIC TEST KEY - absent parent").digest(), DEP, ACCT, 1)


@needs_boundary
def test_corrected_concurrent_processes_disjoint_keys():
    """Worker processes forked before activation (the supported topology) each activate their own authority."""
    epochs = [_in_child(lambda: ea.EpochAuthority(cap=CAP).record_ticket(DEK, DEP, ACCT, 1).epoch.hex())["value"]
              for _ in range(2)]
    epochs.append(ea.EpochAuthority(cap=CAP).current_epoch().hex())
    assert len(set(epochs)) == 3


@needs_boundary
def test_corrected_fork_with_hook_fresh_epoch():
    """A child forked (with the hook) before activation draws its own fresh epoch; the parent's differs."""
    child = _in_child(lambda: ea.EpochAuthority(cap=CAP).current_epoch().hex())
    process = ea.EpochAuthority(cap=CAP)
    assert bytes.fromhex(child["value"]) != process.current_epoch()


def test_corrected_reboot_changes_no_stored_state(tmp_path, monkeypatch):
    """Starting a process creates an epoch in memory only: no file, no environment change, no stored row."""
    before_env = dict(os.environ)
    monkeypatch.chdir(tmp_path)
    opened = []
    import builtins
    real_open = builtins.open

    def spy(*args, **kwargs):
        opened.append(args[0] if args else kwargs.get("file"))
        return real_open(*args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    process = ea.EpochAuthority(cap=CAP)
    process.record_ticket(DEK, DEP, ACCT, 1).seal_record(0x0601, {}, "Name")
    process.wrap_ticket(KEK, DEP, "kek-v1").wrap_dek(ACCT, 1, DEK)
    monkeypatch.setattr(builtins, "open", real_open)
    assert opened == [] and list(tmp_path.iterdir()) == [] and dict(os.environ) == before_env


isolate_tests(globals())
