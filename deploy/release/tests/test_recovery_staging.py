"""The staging recovery exercise (recovery_staging.py, B5): what it accepts as a passed recovery.

    python -m pytest deploy/release/tests/test_recovery_staging.py -v

A fake service with the recovery rules of the real one (one-time tokens, every session ended by the reset, no
sign-in on reset, no enumeration) passes; a service that breaks any one rule fails the exercise. No network.
"""
import importlib.util
import os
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


ACCESS_LINES = "CF-Access-Client-Id: 0123abcd.access" + chr(10) + "CF-Access-Client-Secret: ACCESS_SECRET_NEVER_PRINTED" + chr(10)


def test_the_real_client_sends_the_access_service_token_on_every_request(monkeypatch):
    sent = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    class Opener:
        def open(self, request, timeout):
            sent.append(request)
            return Response()

    monkeypatch.setattr(staging.urllib.request, "build_opener", lambda *handlers: Opener())
    client = staging.Client("https://rehearsal.example.net", access=("0123abcd.access", "ACCESS_SECRET"))
    client.send("POST", "/api/account/login", {"email": "a@example.test"})
    client.send("GET", "/api/account/me", cookie=("kalillac_session", "s1"))
    staging.Client("https://rehearsal.example.net").send("GET", "/api/account/me")
    assert [(r.get_header("Cf-access-client-id"), r.get_header("Cf-access-client-secret")) for r in sent] == [
        ("0123abcd.access", "ACCESS_SECRET"), ("0123abcd.access", "ACCESS_SECRET"), (None, None)]


def _access_file(tmp_path, text=ACCESS_LINES):
    path = tmp_path / "access-service-token"
    path.write_text(text, encoding="ascii")
    if os.name == "posix":
        path.chmod(0o600)
    return str(path)


def test_the_exercise_passes_through_access_and_never_prints_the_service_token(tmp_path, capsys):
    service, given = Service(), []

    def factory(base, access=None):
        given.append(access)
        return FakeClient(service, base)

    environ = {"KALILLAC_STAGING_PASSWORD": OLD, "KALILLAC_STAGING_NEW_PASSWORD": NEW}
    argv = ["request", "--base-url", BASE, "--email", "a@example.test", "--state", str(tmp_path / "state"),
            "--access-credential", _access_file(tmp_path)]
    assert staging.main(argv, environ=environ, client_factory=factory) == 0
    assert given == [("0123abcd.access", "ACCESS_SECRET_NEVER_PRINTED")]
    assert "ACCESS_SECRET_NEVER_PRINTED" not in capsys.readouterr().out


@pytest.mark.parametrize("text, environ, reason", [
    ("CF-Access-Client-Id: 0123abcd.access" + chr(10), {}, "must hold exactly the lines"),
    (ACCESS_LINES + "X-Extra: 1" + chr(10), {}, "must hold exactly the lines"),
    (ACCESS_LINES.replace("NEVER_PRINTED", "NEVER PRINTED"), {}, "must hold exactly the lines"),
    (ACCESS_LINES, {"KALILLAC_STAGING_ACCESS_CLIENT_SECRET": "ACCESS_SECRET_NEVER_PRINTED"}, "read only from"),
    (None, {"KALILLAC_STAGING_ACCESS_CLIENT_ID": "0123abcd.access"}, "read only from"),
], ids=["no-secret", "an-extra-header", "a-malformed-secret", "token-in-the-environment", "id-in-the-environment"])
def test_an_access_token_outside_its_exact_root_only_file_is_refused_before_any_request(tmp_path, capsys, text,
                                                                                         environ, reason):
    argv = ["request", "--base-url", BASE, "--email", "a@example.test", "--state", str(tmp_path / "state")]
    if text is not None:
        argv += ["--access-credential", _access_file(tmp_path, text)]
    environ = {"KALILLAC_STAGING_PASSWORD": OLD, **environ}
    assert staging.main(argv, environ=environ, client_factory=lambda *a, **k: pytest.fail("no request")) == 2
    out = capsys.readouterr().out
    assert reason in out and "ACCESS_SECRET_NEVER_PRINTED" not in out


@pytest.mark.skipif(os.name != "posix", reason="POSIX modes")
def test_an_access_file_readable_by_others_is_refused(tmp_path, capsys):
    path = _access_file(tmp_path)
    os.chmod(path, 0o644)
    argv = ["request", "--base-url", BASE, "--email", "a@example.test", "--state", str(tmp_path / "state"),
            "--access-credential", path]
    assert staging.main(argv, environ={"KALILLAC_STAGING_PASSWORD": OLD},
                        client_factory=lambda *a, **k: pytest.fail("no request")) == 2
    assert "group or others" in capsys.readouterr().out


@pytest.mark.parametrize("cookie", [None, ("kalillac_session", "s1")], ids=["jar", "restored-cookie"])
def test_a_redirect_is_refused_not_followed_and_names_no_credential(monkeypatch, cookie):
    import io
    sent, built = [], []

    class Opener:
        def __init__(self, handlers):
            built.append(handlers)

        def open(self, request, timeout):
            sent.append(request)
            raise staging.urllib.error.HTTPError(request.full_url, 302, "Found",
                                                 {"Location": "https://login.example/"}, io.BytesIO(b""))

    monkeypatch.setattr(staging.urllib.request, "build_opener", lambda *handlers: Opener(handlers))
    client = staging.Client("https://rehearsal.example.net", access=("0123abcd.access", "ACCESS_SECRET"))
    with pytest.raises(staging.Failed) as refused:
        client.send("POST", "/api/account/login", {"password": "PASSWORD_SECRET"}, cookie=cookie)
    message = str(refused.value)
    assert "redirect (302): refused, not followed" in message
    assert "ACCESS_SECRET" not in message and "PASSWORD_SECRET" not in message and "s1" not in message
    assert len(sent) == 1                                               # nothing was sent to the Location
    assert all(any(isinstance(h, staging._NoRedirect) for h in handlers) for handlers in built)
