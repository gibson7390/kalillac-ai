"""The staging recovery exercise (recovery_staging.py, B5): what it accepts as a passed recovery.

    python -m pytest deploy/release/tests/test_recovery_staging.py -v

A fake service with the recovery rules of the real one (one-time tokens, every session ended by the reset, no
sign-in on reset, no enumeration) passes; a service that breaks any one rule fails the exercise. No network.
"""
import importlib.util
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("kdt_recovery_staging", HERE / "recovery_staging.py")
staging = importlib.util.module_from_spec(spec)
spec.loader.exec_module(staging)

BASE = "https://staging.example.test"
EMAIL, OLD, NEW = "customer@example.test", "old-password-1234", "new-password-5678"
TOKEN = "t" * 43
COMMIT = "c" * 40


class Service:
    """Accounts and recovery as the real routes behave; `breaks` turns one rule off."""

    def __init__(self, breaks=None):
        self.breaks = breaks
        self.password, self.sessions, self.tokens, self.issued, self.counter = OLD, set(), {TOKEN}, [], 0

    def client(self, base):
        return FakeClient(self, base)


class FakeClient:
    def __init__(self, service, base):
        self.service, self.base, self.cookie = service, base, None

    def session_cookie(self):
        return self.cookie

    def send(self, method, path, body=None, cookie=None):
        s = self.service
        if path == "/api/account/login":
            if body["password"] != s.password and not (s.breaks == "old_password_kept" and body["password"] == OLD):
                return 401, {"error": "invalid_credentials"}
            s.counter += 1
            self.cookie = ("kalillac_session", f"s{s.counter}")
            s.sessions.add(self.cookie[1])
            return 200, {"ok": True}
        if path == "/api/account/me":
            return (200, {"email": EMAIL}) if cookie and cookie[1] in s.sessions else (401, {"error": "x"})
        if path == "/api/account/recovery/request":
            if s.breaks == "enumeration" and body["email"] != EMAIL:
                return 404, {"error": "unknown"}
            s.issued.append(body["email"])
            return 202, {"ok": True}
        if path == "/api/account/recovery/confirm":
            if len(body["password"]) < 8:
                return 422, {"error": "password_length"}
            if body["token"] not in s.tokens:
                return 400, {"error": "invalid_or_expired_token"}
            if s.breaks != "token_reusable":
                s.tokens.discard(body["token"])
            s.password = body["password"]
            if s.breaks != "sessions_kept":
                s.sessions.clear()
            if s.breaks == "reset_signs_in":
                self.cookie = ("kalillac_session", "auto")
            return 200, {"ok": True}
        raise AssertionError(path)


def run(tmp_path, service, phase, *extra, environ=None):
    environ = {"KALILLAC_STAGING_PASSWORD": OLD, "KALILLAC_STAGING_NEW_PASSWORD": NEW} if environ is None else environ
    argv = [phase, "--base-url", BASE, "--email", EMAIL, "--state", str(tmp_path / "state"), *extra]
    return staging.main(argv, environ=environ, client_factory=service.client)


def complete_args(tmp_path, token_text=TOKEN):
    token = tmp_path / "token.txt"
    token.write_text(token_text)
    return ["--token-file", str(token), "--release-commit", COMMIT, "--no-email-for-closed-and-unverified-confirmed"]


def test_the_full_customer_recovery_passes_and_names_the_attestation(tmp_path, capsys):
    service = Service()
    assert run(tmp_path, service, "request", "--closed-email", "closed@example.test",
               "--unverified-email", "unverified@example.test") == 0
    assert "RECOVERY_STAGING_REQUESTED" in capsys.readouterr().out
    assert run(tmp_path, service, "complete", *complete_args(
        tmp_path, f"https://staging.example.test/reset?token={TOKEN}\n")) == 0
    out = capsys.readouterr().out
    assert f"RECOVERY_STAGING_PASSED {BASE} {COMMIT}" in out
    assert f"kalillac-recovery-staging v1 {COMMIT} passed" in out
    for secret in (OLD, NEW, TOKEN, "s1"):
        assert secret not in out
    assert not (tmp_path / "state" / "session.json").exists()          # the staging session cookie is deleted


@pytest.mark.parametrize("breaks, failure", [
    ("token_reusable", "the token is one-time"),
    ("sessions_kept", "the session from before the reset is ended"),
    ("old_password_kept", "the old password is refused"),
    ("reset_signs_in", "the reset does not sign in"),
])
def test_a_service_that_breaks_a_recovery_rule_fails_the_exercise(tmp_path, capsys, breaks, failure):
    service = Service(breaks)
    assert run(tmp_path, service, "request") == 0
    capsys.readouterr()
    assert run(tmp_path, service, "complete", *complete_args(tmp_path)) == 1
    out = capsys.readouterr().out
    assert f"RECOVERY_STAGING_FAILED: {failure}" in out and "RECOVERY_STAGING_PASSED" not in out


def test_account_enumeration_fails_the_request_phase(tmp_path, capsys):
    assert run(tmp_path, Service("enumeration"), "request", "--closed-email", "closed@example.test") == 1
    assert "no account enumeration" in capsys.readouterr().out


@pytest.mark.parametrize("argv_change, environ, reason", [
    ({"--base-url": "https://kalillac.ai"}, None, "never runs against production"),
    ({"--base-url": "https://www.kalillac.ai/"}, None, "never runs against production"),
    ({"--base-url": "http://staging.example.test"}, None, "https"),
    ({}, {"KALILLAC_STAGING_PASSWORD": ""}, "KALILLAC_STAGING_PASSWORD"),
])
def test_the_exercise_refuses_production_and_missing_inputs(tmp_path, capsys, argv_change, environ, reason):
    argv = ["request", "--base-url", BASE, "--email", EMAIL, "--state", str(tmp_path / "state")]
    for key, value in argv_change.items():
        argv[argv.index(key) + 1] = value
    env = {"KALILLAC_STAGING_PASSWORD": OLD} if environ is None else environ
    assert staging.main(argv, environ=env, client_factory=Service().client) == 2
    assert reason in capsys.readouterr().out


@pytest.mark.parametrize("change, reason", [
    ("unconfirmed_inbox_check", "received no reset email"),
    ("short_commit", "40-hex"),
    ("same_new_password", "differ from the current password"),
    ("no_token", "no reset token"),
    ("no_request_first", "run `request` first"),
])
def test_completion_refuses_without_its_evidence(tmp_path, capsys, change, reason):
    service = Service()
    if change != "no_request_first":
        assert run(tmp_path, service, "request") == 0
    extra = complete_args(tmp_path, "" if change == "no_token" else TOKEN)
    environ = None
    if change == "unconfirmed_inbox_check":
        extra.remove("--no-email-for-closed-and-unverified-confirmed")
    elif change == "short_commit":
        extra[extra.index("--release-commit") + 1] = "c" * 8
    elif change == "same_new_password":
        environ = {"KALILLAC_STAGING_PASSWORD": OLD, "KALILLAC_STAGING_NEW_PASSWORD": OLD}
    capsys.readouterr()
    assert run(tmp_path, service, "complete", *extra, environ=environ) == 2
    assert reason in capsys.readouterr().out
    assert service.password == OLD                                      # nothing was reset
