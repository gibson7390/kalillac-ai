"""The STAGING exercise of customer account recovery, end to end through the public API (B5). Never production.

Profile C3 (billing) is refused until the owner attests that this exercise passed for the exact release commit
($ROLLBACK_PARENT/recovery-staging.approved: `kalillac-recovery-staging v1 <commit> passed`). It drives the real
routes of the running staging service (kalillac_accounts router and recovery_router, V1 authority): nothing here
reimplements recovery.

Prerequisites on staging: the release under test with profile C2 (recovery on, billing off) and a real email
provider; a test customer with a VERIFIED email the operator can read, its current password; optionally a second,
closed (deletion-requested) account and an account whose email is not verified.

    1. python -I -B recovery_staging.py request --base-url https://<staging host> --email <customer> \
           --state <dir> [--closed-email <closed account>] [--unverified-email <unverified account>]
       env KALILLAC_STAGING_PASSWORD: the customer's current password.
       Signs in (the session the reset must end), requests a reset for the customer, the closed and the unverified
       account and an unknown address; every request answers the same 202 (no account enumeration).
    2. The operator reads the customer's reset email and saves its token (or the whole link) in a file; and checks
       that the closed and the unverified account received NOTHING.
    3. python -I -B recovery_staging.py complete --base-url ... --email ... --state <dir> --token-file <file> \
           --release-commit <40 hex> --no-email-for-closed-and-unverified-confirmed
       env KALILLAC_STAGING_PASSWORD (the old password), KALILLAC_STAGING_NEW_PASSWORD.
       A too-short password is refused without using the token; the reset with the token succeeds and does NOT sign
       in; the same token is refused (one-time); the session from step 1 is ended; the old password is refused; the
       new password signs in. Prints RECOVERY_STAGING_PASSED and the attestation line for the owner.

Staging behind Cloudflare Access: --access-credential <file> (both phases) names the root-only header file of the
Access service token staging's policy allows (the file EDGE_ACCESS_CREDENTIAL names for lib.sh's edge probes:
exactly `CF-Access-Client-Id: <id>` and `CF-Access-Client-Secret: <secret>`, mode 600 or 400). Every request then
carries both headers; the token is never taken from argv or the environment, never printed, and a redirect (an
Access login) is refused, never followed.

The state directory (mode 700) holds the step-1 session cookie: a staging secret, deleted by `complete`. Nothing
printed holds a password, a token or a cookie. Exit codes: 0 passed; 2 refused (arguments, production); 1 a check
failed (the line names it).
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
from pathlib import Path
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

PRODUCTION_HOSTS = frozenset({"kalillac.ai", "www.kalillac.ai"})
TOKEN = re.compile(r"[A-Za-z0-9_-]{20,200}")
COMMIT = re.compile(r"[0-9a-f]{40}")


class Refused(Exception):
    pass


class Failed(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Every request carries a credential (the Access service token, a password, a session cookie or a reset token):
    a redirect is never followed, so none of them is sent anywhere else. The 3xx comes back as an HTTPError."""

    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    """JSON over HTTPS with one cookie jar (the customer's browser). Redirects are refused, never followed."""

    def __init__(self, base_url, cookie=None, access=None):
        self.base = base_url.rstrip("/")
        self.access = access            # (client id, client secret) of a Cloudflare Access service token, or None
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.jar), _NoRedirect())
        self.cookie = cookie            # (name, value) restored from step 1, sent as a header

    def send(self, method, path, body=None, cookie=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(self.base + path, data=data, method=method)
        request.add_header("Origin", self.base)
        if self.access is not None:
            request.add_header("CF-Access-Client-Id", self.access[0])
            request.add_header("CF-Access-Client-Secret", self.access[1])
        if data is not None:
            request.add_header("Content-Type", "application/json")
        if cookie is not None:
            request.add_header("Cookie", f"{cookie[0]}={cookie[1]}")
        opener = urllib.request.build_opener(_NoRedirect()) if cookie is not None else self.opener
        try:
            with opener.open(request, timeout=30) as response:
                status, answer = response.status, _json(response.read())
        except urllib.error.HTTPError as error:
            status, answer = error.code, _json(error.read())
        if 300 <= status < 400:
            raise Failed(f"{method} {path} answered a redirect ({status}): refused, not followed (an Access login "
                         "means the service token is missing or not allowed)")
        return status, answer

    def session_cookie(self):
        cookies = [c for c in self.jar if c.value]
        return (cookies[0].name, cookies[0].value) if len(cookies) == 1 else None


def _json(raw):
    try:
        return json.loads(raw.decode("utf-8") or "null")
    except (UnicodeDecodeError, ValueError):
        return None


def _base_url(value):
    parsed = urllib.parse.urlsplit(value or "")
    if parsed.scheme != "https" or not parsed.hostname or parsed.path not in ("", "/") or parsed.query:
        raise Refused("--base-url must be https://<staging host>")
    if parsed.hostname.lower() in PRODUCTION_HOSTS:
        raise Refused("this exercise never runs against production")
    return f"https://{parsed.netloc}"


ACCESS_ID = re.compile(r"CF-Access-Client-Id: ([A-Za-z0-9._-]{8,200})")
ACCESS_SECRET = re.compile(r"CF-Access-Client-Secret: ([A-Za-z0-9._-]{16,200})")


def _access(path, environ):
    """The Access service token from the same root-only header file lib.sh's edge probes use (EDGE_ACCESS_CREDENTIAL:
    exactly `CF-Access-Client-Id: <id>` and `CF-Access-Client-Secret: <secret>`). Never from argv or the environment,
    where a shell's history or a process listing could keep it."""
    if any(name in environ for name in ("KALILLAC_STAGING_ACCESS_CLIENT_ID", "KALILLAC_STAGING_ACCESS_CLIENT_SECRET")):
        raise Refused("the Access service token is read only from --access-credential <file>: unset "
                      "KALILLAC_STAGING_ACCESS_CLIENT_ID/KALILLAC_STAGING_ACCESS_CLIENT_SECRET")
    if path is None:
        return None
    file = Path(path)
    if file.is_symlink() or not file.is_file():
        raise Refused("--access-credential is not a regular file")
    if os.name == "posix" and file.stat().st_mode & 0o077:
        raise Refused("--access-credential must not be readable by group or others (mode 600 or 400)")
    try:
        lines = file.read_text(encoding="ascii").splitlines()
    except (OSError, UnicodeError):
        raise Refused("--access-credential cannot be read") from None
    found = (len(lines) == 2 and ACCESS_ID.fullmatch(lines[0]), len(lines) == 2 and ACCESS_SECRET.fullmatch(lines[1]))
    if not all(found):
        raise Refused("--access-credential must hold exactly the lines CF-Access-Client-Id: <id> and "
                      "CF-Access-Client-Secret: <secret>")
    return found[0].group(1), found[1].group(1)


def _token(text):
    text = text.strip()
    match = re.search(r"[?&#]token=([^&#\s]+)", text)
    token = urllib.parse.unquote(match.group(1)) if match else text
    if not TOKEN.fullmatch(token):
        raise Refused("the token file holds no reset token")
    return token


def check(condition, what):
    if not condition:
        raise Failed(what)
    print(f"ok: {what}")


def request_phase(client, email, password, state, closed=None, unverified=None):
    status, _ = client.send("POST", "/api/account/login", {"email": email, "password": password})
    check(status == 200, "the customer signs in with the current password")
    cookie = client.session_cookie()
    check(cookie is not None, "the sign-in set exactly one session cookie")
    status, _ = client.send("GET", "/api/account/me", cookie=cookie)
    check(status == 200, "the session is accepted before the reset")
    answers = []
    for address in [email, closed, unverified, "kalillac-staging-unknown@example.invalid"]:
        if address:
            answers.append(client.send("POST", "/api/account/recovery/request", {"email": address}))
    check(all(answer == (202, {"ok": True}) for answer in answers),
          "every reset request answers the same 202 (no account enumeration)")
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state / "session.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump({"cookie": list(cookie), "email": email}, handle)
    print("RECOVERY_STAGING_REQUESTED: read the customer's reset email; confirm the closed and the unverified account"
          " received nothing; then run `complete`")


def complete_phase(client, email, old_password, new_password, state, token, commit):
    path = state / "session.json"
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise Refused("no step-1 state: run `request` first") from None
    if saved.get("email") != email:
        raise Refused("the step-1 state is for another account")
    old_cookie = tuple(saved["cookie"])
    try:
        status, body = client.send("POST", "/api/account/recovery/confirm", {"token": token, "password": "short"})
        check((status, body) == (422, {"error": "password_length"}), "a too-short password is refused (token unused)")
        status, body = client.send("POST", "/api/account/recovery/confirm", {"token": token, "password": new_password})
        check(status == 200 and isinstance(body, dict) and body.get("ok") is True, "the reset with the token succeeds")
        check(client.session_cookie() is None, "the reset does not sign in")
        status, body = client.send("POST", "/api/account/recovery/confirm", {"token": token, "password": new_password})
        check((status, body) == (400, {"error": "invalid_or_expired_token"}), "the token is one-time")
        status, _ = client.send("GET", "/api/account/me", cookie=old_cookie)
        check(status == 401, "the session from before the reset is ended")
        status, _ = client.send("POST", "/api/account/login", {"email": email, "password": old_password})
        check(status != 200, "the old password is refused")
        status, _ = client.send("POST", "/api/account/login", {"email": email, "password": new_password})
        check(status == 200 and client.session_cookie() is not None, "the new password signs in")
    finally:
        path.unlink(missing_ok=True)
    print(f"RECOVERY_STAGING_PASSED {client.base} {commit}")
    print(f"Owner attestation for {commit} ($ROLLBACK_PARENT/recovery-staging.approved, root 600):"
          f" kalillac-recovery-staging v1 {commit} passed")


def main(argv=None, environ=None, client_factory=Client):
    environ = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(prog="recovery_staging.py", allow_abbrev=False)
    phases = parser.add_subparsers(dest="phase", required=True)
    for name in ("request", "complete"):
        phase = phases.add_parser(name)
        phase.add_argument("--base-url", required=True)
        phase.add_argument("--email", required=True)
        phase.add_argument("--state", required=True)
        phase.add_argument("--access-credential")
    phases.choices["request"].add_argument("--closed-email")
    phases.choices["request"].add_argument("--unverified-email")
    phases.choices["complete"].add_argument("--token-file", required=True)
    phases.choices["complete"].add_argument("--release-commit", required=True)
    phases.choices["complete"].add_argument("--no-email-for-closed-and-unverified-confirmed", action="store_true")
    try:
        args = parser.parse_args(argv)
    except SystemExit as stop:
        return 0 if stop.code == 0 else 2
    try:
        base = _base_url(args.base_url)
        access = _access(args.access_credential, environ)
        factory = client_factory if access is None else (lambda url: client_factory(url, access=access))
        password = environ.get("KALILLAC_STAGING_PASSWORD", "")
        if not password:
            raise Refused("KALILLAC_STAGING_PASSWORD (the customer's current password) is required")
        if args.phase == "request":
            request_phase(factory(base), args.email, password, Path(args.state), args.closed_email,
                          args.unverified_email)
            return 0
        if not COMMIT.fullmatch(args.release_commit):
            raise Refused("--release-commit must be the full 40-hex commit staging runs")
        if not args.no_email_for_closed_and_unverified_confirmed:
            raise Refused("confirm that the closed and the unverified account received no reset email")
        new_password = environ.get("KALILLAC_STAGING_NEW_PASSWORD", "")
        if not new_password or new_password == password:
            raise Refused("KALILLAC_STAGING_NEW_PASSWORD must be set and differ from the current password")
        token = _token(Path(args.token_file).read_text(encoding="utf-8"))
        complete_phase(factory(base), args.email, password, new_password, Path(args.state), token,
                       args.release_commit)
        return 0
    except Refused as refused:
        print(f"refused: {refused}")
        return 2
    except Failed as failed:
        print(f"RECOVERY_STAGING_FAILED: {failed}")
        return 1
    except (OSError, urllib.error.URLError) as error:
        print(f"RECOVERY_STAGING_FAILED: {type(error).__name__}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
