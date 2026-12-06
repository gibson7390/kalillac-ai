"""E1 and E2 without a database server: the final-grant statements and their inverse, 0025's statements,
the SCRAM verifier the transition sends instead of a password, and the tool's refusals before any change.
Real PostgreSQL: test_v1_transition_postgres.py and test_v1_lifecycle_postgres.py (E3)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import importlib.util
import re
import sys
from pathlib import Path

import pytest

from kalillac_accounts.v1_final_grants import (FINAL, LEGACY, TABLE_RIGHTS, GrantStateInvalid, e1a_statements,
                                               rollback_statements)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import v1_security_transition as transition  # noqa: E402

COLUMNS = ["id", "email", "password_hash", "created_at", "updated_at", "is_active", "email_verified_at",
           "registration_intent_id", "quarantined_at", "sessions_valid_after", "deletion_requested_at",
           "password_reset_required", "row_lock_anchor"]


def test_e1a_takes_every_write_and_the_hash_read_and_keeps_reads_and_the_anchor():
    statements = e1a_statements("kalillac_r", COLUMNS)
    grant = next(s for s in statements if s.startswith("GRANT SELECT ("))
    assert "password_hash" not in grant and "UPDATE (row_lock_anchor)" in grant
    assert all(c in grant for c in COLUMNS if c != "password_hash")
    assert "REVOKE SELECT, INSERT, UPDATE, DELETE ON kalillac.users FROM kalillac_r" in statements
    assert "REVOKE INSERT, UPDATE, DELETE ON kalillac.account_sessions FROM kalillac_r" in statements
    assert "GRANT SELECT ON kalillac.account_security_activation TO kalillac_r" in statements
    # Entitlements and billing (E1b) are untouched here.
    assert not any("entitlement" in s or "billing" in s for s in statements)


def test_rollback_is_the_exact_inverse_table_by_table():
    forward, back = e1a_statements("kalillac_r", COLUMNS), rollback_statements("kalillac_r", COLUMNS)
    touched = lambda statements: {re.search(r"ON (kalillac\.\w+)", s).group(1) for s in statements}  # noqa: E731
    assert touched(forward) == touched(back)
    assert "GRANT INSERT, UPDATE, DELETE ON kalillac.account_sessions TO kalillac_r" in back
    assert "REVOKE SELECT ON kalillac.account_security_activation FROM kalillac_r" in back
    assert set(TABLE_RIGHTS) == {"account_sessions", "account_recovery_tokens", "account_email_verification_tokens",
                                 "account_security_activation"}
    assert {LEGACY, FINAL} == {state for rights in TABLE_RIGHTS.values() for state in rights}


@pytest.mark.parametrize("bad", ["kalillac r", "r; DROP TABLE x", "", "R"])
def test_role_names_are_validated_before_any_statement_is_built(bad):
    with pytest.raises(Exception):
        e1a_statements(bad, COLUMNS)


def test_e1a_needs_the_anchor_column():
    with pytest.raises(GrantStateInvalid):
        e1a_statements("kalillac_r", [c for c in COLUMNS if c != "row_lock_anchor"])


def test_the_scram_verifier_matches_rfc_7677_and_carries_no_password():
    salt = bytes(range(16))
    verifier = transition.scram_verifier("pencil", salt=salt)
    method, rest = verifier.split("$", 1)
    iterations_salt, keys = rest.split("$")
    iterations, salt_b64 = iterations_salt.split(":")
    stored_b64, server_b64 = keys.split(":")
    assert method == "SCRAM-SHA-256" and iterations == "4096" and base64.b64decode(salt_b64) == salt
    salted = hashlib.pbkdf2_hmac("sha256", b"pencil", salt, 4096)
    assert base64.b64decode(stored_b64) == hashlib.sha256(hmac.new(salted, b"Client Key", hashlib.sha256).digest()).digest()
    assert base64.b64decode(server_b64) == hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    assert "pencil" not in verifier and re.fullmatch(r"[A-Za-z0-9+/=$:-]+", verifier)
    assert transition.scram_verifier("pencil") != transition.scram_verifier("pencil")      # Fresh salt.


def test_the_0025_migration_adds_only_the_column_and_its_check():
    path = Path(__file__).resolve().parents[1] / "migrations" / "versions" / "0025_v1_row_lock_anchor.py"
    spec = importlib.util.spec_from_file_location("v1_0025", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    names = {"service": "kalillac_s", "executor": "kalillac_e", "owner": "kalillac_o", "runtime": "kalillac_r",
             "operator": "kalillac_p"}
    statements = module.upgrade_statements(names)
    changes = [s for s in statements if not s.startswith("DO ")]
    assert changes == ["ALTER TABLE kalillac.users ADD COLUMN row_lock_anchor smallint",
                       "ALTER TABLE kalillac.users ADD CONSTRAINT ck_users_row_lock_anchor_null"
                       " CHECK (row_lock_anchor IS NULL)"]
    assert (module.revision, module.down_revision) == ("0025_v1_row_lock_anchor", "0024_v1_recovery_credential")


@pytest.mark.parametrize("argv, environ, message", [
    (["activate", "--release-sha", "a" * 40, "--apply"], {}, "KALILLAC_V1_OPERATOR_RECORD_FILE"),
    (["rollback", "--apply"], {}, "KALILLAC_V1_OPERATOR_RECORD_FILE"),
    (["rebind", "--release-sha", "a" * 40, "--expect-target", "1:2", "--apply"], {}, "KALILLAC_V1_OPERATOR_RECORD_FILE"),
    (["refence", "--expect-target", "1:2", "--apply"], {}, "KALILLAC_V1_OPERATOR_RECORD_FILE"),
    (["activate"], {}, ""),
    (["rebind"], {}, ""),
    (["rebind", "--release-sha", "a" * 40], {}, ""),                 # no qualified restore target named
    (["refence", "--apply"], {transition.RECORD_FILE_ENV: "r"}, ""),
    (["rebind", "--release-sha", "a" * 40, "--expect-target", "db.example:5432"], {}, "--expect-target"),
    (["refence", "--expect-target", "1:2; DROP"], {}, "--expect-target"),
    (["deactivate"], {}, ""),
])
def test_the_tool_refuses_before_connecting(argv, environ, message, capsys):
    connected = []
    code = transition.run(argv, admin_engine_factory=lambda: connected.append(1), environ=environ,
                          read_file=lambda *a: b"")
    assert code == 2 and connected == [] and message in capsys.readouterr().out


def test_an_unconfigured_administrative_connection_is_refused(tmp_path, capsys):
    def missing():
        raise OSError()
    code = transition.run(["check"], admin_engine_factory=missing, environ={}, read_file=lambda *a: b"")
    assert code == 2 and "administrative connection" in capsys.readouterr().out


# --- rebind: a restored credential is recognised whatever form the server stored it in -----------------------

@pytest.mark.parametrize("stored, accepted", [
    (lambda: transition.scram_verifier("restored-password"), True),
    (lambda: transition.scram_verifier("restored-password", iterations=8192), True),
    (lambda: transition.scram_verifier("another-password"), False),
    (lambda: "md5" + hashlib.md5(b"restored-passwordkalillac_s").hexdigest(), True),
    (lambda: "md5" + hashlib.md5(b"restored-passwordkalillac_p").hexdigest(), False),   # md5 is salted by role
    (lambda: None, False),
    (lambda: "", False),
    (lambda: "SCRAM-SHA-256$4096:not base64!$x:y", True),                                # unknown: never harmless
    (lambda: "plain-text", True),
])
def test_a_restored_verifier_that_accepts_the_new_password_is_recognised(stored, accepted):
    assert transition._verifier_accepts("restored-password", stored(), "kalillac_s") is accepted


def test_rebind_refuses_a_malformed_release_before_any_statement():
    class Connection:
        def begin(self):
            raise AssertionError("a transaction was begun")
    for release in (None, "", "A" * 40, "a" * 39):
        with pytest.raises(transition.Refused, match="release-sha"):
            transition.rebind(Connection(), environ={}, read_file=None, release_sha=release)


# --- rebind resume: only this deployment's own recorded rebind may be resumed ---------------------------------


def test_only_a_recorded_rebind_intent_of_the_same_deployment_makes_a_rebind_resumable(tmp_path):
    import json
    record = tmp_path / "record.jsonl"
    assert not transition._rebind_begun(str(record), "recovery")                 # no record at all
    lines = [{"action": "v1_transition_activate", "phase": "intent", "deployment_id": "recovery"},
             {"action": "v1_transition_rebind", "phase": "intent", "deployment_id": "other"},
             {"action": "v1_transition_rebind", "phase": "outcome", "deployment_id": "recovery"}]
    record.write_text("".join(json.dumps(line) + chr(10) for line in lines) + "not json" + chr(10))
    assert not transition._rebind_begun(str(record), "recovery")
    with record.open("a") as handle:
        handle.write(json.dumps({"action": "v1_transition_rebind", "phase": "intent", "deployment_id": "recovery"})
                     + chr(10))
    assert transition._rebind_begun(str(record), "recovery")
    assert not transition._rebind_begun(str(record), "")
    assert not transition._rebind_begun("", "recovery")


# --- B4: resuming an interrupted rebind is bound to its release, restore target and credential files -----------


def _authority_record(tmp_path, *, outcome="__none__", **changes):
    import base64
    import json
    salt = b"s" * 16
    material = b"service-file" + b"\0" + b"operator-file"
    intent = {"action": "v1_transition_rebind", "phase": "intent", "deployment_id": "recovery",
              "release_sha": "b" * 40, "target": "7311234567890123456:16384", "operation_id": "op-1",
              "credential_salt": base64.b64encode(salt).decode(),
              "credential_digest": transition._credential_fingerprint(material, salt)}
    intent.update(changes)
    intent = {k: v for k, v in intent.items() if v is not None}
    lines = [intent]
    if outcome != "__none__":
        lines.append({**intent, "phase": "outcome", "outcome": outcome})
    record = tmp_path / "record.jsonl"
    record.write_text("".join(json.dumps(line) + chr(10) for line in lines))
    current = {"deployment_id": "recovery", "release_sha": "b" * 40, "target": "7311234567890123456:16384"}
    return str(record), current, material


@pytest.mark.parametrize("outcome", ["__none__", "applied", "resumed", "failed_and_refenced",
                                     "failed_refence_unverified"])
def test_a_rebind_that_may_have_committed_authorizes_resuming_only_itself(tmp_path, outcome):
    record, current, material = _authority_record(tmp_path, outcome=outcome)
    assert transition._rebind_authorized(record, current, material)


@pytest.mark.parametrize("case", [
    "previously_refused", "rolled_back", "changed_release", "another_target", "substituted_credentials",
    "restored_passwords", "another_deployment", "no_operation_id", "no_fingerprint", "unrecorded_target",
    "malformed_salt", "no_record",
])
def test_nothing_else_authorizes_resuming_a_rebind(tmp_path, case):
    changes, outcome = {}, "__none__"
    if case == "previously_refused":
        outcome = "refused"
    elif case == "rolled_back":
        outcome = "failed"
    elif case == "no_operation_id":
        changes = {"operation_id": None}
    elif case == "no_fingerprint":
        changes = {"credential_digest": None}
    elif case == "malformed_salt":
        changes = {"credential_salt": "not base64!"}
    record, current, material = _authority_record(tmp_path, outcome=outcome, **changes)
    if case == "changed_release":
        current["release_sha"] = "c" * 40
    elif case == "another_target":
        current["target"] = "7311234567890123456:16999"           # another database (or a cluster restored anew)
    elif case == "substituted_credentials":
        material = b"other-service-file" + b"\0" + b"operator-file"
    elif case == "restored_passwords":
        material = b"restored-service-file" + b"\0" + b"restored-operator-file"
    elif case == "another_deployment":
        current["deployment_id"] = "other"
    elif case == "unrecorded_target":
        current["target"] = None
    elif case == "no_record":
        record = ""
    assert not transition._rebind_authorized(record, current, material)


def test_the_credential_fingerprint_is_salted_and_never_the_credential():
    material = b'{"password": "correct horse battery staple"}' + b"\0" + b"operator"
    one, two = (transition._credential_fingerprint(material, salt) for salt in (b"a" * 16, b"b" * 16))
    assert one != two and "correct horse" not in one and len(one) == 64


# --- the qualified restore target, the single credential read, and refence without --apply ----------------------

TARGET = "7311234567890123456:16384"
RELEASE = "b" * 40


class _Engine:
    def __init__(self):
        self.disposed = False

    def dispose(self):
        self.disposed = True

    def connect(self):
        import contextlib
        return contextlib.nullcontext(object())


def _harness(monkeypatch, tmp_path, *, target=TARGET, contents=None):
    """run() with a fake engine reaching `target`, and transition() replaced by a probe that reads the S and P
    files exactly as the real one does (twice: _passwords on a resumed and on a fresh path)."""
    import itertools
    record = tmp_path / "record.jsonl"
    environ = {transition.SERVICE_FILE_ENV: "/s", transition.OPERATOR_FILE_ENV: "/p",
               transition.RECORD_FILE_ENV: str(record), "KALILLAC_DEPLOYMENT_ID": "recovery"}
    versions = contents or {"/s": itertools.count(), "/p": itertools.count()}
    reads, seen = [], []

    def read_file(path, ceiling):              # every read of a path returns new contents (a replaced file)
        reads.append(path)
        return f"{path}-version-{next(versions[path])}".encode()

    def probe(connection, command, *, environ, read_file, **kwargs):
        for _ in range(2):
            seen.append((read_file(environ[transition.SERVICE_FILE_ENV], 8192),
                         read_file(environ[transition.OPERATOR_FILE_ENV], 8192)))
        return {"command": command}
    monkeypatch.setattr(transition, "transition", probe)
    monkeypatch.setattr(transition, "_target_identity", lambda engine: target)
    engine = _Engine()
    return environ, record, read_file, reads, seen, engine


def test_each_credential_file_is_read_once_and_everything_uses_those_contents(monkeypatch, tmp_path):
    import json
    environ, record, read_file, reads, seen, engine = _harness(monkeypatch, tmp_path)
    code = transition.run(["rebind", "--release-sha", RELEASE, "--expect-target", TARGET, "--apply"],
                          admin_engine_factory=lambda: engine, environ=environ, read_file=read_file)
    assert code == 0 and reads == ["/s", "/p"]                             # one protected read per file
    assert seen == [(b"/s-version-0", b"/p-version-0")] * 2                 # the same contents every time
    intent = json.loads(record.read_text().splitlines()[0])
    assert intent["target"] == TARGET
    # The recorded fingerprint is of exactly the contents installed, never of a later version of the files.
    assert transition._rebind_authorized(str(record), {"deployment_id": "recovery", "release_sha": RELEASE,
                                                       "target": TARGET}, b"/s-version-0\0/p-version-0")
    assert not transition._rebind_authorized(str(record), {"deployment_id": "recovery", "release_sha": RELEASE,
                                                           "target": TARGET}, b"/s-version-1\0/p-version-1")
    assert "version" not in record.read_text()


def test_a_file_replaced_after_its_read_cannot_authorize_or_be_installed(monkeypatch, tmp_path):
    """A retry whose identity check matches the recorded files, while the files are replaced afterwards, still
    installs exactly what was checked: there is no second read to substitute."""
    import itertools
    environ, record, read_file, reads, seen, engine = _harness(monkeypatch, tmp_path)
    assert transition.run(["rebind", "--release-sha", RELEASE, "--expect-target", TARGET, "--apply"],
                          admin_engine_factory=lambda: engine, environ=environ, read_file=read_file) == 0
    # The retry: the first read of each file returns the recorded contents, every later one a substitute.
    swapped = {"/s": itertools.chain([0], itertools.repeat(9)), "/p": itertools.chain([0], itertools.repeat(9))}
    environ2, _, read_file2, reads2, seen2, engine2 = _harness(monkeypatch, tmp_path, contents=swapped)
    assert transition.run(["rebind", "--release-sha", RELEASE, "--expect-target", TARGET, "--apply"],
                          admin_engine_factory=lambda: engine2, environ=environ2, read_file=read_file2) == 0
    assert reads2 == ["/s", "/p"] and seen2 == [(b"/s-version-0", b"/p-version-0")] * 2


def test_an_unreadable_credential_file_is_never_read_again(monkeypatch, tmp_path):
    environ, record, _, _, _, engine = _harness(monkeypatch, tmp_path)
    calls = []

    def unreadable(path, ceiling):
        calls.append(path)
        raise OSError("not protected")
    reader = transition._captured_reader(environ, transition._capture_credentials(environ, unreadable))
    with pytest.raises(OSError):
        reader("/s", 8192)
    assert calls == ["/s"]
    assert transition._captured_reader(environ, (b"s", b"p"))("/p", 8192) == b"p"
    for path, ceiling in (("/other", 8192), ("", 8192), ("/s", 0)):
        with pytest.raises(OSError):
            transition._captured_reader(environ, (b"s", b"p"))(path, ceiling)


@pytest.mark.parametrize("command", [["rebind", "--release-sha", RELEASE], ["refence"]])
@pytest.mark.parametrize("apply", [False, True])
def test_another_cluster_or_database_is_refused_before_anything_is_recorded_or_changed(monkeypatch, tmp_path,
                                                                                         capsys, command, apply):
    environ, record, read_file, reads, seen, engine = _harness(monkeypatch, tmp_path,
                                                               target="7311234567890123456:16999")
    argv = command + ["--expect-target", TARGET] + (["--apply"] if apply else [])
    code = transition.run(argv, admin_engine_factory=lambda: engine, environ=environ, read_file=read_file)
    assert code == 2 and "does not reach the qualified restore target" in capsys.readouterr().out
    assert seen == [] and not record.exists() and engine.disposed


def test_an_unidentifiable_target_is_refused(monkeypatch, tmp_path, capsys):
    environ, record, read_file, reads, seen, engine = _harness(monkeypatch, tmp_path)

    def broken(engine):
        raise RuntimeError("permission denied for function pg_control_system")
    monkeypatch.setattr(transition, "_target_identity", broken)
    code = transition.run(["refence", "--expect-target", TARGET, "--apply"], admin_engine_factory=lambda: engine,
                          environ=environ, read_file=read_file)
    assert code == 2 and "cannot be identified" in capsys.readouterr().out and not record.exists()


class _Recorder:
    """A connection that records every statement; the latch reads as bound to `bound`. Before any session is
    ended, `sessions` are open; after, each verification read returns the next of `after` (logins, sessions)
    (the last one repeated)."""

    def __init__(self, bound=("active", "recovery"), sessions=3, after=((0, 0),)):
        self.statements, self.events, self.bound, self.sessions = [], [], bound, sessions
        self.after, self.ended, self.reads = list(after), False, 0

    def begin(self):
        recorder = self

        class Transaction:
            is_active = True

            def commit(self):
                recorder.events.append("commit")
                self.is_active = False

            def rollback(self):
                recorder.events.append("rollback")
                self.is_active = False

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                if self.is_active:
                    self.commit()
        self.events.append("begin")
        return Transaction()

    def exec_driver_sql(self, sql):
        self.statements.append(sql)

    def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        recorder = self

        class Result:
            def one_or_none(self):
                return recorder.bound

            def scalar_one(self):
                if "pg_terminate_backend" in sql:
                    recorder.ended = True
                    return recorder.sessions
                if not recorder.ended:
                    return recorder.sessions
                logins, sessions = recorder.after[min(recorder.reads // 2, len(recorder.after) - 1)]
                recorder.reads += 1
                return logins if "rolcanlogin" in sql else sessions
        return Result()


def test_refence_without_apply_ends_no_session_and_changes_nothing(monkeypatch):
    monkeypatch.setattr(transition, "_roles", lambda: {"service": "kalillac_s", "operator": "kalillac_p"})
    connection = _Recorder()
    summary = transition.refence(connection, deployment="recovery", apply=False)
    assert summary == {"command": "refence", "to": "fenced", "applied": False, "sessions_to_end": 3}
    assert not any("pg_terminate_backend" in sql for sql in connection.statements)
    assert connection.events == ["begin", "rollback"]


def test_refence_with_apply_ends_sessions_only_after_the_nologin_is_committed(monkeypatch):
    monkeypatch.setattr(transition, "_roles", lambda: {"service": "kalillac_s", "operator": "kalillac_p"})
    connection = _Recorder()
    summary = transition.refence(connection, deployment="recovery", apply=True)
    assert summary == {"command": "refence", "to": "fenced", "applied": True, "sessions_ended": 3,
                       "logins": 0, "sessions_remaining": 0}
    terminate = next(i for i, sql in enumerate(connection.statements) if "pg_terminate_backend" in sql)
    assert all("NOLOGIN" not in sql for sql in connection.statements[terminate:])
    # The verification reads come after the termination, in their own transaction (a fresh activity snapshot).
    assert any("rolcanlogin" in sql for sql in connection.statements[terminate:])
    assert connection.events == ["begin", "commit", "begin", "commit", "begin", "commit"]


def test_refence_waits_within_its_bound_for_terminated_sessions_to_end(monkeypatch):
    """RH-2: pg_terminate_backend only signals a backend. A session still listed is read again, each time in a
    new transaction, until none is left."""
    monkeypatch.setattr(transition, "_roles", lambda: {"service": "kalillac_s", "operator": "kalillac_p"})
    monkeypatch.setattr(transition.time, "sleep", lambda seconds: None)
    connection = _Recorder(after=((0, 2), (0, 1), (0, 0)))
    summary = transition.refence(connection, deployment="recovery", apply=True)
    assert summary["sessions_remaining"] == 0 and summary["logins"] == 0
    assert connection.events.count("begin") == 2 + 3


@pytest.mark.parametrize("left", [(0, 1), (1, 0), (2, 3)], ids=["a_session_left", "a_login_left", "both_left"])
def test_refence_that_cannot_show_s_and_p_fenced_fails_naming_what_is_left(monkeypatch, left):
    """RH-2: never reported fenced on the signal alone. A session that survives the bound, or a login that came
    back, fails the refence (Unfenced: the NOLOGIN stays committed; nothing is rolled back or claimed)."""
    monkeypatch.setattr(transition, "_roles", lambda: {"service": "kalillac_s", "operator": "kalillac_p"})
    monkeypatch.setattr(transition, "REFENCE_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(transition.time, "sleep", lambda seconds: None)
    connection = _Recorder(after=(left,))
    with pytest.raises(transition.Unfenced) as failed:
        transition.refence(connection, deployment="recovery", apply=True)
    assert f"{left[0]} can log in and {left[1]} session(s) remain" in str(failed.value)
    assert isinstance(failed.value, transition.Failed)


def test_an_unverified_refence_is_reported_as_such_never_as_rolled_back(monkeypatch, tmp_path, capsys):
    import json
    environ, record, read_file, reads, seen, engine = _harness(monkeypatch, tmp_path)

    def unfenced(connection, command, **kwargs):
        raise transition.Unfenced("S and P are not shown fenced: 0 can log in and 1 session(s) remain after 15s")
    monkeypatch.setattr(transition, "transition", unfenced)
    code = transition.run(["refence", "--expect-target", TARGET, "--apply"], admin_engine_factory=lambda: engine,
                          environ=environ, read_file=read_file)
    out = capsys.readouterr().out
    assert code == 1 and "failed: S and P are not shown fenced" in out and "rolled back" not in out
    assert json.loads(record.read_text().splitlines()[-1])["outcome"] == "refence_unverified"


def test_refence_of_another_latch_is_refused_before_any_statement(monkeypatch):
    monkeypatch.setattr(transition, "_roles", lambda: {"service": "kalillac_s", "operator": "kalillac_p"})
    for bound in (("active", "restored"), ("prepared", "recovery"), None):
        connection = _Recorder(bound=bound)
        with pytest.raises(transition.Refused):
            transition.refence(connection, deployment="recovery", apply=False)
        assert not any("ALTER ROLE" in sql or "pg_terminate_backend" in sql for sql in connection.statements)
