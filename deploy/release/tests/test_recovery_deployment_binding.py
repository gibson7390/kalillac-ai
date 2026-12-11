"""The recovery deployment, across V1 and registration (hosted run 48729755431 halted on their conflict).

Production binds the V1 latch and the registration activation to one DEPLOYMENT_ID (D1). A recovery is a NEW
deployment (D2): the V1 rebind (candidate/tools/v1_security_transition.py, unchanged) refuses the restored binding's
own; registration now follows it: the operator's signed authorization names recovery_deployment=D2, registration_rebind
refuses D1, the handoff's rotation issues the registration credential for D2 only after that check, the rebind records
D2 beside the activation's unchanged D1, and the release serves registration as D2 only through that verified rebind.
These tests run the pinned V1 rebind and the delivered registration tooling and release together on one recovery,
including a recovery of an already recovered deployment (D2 -> D3) and the refusals of every other deployment.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CANDIDATE = REPO / "candidate"
LIB = REPO / "deploy/release/lib.sh"
HANDOFF = REPO / "deploy/release/restore-handoff.sh"
ORIGINAL = "kalillac-production"        # test_registration_rebind.DEPLOYMENT: the activation's deployment (D1)
RECOVERY = "kalillac-recovery-1"        # test_registration_rebind.RECOVERY (D2)
NEXT = "kalillac-recovery-2"            # a recovery of the recovered deployment (D3)
linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the registration rebind runs on Linux")


def _v1():
    pytest.importorskip("sqlalchemy")
    if str(CANDIDATE) not in sys.path:
        sys.path.insert(0, str(CANDIDATE))
    from tools import v1_security_transition as tool
    from kalillac_accounts.v1_schema import ACTIVE
    return tool, ACTIVE


class _Reached(Exception):
    """The V1 rebind got past its deployment rule to its next read."""


def v1_rebind(monkeypatch, restored, deployment):
    """The pinned V1 rebind (dry run) against a restored active latch bound to `restored`, as `deployment`."""
    tool, active = _v1()
    import sqlalchemy.orm

    class Result:
        def __init__(self, value):
            self.value = value

        def scalar_one(self):
            return self.value

        one_or_none = one = scalar_one

    class Session:
        def __init__(self, bind):
            pass

        def execute(self, clause, params=None):
            sql = str(clause)
            if "alembic_version" in sql:
                return Result(tool.HEAD)
            if "FOR UPDATE" in sql:
                return Result((active, restored))
            raise _Reached(sql)

    class Transaction:
        is_active = True

        def rollback(self):
            self.is_active = False

        commit = rollback

    class Connection:
        def begin(self):
            return Transaction()

        def exec_driver_sql(self, sql):
            return None

    monkeypatch.setattr(sqlalchemy.orm, "Session", Session)
    for setting, role in (("KALILLAC_V1_SECURITY_SERVICE_ROLE", "kalillac_v1_service"),
                          ("KALILLAC_V1_SECURITY_OPERATOR_ROLE", "kalillac_v1_operator"),
                          ("KALILLAC_V1_SECURITY_EXECUTOR_ROLE", "kalillac_v1_executor")):
        monkeypatch.setenv(setting, role)
    try:
        tool.rebind(Connection(), environ={"KALILLAC_DEPLOYMENT_ID": deployment}, read_file=None,
                    release_sha="b432194ba19332cea8f41807e70025b9de8c0958", apply=False)
    except _Reached:
        return "passes"
    except tool.Refused as refused:
        return "refused: " + str(refused)
    return "returned"


def test_v1_still_refuses_the_restored_deployment_and_admits_a_new_one(monkeypatch):
    assert v1_rebind(monkeypatch, ORIGINAL, ORIGINAL).startswith("refused: KALILLAC_DEPLOYMENT_ID must name the recovery")
    assert v1_rebind(monkeypatch, ORIGINAL, RECOVERY) == "passes"


# --- the whole recovery: V1 and registration agree on D2 ------------------------------------------------------
@linux
def test_one_recovery_deployment_passes_v1_registration_and_the_release(s, monkeypatch):
    from test_registration_rebind import issue, release, rr
    before = {name: (s.protected / name).read_bytes() for name in (rr.FILES["activation"], rr.FILES["evidence"])}
    # Preflight (before the rotation): the credential is still the original deployment's; the authorization is D2's.
    issue(s.protected, ORIGINAL)
    assert rr.check(s.o, s.row) == "REGISTRATION_REBIND_READY"
    with pytest.raises(rr.Refused, match="not issued for the recovery deployment"):
        rr.apply(s.o, s.row)                         # never written before the credential is issued for D2
    assert not (s.protected / rr.REBIND_NAME).exists()
    # Step 2 (rotation) issues the credential for D2; step 3 (V1) rebinds the latch to the same D2; step 5 writes.
    issue(s.protected, RECOVERY)
    assert v1_rebind(monkeypatch, ORIGINAL, s.o.deployment_id) == "passes"
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_WRITTEN"
    raw = (s.protected / rr.REBIND_NAME).read_bytes()
    rebind = json.loads(raw)
    assert rebind["format_version"] == 2 and rebind["recovery_deployment"] == RECOVERY
    assert rebind["deployment_id"] == s.activation["deployment_id"] == ORIGINAL      # history kept
    assert {name: (s.protected / name).read_bytes() for name in before} == before       # activation untouched
    startup = release(raw, s.protected, f"{s.root}/socket")
    activation = json.loads(before[rr.FILES["activation"]])
    assert startup.serving_deployment(activation, rebind) == RECOVERY                 # = V1's KALILLAC_DEPLOYMENT_ID
    assert startup.serving_deployment(activation, None) == ORIGINAL                   # outside recovery: unchanged


@linux
def test_the_activations_own_deployment_is_refused_by_both(s, monkeypatch):
    from test_registration_rebind import rr, sign
    sign(s, recovery_deployment=ORIGINAL)
    s.o.deployment_id = ORIGINAL
    with pytest.raises(rr.Refused, match="a recovery is a new deployment"):
        rr.check(s.o, s.row)
    assert v1_rebind(monkeypatch, ORIGINAL, ORIGINAL).startswith("refused:")


@linux
@pytest.mark.parametrize("signed, handoff", [(RECOVERY, NEXT), (NEXT, RECOVERY)])
def test_a_deployment_other_than_the_signed_one_is_refused(s, signed, handoff):
    from test_registration_rebind import issue, rr, sign
    sign(s, recovery_deployment=signed)
    s.o.deployment_id = handoff
    issue(s.protected, handoff)
    with pytest.raises(rr.Refused, match="names another recovery_deployment"):
        rr.apply(s.o, s.row)
    assert not (s.protected / rr.REBIND_NAME).exists()


@linux
def test_an_unsigned_or_v2_authorization_is_refused(s):
    from test_registration_rebind import rr
    Path(str(s.auth) + ".sig").unlink()
    with pytest.raises(rr.Refused):
        rr.check(s.o, s.row)
    v2 = s.auth.read_text().replace(rr.HEADER, "kalillac-registration-rebind v2").replace("recovery_deployment=",
                                                                                          "deployment=")
    s.auth.write_text(v2)
    subprocess.run(["ssh-keygen", "-Y", "sign", "-n", rr.NAMESPACE, "-f", str(s.keys / "operator"), str(s.auth)],
                   check=True, capture_output=True)
    with pytest.raises(rr.Refused):
        rr.check(s.o, s.row)


@linux
def test_a_credential_issued_for_another_deployment_is_refused(s):
    from test_registration_rebind import issue, rr
    issue(s.protected, NEXT)
    with pytest.raises(rr.Refused, match="not issued for the recovery deployment"):
        rr.apply(s.o, s.row)


@linux
def test_a_recovery_of_the_recovered_deployment(s, monkeypatch):
    """Recovery 1 ran as D2. Its backups hold the original activation (D1) and a V1 latch bound to D2. Recovery 2 runs
    as D3: V1 refuses D2 and admits D3; registration refuses to replace recovery 1's rebind (fail closed), and once the
    operator starts from the activation's own files it writes D3's, the activation still D1."""
    from test_registration_rebind import issue, release, rr, sign
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_WRITTEN"                     # recovery 1 (D2)
    assert v1_rebind(monkeypatch, RECOVERY, RECOVERY).startswith("refused:")
    assert v1_rebind(monkeypatch, RECOVERY, NEXT) == "passes"
    sign(s, recovery_deployment=NEXT)
    s.o.deployment_id = NEXT
    issue(s.protected, NEXT)
    with pytest.raises(rr.Refused, match="a previous recovery's rebind is never replaced"):
        rr.apply(s.o, s.row)
    (s.protected / rr.REBIND_NAME).rename(s.base / "recovery-1.rebind.json")          # the operator's explicit step
    assert rr.apply(s.o, s.row) == "REGISTRATION_REBIND_WRITTEN"
    raw = (s.protected / rr.REBIND_NAME).read_bytes()
    rebind = json.loads(raw)
    assert rebind["recovery_deployment"] == NEXT and rebind["deployment_id"] == ORIGINAL
    startup = release(raw, s.protected, f"{s.root}/socket")
    assert startup.serving_deployment(s.activation, rebind) == NEXT


# --- the handoff's issuance -----------------------------------------------------------------------------------
def _function(name):
    return re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", LIB.read_text(), re.M | re.S).group(0)


@linux
@pytest.mark.parametrize("deployment, expected", [("", ORIGINAL), (RECOVERY, RECOVERY)])
def test_the_rotation_issues_the_credential_only_when_the_handoff_names_a_deployment(tmp_path, deployment, expected):
    credential = tmp_path / "registration-credential.json"
    credential.write_text(json.dumps({"format_version": 1, "role": "kalillac_registration", "deployment_id": ORIGINAL,
                                      "database_instance_id": "6f1c2f3e-8d4b-4a51-9c3e-2b7d1e0f9a11",
                                      "password": "old"}))
    credential.chmod(0o440)
    (tmp_path / "new").write_text("n" * 43)
    script = ("SYSTEM_PYTHON=python3\n" + _function("registration_json_stage") +
              'registration_json_stage "$1" "$2" "$3"\n')
    subprocess.run(["bash", "-c", script, "stage", str(credential), str(tmp_path / "new"), deployment], check=True)
    staged = json.loads((tmp_path / "registration-credential.json.kalillac-new").read_text())
    assert staged["deployment_id"] == expected and staged["password"] == "n" * 43
    assert (tmp_path / "registration-credential.json.kalillac-new").stat().st_mode & 0o777 == 0o440


def test_the_handoff_issues_only_after_its_verified_preflight_and_never_from_the_environment():
    lib = LIB.read_text()
    assert 'REGISTRATION_CREDENTIAL_DEPLOYMENT=""' in lib                     # reset when lib.sh loads
    assert 'registration_json_stage "$json" "$new" "${REGISTRATION_CREDENTIAL_DEPLOYMENT:-}"' in lib
    handoff = HANDOFF.read_text()
    check = handoff.index('((REG_ACTIVE == 0)) || registration_rebind check || die "registration is active and this')
    assigned = handoff.index("((REG_ACTIVE == 0)) || REGISTRATION_CREDENTIAL_DEPLOYMENT=$DEPLOYMENT_ID")
    rotation = handoff.index("rotate_runtime_credentials || die")
    apply = handoff.index('registration_rebind apply || die')
    assert check < assigned < rotation < apply
    assert handoff.count("REGISTRATION_CREDENTIAL_DEPLOYMENT=") == 1
    for other in ("window.sh", "reconfigure.sh", "activate.sh", "backup-window.sh"):
        path = REPO / "deploy/release" / other
        if path.exists():
            assert "REGISTRATION_CREDENTIAL_DEPLOYMENT" not in path.read_text()


try:
    from test_registration_rebind import s  # noqa: E402,F401  (the registered, custodied fixture)
except ImportError:  # pragma: no cover - non-Linux collection
    pass
