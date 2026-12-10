"""Registration recovery rebind (registration_startup._rebind_shape / _evidence_shape).

Without a rebind the activation evidence must name the served database and endpoint (unchanged). With one, the
served database must be the rebind's target, the live "<system identifier>:<oid>" must be its target_identity, and
every activation binding must be the original's. Tampering, replay on another cluster and a rebind of the original
identity to itself are refused.
"""
import copy
import hashlib
import json

import pytest
from sqlalchemy.engine import make_url

from kalillac_accounts import registration_startup as rs
from kalillac_accounts.registration_crypto import RegistrationUnavailable

INSTANCE = "6f1c2f3e-8d4b-4a51-9c3e-2b7d1e0f9a11"
CUTOVER = "0b6f3c1e-2a4d-4e8f-9c1b-3d5e7f9a1b2c"
PRODUCTION = make_url("postgresql+psycopg://kalillac_app@127.0.0.1:5432/kalillac")
RECOVERY = make_url("postgresql+psycopg://kalillac_app@127.0.0.1:55501/kalillac_dr_0123456789abcdef")
TARGET = "7311234567890123456:16999"
POINT = "a" * 32


def _documents():
    query = "SELECT count(*) FROM kalillac.users WHERE email_verified_at IS NULL"
    evidence = {"query_text": query, "query_sha256": hashlib.sha256(query.encode()).hexdigest(),
                "aggregates": {"total_users": 3, "legacy_unverified_count": 0},
                "database_identity": {"database_instance_id": INSTANCE, "database_name": "kalillac",
                                      "endpoint_identity": "127.0.0.1:5432"},
                "schema_revision": "0011_registration_intents", "inventory_at": "2026-12-10T12:00:00Z",
                "cutover_id": CUTOVER, "deployment_id": "kalillac-production",
                "writer_exclusion": {"stopped_release": "a" * 40, "lease_id": "1c2d3e4f-5a6b-4c7d-8e9f-0a1b2c3d4e5f",
                                     "cutover_id": CUTOVER}}
    canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    activation = {"format_version": 1, "policy_version": 1, "database_instance_id": INSTANCE,
                  "activation_id": "9d8c7b6a-5f4e-4d3c-8b2a-1f0e9d8c7b6a", "cutover_id": CUTOVER,
                  "deployment_id": "kalillac-production", "schema_revision": "0011_registration_intents",
                  "evidence_sha256": hashlib.sha256(canonical).hexdigest(), "inventory_at": "2026-12-10T12:00:00Z",
                  "activated_at": "2026-12-10T12:00:01Z", "legacy_unverified_count": 0}
    rebind = {"format_version": 1, "purpose": rs.REBIND_PURPOSE,
              **{k: activation[k] for k in ("activation_id", "cutover_id", "database_instance_id", "deployment_id",
                                            "evidence_sha256")},
              "recovery_point": POINT,
              "source": {"database_name": "kalillac", "endpoint_identity": "127.0.0.1:5432"},
              "target": {"database_name": "kalillac_dr_0123456789abcdef", "endpoint_identity": "127.0.0.1:55501",
                         "target_identity": TARGET},
              "authorization_sha256": "b" * 64}
    return activation, evidence, rebind


def _accepts(activation, evidence, ordinary, rebind=None, live=TARGET):
    if rebind is not None:
        rs._rebind_shape(activation, evidence, rebind, live)
    rs._evidence_shape(activation, evidence, ordinary, rebind)


def test_without_a_rebind_only_the_activated_database_is_accepted():
    activation, evidence, _ = _documents()
    _accepts(activation, evidence, PRODUCTION)
    with pytest.raises(RegistrationUnavailable):
        _accepts(activation, evidence, RECOVERY)


def test_an_authorized_rebind_serves_registration_on_the_recovered_database():
    activation, evidence, rebind = _documents()
    _accepts(activation, evidence, RECOVERY, rebind)


def test_with_a_rebind_the_original_or_any_other_database_is_refused():
    activation, evidence, rebind = _documents()
    other = make_url("postgresql+psycopg://kalillac_app@127.0.0.1:55502/kalillac_dr_0123456789abcdef")
    for ordinary in (PRODUCTION, other):
        with pytest.raises(RegistrationUnavailable):
            _accepts(activation, evidence, ordinary, rebind)


@pytest.mark.parametrize("live", ["7311234567890123457:16999", "7311234567890123456:17000", "", None])
def test_a_rebind_replayed_on_another_cluster_or_database_is_refused(live):
    activation, evidence, rebind = _documents()
    with pytest.raises(RegistrationUnavailable):
        _accepts(activation, evidence, RECOVERY, rebind, live=live)


def _tampered():
    cases = []
    for key, value in [("activation_id", "00000000-0000-4000-8000-000000000000"),
                       ("cutover_id", "00000000-0000-4000-8000-000000000000"),
                       ("database_instance_id", "00000000-0000-4000-8000-000000000000"),
                       ("deployment_id", "kalillac-other"), ("evidence_sha256", "c" * 64),
                       ("recovery_point", "A" * 32), ("recovery_point", "a" * 31), ("authorization_sha256", "x" * 64),
                       ("purpose", "something-else"), ("format_version", 2), ("format_version", True),
                       ("source", {"database_name": "kalillac", "endpoint_identity": "127.0.0.1:5433"}),
                       ("source", {"database_name": "other", "endpoint_identity": "127.0.0.1:5432"})]:
        cases.append((key, value))
    return cases


@pytest.mark.parametrize("key, value", _tampered())
def test_a_tampered_rebind_is_refused(key, value):
    activation, evidence, rebind = _documents()
    rebind[key] = value
    with pytest.raises(RegistrationUnavailable):
        _accepts(activation, evidence, RECOVERY, rebind)


def test_extra_or_missing_fields_and_bad_targets_are_refused():
    activation, evidence, base = _documents()
    variants = []
    extra = copy.deepcopy(base); extra["note"] = "x"; variants.append(extra)
    missing = copy.deepcopy(base); del missing["authorization_sha256"]; variants.append(missing)
    target_extra = copy.deepcopy(base); target_extra["target"]["port"] = "1"; variants.append(target_extra)
    bad_name = copy.deepcopy(base); bad_name["target"]["database_name"] = "Kalillac;drop"; variants.append(bad_name)
    same = copy.deepcopy(base)                                            # a "rebind" to the activated identity
    same["target"].update(database_name="kalillac", endpoint_identity="127.0.0.1:5432"); variants.append(same)
    for rebind in variants + [None, [], "x"]:
        with pytest.raises((RegistrationUnavailable, TypeError, KeyError)):
            rs._rebind_shape(activation, evidence, rebind, TARGET)


def test_a_rebind_does_not_relax_the_evidence_or_activation_checks():
    activation, evidence, rebind = _documents()
    forged = copy.deepcopy(evidence)
    forged["database_identity"]["database_instance_id"] = "00000000-0000-4000-8000-000000000000"
    with pytest.raises(RegistrationUnavailable):
        _accepts(activation, forged, RECOVERY, rebind)
    bad_activation = dict(activation, inventory_at="2026-12-11T00:00:00Z")     # inventory after activation
    with pytest.raises(RegistrationUnavailable):
        _accepts(bad_activation, evidence, RECOVERY, rebind)
