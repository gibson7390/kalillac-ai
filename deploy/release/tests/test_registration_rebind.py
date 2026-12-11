"""registration_rebind.py: active registration carried onto an authorized recovery target, and nothing else.

    python -m pytest deploy/release/tests/test_registration_rebind.py -v      (Linux; as root for real ownership)

Real ssh-keygen keys and signatures, real file trees (trusted ancestry from "/"), deploy/recovery's target
registration file, and the protected files registration_activation.documents() writes; the rebind written is judged
by the RELEASE's own registration_startup checks (live anchor included). Covers the three independent findings:
physical clone identity (same endpoint, copied artifacts), signer trust (fixed policy, machine-key separation,
ancestry, path replacement during verification) and interrupted publication at every boundary; and the three r2
findings: recovery-target custody (the cluster substituted beneath the intact root and registration), temporary
provenance (an unrelated temporary is refused and preserved) and the handoff's explicit database routing.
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
DEPLOYMENT = "kalillac-production"          # the activation's (original) deployment
RECOVERY = "kalillac-recovery-1"           # a recovery is a new deployment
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


# The recovery (database) OS user: a separate unprivileged UID when run as root, else the test's own user.
if sys.platform == "linux":
    import pwd
    DB_USER = pwd.getpwnam("nobody") if os.geteuid() == 0 else pwd.getpwuid(os.getuid())


def as_db_user(*argv):
    """A command as the recovery UID (root only: runuser), its exit status."""
    return subprocess.run(["runuser", "-u", DB_USER.pw_name, "--", *map(str, argv)], capture_output=True).returncode


def register(root):
    """deploy/recovery register-target's layout and file, for this directory: everything the recovery UID's, private."""
    root.mkdir(mode=0o700)
    for name in ("pg", "socket"):
        (root / name).mkdir(mode=0o700)
    info = root.stat()
    (root / rr.TARGET_REGISTRATION).write_text(json.dumps(
        {"format": 1, "purpose": "isolated-rehearsal", "id": TID, "device": info.st_dev, "inode": info.st_ino,
         "database": DR_DB, "port": 55501, "user": DB_USER.pw_name, "system_id": TARGET.split(":")[0]}))
    os.chmod(root / rr.TARGET_REGISTRATION, 0o600)
    for path in (root, root / "pg", root / "socket", root / rr.TARGET_REGISTRATION):
        os.chown(path, DB_USER.pw_uid, DB_USER.pw_gid)


@pytest.fixture
def s(monkeypatch):
    parent = Path("/run") if os.geteuid() == 0 else Path.home()     # traversable by the recovery UID
    base = Path(tempfile.mkdtemp(prefix="kalillac-rebind-test-", dir=parent))
    os.chmod(base, 0o755)
    monkeypatch.setattr(rr, "TRUSTED_UIDS", (0, os.getuid()))
    # No postmaster here: the live proof (/proc) is the real-PostgreSQL rehearsal's; every call is recorded.
    served = []
    monkeypatch.setattr(rr, "_served", lambda base, port, uid: served.append((str(base), port, uid)))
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
        issue(protected, RECOVERY)                  # as the handoff's credential rotation does before `apply`
        root = base / "target-a"
        register(root)
        assert rr.custody(str(root), DR_DB) == f"REGISTRATION_TARGET_CUSTODY {TID}"
        assert served == [(str(root), 55501, DB_USER.pw_uid)] * 2         # before and after sealing
        endpoint = f"{root}/socket:55501"
        auth_dir = base / "authorization"
        auth_dir.mkdir(mode=0o755)
        st = Namespace(base=base, keys=keys, served=served, recovery=recovery, protected=protected, root=root, auth=auth_dir / "rebind",
                       activation=activation, endpoint=endpoint,
                       row={"state": "active_zero_legacy", **{k: activation[k] for k in rr.ROW_KEYS}},
                       o=Namespace(protected_dir=str(protected), authorization=str(auth_dir / "rebind"),
                                   recovery_target=str(root), point=POINT, target_identity=TARGET, database=DR_DB,
                                   endpoint=endpoint, deployment_id=RECOVERY, role="kalillac_registration"))
        sign(st)
        yield st
    finally:
        shutil.rmtree(base, ignore_errors=True)


def sign(st, key="operator", namespace=rr.NAMESPACE, **over):
    values = {"point": POINT, "target": TARGET, "recovery_target": TID, "database": DR_DB, "endpoint": st.endpoint,
              "recovery_deployment": RECOVERY, "activation_id": st.activation["activation_id"],
              "evidence_sha256": st.activation["evidence_sha256"], **over}
    st.auth.write_bytes((rr.HEADER + "\n" + "".join(f"{k}={values[k]}\n" for k in rr.AUTH_FIELDS)).encode())
    Path(str(st.auth) + ".sig").unlink(missing_ok=True)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", namespace, "-f", str(st.keys / key), str(st.auth)],
                   check=True, capture_output=True)


def issue(protected, deployment):
    """The registration credential issued for a deployment (lib.sh registration_json_stage): only that field changes."""
    path = protected / rr.FILES["credential"]
    os.chmod(path, 0o640)
    path.write_bytes(rr.canonical({**json.loads(path.read_bytes()), "deployment_id": deployment}))
    os.chmod(path, 0o440)


def snapshot(directory):
    return {p.name: (p.read_bytes(), p.stat().st_nlink) for p in sorted(directory.iterdir())}


def release(rebind_raw, protected, host, live=TARGET):
    pytest.importorskip("sqlalchemy")
    candidate = str(REPO / "candidate")
    if candidate not in sys.path:
        sys.path.insert(0, candidate)
    startup = pytest.importorskip("kalillac_accounts.registration_startup")
    startup.CUSTODY_UIDS = (0, os.getuid())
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
    rr.custody(str(s.root), DR_DB)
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


# --- r2 finding 1: recovery-target custody -----------------------------------------------------------------------
@linux
def test_custody_makes_root_socket_and_registration_root_owned_and_pg_the_database_users(s):
    modes = {n: os.lstat(s.root / n) for n in ("", "socket", "pg", rr.TARGET_REGISTRATION)}
    assert [oct(m.st_mode & 0o777) for m in modes.values()] == ["0o711", "0o711", "0o700", "0o444"]
    if os.geteuid() == 0:
        assert [m.st_uid for m in modes.values()] == [0, 0, DB_USER.pw_uid, 0]
    assert rr.custody(str(s.root), DR_DB) == f"REGISTRATION_TARGET_CUSTODY {TID}"     # idempotent


@linux
def test_a_target_not_in_custody_or_not_shown_served_by_its_pg_is_refused(s, monkeypatch):
    os.chmod(s.root, 0o700)                                              # as register-target leaves it
    with pytest.raises(rr.Refused, match="not in root custody"):
        rr.check(s.o, s.row)
    os.chmod(s.root, 0o711)
    rr.check(s.o, s.row)

    def not_served(base, port, uid):
        raise rr.Refused("the cluster serving the registered socket cannot be shown to be pg/")
    monkeypatch.setattr(rr, "_served", not_served)
    with pytest.raises(rr.Refused, match="cannot be shown"):
        rr.check(s.o, s.row)
    assert not (s.protected / rr.REBIND_NAME).exists()


@linux
def test_the_real_served_proof_refuses_a_target_with_no_postmaster(s, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(rr, "TRUSTED_UIDS", (0, os.getuid()))
    with pytest.raises(rr.Refused, match="cannot be shown to be pg/"):
        rr._served(s.root, 55501, DB_USER.pw_uid)


@linux
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="a separate recovery UID (runuser)")
def test_the_recovery_uid_cannot_substitute_the_cluster_beneath_the_intact_root(s):
    """Codex r2 finding 1, exactly: the recovery UID renames pg/ and creates another, the root and registration file
    untouched. Before custody the substitution is possible and custody refuses the result; after custody the
    recovery UID can no longer do it at all, and a substitution by anyone else is refused by the release."""
    rr.apply(s.o, s.row)
    raw = (s.protected / rr.REBIND_NAME).read_bytes()
    release(raw, s.protected, f"{s.root}/socket")
    anchor = json.loads(raw)["target"]["recovery_target"]
    # after custody: every substitution step is denied to the recovery UID
    assert as_db_user("mv", s.root / "pg", s.root / "pg-old") != 0
    assert as_db_user("mkdir", s.root / "pg-new") != 0
    assert as_db_user("mv", s.root / "socket", s.root / "socket-old") != 0
    assert as_db_user("touch", s.root / "socket" / ".s.PGSQL.55501") != 0
    assert as_db_user("sh", "-c", f"echo {{}} > {s.root / rr.TARGET_REGISTRATION}") != 0
    assert as_db_user("ls", s.root) != 0 and as_db_user("test", "-x", s.root) == 0      # traverse, not list
    assert sorted(os.listdir(s.root)) == sorted(rr.TARGET_ENTRIES)
    assert rr.check(s.o, s.row) == "REGISTRATION_REBIND_READY"
    release(raw, s.protected, f"{s.root}/socket")
    # the same substitution by a privileged actor, root and registration intact: the release refuses it
    from kalillac_accounts.registration_crypto import RegistrationUnavailable
    (s.root / "pg").rename(s.base / "pg-old")
    (s.root / "pg").mkdir(mode=0o700)
    os.chown(s.root / "pg", DB_USER.pw_uid, DB_USER.pw_gid)
    assert (os.lstat(s.root).st_ino, os.lstat(s.root / rr.TARGET_REGISTRATION).st_ino) == (
        anchor["root_inode"], anchor["registration_inode"])
    with pytest.raises(RegistrationUnavailable):
        release(raw, s.protected, f"{s.root}/socket")
    # before custody (as register-target leaves it): the recovery UID can substitute, and custody refuses that
    os.rmdir(s.root / "pg")
    (s.base / "pg-old").rename(s.root / "pg")
    for path, mode in ((s.root, 0o700), (s.root / "socket", 0o700), (s.root / rr.TARGET_REGISTRATION, 0o600)):
        os.chown(path, DB_USER.pw_uid, DB_USER.pw_gid)
        os.chmod(path, mode)
    assert as_db_user("mv", s.root / "pg", s.root / "pg-old") == 0
    assert as_db_user("mkdir", "-m", "700", s.root / "pg") == 0
    with pytest.raises(rr.Refused, match="other entries"):
        rr.custody(str(s.root), DR_DB)
    with pytest.raises(rr.Refused, match="other entries"):
        rr.check(s.o, s.row)
    assert as_db_user("rmdir", s.root / "pg") == 0 and as_db_user("mv", s.root / "pg-old", s.root / "pg") == 0
    with pytest.raises(rr.Refused, match="not in root custody"):           # restored, but no longer in custody
        rr.check(s.o, s.row)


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
@pytest.mark.parametrize("kind", ["other_owner", "writable", "other_bytes", "longer", "wrong_mode", "two_links",
                                  "symbolic_link", "directory"])
def test_an_unrelated_temporary_is_refused_and_preserved(s, kind):
    """r2 finding 2: only this tool's own interrupted write of these exact bytes may be removed and rewritten."""
    raw = rr.plan(s.o, s.row)
    temporary = s.protected / rr.TEMPORARY_NAME
    if kind == "symbolic_link":
        (s.base / "elsewhere").write_bytes(raw)
        temporary.symlink_to(s.base / "elsewhere")
    elif kind == "directory":
        temporary.mkdir()
    else:
        temporary.write_bytes({"other_bytes": b"unrelated synthetic staging object", "longer": raw + b"\n"}
                              .get(kind, raw[:10]))
        os.chmod(temporary, {"writable": 0o666, "wrong_mode": 0o644}.get(kind, 0o600))
        if kind == "other_owner":
            if os.geteuid() != 0:
                pytest.skip("another owner needs root")
            os.chown(temporary, DB_USER.pw_uid, DB_USER.pw_gid)
        if kind == "two_links":
            os.link(temporary, s.base / "second-name")
    before = (os.lstat(temporary).st_ino, os.lstat(temporary).st_mode,
              None if kind == "directory" else os.readlink(temporary) if kind == "symbolic_link"
              else temporary.read_bytes())
    for attempt in (rr.check, rr.apply):
        with pytest.raises(rr.Refused, match="unrecognized temporary"):
            attempt(s.o, s.row)
    assert (os.lstat(temporary).st_ino, os.lstat(temporary).st_mode,
            None if kind == "directory" else os.readlink(temporary) if kind == "symbolic_link"
            else temporary.read_bytes()) == before
    assert not (s.protected / rr.REBIND_NAME).exists()


@linux
@pytest.mark.parametrize("length", ["empty", "prefix", "whole_0600", "whole_0440"])
def test_our_own_interrupted_temporary_is_resumed(s, length):
    raw = rr.plan(s.o, s.row)
    temporary = s.protected / rr.TEMPORARY_NAME
    temporary.write_bytes({"empty": b"", "prefix": raw[:7]}.get(length, raw))
    if length == "whole_0440":
        os.chown(temporary, os.geteuid(), os.lstat(s.protected / ra.FILES["activation"]).st_gid)
    os.chmod(temporary, 0o440 if length == "whole_0440" else 0o600)
    assert rr.check(s.o, s.row) == "REGISTRATION_REBIND_READY"
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_WRITTEN"
    assert not temporary.exists() and (s.protected / rr.REBIND_NAME).read_bytes() == raw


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
                   "REBIND_INTERRUPTED_RETRY_WRITTEN", "REGISTRATION_REBIND_REHEARSAL_PASS",
                   "CUSTODY_SUBSTITUTED_CLUSTER_REFUSED", "CLUSTER_SUBSTITUTION_DENIED", "SOCKET_TAKEOVER_DENIED",
                   "APP_UID_PG_DENIED", "ROUTE_RESTORECHECK_REGISTERED_ENDPOINT", "ROUTE_PSQL_RO_REGISTERED_ENDPOINT",
                   "BILLING_DISABLED_NO_OBLIGATIONS_PASS", "BILLING_DISABLED_OUTSTANDING_REFUSED",
                   "BILLING_DISABLED_CLOSURE_REFUSED", "BILLING_DISABLED_UNVERIFIABLE_REFUSED"):
        assert marker in script
    assert "--app-os-user runner" in job


# --- r2 finding 3: the handoff's database routing -----------------------------------------------------------------
def test_restorecheck_names_the_registered_socket_and_port_and_verifies_the_server(monkeypatch):
    import restorecheck
    calls = []

    def psql(argv, **kwargs):
        calls.append((argv, kwargs["env"]))
        reply = b"/srv/t/socket 55501" if answer[0] else b"/var/run/postgresql 5432"
        return subprocess.CompletedProcess(argv, 0, stdout=reply, stderr=b"")
    answer = [True]
    monkeypatch.setattr(restorecheck.shutil, "which", lambda tool, **_: "/usr/bin/" + tool)
    monkeypatch.setattr(restorecheck.subprocess, "run", psql)
    monkeypatch.setenv("PGHOST", "/var/run/postgresql")
    monkeypatch.setenv("PGPORT", "5432")
    monkeypatch.setenv("PGHOSTADDR", "127.0.0.1")
    args = Namespace(database=DR_DB, db_os_user="nobody", socket="/srv/t/socket", port=55501)
    restorecheck.Psql(args)
    argv, env = calls[-1]
    assert argv[:4] == ["/usr/bin/runuser", "-u", "nobody", "--"]
    assert argv[argv.index("-h") + 1] == "/srv/t/socket" and argv[argv.index("-p") + 1] == "55501"
    assert not any(k.startswith("PG") for k in env)
    answer[0] = False                                                    # another server answers
    with pytest.raises(restorecheck.Refused, match="not the one at --socket"):
        restorecheck.Psql(args)


def test_every_handoff_database_session_is_routed_to_the_registered_target():
    import re
    handoff = (HERE / "restore-handoff.sh").read_text(encoding="utf-8")
    lib = (HERE / "lib.sh").read_text(encoding="utf-8")
    for source in (handoff, lib):
        for line in source.splitlines():
            if re.search(r'runuser -u "\$DB_OS_USER" -- psql', line):
                assert 'PSQL_ROUTE[@]' in line or 'PSQL_ROUTE[@]' in source[source.index(line):][:400].split(
                    "\n", 2)[1], line
    assert '--db-os-user "$DB_OS_USER" \\\n        --socket "$TARGET_SOCKET" --port "$TARGET_PORT"' in handoff
    preflight = handoff[handoff.index('log "Preflight"'):]
    routed = preflight.index('PSQL_ROUTE=(-h "$TARGET_SOCKET" -p "$TARGET_PORT")')
    assert preflight.index("for pg_variable in ${!PG@}; do unset") < routed
    assert preflight.index("registration_rebind.py\" endpoint") < routed
    assert routed < preflight.index("$(psql_ro ") and routed < preflight.index("$(db_revision)")
    assert '$reg_endpoint == "$TARGET_SOCKET:$TARGET_PORT"' in handoff


# --- supplemental: the billing-disabled (C2R) recovery path -------------------------------------------------------
def _obligations(answers, extra=()):
    import contextlib
    import io
    import restorecheck

    class Fake:
        def __init__(self, args):
            pass

        def value(self, sql):
            if isinstance(answers, Exception):
                raise answers
            if sql == restorecheck.REVISION_SQL:
                return answers.get("revision", "0039_billing_closure_guard")
            if sql == restorecheck.IDENTITY_SQL:
                return TARGET
            key = next(k for k, q in restorecheck.billing_queries(39) if q == sql)
            return answers.get(key, "0")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = restorecheck.main(["--obligations", "--db-os-user", "nobody", "--socket", "/t/socket", "--port", "55501",
                                  "--database", DR_DB, "--revision", "0039_billing_closure_guard", *extra],
                                 psql_factory=Fake)
    return code, out.getvalue().strip().splitlines()[-1]


def test_obligations_none_passes_only_when_every_count_is_zero():
    assert _obligations({}) == (0, f"OBLIGATIONS_NONE {TARGET}")


@pytest.mark.parametrize("key", ["linked_subscriptions", "pending_checkouts", "unsettled_reservations",
                                 "open_billing_cases", "closures_in_progress"])
def test_any_outstanding_obligation_refuses(key):
    assert _obligations({key: "1"}) == (2, f"OBLIGATIONS_OUTSTANDING {key}")


@pytest.mark.parametrize("answers,extra", [
    ({"revision": "0034_commercial_checkout_fence"}, ()), ({"pending_checkouts": ""}, ()),
    ({"pending_checkouts": "-1"}, ()), (RuntimeError("psql failed"), ()),
    ({}, ("--reconciliation", "/r.json")), ({}, ("--fenced-role", "kalillac_app")), ({}, ("--fence",))])
def test_ambiguous_or_unverifiable_obligations_refuse(answers, extra):
    assert _obligations(answers, extra) == (2, "OBLIGATIONS_UNVERIFIED")


@pytest.mark.parametrize("value,verdict", [("", "disabled"), ("0", "disabled"), ("off", "disabled"),
                                           (" False ", "disabled"), ("1", "enabled"), ("ON", "enabled"),
                                           ("yes", "enabled"), ("maybe", None), ("2", None)])
def test_billing_unit_reads_the_applications_flag_and_refuses_ambiguity(monkeypatch, value, verdict):
    monkeypatch.setattr(cp, "Unit", _unit({**GOOD_UNIT, "KALILLAC_BILLING_ENABLED": value}))
    if verdict is None:
        with pytest.raises(cp.Refused):
            cp.cmd_billing_unit(["kalillac.service"])
    else:
        assert cp.cmd_billing_unit(["kalillac.service"]) == verdict


def test_billing_unit_refuses_a_flag_passed_in_from_outside(monkeypatch):
    class U:
        def __init__(self, name):
            self.name = name

        def environment(self):
            return {"values": {}, "passed": {"KALILLAC_BILLING_ENABLED"}}
    monkeypatch.setattr(cp, "Unit", U)
    with pytest.raises(cp.Refused, match="from outside"):
        cp.cmd_billing_unit(["kalillac.service"])


def test_the_handoff_verifies_zero_obligations_before_any_change_and_never_reconciles_with_billing_off():
    handoff = (HERE / "restore-handoff.sh").read_text(encoding="utf-8")
    body = handoff[handoff.index('log "Preflight"'):]
    preflight = body[:body.index("PHASE=fenced")]
    assert "BILLING_MODE=$(credential_probe billing-unit" in preflight
    assert preflight.index("no_obligations ||") < preflight.index('log "Preflight passed')
    assert "pass 'disabled', not a Stripe mode" in preflight and "name the Stripe mode (live|test)" in preflight
    rec = body[body.index("PHASE=reconciliation"):body.index("# ================================================================ 5.")]
    enabled, disabled = rec.split("\nelse\n")
    assert enabled.startswith("PHASE=reconciliation\nif [[ $BILLING_MODE == enabled ]]; then")
    assert "reconcile list" in enabled and "reconcile apply" in enabled and "restore_binding reconciled" in enabled
    assert "reconcile" not in disabled.replace("reconciliation", "") and "no_obligations ||" in disabled
    started = body[body.index("PHASE=started"):body.index("PHASE=exposed")]
    assert '! truthy "$(proc_env "$NEW_PID" KALILLAC_BILLING_ENABLED)"' in started
    assert "<live|test|disabled>" in handoff and 'echo "Payments:         $PAYMENTS"' in handoff


@pytest.mark.skipif(not shutil.which("bash") or sys.platform != "linux", reason="the handoff's own bash function")
@pytest.mark.parametrize("output,status,expected", [
    (f"OBLIGATIONS_NONE {TARGET}", 0, 0), ("OBLIGATIONS_NONE 1:2", 0, 1),
    ("OBLIGATIONS_OUTSTANDING pending_checkouts", 2, 1), ("OBLIGATIONS_UNVERIFIED", 2, 1),
    (f"OBLIGATIONS_NONE {TARGET}", 2, 1)])
def test_the_handoffs_no_obligations_judges_the_exact_target(output, status, expected):
    handoff = (HERE / "restore-handoff.sh").read_text(encoding="utf-8")
    function = handoff[handoff.index("no_obligations() {"):]
    function = function[:function.index("\n}\n") + 3]
    script = (f"set -euo pipefail\nIDENTITY={TARGET}\nrestorecheck() {{ echo '{{}}'; echo '{output}'; return {status}; }}\n"
              f"{function}\nno_obligations")
    assert subprocess.run(["bash", "-c", script], capture_output=True).returncode == expected


@linux
@pytest.mark.skipif(sys.platform != "linux" or os.geteuid() != 0, reason="a database OS user distinct from the recovery UID")
def test_a_database_os_user_distinct_from_the_recovery_identity_is_named_explicitly(s):
    """Codex's fixture: the recovery identity registered the target; another OS user owns the data and runs the
    cluster. Custody and the rebind accept that user only when named (--db-os-user); the default stays the
    registered one, and the release checks the named one."""
    other = pwd.getpwnam("daemon")
    os.chown(s.root / "pg", other.pw_uid, other.pw_gid)
    with pytest.raises(rr.Refused, match="not the database user's"):
        rr.check(s.o, s.row)
    assert rr.custody(str(s.root), DR_DB, "daemon") == f"REGISTRATION_TARGET_CUSTODY {TID}"
    o = Namespace(**{**vars(s.o), "db_os_user": "daemon"})
    assert rr.apply(o, s.row) == "REGISTRATION_REBIND_WRITTEN"
    raw = (s.protected / rr.REBIND_NAME).read_bytes()
    assert json.loads(raw)["target"]["recovery_target"]["database_uid"] == other.pw_uid
    release(raw, s.protected, f"{s.root}/socket")
