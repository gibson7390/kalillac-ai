"""The recovery deployment identity: what the pinned release and tooling require of KALILLAC_DEPLOYMENT_ID / DEPLOYMENT_ID
when a database with BOTH the V1 latch and registration active (bound to one deployment, D1) is restored.

Hosted run 48729755431 halted at restore-handoff.sh:650 ("the rebind dry run did not pass"): the fixture recovers under
the source's own deployment. These tests run the pinned code and show that no single deployment satisfies both:
  * V1 (candidate/tools/v1_security_transition.py rebind): refused unless the recovery deployment DIFFERS from the
    restored latch's ("a recovery is a new deployment, with credential files of its own");
  * registration (deploy/release/registration_rebind.py plan, and the release's registration_startup): refused unless
    the deployment EQUALS the restored activation's.
They assert today's behavior; a correction must change them deliberately.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
CANDIDATE = REPO / "candidate"
RESTORED = "production-d1"          # the deployment the V1 latch and the registration activation were bound to
RECOVERY = "recovery-d2"            # a new recovery deployment


def _v1():
    pytest.importorskip("sqlalchemy")
    if str(CANDIDATE) not in sys.path:
        sys.path.insert(0, str(CANDIDATE))
    from tools import v1_security_transition as tool
    from kalillac_accounts.v1_schema import ACTIVE
    return tool, ACTIVE


class _Reached(Exception):
    """The rebind got past the deployment rule to its next read."""


def _rebind_against_restored_latch(monkeypatch, deployment):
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
            self.bind = bind

        def execute(self, clause, params=None):
            sql = str(clause)
            if "alembic_version" in sql:
                return Result(tool.HEAD)
            if "FOR UPDATE" in sql:
                return Result((active, RESTORED))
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
    for setting, role in (("KALILLAC_V1_SECURITY_SERVICE_ROLE", "kalillac_v1_service"),       # the fixture's app.env
                          ("KALILLAC_V1_SECURITY_OPERATOR_ROLE", "kalillac_v1_operator"),
                          ("KALILLAC_V1_SECURITY_EXECUTOR_ROLE", "kalillac_v1_executor")):
        monkeypatch.setenv(setting, role)
    return tool.rebind(Connection(), environ={"KALILLAC_DEPLOYMENT_ID": deployment}, read_file=None,
                       release_sha="b432194ba19332cea8f41807e70025b9de8c0958", apply=False)


def test_v1_rebind_refuses_the_restored_deployment(monkeypatch):
    tool, _ = _v1()
    with pytest.raises(tool.Refused, match="KALILLAC_DEPLOYMENT_ID must name the recovery deployment"):
        _rebind_against_restored_latch(monkeypatch, RESTORED)


def test_v1_rebind_passes_its_deployment_rule_only_for_a_new_deployment(monkeypatch):
    with pytest.raises(_Reached, match="authority_version"):
        _rebind_against_restored_latch(monkeypatch, RECOVERY)


def test_the_release_binds_registration_to_the_activations_own_deployment():
    """registration_startup: the process's KALILLAC_DEPLOYMENT_ID must equal the (immutable, restored) activation's,
    and a rebind document must repeat the activation's deployment; V1 authority must equal the latch's."""
    startup = (CANDIDATE / "kalillac_accounts/registration_startup.py").read_text()
    assert 'if activation["deployment_id"]!=deployment or' in startup
    assert re.search(r'rebind\[k\]!=activation\[k\] for k in \("activation_id","cutover_id","database_instance_id",'
                     r'"deployment_id","evidence_sha256"\)', startup)
    authority = (CANDIDATE / "kalillac_accounts/v1_authority.py").read_text()
    assert 'deployment_id=environ.get("KALILLAC_DEPLOYMENT_ID", "")' in authority
    handoff = (REPO / "deploy/release/restore-handoff.sh").read_text()
    # One DEPLOYMENT_ID feeds both rebinds: the registration check (preflight) and the V1 rebind (step 3).
    assert '--deployment-id "$DEPLOYMENT_ID" --role "$reg_role"' in handoff
    assert re.search(r'^e2 rebind-dry rebind --release-sha "\$RELEASE_COMMIT" --expect-target "\$IDENTITY"', handoff, re.M)


linux = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the registration rebind runs on Linux")


@linux
def test_registration_rebind_refuses_a_new_recovery_deployment(s):
    from test_registration_rebind import rr, sign
    sign(s, deployment=RECOVERY)
    s.o.deployment_id = RECOVERY
    with pytest.raises(rr.Refused, match="the activation belongs to another deployment"):
        rr.check(s.o, s.row)


@linux
def test_registration_rebind_accepts_only_the_activations_deployment(s):
    from test_registration_rebind import rr
    assert s.o.deployment_id == s.activation["deployment_id"]
    assert rr.check(s.o, s.row) == "REGISTRATION_REBIND_READY"


from test_registration_rebind import s  # noqa: E402,F401  (the registered, custodied fixture)
