"""registration_rebind.py: active registration carried onto an authorized recovery target, and nothing else.

    python -m pytest deploy/release/tests/test_registration_rebind.py -v

The protected files are the ones registration_activation.documents() writes; the rebind written is judged by the
RELEASE's own registration_startup checks (when its dependencies are installed). The signature is a stub except in
the real ssh-keygen round trip. Root ownership is checked on Linux as root only (owner_checked=False here).
"""
import json
import os
import shutil
import subprocess
import sys
import uuid
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import registration_activation as ra  # noqa: E402
import registration_rebind as rr  # noqa: E402

INSTANCE = "6f1c2f3e-8d4b-4a51-9c3e-2b7d1e0f9a11"
DEPLOYMENT = "kalillac-production"
POINT = "0123456789abcdef0123456789abcdef"
TARGET = "7311234567890123456:16999"
DR_DB, DR_ENDPOINT = "kalillac_dr_0123456789abcdef", "127.0.0.1:55501"
ACTIVATED = Namespace(schema="kalillac", deployment_id=DEPLOYMENT, database="kalillac", db_host="127.0.0.1",
                      db_port=5432, stopped_release="a" * 40, lease_id=str(uuid.uuid4()),
                      registration_role="kalillac_registration")


def ok(*_):
    return True


def deny(*_):
    return False


@pytest.fixture
def setup(tmp_path):
    protected = tmp_path / "protected"
    protected.mkdir()
    moment = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    activation, files = ra.documents(ACTIVATED, {"instance": INSTANCE, "total": 3, "unverified": 0}, "p" * 43,
                                     moment, moment)
    for name, raw in files.items():
        (protected / name).write_bytes(raw)
    row = {"state": "active_zero_legacy", **{k: activation[k] for k in rr.ROW_KEYS}}
    auth = tmp_path / "rebind-authorization"
    write_auth(auth, activation)
    Path(str(auth) + ".sig").write_text("stub signature\n")
    signers = tmp_path / "operator_signers"
    signers.write_text("kalillac-recovery-operator ssh-ed25519 AAAA\n")
    o = Namespace(protected_dir=str(protected), authorization=str(auth), operator_signers=str(signers), point=POINT,
                  target_identity=TARGET, database=DR_DB, endpoint=DR_ENDPOINT, deployment_id=DEPLOYMENT,
                  role="kalillac_registration")
    return Namespace(o=o, row=row, activation=activation, protected=protected, auth=auth, tmp=tmp_path)


def write_auth(path, activation, **over):
    values = {"point": POINT, "target": TARGET, "database": DR_DB, "endpoint": DR_ENDPOINT,
              "deployment": DEPLOYMENT, "activation_id": activation["activation_id"],
              "evidence_sha256": activation["evidence_sha256"], **over}
    path.write_bytes((rr.HEADER + "\n" + "".join(f"{k}={values[k]}\n" for k in rr.AUTH_FIELDS)).encode())


def snapshot(directory):
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir())}


def release_accepts(s, rebind_raw, ordinary_url, live=TARGET):
    pytest.importorskip("sqlalchemy")
    candidate = str(REPO / "candidate")
    if candidate not in sys.path:
        sys.path.insert(0, candidate)
    startup = pytest.importorskip("kalillac_accounts.registration_startup")
    from sqlalchemy.engine import make_url
    activation = json.loads((s.protected / ra.FILES["activation"]).read_bytes())
    evidence = json.loads((s.protected / ra.FILES["evidence"]).read_bytes())
    rebind = json.loads(rebind_raw)
    startup._rebind_shape(activation, evidence, rebind, live)
    startup._evidence_shape(activation, evidence, make_url(ordinary_url), rebind)


# --- successful recovery ---------------------------------------------------------------------------------------
def test_an_authorized_recovery_writes_a_rebind_the_release_accepts(setup):
    s = setup
    before = snapshot(s.protected)
    assert rr.apply(s.o, s.row, owner_checked=False, verify=ok) == "REGISTRATION_REBIND_WRITTEN"
    after = snapshot(s.protected)
    assert {k: v for k, v in after.items() if k != rr.REBIND_NAME} == before      # nothing else written
    raw = after[rr.REBIND_NAME]
    rebind = json.loads(raw)
    assert rebind["target"] == {"database_name": DR_DB, "endpoint_identity": DR_ENDPOINT, "target_identity": TARGET}
    assert rebind["source"] == {"database_name": "kalillac", "endpoint_identity": "127.0.0.1:5432"}
    release_accepts(s, raw, f"postgresql+psycopg://kalillac_app@{DR_ENDPOINT}/{DR_DB}")


def test_the_release_refuses_the_written_rebind_anywhere_else(setup):
    s = setup
    rr.apply(s.o, s.row, owner_checked=False, verify=ok)
    raw = (s.protected / rr.REBIND_NAME).read_bytes()
    pytest.importorskip("sqlalchemy")
    sys.path.insert(0, str(REPO / "candidate"))
    from kalillac_accounts.registration_crypto import RegistrationUnavailable
    for url, live in [("postgresql+psycopg://kalillac_app@127.0.0.1:5432/kalillac", TARGET),      # the original
                      (f"postgresql+psycopg://kalillac_app@{DR_ENDPOINT}/{DR_DB}", "7311234567890123457:16999")]:
        with pytest.raises(RegistrationUnavailable):
            release_accepts(s, raw, url, live)


# --- invalid authorization -------------------------------------------------------------------------------------
def test_an_unsigned_or_wrongly_signed_authorization_is_refused(setup):
    s = setup
    before = snapshot(s.protected)
    with pytest.raises(rr.Refused, match="not signed"):
        rr.apply(s.o, s.row, owner_checked=False, verify=deny)
    Path(str(s.auth) + ".sig").unlink()
    with pytest.raises(rr.Refused, match="missing"):
        rr.apply(s.o, s.row, owner_checked=False, verify=ok)
    assert snapshot(s.protected) == before


@pytest.mark.parametrize("field, value", [
    ("point", "f" * 32), ("target", "7311234567890123457:16999"), ("database", "kalillac_dr_ffffffffffffffff"),
    ("endpoint", "127.0.0.1:55502"), ("deployment", "kalillac-other"),
    ("activation_id", "00000000-0000-4000-8000-000000000000"), ("evidence_sha256", "c" * 64)])
def test_an_authorization_for_another_point_target_or_activation_is_refused(setup, field, value):
    s = setup
    write_auth(s.auth, s.activation, **{field: value})
    before = snapshot(s.protected)
    with pytest.raises(rr.Refused, match="another"):
        rr.apply(s.o, s.row, owner_checked=False, verify=ok)
    assert snapshot(s.protected) == before


def test_a_malformed_authorization_is_refused(setup):
    s = setup
    for text in ["kalillac-registration-rebind v2\n", s.auth.read_bytes().decode().replace("point=", "pont="),
                 s.auth.read_bytes().decode() + "extra=1\n", s.auth.read_bytes().decode().rstrip("\n")]:
        s.auth.write_bytes(text.encode())
        with pytest.raises(rr.Refused):
            rr.plan(s.o, s.row, owner_checked=False, verify=ok)


# --- tampering, incorrect database identity, silent activation ---------------------------------------------------
def test_tampered_evidence_or_activation_is_refused(setup):
    s = setup
    path = s.protected / ra.FILES["evidence"]
    evidence = json.loads(path.read_bytes())
    evidence["database_identity"]["database_name"] = DR_DB                # a hand "rebind" of the evidence
    path.write_bytes(rr.canonical(evidence))
    with pytest.raises(rr.Refused, match="digest"):
        rr.plan(s.o, s.row, owner_checked=False, verify=ok)


@pytest.mark.parametrize("key", rr.ROW_KEYS)
def test_a_receipt_from_another_activation_is_refused(setup, key):
    s = setup
    s.row[key] = 1 if key == "legacy_unverified_count" else ("b" * 64 if key == "evidence_sha256" else "other")
    with pytest.raises(rr.Refused, match="not the protected activation"):
        rr.plan(s.o, s.row, owner_checked=False, verify=ok)


def test_an_unactivated_receipt_is_never_given_a_rebind(setup):
    s = setup
    with pytest.raises(rr.Refused, match="not an active registration"):
        rr.apply(s.o, {**s.row, "state": "unactivated"}, owner_checked=False, verify=ok)
    assert not (s.protected / rr.REBIND_NAME).exists()


def test_the_activated_identity_itself_and_another_deployment_or_role_are_refused(setup):
    s = setup
    for change, reason in [({"database": "kalillac", "endpoint": "127.0.0.1:5432"}, "nothing to rebind"),
                           ({"deployment_id": "kalillac-other"}, "another deployment"),
                           ({"role": "kalillac_other"}, "credential")]:
        o = Namespace(**{**vars(s.o), **change})
        with pytest.raises(rr.Refused, match=reason):
            rr.plan(o, s.row, owner_checked=False, verify=ok)


# --- replay and interrupted recovery ----------------------------------------------------------------------------
def test_a_rerun_after_interruption_accepts_only_the_identical_rebind(setup):
    s = setup
    assert rr.apply(s.o, s.row, owner_checked=False, verify=ok) == "REGISTRATION_REBIND_WRITTEN"
    assert rr.apply(s.o, s.row, owner_checked=False, verify=ok) == "REGISTRATION_REBIND_PRESENT"
    written = (s.protected / rr.REBIND_NAME).read_bytes()
    # A replay of another authorization (another point and target) onto the same protected directory.
    write_auth(s.auth, s.activation, point="f" * 32, target="7311234567890123457:16999")
    o = Namespace(**{**vars(s.o), "point": "f" * 32, "target_identity": "7311234567890123457:16999"})
    with pytest.raises(rr.Refused, match="different rebind"):
        rr.apply(o, s.row, owner_checked=False, verify=ok)
    assert (s.protected / rr.REBIND_NAME).read_bytes() == written


def test_a_write_interrupted_before_its_link_is_completed_cleanly(setup):
    s = setup
    (s.protected / (rr.REBIND_NAME + ".kalillac-new")).write_bytes(b"partial")
    assert rr.apply(s.o, s.row, owner_checked=False, verify=ok) == "REGISTRATION_REBIND_WRITTEN"
    assert not (s.protected / (rr.REBIND_NAME + ".kalillac-new")).exists()


# --- the real signature ------------------------------------------------------------------------------------------
def test_a_real_operator_signature_is_verified_and_a_foreign_key_refused(setup, monkeypatch):
    tool = shutil.which("ssh-keygen")
    if not tool:
        pytest.skip("ssh-keygen is not installed")
    monkeypatch.setattr(rr, "TOOL_PATH", os.path.dirname(tool))
    s = setup
    keys = {}
    for name in ("operator", "stranger"):
        key = s.tmp / name
        subprocess.run([tool, "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)], check=True)
        keys[name] = key
    pub = Path(str(keys["operator"]) + ".pub").read_text().split()
    Path(s.o.operator_signers).write_text(
        f'{rr.PRINCIPAL} namespaces="{rr.NAMESPACE}" {pub[0]} {pub[1]}\n')
    for name, expected in (("stranger", False), ("operator", True)):
        Path(str(s.auth) + ".sig").unlink(missing_ok=True)
        subprocess.run([tool, "-Y", "sign", "-n", rr.NAMESPACE, "-f", str(keys[name]), str(s.auth)], check=True,
                       capture_output=True)
        if expected:
            assert rr.apply(s.o, s.row, owner_checked=False) == "REGISTRATION_REBIND_WRITTEN"
        else:
            with pytest.raises(rr.Refused, match="not signed"):
                rr.apply(s.o, s.row, owner_checked=False)
    # The right key, the wrong namespace (another kind of operator signature) is refused too.
    Path(str(s.auth) + ".sig").unlink()
    subprocess.run([tool, "-Y", "sign", "-n", "kalillac-restore-reconciliation", "-f", str(keys["operator"]),
                    str(s.auth)], check=True, capture_output=True)
    assert rr.ssh_verify(s.auth.read_bytes(), Path(str(s.auth) + ".sig"), Path(s.o.operator_signers)) is False


# --- the unit's next-start registration settings (credential_probe.py registration-unit) ------------------------
import credential_probe as cp  # noqa: E402

GOOD_UNIT = {"KALILLAC_DB_HOST": "127.0.0.1", "KALILLAC_DB_PORT": "55501", "KALILLAC_DB_NAME": DR_DB,
             "KALILLAC_MIGRATION_REGISTRATION_ROLE": "kalillac_registration",
             "KALILLAC_ACCOUNT_REGISTRATION_ACTIVATION_FILE": "/srv/kalillac/protected/registration-activation.json",
             "KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE": "/srv/kalillac/protected/registration-keyring.json",
             "KALILLAC_ACCOUNT_REGISTRATION_DATABASE_CREDENTIAL_FILE":
                 "/srv/kalillac/protected/registration-credential.json"}


def _unit(values):
    class U:
        def __init__(self, name):
            self.name = name

        def environment(self):
            return {"values": dict(values), "passed": set()}
    return U


def test_registration_unit_prints_the_next_starts_settings(monkeypatch):
    monkeypatch.setattr(cp, "Unit", _unit(GOOD_UNIT))
    assert cp.cmd_registration_unit(["kalillac.service"]).split()[:3] == [DR_DB, DR_ENDPOINT, "kalillac_registration"]


@pytest.mark.parametrize("change", [
    {"KALILLAC_DATABASE_URL": "postgresql://x"}, {"KALILLAC_DB_HOST": ""}, {"KALILLAC_DB_PORT": "x"},
    {"KALILLAC_MIGRATION_REGISTRATION_ROLE": ""}, {"KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE": "relative"}])
def test_registration_unit_refuses_unplain_settings(monkeypatch, change):
    monkeypatch.setattr(cp, "Unit", _unit({**GOOD_UNIT, **change}))
    with pytest.raises(cp.Refused):
        cp.cmd_registration_unit(["kalillac.service"])
