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
ROOT = "/srv/kalillac-rehearsal/target-a"
RECOVERY = make_url("postgresql+psycopg://kalillac_app@/kalillac_dr_0123456789abcdef").set(host=ROOT + "/socket",
                                                                                         port=55501)
ANCHOR = {"id": "0123456789abcdef" * 2, "root": ROOT, "root_device": 64769, "root_inode": 1310721,
          "registration_inode": 1310724, "registration_ctime_ns": 1765380000123456789}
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
    rebind = {"format_version": 2, "purpose": rs.REBIND_PURPOSE, "recovery_deployment": "kalillac-recovery-1",
              **{k: activation[k] for k in ("activation_id", "cutover_id", "database_instance_id", "deployment_id",
                                            "evidence_sha256")},
              "recovery_point": POINT,
              "source": {"database_name": "kalillac", "endpoint_identity": "127.0.0.1:5432"},
              "target": {"database_name": "kalillac_dr_0123456789abcdef", "endpoint_identity": ROOT + "/socket:55501",
                         "target_identity": TARGET, "recovery_target": dict(ANCHOR)},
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
    other = RECOVERY.set(port=55502)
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
                       ("purpose", "something-else"), ("format_version", 1), ("format_version", 3),
                       ("format_version", True), ("recovery_deployment", "kalillac-production"),
                       ("recovery_deployment", ""), ("recovery_deployment", "-bad"), ("recovery_deployment", None),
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


def test_the_process_runs_as_the_activation_or_the_authorized_recovery_deployment():
    """Outside recovery (no rebind) registration is the activation's deployment, exactly as before; on a verified rebind
    it is the recovery deployment the operator authorized (never the activation's), and the activation keeps its own."""
    activation, evidence, rebind = _documents()
    assert rs.serving_deployment(activation, None) == "kalillac-production"
    _accepts(activation, evidence, RECOVERY, rebind)
    assert rs.serving_deployment(activation, rebind) == "kalillac-recovery-1"
    assert rebind["deployment_id"] == activation["deployment_id"] == "kalillac-production"
    v1_shape = copy.deepcopy(rebind)                    # the r7 shape: no recovery deployment, format 1
    del v1_shape["recovery_deployment"]
    v1_shape["format_version"] = 1
    with pytest.raises(RegistrationUnavailable):
        _accepts(activation, evidence, RECOVERY, v1_shape)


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


# --- the recovery target's own identity (outside the database and the recovery point) ---------------------------
import os
import shutil
from pathlib import Path
import sys as _sys

posix_only = pytest.mark.skipif(_sys.platform == "win32", reason="POSIX paths, inodes and ctime")


@pytest.fixture
def trusted(monkeypatch):
    """A directory under the (root-owned or own) home: an ancestry the custody check accepts, unlike /tmp (1777)."""
    import tempfile
    monkeypatch.setattr(rs, "CUSTODY_UIDS", (0, os.getuid()))
    base = Path(tempfile.mkdtemp(prefix="kalillac-anchor-", dir=str(Path.home())))
    os.chmod(base, 0o755)
    yield base
    shutil.rmtree(base, ignore_errors=True)


def _target(base, name="target-a"):
    """A registered target after registration_rebind.py custody: root and socket/ 0711, registration 0444, pg/ 0700."""
    root = base / name
    root.mkdir()
    (root / "pg").mkdir(mode=0o700)
    (root / "socket").mkdir(mode=0o711)
    (root / rs.TARGET_REGISTRATION).write_text('{"id": "x"}')
    os.chmod(root / rs.TARGET_REGISTRATION, 0o444)
    os.chmod(root, 0o711)
    r, f = os.lstat(root), os.lstat(root / rs.TARGET_REGISTRATION)
    anchor = {"id": "0123456789abcdef" * 2, "root": str(root), "root_device": r.st_dev, "root_inode": r.st_ino,
              "registration_inode": f.st_ino, "registration_ctime_ns": f.st_ctime_ns,
              "socket_inode": os.lstat(root / "socket").st_ino, "pg_inode": os.lstat(root / "pg").st_ino,
              "database_uid": os.getuid()}
    return root, anchor


def _anchored(base):
    root, anchor = _target(base)
    activation, evidence, rebind = _documents()
    rebind["target"].update(endpoint_identity=f"{root}/socket:55501", recovery_target=anchor)
    ordinary = RECOVERY.set(host=f"{root}/socket")
    return root, activation, evidence, rebind, ordinary


@posix_only
def test_the_registered_recovery_target_is_accepted(trusted):
    root, activation, evidence, rebind, ordinary = _anchored(trusted)
    _accepts(activation, evidence, ordinary, rebind)
    rs._rebind_anchor(rebind, ordinary)


@posix_only
def test_a_physical_clone_at_the_same_endpoint_with_copied_artifacts_is_refused(trusted):
    """The database copy keeps system identifier, oid, receipt, files and rebind; the target registration is
    another (copied, re-created) or absent, at the very same root path and socket endpoint."""
    root, activation, evidence, rebind, ordinary = _anchored(trusted)
    _accepts(activation, evidence, ordinary, rebind)                      # same live sysid:oid as the original
    original = trusted / "moved-away"
    root.rename(original)
    shutil.copytree(original, root, copy_function=shutil.copy2)          # cloned host tree: registration copied
    with pytest.raises(RegistrationUnavailable):
        rs._rebind_anchor(rebind, ordinary)
    os.chmod(root, 0o755)
    (root / rs.TARGET_REGISTRATION).unlink()                              # registration absent
    with pytest.raises(RegistrationUnavailable):
        rs._rebind_anchor(rebind, ordinary)
    shutil.rmtree(root)
    with pytest.raises(RegistrationUnavailable):                          # no target at all
        rs._rebind_anchor(rebind, ordinary)


@posix_only
@pytest.mark.parametrize("change", ["cluster_replaced", "socket_replaced", "not_in_custody", "writable_socket_dir",
                                    "group_readable_pg", "writable_ancestor"])
def test_a_substituted_cluster_or_broken_custody_under_the_intact_root_is_refused(trusted, monkeypatch, change):
    """r2 finding 1: the root and its registration file stay exactly as anchored; only what lies beneath (pg/,
    socket/) or the custody around it changes."""
    root, activation, evidence, rebind, ordinary = _anchored(trusted)
    rs._rebind_anchor(rebind, ordinary)
    if change in ("cluster_replaced", "socket_replaced"):
        name = "pg" if change == "cluster_replaced" else "socket"
        os.chmod(root, 0o755)                     # (a privileged actor: the database UID cannot, see the tooling)
        (root / name).rename(root / (name + "-old"))
        (root / name).mkdir(mode=0o700 if name == "pg" else 0o711)
        (root / (name + "-old")).rmdir()
        os.chmod(root, 0o711)
    elif change == "not_in_custody":
        monkeypatch.setattr(rs, "CUSTODY_UIDS", (2 ** 31 - 7,))              # root/socket owned by another UID
    elif change == "writable_socket_dir":
        os.chmod(root / "socket", 0o733)
    elif change == "group_readable_pg":
        os.chmod(root / "pg", 0o750)
    else:
        os.chmod(trusted, 0o777)
    assert os.lstat(root).st_ino == rebind["target"]["recovery_target"]["root_inode"]
    with pytest.raises(RegistrationUnavailable):
        rs._rebind_anchor(rebind, ordinary)


@posix_only
def test_another_endpoint_or_a_tampered_anchor_is_refused(trusted):
    root, activation, evidence, rebind, ordinary = _anchored(trusted)
    with pytest.raises(RegistrationUnavailable):
        rs._rebind_anchor(rebind, RECOVERY.set(host="/srv/elsewhere/socket"))
    for key, value in [("root_inode", 1), ("registration_inode", 1), ("registration_ctime_ns", 1), ("id", "x"),
                       ("root", str(root) + "/.."), ("root_device", True), ("socket_inode", 1), ("pg_inode", 1),
                       ("database_uid", os.getuid() + 1)]:
        bad = copy.deepcopy(rebind)
        bad["target"]["recovery_target"][key] = value
        with pytest.raises(RegistrationUnavailable):
            rs._rebind_anchor(bad, ordinary)
    os.chmod(root, 0o755)
    os.link(root / rs.TARGET_REGISTRATION, root / "second-name")       # an extra link to the registration
    with pytest.raises(RegistrationUnavailable):
        rs._rebind_anchor(rebind, ordinary)
