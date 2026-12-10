"""registration_rebind.py: active registration carried onto an authorized recovery target, and nothing else.

    python -m pytest deploy/release/tests/test_registration_rebind.py -v      (Linux; as root for real ownership)

Real ssh-keygen keys and signatures, real file trees (trusted ancestry from "/"), deploy/recovery's target
registration file, and the protected files registration_activation.documents() writes; the rebind written is judged
by the RELEASE's own registration_startup checks (live anchor included). Covers the three independent findings:
physical clone identity (same endpoint, copied artifacts), signer trust (fixed policy, machine-key separation,
ancestry, path replacement during verification) and interrupted publication at every boundary.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from argparse import Namespace
from datetime import datetime, timezone
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import credential_probe as cp  # noqa: E402
import registration_activation as ra  # noqa: E402
import registration_rebind as rr  # noqa: E402

linux = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("ssh-keygen"),
                           reason="POSIX trust checks and OpenSSH ssh-keygen")
INSTANCE = "6f1c2f3e-8d4b-4a51-9c3e-2b7d1e0f9a11"
DEPLOYMENT = "kalillac-production"
POINT = "0123456789abcdef0123456789abcdef"
TARGET = "7311234567890123456:16999"
TID = "fedcba9876543210" * 2
DR_DB = "kalillac_dr_" + TID[:16]
ACTIVATED = Namespace(schema="kalillac", deployment_id=DEPLOYMENT, database="kalillac", db_host="127.0.0.1",
                      db_port=5432, stopped_release="a" * 40, lease_id=str(uuid.uuid4()),
                      registration_role="kalillac_registration")


def keygen(path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", path.name, "-f", str(path)], check=True)
    return Path(str(path) + ".pub").read_text().split()[:2]


def register(root):
    """deploy/recovery register-target's file, for this directory."""
    for name in ("pg", "socket"):
        (root / name).mkdir(mode=0o700, parents=True)
    info = root.stat()
    (root / rr.TARGET_REGISTRATION).write_text(json.dumps(
        {"format": 1, "purpose": "isolated-rehearsal", "id": TID, "device": info.st_dev, "inode": info.st_ino,
         "database": DR_DB, "port": 55501, "user": "kalillac_dr", "system_id": TARGET.split(":")[0]}))
    os.chmod(root / rr.TARGET_REGISTRATION, 0o600)


@pytest.fixture
def s(monkeypatch):
    parent = Path("/root") if os.geteuid() == 0 else Path.home()
    base = Path(tempfile.mkdtemp(prefix="kalillac-rebind-test-", dir=parent))
    os.chmod(base, 0o755)
    monkeypatch.setattr(rr, "TRUSTED_UIDS", (0, os.getuid()))
    try:
        recovery = base / "etc/kalillac/recovery"
        recovery.mkdir(parents=True, mode=0o755)
        keys = base / "keys"
        keys.mkdir(mode=0o700)
        operator, machine = keygen(keys / "operator"), keygen(keys / "machine")
        (recovery / "operator_signers").write_text(
            f'{rr.PRINCIPAL} namespaces="{rr.NAMESPACE}" {operator[0]} {operator[1]}\n')
        (recovery / "allowed_signers").write_text(f"kalillac-producer {machine[0]} {machine[1]}\n")
        monkeypatch.setattr(rr, "REGISTRATION_SIGNERS", str(recovery / "operator_signers"))
        monkeypatch.setattr(rr, "MACHINE_SIGNERS", str(recovery / "allowed_signers"))
        protected = base / "protected"
        protected.mkdir(mode=0o750)
        moment = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        activation, files = ra.documents(ACTIVATED, {"instance": INSTANCE, "total": 3, "unverified": 0}, "p" * 43,
                                         moment, moment)
        for name, raw in files.items():
            (protected / name).write_bytes(raw)
            os.chmod(protected / name, 0o440)
        root = base / "target-a"
        register(root)
        endpoint = f"{root}/socket:55501"
        auth_dir = base / "authorization"
        auth_dir.mkdir(mode=0o755)
        st = Namespace(base=base, keys=keys, recovery=recovery, protected=protected, root=root, auth=auth_dir / "rebind",
                       activation=activation, endpoint=endpoint,
                       row={"state": "active_zero_legacy", **{k: activation[k] for k in rr.ROW_KEYS}},
                       o=Namespace(protected_dir=str(protected), authorization=str(auth_dir / "rebind"),
                                   recovery_target=str(root), point=POINT, target_identity=TARGET, database=DR_DB,
                                   endpoint=endpoint, deployment_id=DEPLOYMENT, role="kalillac_registration"))
        sign(st)
        yield st
    finally:
        shutil.rmtree(base, ignore_errors=True)


def sign(st, key="operator", namespace=rr.NAMESPACE, **over):
    values = {"point": POINT, "target": TARGET, "recovery_target": TID, "database": DR_DB, "endpoint": st.endpoint,
              "deployment": DEPLOYMENT, "activation_id": st.activation["activation_id"],
              "evidence_sha256": st.activation["evidence_sha256"], **over}
    st.auth.write_bytes((rr.HEADER + "\n" + "".join(f"{k}={values[k]}\n" for k in rr.AUTH_FIELDS)).encode())
    Path(str(st.auth) + ".sig").unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", namespace, "-f", str(st.keys / key), str(st.auth)],
                   check=True, capture_output=True)


def snapshot(directory):
    return {p.name: (p.read_bytes(), p.stat().st_nlink) for p in sorted(directory.iterdir())}


def release(rebind_raw, protected, host, live=TARGET):
    pytest.importorskip("sqlalchemy")
    candidate = str(REPO / "candidate")
    if candidate not in sys.path:
        sys.path.insert(0, candidate)
    startup = pytest.importorskip("kalillac_accounts.registration_startup")
    from sqlalchemy.engine import make_url
    activation = json.loads((protected / ra.FILES["activation"]).read_bytes())
    evidence = json.loads((protected / ra.FILES["evidence"]).read_bytes())
    rebind = json.loads(rebind_raw)
    ordinary = make_url(f"postgresql+psycopg://kalillac_app@/{DR_DB}").set(host=host, port=55501)
    startup._rebind_shape(activation, evidence, rebind, live)
    startup._rebind_anchor(rebind, ordinary)
    startup._evidence_shape(activation, evidence, ordinary, rebind)
    return startup


# --- successful recovery ---------------------------------------------------------------------------------------
@linux
def test_an_authorized_recovery_writes_a_rebind_the_release_accepts(s):
    before = snapshot(s.protected)
    assert rr.check(s.o, s.row) == "REGISTRATION_REBIND_READY"
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_WRITTEN"
    after = snapshot(s.protected)
    assert {k: v for k, v in after.items() if k != rr.REBIND_NAME} == before       # nothing else written
    raw, links = after[rr.REBIND_NAME]
    assert links == 1 and oct((s.protected / rr.REBIND_NAME).stat().st_mode & 0o777) == "0o440"
    anchor = json.loads(raw)["target"]["recovery_target"]
    assert anchor["id"] == TID and anchor["root"] == str(s.root)
    release(raw, s.protected, f"{s.root}/socket")
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_PRESENT"                      # identical retry


# --- finding 1: physical clone identity --------------------------------------------------------------------------
@linux
def test_a_physical_clone_at_the_same_endpoint_with_copied_artifacts_is_refused(s):
    """Same system identifier and oid (a cold copy), same database name and socket endpoint, the same signed
    authorization, the same protected files and rebind: only the target's registration differs or is absent."""
    rr.apply(s.o, s.row)
    raw = (s.protected / rr.REBIND_NAME).read_bytes()
    release(raw, s.protected, f"{s.root}/socket")                                   # the original target
    from kalillac_accounts.registration_crypto import RegistrationUnavailable
    original = s.base / "original-target"
    s.root.rename(original)
    shutil.copytree(original, s.root, copy_function=shutil.copy2)    # cloned tree, registration file copied
    with pytest.raises(rr.Refused, match="not registered"):          # the copied registration names another inode
        rr.check(s.o, s.row)
    with pytest.raises(RegistrationUnavailable):
        release(raw, s.protected, f"{s.root}/socket")
    shutil.rmtree(s.root)                                            # re-registered at the same path: a new file
    register(s.root)
    with pytest.raises(RegistrationUnavailable):
        release(raw, s.protected, f"{s.root}/socket")
    (s.root / rr.TARGET_REGISTRATION).unlink()                        # registration absent
    with pytest.raises(rr.Refused, match="not registered"):
        rr.check(s.o, s.row)
    with pytest.raises(RegistrationUnavailable):
        release(raw, s.protected, f"{s.root}/socket")


@linux
def test_an_authorization_for_another_registered_target_or_a_tcp_endpoint_is_refused(s):
    sign(s, recovery_target="0" * 32)
    with pytest.raises(rr.Refused, match="another recovery_target"):
        rr.check(s.o, s.row)
    sign(s)
    o = Namespace(**{**vars(s.o), "endpoint": "127.0.0.1:55501"})
    with pytest.raises(rr.Refused):
        rr.check(o, s.row)


# --- finding 2: signer trust -------------------------------------------------------------------------------------
@linux
def test_only_the_fixed_owner_policy_authorizes(s):
    sign(s, key="machine")                                               # the host's machine-attestation key
    with pytest.raises(rr.Refused, match="not signed"):
        rr.check(s.o, s.row)
    sign(s, namespace="kalillac-restore-reconciliation")                # right key, another kind of signature
    with pytest.raises(rr.Refused, match="not signed"):
        rr.check(s.o, s.row)
    with pytest.raises(SystemExit):                                     # no caller-chosen signer argument exists
        rr.main(["check", "--operator-signers", "/tmp/x"])


@linux
def test_a_signer_policy_sharing_a_machine_key_is_refused(s):
    sign(s, key="machine")
    machine = (s.recovery / "allowed_signers").read_text().split()[1:3]
    with open(s.recovery / "operator_signers", "a") as policy:          # the machine key added to the policy
        policy.write(f'{rr.PRINCIPAL} namespaces="{rr.NAMESPACE}" {machine[0]} {machine[1]}\n')
    with pytest.raises(rr.Refused, match="shares a key with machine attestation"):
        rr.check(s.o, s.row)


@linux
@pytest.mark.parametrize("attack", ["symlinked_policy", "writable_policy", "writable_ancestor", "symlinked_sig",
                                     "linked_authorization", "absent_policy"])
def test_untrusted_acquisition_is_refused(s, attack):
    policy = s.recovery / "operator_signers"
    if attack == "symlinked_policy":
        real = s.base / "elsewhere"
        policy.rename(real)
        policy.symlink_to(real)
    elif attack == "writable_policy":
        os.chmod(policy, 0o666)
    elif attack == "writable_ancestor":
        os.chmod(s.recovery, 0o777)
    elif attack == "symlinked_sig":
        sig = Path(str(s.auth) + ".sig")
        sig.rename(s.base / "sig")
        sig.symlink_to(s.base / "sig")
    elif attack == "linked_authorization":
        os.link(s.auth, s.base / "second-name")
    else:
        policy.unlink()
    before = snapshot(s.protected)
    with pytest.raises(rr.Refused):
        rr.apply(s.o, s.row)
    assert snapshot(s.protected) == before


@linux
def test_a_file_changed_or_replaced_during_verification_is_refused(s):
    """The verifier sees only the bytes read once; a rewrite of an open file or a path swapped to other bytes while
    it runs is detected (the held descriptor's identity changes) and refused."""
    real = rr.ssh_verify

    def rewrite_policy(data, sig, signers):
        ok = real(data, sig, signers)
        policy = s.recovery / "operator_signers"
        policy.write_text(policy.read_text() + "# appended during verification\n")       # same inode, new bytes
        return ok
    with pytest.raises(rr.Refused, match="changed during verification"):
        rr.check(s.o, s.row, verify=rewrite_policy)

    def swap_authorization(data, sig, signers):
        ok = real(data, sig, signers)
        replacement = s.base / "authorization" / "replacement"
        replacement.write_bytes(data.replace(POINT.encode(), b"f" * 32))
        os.replace(replacement, s.auth)                                          # path swapped to new bytes
        return ok
    sign(s)
    with pytest.raises(rr.Refused, match="changed during verification"):     # the verified inode was unlinked
        rr.authorization(s.o.authorization, verify=swap_authorization)


# --- finding 3: interrupted publication ---------------------------------------------------------------------------
@linux
@pytest.mark.parametrize("boundary", ["temporary_partial", "temporary_written", "linked"])
def test_an_identical_retry_completes_every_interrupted_publication(s, boundary):
    assert rr.apply(s.o, s.row, stop_at=boundary) == "INTERRUPTED"
    assert rr.check(s.o, s.row) == "REGISTRATION_REBIND_READY"                  # check agrees with apply
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_WRITTEN"
    assert not (s.protected / rr.TEMPORARY_NAME).exists()
    raw = (s.protected / rr.REBIND_NAME).read_bytes()
    assert (s.protected / rr.REBIND_NAME).stat().st_nlink == 1
    release(raw, s.protected, f"{s.root}/socket")
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_PRESENT"


@linux
def test_an_interrupted_publication_of_other_bytes_is_refused_and_left_as_found(s):
    rr.apply(s.o, s.row, stop_at="linked")
    final = s.protected / rr.REBIND_NAME
    os.chmod(final, 0o640)
    final.write_bytes(final.read_bytes().replace(TARGET.encode(), b"7311234567890123456:17000"))
    os.chmod(final, 0o440)
    with pytest.raises(rr.Refused, match="interrupted publication of another rebind"):
        rr.check(s.o, s.row)
    with pytest.raises(rr.Refused):
        rr.apply(s.o, s.row)
    assert final.stat().st_nlink == 2
    os.unlink(s.protected / rr.TEMPORARY_NAME)
    with pytest.raises(rr.Refused, match="different rebind"):
        rr.apply(s.o, s.row)


@linux
def test_an_unsigned_or_other_authorization_never_completes_an_interruption(s):
    rr.apply(s.o, s.row, stop_at="linked")
    Path(str(s.auth) + ".sig").unlink()
    with pytest.raises(rr.Refused, match="missing"):
        rr.apply(s.o, s.row)
    sign(s, point="f" * 32)
    o = Namespace(**{**vars(s.o), "point": "f" * 32})
    with pytest.raises(rr.Refused, match="interrupted publication of another rebind"):
        rr.apply(o, s.row)
    assert (s.protected / rr.REBIND_NAME).stat().st_nlink == 2


# --- activation integrity ----------------------------------------------------------------------------------------
@linux
def test_tampering_an_unactivated_receipt_or_another_activation_is_refused(s):
    with pytest.raises(rr.Refused, match="not an active registration"):
        rr.apply(s.o, {**s.row, "state": "unactivated"})
    with pytest.raises(rr.Refused, match="not the protected activation"):
        rr.check(s.o, {**s.row, "activation_id": str(uuid.uuid4())})
    evidence = s.protected / ra.FILES["evidence"]
    os.chmod(evidence, 0o640)
    value = json.loads(evidence.read_bytes())
    value["database_identity"]["database_name"] = DR_DB
    evidence.write_bytes(rr.canonical(value))
    os.chmod(evidence, 0o440)
    with pytest.raises(rr.Refused, match="digest"):
        rr.check(s.o, s.row)
    assert not (s.protected / rr.REBIND_NAME).exists()


# --- the unit's next-start settings (credential_probe.py registration-unit) --------------------------------------
GOOD_UNIT = {"KALILLAC_DB_HOST": "/srv/kalillac-rehearsal/target-a/socket", "KALILLAC_DB_PORT": "55501",
             "KALILLAC_DB_NAME": DR_DB, "KALILLAC_MIGRATION_REGISTRATION_ROLE": "kalillac_registration",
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
    assert cp.cmd_registration_unit(["kalillac.service"]).split()[:3] == [
        DR_DB, "/srv/kalillac-rehearsal/target-a/socket:55501", "kalillac_registration"]


@pytest.mark.parametrize("change", [
    {"KALILLAC_DATABASE_URL": "postgresql://x"}, {"KALILLAC_DB_HOST": ""}, {"KALILLAC_DB_HOST": "/a b"},
    {"KALILLAC_DB_PORT": "x"}, {"KALILLAC_MIGRATION_REGISTRATION_ROLE": ""},
    {"KALILLAC_ACCOUNT_REGISTRATION_KEYRING_FILE": "relative"}])
def test_registration_unit_refuses_unplain_settings(monkeypatch, change):
    monkeypatch.setattr(cp, "Unit", _unit({**GOOD_UNIT, **change}))
    with pytest.raises(cp.Refused):
        cp.cmd_registration_unit(["kalillac.service"])


def test_hosted_deploy_tooling_selects_the_rehearsal_and_these_tests():
    workflow = (REPO / ".github/workflows/deploy-tooling-verification.yml").read_text(encoding="utf-8")
    job = workflow[workflow.index("  disposable-systemd:"):workflow.index("  preflight-real-application:")]
    assert "sudo python3 -I deploy/release/tests/registration-rebind-rehearsal.py" in job
    assert "deploy/release/tests/test_registration_rebind.py" in workflow
    script = (HERE / "tests/registration-rebind-rehearsal.py").read_text(encoding="utf-8")
    for marker in ("CLONE_SAME_TARGET_TUPLE", "CLONE_APP_REFUSED", "UNREGISTERED_APP_REFUSED",
                   "REBIND_INTERRUPTED_RETRY_WRITTEN", "REGISTRATION_REBIND_REHEARSAL_PASS"):
        assert marker in script
