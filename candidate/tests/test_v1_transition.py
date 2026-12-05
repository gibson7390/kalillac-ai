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
    (["rebind", "--release-sha", "a" * 40, "--apply"], {}, "KALILLAC_V1_OPERATOR_RECORD_FILE"),
    (["activate"], {}, ""),
    (["rebind"], {}, ""),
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


@pytest.mark.parametrize("outcome", ["__none__", "applied", "resumed", "failed_and_refenced"])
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
