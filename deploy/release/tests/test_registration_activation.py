"""registration_activation.py (R-a): the one-way registration V2 activation of an existing deployment.

    python -m pytest deploy/release/tests/test_registration_activation.py -v

The database is simulated (FakeHost); file ownership, the root-only checks and the service-user read are replaced,
because they need root on Linux (the real-systemd and real-PostgreSQL proofs are the staging exercise). What is
proved here: the order of the steps, every refusal changing nothing, `undo` before the point of no return, its
refusal after it, and - against the RELEASE's own bootstrap checks when its dependencies are installed - that the
documents written are the ones registration_startup accepts.
"""
import base64
import hashlib
import json
import re
import sys
import uuid
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parents[1]
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import registration_activation as ra  # noqa: E402

INSTANCE = "6f1c2f3e-8d4b-4a51-9c3e-2b7d1e0f9a11"
OLD_PASSWORD = "0123456789abcdef" * 4
UPDATE = re.compile(r"UPDATE (\w+)\.account_registration_activation SET state = 'active_zero_legacy',"
                    r" activation_id = '([0-9a-f-]{36})', cutover_id = '([0-9a-f-]{36})', deployment_id = '([^']+)',"
                    r" evidence_sha256 = '([0-9a-f]{64})', inventory_at = '([^']+)', activated_at = '([^']+)',"
                    r" legacy_unverified_count = 0 WHERE state = 'unactivated' RETURNING activation_id;")


class FakeHost:
    """The database as the tool sees it through psql, plus the two proofs."""

    def __init__(self):
        self.state, self.policy, self.latch = "unactivated", "1", "active"
        self.total, self.unverified, self.sessions = 3, 0, 0
        self.role = ["t", "f", "f", "f", "f", "f", "f"]
        self.verifier = ra.scram_verifier(OLD_PASSWORD)
        self.row = None
        self.identity_ok = self.service_ok = True
        self.commit_reply = None           # None: the real reply; "lost": committed, then the reply fails
        self.log = []

    def psql(self, sql):
        self.log.append(sql)
        if "FROM kalillac.account_registration_activation" in sql and sql.startswith("SELECT state, policy_version"):
            return f"{self.state}|{self.policy}|{INSTANCE}\n"
        if sql.startswith("SELECT state FROM kalillac.account_security_activation"):
            return f"{self.latch}\n"
        if "FROM kalillac.users" in sql:
            return f"{self.total}|{self.unverified}\n"
        if "pg_stat_activity" in sql:
            return f"{self.sessions}\n"
        if "pg_catalog.pg_roles" in sql:
            return "|".join(self.role) + "\n"
        if "pg_catalog.pg_authid" in sql:
            return (self.verifier or "") + "\n"
        if sql.startswith("ALTER ROLE kalillac_registration PASSWORD NULL"):
            self.verifier = None
            return ""
        if sql.startswith("ALTER ROLE kalillac_registration PASSWORD '"):
            self.verifier = sql.split("'")[1]
            return ""
        if sql.startswith("BEGIN;"):
            assert "SET LOCAL ROLE kalillac_owner;" in sql and "COMMIT;" in sql
            m = UPDATE.search(sql)
            assert m, sql
            if self.state != "unactivated":
                return "\n"
            self.state = "active_zero_legacy"
            self.row = m.groups()[1:]
            if self.commit_reply == "lost":
                raise ra.Failed("the database refused a statement")
            return f"{m.group(2)}\n"
        if sql.startswith("SELECT state, activation_id"):
            a, c, d, e, inv, act = self.row
            return f"{self.state}|{a}|{c}|{d}|{e}|0|t|t\n"
        if sql.startswith("SELECT state FROM kalillac.account_registration_activation"):
            return f"{self.state}\n"
        raise AssertionError(f"unexpected SQL: {sql}")

    def login_identity(self, role, password, run_dir):
        ok = self.identity_ok and self.verifier and ra.scram_matches(self.verifier, password)
        return f"{role} scram-sha-256:{role}" if ok else None

    def verify_as_service(self, paths, expected):
        self.service_paths, self.service_expected = paths, expected
        return self.service_ok

    def group_id(self, name):
        return 1234


@pytest.fixture
def env(tmp_path, monkeypatch):
    protected, run_dir = tmp_path / "protected", tmp_path / "run"
    run_dir.mkdir()
    login = tmp_path / "kalillac_registration.credential"
    login.write_text(OLD_PASSWORD + "\n")
    modes = {}

    def write(path, raw, uid, gid, mode):        # ownership needs root: recorded, not applied
        Path(path).write_bytes(raw)
        modes[Path(path)] = (uid, gid, mode)

    monkeypatch.setattr(ra, "_write", write)
    monkeypatch.setattr(ra, "_directory_ok", lambda host, o: 1234)
    monkeypatch.setattr(ra, "_login_file_ok", lambda path: 0o400)
    monkeypatch.setattr(ra.os, "chown", lambda *a: None, raising=False)
    args = Namespace(deployment_id="kalillac-prod-1", release_sha="c" * 40, stopped_release="c" * 40,
                     lease_id=str(uuid.uuid4()), database="kalillac", schema="kalillac", owner_role="kalillac_owner",
                     app_role="kalillac_app", registration_role="kalillac_registration", db_os_user="postgres",
                     db_host="127.0.0.1", db_port=5432, service_user="kalillac", service_group="kalillac",
                     protected_dir="/srv/kalillac/protected", login_credential="/etc/kalillac/credentials/r",
                     run_dir="/run/kalillac-registration", release_cwd="/opt/kalillac/current/candidate",
                     venv_python="/opt/kalillac/venv/bin/python", expect_latch="active")
    o = ra.Options(args)
    o.protected_dir, o.run_dir, o.login_credential = protected, run_dir, login
    return SimpleNamespace(o=o, host=FakeHost(), modes=modes, args=args, tmp=tmp_path)


def files_of(o):
    return sorted(p.name for p in o.protected_dir.iterdir()) if o.protected_dir.exists() else []


# ------------------------------------------------------------------ preconditions

def test_plan_does_not_count_sessions_but_apply_does(env):
    env.host.sessions = 2           # the service still serves while reconfigure.sh plans
    assert ra.survey(env.host, env.o, writers_stopped=False)["total"] == 3
    with pytest.raises(ra.Refused, match="open session"):
        ra.survey(env.host, env.o)
    with pytest.raises(ra.Refused, match="open session"):
        ra.apply(env.host, env.o)
    assert files_of(env.o) == [] and env.host.state == "unactivated"


@pytest.mark.parametrize("change, message", [
    (dict(state="active_zero_legacy"), "not unactivated"),
    (dict(policy="2"), "not unactivated"),
    (dict(latch="prepared"), "latch"),
    (dict(unverified=1), "no verified email"),
    (dict(role=["t", "t", "f", "f", "f", "f", "f"]), "without attributes"),
    (dict(role=["f", "f", "f", "f", "f", "f", "f"]), "LOGIN role"),
])
def test_every_precondition_refuses_with_nothing_changed(env, change, message):
    for key, value in change.items():
        setattr(env.host, key, value)
    before = env.host.verifier
    with pytest.raises(ra.Refused, match=message):
        ra.apply(env.host, env.o)
    assert files_of(env.o) == [] and env.host.verifier == before
    assert not any(s.startswith(("ALTER", "BEGIN")) for s in env.host.log)
    assert sorted(p.name for p in env.o.run_dir.iterdir()) == []


def test_a_file_already_present_refuses(env):
    env.o.protected_dir.mkdir()
    (env.o.protected_dir / "registration-keyring.json").write_text("{}")
    with pytest.raises(ra.Refused, match="already exists"):
        ra.apply(env.host, env.o)


def test_a_used_run_directory_refuses(env):
    (env.o.run_dir / "written").write_text("x")
    with pytest.raises(ra.Refused, match="used before"):
        ra.apply(env.host, env.o)


# ------------------------------------------------------------------ the activation

def test_apply_writes_the_files_rotates_the_login_and_records_once(env):
    activation_id = ra.apply(env.host, env.o)
    o, host = env.o, env.host
    assert host.state == "active_zero_legacy" and host.row[0] == activation_id
    assert files_of(o) == sorted(ra.FILES.values())
    for name in ra.FILES.values():
        assert env.modes[o.protected_dir / name] == (0, 1234, 0o440)
    assert env.modes[o.login_credential] == (0, 0, 0o400)          # the mode it had (lib.sh: 600 or 400)
    credential = json.loads((o.protected_dir / "registration-credential.json").read_text())
    password = credential["password"]
    assert o.login_credential.read_text() == password               # as window.sh writes it: no newline
    assert ra.scram_matches(host.verifier, password) and not ra.scram_matches(host.verifier, OLD_PASSWORD)
    assert len(password) == 43 and len(base64.urlsafe_b64decode(password + "=")) == 32
    # The order: files, verifier, proofs, then the single UPDATE as the schema owner.
    kinds = [s.split()[0] for s in host.log if s.startswith(("ALTER", "BEGIN"))]
    assert kinds == ["ALTER", "BEGIN;"]
    assert (o.run_dir / "committed").read_text() == activation_id
    activation = json.loads((o.protected_dir / "registration-activation.json").read_text())
    assert host.service_expected["activation_id"] == activation_id == activation["activation_id"]
    assert host.service_expected["password_sha256"] == hashlib.sha256(password.encode()).hexdigest()
    # The receipt in the database is the file's.
    _, cutover, deployment, digest, inventory_at, activated_at = host.row
    assert (cutover, deployment, digest) == (activation["cutover_id"], "kalillac-prod-1", activation["evidence_sha256"])
    assert (inventory_at, activated_at) == (activation["inventory_at"], activation["activated_at"])
    # No secret in the run directory beyond the previous login it must be able to restore.
    for path in o.run_dir.iterdir():
        assert password not in path.read_text()


def test_the_absent_protected_directory_is_created_and_recorded(env):
    ra.apply(env.host, env.o)
    assert (env.o.run_dir / "created-directory").read_text() == str(env.o.protected_dir)


@pytest.mark.parametrize("fault, message", [
    ("identity_ok", "authenticate"),
    ("service_ok", "strict loader"),
])
def test_a_failed_proof_stops_before_the_point_of_no_return_and_undo_restores(env, fault, message):
    setattr(env.host, fault, False)
    previous_verifier = env.host.verifier
    with pytest.raises(ra.Failed, match=message):
        ra.apply(env.host, env.o)
    assert env.host.state == "unactivated" and not (env.o.run_dir / "committed").exists()
    assert not any(s.startswith("BEGIN") for s in env.host.log)
    ra.undo(env.host, env.o)
    assert env.host.verifier == previous_verifier
    assert env.o.login_credential.read_text() == OLD_PASSWORD + "\n"
    assert env.modes[env.o.login_credential] == (0, 0, 0o400)       # back with its own mode
    assert not env.o.protected_dir.exists()          # created by this run, now empty: removed


def test_undo_keeps_a_directory_this_run_did_not_create(env):
    env.o.protected_dir.mkdir()
    (env.o.protected_dir / "other").write_text("kept")
    env.host.service_ok = False
    with pytest.raises(ra.Failed):
        ra.apply(env.host, env.o)
    ra.undo(env.host, env.o)
    assert files_of(env.o) == ["other"]


def test_undo_clears_a_password_the_role_did_not_have(env):
    env.host.verifier = None
    env.o.login_credential.write_text("")
    env.host.service_ok = False
    with pytest.raises(ra.Failed):
        ra.apply(env.host, env.o)
    ra.undo(env.host, env.o)
    assert env.host.verifier is None and env.o.login_credential.read_text() == ""


def test_after_the_point_of_no_return_undo_refuses(env):
    ra.apply(env.host, env.o)
    with pytest.raises(ra.Refused, match="only a restore"):
        ra.undo(env.host, env.o)
    assert files_of(env.o) == sorted(ra.FILES.values())


def test_a_lost_commit_reply_is_still_refused_by_undo_from_the_database_state(env):
    env.host.commit_reply = "lost"
    with pytest.raises(ra.Failed):
        ra.apply(env.host, env.o)
    assert not (env.o.run_dir / "committed").exists() and (env.o.run_dir / "committing").exists()
    with pytest.raises(ra.Refused, match="only a restore"):
        ra.undo(env.host, env.o)
    assert files_of(env.o) == sorted(ra.FILES.values())


def test_a_concurrent_activation_is_not_counted_as_ours(env):
    original = env.host.psql

    def racing(sql):
        if sql.startswith("BEGIN;"):
            env.host.state = "active_zero_legacy"     # someone else, under the row lock
        return original(sql)

    env.host.psql = racing
    with pytest.raises(ra.Failed, match="exactly once"):
        ra.apply(env.host, env.o)
    assert not (env.o.run_dir / "committed").exists()


# ------------------------------------------------------------------ options and the command

@pytest.mark.parametrize("key, value, message", [
    ("registration_role", "kalillac_app", "must differ"),
    ("protected_dir", "srv/relative", "canonical absolute"),
    ("protected_dir", "/srv/../etc", "canonical absolute"),
    ("deployment_id", "-bad", "deployment id"),
    ("release_sha", "abc", "release commit"),
    ("expect_latch", "unactivated", "expect-latch"),
    ("db_port", 0, "database port"),
    ("schema", "kalillac; DROP", "schema"),
])
def test_options_refuse_unsafe_values(env, key, value, message):
    args = Namespace(**{**vars(env.args), key: value})
    with pytest.raises(ra.Refused, match=message):
        ra.Options(args)


def test_the_command_runs_only_as_root_on_linux(env, capsys, monkeypatch):
    monkeypatch.setattr(ra.sys, "platform", "win32")
    argv = ["plan"] + [x for k, v in vars(env.args).items() for x in ("--" + k.replace("_", "-"), str(v))]
    assert ra.main(argv) == 2
    assert capsys.readouterr().out.strip() == "REFUSED: run as root on the deployment's host, by reconfigure.sh"


# ------------------------------------------------------------------ the release's own bootstrap accepts the documents

def _release_startup():
    pytest.importorskip("sqlalchemy")
    candidate = str(REPO / "candidate")
    if candidate not in sys.path:
        sys.path.insert(0, candidate)
    startup = pytest.importorskip("kalillac_accounts.registration_startup")
    crypto = pytest.importorskip("kalillac_accounts.registration_crypto")
    return startup, crypto


def test_the_documents_pass_the_release_bootstrap_checks(env):
    startup, crypto = _release_startup()
    facts = {"instance": INSTANCE, "total": 3, "unverified": 0}
    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    activation, files = ra.documents(env.o, facts, ra.new_password(), now, now + timedelta(seconds=5))
    read = {name: crypto.strict_json(raw) for name, raw in files.items()}
    activation = read["registration-activation.json"]
    evidence = read["registration-activation.json.evidence.json"]
    # registration_startup.bootstrap's checks, in its order (the inline ones repeated from its source).
    assert set(activation) == {"format_version", "policy_version", "database_instance_id", "activation_id",
                               "cutover_id", "deployment_id", "schema_revision", "evidence_sha256", "inventory_at",
                               "activated_at", "legacy_unverified_count"}
    assert activation["schema_revision"] == "0011_registration_intents" and activation["legacy_unverified_count"] == 0
    assert set(evidence) == {"query_text", "query_sha256", "aggregates", "database_identity", "schema_revision",
                             "inventory_at", "cutover_id", "deployment_id", "writer_exclusion"}
    ordinary = SimpleNamespace(host="127.0.0.1", port=5432, database="kalillac")
    startup._evidence_shape(activation, evidence, ordinary)
    canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    assert hashlib.sha256(canonical).hexdigest() == activation["evidence_sha256"]
    assert hashlib.sha256(evidence["query_text"].encode()).hexdigest() == evidence["query_sha256"]
    assert all(evidence[k] == activation[k] for k in ("inventory_at", "cutover_id", "deployment_id"))
    ring = crypto.Keyring.parse(files["registration-keyring.json"])
    password = startup._check_credential(files["registration-credential.json"], "kalillac_registration", INSTANCE,
                                         "kalillac-prod-1", None, ring)
    assert len(password) == 43
    # The timestamps the bootstrap compares with the recorded row parse back to the same instant.
    assert datetime.fromisoformat(activation["inventory_at"]) == now


def test_the_real_host_launches_runuser_by_its_system_path_not_the_reduced_child_path(monkeypatch):
    # Hosted run 48695141577: verify_as_service ran "runuser" under PATH=/usr/bin:/bin, where Debian and Ubuntu do
    # not install it (/usr/sbin/runuser), so `apply` stopped at FAILED: FileNotFoundError before the commit.
    looked_up, calls = [], []
    monkeypatch.setattr(ra.shutil, "which", lambda name, path=None: looked_up.append((name, path)) or "/usr/sbin/runuser")

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="FILES_OK\n")
    monkeypatch.setattr(ra.subprocess, "run", run)
    o = SimpleNamespace(db_os_user="postgres", database="kalillac", service_user="kalillac", venv_python="/opt/v/python3",
                        release_cwd=Path("/opt/release/candidate"))
    host = ra.Host(o)
    host.psql("SELECT 1;\n")
    assert host.verify_as_service({"keyring": "/k"}, {"activation_id": "a"})
    assert [argv[0] for argv, _ in calls] == ["/usr/sbin/runuser", "/usr/sbin/runuser"]
    assert looked_up == [("runuser", ra.SYSTEM_PATH)] * 2 and "/usr/sbin" in ra.SYSTEM_PATH.split(":")
    assert calls[1][1]["env"]["PATH"] == "/usr/bin:/bin"          # the service user's child keeps its reduced PATH


def test_a_missing_runuser_fails_before_any_command(monkeypatch):
    monkeypatch.setattr(ra.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(ra.subprocess, "run", lambda *a, **k: pytest.fail("no command may run without runuser"))
    o = SimpleNamespace(db_os_user="postgres", database="kalillac", service_user="kalillac", venv_python="/v/python3",
                        release_cwd=Path("/r"))
    with pytest.raises(ra.Failed, match="runuser is not installed"):
        ra.Host(o).verify_as_service({}, {})
