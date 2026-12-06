"""Verify a deployed (staging) Stripe webhook endpoint in TEST mode, for a separately authorized run. Never in CI.

Sends synthetic events signed exactly as Stripe signs them (Stripe-Signature: t=<unix>,v1=<hex HMAC-SHA256 of
"<t>.<raw body>" keyed with the whole whsec_ secret>) and checks the route's answers
(candidate/kalillac_billing/router.py, the stripe_webhook route):

  W1 no Stripe-Signature header                                    -> 400 {"error": "invalid_signature"}
  W2 a signature made with another secret                          -> 400 {"error": "invalid_signature"}
  W3 correctly signed, timestamp 600 s old (tolerance 300 s)       -> 400 {"error": "invalid_signature"}
  W4 correctly signed, fresh, "livemode": true                     -> 400 {"error": "livemode_mismatch"}
  W5 correctly signed, fresh, "livemode": false                    -> 200 {"received": true, "result": "ignored"}
  W6 as W5 with two v1 signatures, another secret's first (the
     shape Stripe sends while a rolled secret's old one is valid)  -> 200 {"received": true, "result": "ignored"}
  W7 (manual) duplicate delivery and reconciliation with REAL Stripe test events: printed, never sent.
  W8 (with --retired-secret-file, after a rotation) signed with the RETIRED secret only -> 400 {"error":
     "invalid_signature"}; W6 then signs with the retired secret first. The rotation is VERIFIED only when W5 (the
     replacement secret works), W6 and W8 (the retired secret is refused) all pass.

Every synthetic event has the type `kalillac.webhook_check`, which Kalillac does not handle: the route checks
the signature, then the mode, then answers "ignored" before any database or Stripe access. No synthetic event can
change an account, and none is recorded. W4 and W5 together identify the endpoint's mode: a live-mode endpoint
would ignore W4 and refuse W5. A subscription event cannot be checked synthetically: the service re-reads every
subscription from Stripe, so duplicate handling is verified with real test events (W7).

Refuses (exit 2) before sending anything unless: --expect-mode test; no CI marker; --i-am-authorized (otherwise a
dry run prints the plan); --url is https:// (or, with --allow-loopback-http, http://127.0.0.1 or http://[::1],
for a run on the staging host itself: the edge admits only Stripe's addresses to this path) with no credentials,
query or fragment, ending in /api/billing/stripe/webhook; --secret-file is a regular file (no group or other
bits on POSIX) holding a whsec_ secret, never printed or recorded; --evidence names a new file.

Usage (from candidate/; docs/STRIPE_TEST_MODE_SETUP.md section 4):
    python tools/stripe_webhook_check.py --expect-mode test --i-am-authorized \\
        --url http://127.0.0.1:<PORT>/api/billing/stripe/webhook --allow-loopback-http \\
        --secret-file <DIR>/private/stripe_webhook_secret --evidence <new file> \\
        [--retired-secret-file <the replaced secret's file, kept root-only until this passes>]

The retired secret must differ from the current one; neither is printed or recorded.

Exit codes: 0 W1-W6 (and W8) as expected; 1 any differs (a blocker: record it, do not retry or work around it);
2 refused; 4 aborted (a transport failure: nothing further is sent).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import sys
import time
from typing import Callable, Mapping, Protocol, Sequence
from urllib.parse import urlsplit

TOOLS = Path(__file__).resolve().parent
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))

from stripe_probes import (  # noqa: E402
    CI_MARKERS, Refused, check_evidence_path, read_secret_file, utc_now_iso, write_evidence,
)

EVIDENCE_SCHEMA = "kalillac-stripe-webhook-check v1"
WEBHOOK_PATH = "/api/billing/stripe/webhook"
SYNTHETIC_TYPE = "kalillac.webhook_check"
TOLERANCE_SECONDS = 300        # the stripe library's default, which the gateway uses
STALE_SECONDS = 600
_SECRET_RE = re.compile(r"whsec_[0-9A-Za-z+/=_-]{8,}")
_CODE_RE = re.compile(r"[a-z_]{1,64}")
LOOPBACK_HOSTS = ("127.0.0.1", "::1")

DUPLICATE_AND_RECONCILIATION = (
    "W7 (manual, real Stripe test events; record the outcomes in the operator record):",
    "  1. Take a real test event the endpoint already answered 200 for (e.g. customer.subscription.updated from "
    "the staging journey's test Checkout, card 4242 4242 4242 4242); its id and the endpoint id (we_...) are in "
    "the Dashboard (test mode) > Developers > Webhooks.",
    "  2. `stripe events resend <evt_id> --webhook-endpoint <we_id>` twice: each answers 200 "
    "{\"received\": true, \"result\": \"duplicate\"} (the Dashboard's delivery log shows the body).",
    "  3. From candidate/ in the staging service context: `python tools/billing_reconcile_all.py` (dry run, no "
    "Stripe call; ends `enumeration: complete`), then `python tools/reconcile_billing_account.py <account-uuid> "
    "--expect-stripe-mode test --apply` for the journey's account: reconciled or unchanged, matching Stripe.",
)


class Transport(Protocol):
    def post(self, url: str, body: bytes, headers: Mapping[str, str]) -> tuple[int, bytes]: ...


class UrllibTransport:
    """One POST, no redirect, TLS verified, no retry."""

    def __init__(self, timeout: float = 15.0) -> None:
        import urllib.request

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        self._opener = urllib.request.build_opener(_NoRedirect())
        self._timeout = timeout

    def post(self, url, body, headers):
        import urllib.error
        import urllib.request
        request = urllib.request.Request(url, data=body, method="POST", headers=dict(headers))
        try:
            with self._opener.open(request, timeout=self._timeout) as answer:
                return answer.status, answer.read(65536)
        except urllib.error.HTTPError as error:
            return error.code, error.read(65536)


class Abort(Exception):
    pass


# --------------------------------------------------------------------------- Stripe's signature


def compute_signature(secret: str, timestamp: int, payload: bytes) -> str:
    """Stripe's v1 scheme: hex HMAC-SHA256, keyed with the whole secret string, over "<timestamp>.<raw body>"."""
    return hmac.new(secret.encode("utf-8"), str(timestamp).encode("ascii") + b"." + payload,
                    hashlib.sha256).hexdigest()


def signature_header(timestamp: int, payload: bytes, secrets_in_order: Sequence[str]) -> str:
    """t=<timestamp>,v1=<sig>[,v1=<sig>...]: one v1 per signing secret, as Stripe sends while a rolled secret's
    previous value is still valid."""
    return ",".join([f"t={timestamp}"] + [f"v1={compute_signature(s, timestamp, payload)}" for s in secrets_in_order])


def synthetic_event(event_id: str, *, livemode: bool, created: int) -> bytes:
    return json.dumps({
        "id": event_id, "object": "event", "type": SYNTHETIC_TYPE, "livemode": livemode, "created": created,
        "api_version": None, "pending_webhooks": 0, "request": {"id": None, "idempotency_key": None},
        "data": {"object": {"id": "kalillac_webhook_check", "object": SYNTHETIC_TYPE}},
    }, separators=(",", ":"), sort_keys=True).encode("utf-8")


# --------------------------------------------------------------------------- checks


@dataclass
class Check:
    name: str
    sends: str
    expected: dict


CHECKS = (
    Check("W1", "no Stripe-Signature header", {"http_status": 400, "error": "invalid_signature"}),
    Check("W2", "v1 signature made with another secret", {"http_status": 400, "error": "invalid_signature"}),
    Check("W3", f"correct signature, timestamp {STALE_SECONDS} s old (tolerance {TOLERANCE_SECONDS} s)",
          {"http_status": 400, "error": "invalid_signature"}),
    Check("W4", "correct signature, fresh, livemode true", {"http_status": 400, "error": "livemode_mismatch"}),
    Check("W5", "correct signature, fresh, livemode false", {"http_status": 200, "received": True,
                                                             "result": "ignored"}),
    Check("W6", "two v1 signatures (another secret's first, then the correct one), fresh, livemode false",
          {"http_status": 200, "received": True, "result": "ignored"}),
)
# After a rotation (--retired-secret-file): W5 shows the replacement secret works; W8 shows the retired one is
# refused; W6 then carries the retired secret's signature first, the shape Stripe sends during its overlap.
ROTATION_CHECK = Check("W8", "rotation: v1 signature made with the RETIRED secret only, fresh, livemode false",
                       {"http_status": 400, "error": "invalid_signature"})


def observe(status: int, raw: bytes) -> dict:
    """Status, and only the route's own error code / result: never the body."""
    observed: dict = {"http_status": status}
    try:
        body = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, ValueError):
        body = None
    if not isinstance(body, dict):
        observed["body"] = "not_json" if raw else "empty"
        if status == 403:
            observed["hint"] = "refused before the application (the edge admits only Stripe's addresses)"
        return observed
    for name in ("error", "result"):
        value = body.get(name)
        if isinstance(value, str):
            observed[name] = value if _CODE_RE.fullmatch(value) else "unrecordable"
    if "received" in body:
        observed["received"] = body.get("received") is True
    return observed


def matches(expected: dict, observed: dict) -> bool:
    return all(observed.get(name) == value for name, value in expected.items())


def checks_for(rotation: bool) -> tuple[Check, ...]:
    return CHECKS + ((ROTATION_CHECK,) if rotation else ())


def run_checks(transport: Transport, url: str, secret: str, clock: Callable[[], float], nonce: str,
               say: Callable[[str], None], retired: str | None = None) -> tuple[list[dict], str | None]:
    results = []
    other = "whsec_" + secrets.token_hex(24)            # a well-formed secret that is not the endpoint's
    for number, check in enumerate(checks_for(retired is not None), 1):
        now = int(clock())
        livemode = check.name == "W4"
        timestamp = now - STALE_SECONDS if check.name == "W3" else now
        body = synthetic_event(f"evt_kalillac_check_{nonce}_{number}", livemode=livemode, created=timestamp)
        headers = {"Content-Type": "application/json", "User-Agent": "kalillac-webhook-check/1"}
        if check.name != "W1":
            signers = {"W2": [other], "W6": [retired or other, secret], "W8": [retired]}.get(check.name, [secret])
            headers["Stripe-Signature"] = signature_header(timestamp, body, signers)
        try:
            status, raw = transport.post(url, body, headers)
        except Exception as error:     # the class name only
            results.append({"check": check.name, "sends": check.sends, "expected": check.expected,
                            "observed": {"transport_error": type(error).__name__}, "verdict": "FAIL"})
            return results, f"transport_error:{type(error).__name__}"
        observed = observe(status, raw)
        verdict = "PASS" if matches(check.expected, observed) else "FAIL"
        results.append({"check": check.name, "sends": check.sends, "expected": check.expected,
                        "observed": observed, "verdict": verdict})
        say(f"{check.name}: {verdict}")
    return results, None


# --------------------------------------------------------------------------- arguments


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("invalid_arguments")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="stripe_webhook_check.py", allow_abbrev=False, add_help=False)
    parser.add_argument("--expect-mode")
    parser.add_argument("--i-am-authorized", action="store_true", dest="authorized")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--url")
    parser.add_argument("--allow-loopback-http", action="store_true")
    parser.add_argument("--secret-file")
    parser.add_argument("--retired-secret-file")
    parser.add_argument("--evidence")
    return parser


def validate_url(url: str | None, allow_loopback_http: bool) -> str:
    if not url:
        raise Refused("url_required")
    try:
        parts = urlsplit(url)
        host = parts.hostname
        parts.port                   # raises ValueError for a malformed port
    except ValueError:
        raise Refused("invalid_url") from None
    if parts.username or parts.password or parts.query or parts.fragment or not host:
        raise Refused("invalid_url")
    if parts.path != WEBHOOK_PATH and not parts.path.endswith(WEBHOOK_PATH):
        raise Refused("not_the_webhook_path")
    if parts.scheme == "https":
        return url
    if parts.scheme == "http" and allow_loopback_http:
        try:
            if str(ipaddress.ip_address(host)) in LOOPBACK_HOSTS:
                return url
        except ValueError:
            pass
        raise Refused("http_only_to_a_loopback_address")
    raise Refused("https_required")


def print_plan(say: Callable[[str], None], rotation: bool = False) -> None:
    say("DRY RUN: nothing is read or sent. Plan:")
    for check in checks_for(rotation):
        say(f"  {check.name}: {check.sends} -> expect {json.dumps(check.expected, sort_keys=True)}")
    for line in DUPLICATE_AND_RECONCILIATION:
        say(line)


def main(argv=None, environ=None, *, transport: Transport | None = None, clock: Callable[[], float] = time.time,
         say: Callable[[str], None] = print) -> int:
    environ = os.environ if environ is None else environ
    try:
        args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
        if any(environ.get(name, "").strip() for name in CI_MARKERS):
            raise Refused("ci_environment")
        if args.expect_mode != "test":
            raise Refused("expect_mode_test_required")
        if args.dry_run or not args.authorized:
            if args.url is not None:
                validate_url(args.url, args.allow_loopback_http)
            print_plan(say, rotation=args.retired_secret_file is not None)
            return 0
        url = validate_url(args.url, args.allow_loopback_http)
        if not args.secret_file:
            raise Refused("secret_file_required")
        target = check_evidence_path(args.evidence)
        secret, mode_checked = read_secret_file(args.secret_file, _SECRET_RE, mismatch="not_a_webhook_secret")
        retired, retired_mode_checked = None, None
        if args.retired_secret_file is not None:
            retired, retired_mode_checked = read_secret_file(args.retired_secret_file, _SECRET_RE,
                                                             mismatch="not_a_webhook_secret")
            if hmac.compare_digest(retired.encode(), secret.encode()):
                raise Refused("retired_secret_is_the_current_secret")
    except Refused as refused:
        say(f"REFUSED: {refused.code}")
        return 2

    parts = urlsplit(url)
    nonce = secrets.token_hex(6)
    started = utc_now_iso()
    results, abort = run_checks(transport or UrllibTransport(), url, secret, clock, nonce, say, retired)
    del secret, retired
    failed = abort is not None or any(r["verdict"] != "PASS" for r in results)
    verdict = "ABORTED" if abort else ("FAIL" if failed else "PASS")
    rotation = None
    if retired_mode_checked is not None:
        passed = {r["check"] for r in results if r["verdict"] == "PASS"}
        rotation = {"retired_secret": {"prefix": "whsec_", "file_mode_checked": retired_mode_checked},
                    "replacement_accepted": "W5" in passed, "retired_refused": "W8" in passed,
                    "verdict": "VERIFIED" if {"W5", "W6", "W8"} <= passed and not abort else "NOT_VERIFIED"}
    evidence = {
        "schema": EVIDENCE_SCHEMA, "tool": "candidate/tools/stripe_webhook_check.py",
        "tool_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "started_at": started, "finished_at": utc_now_iso(), "expect_mode": "test",
        "endpoint": {"scheme": parts.scheme, "host": parts.hostname, "port": parts.port, "path": parts.path},
        "secret": {"prefix": "whsec_", "file_mode_checked": mode_checked},
        "synthetic_event_type": SYNTHETIC_TYPE, "run_nonce": nonce, "tolerance_seconds": TOLERANCE_SECONDS,
        "checks": results, "abort": abort, "rotation": rotation,
        "manual": {"check": "W7", "verdict": "MANUAL", "steps": list(DUPLICATE_AND_RECONCILIATION[1:])},
        "result": verdict,
        "rule": "Any FAIL is an acceptance blocker: record it, do not retry or work around it.",
    }
    code = 4 if abort else (1 if failed else 0)
    try:
        write_evidence(target, evidence)
    except OSError:
        say("EVIDENCE NOT WRITTEN")
        code = code or 1
    for line in DUPLICATE_AND_RECONCILIATION:
        say(line)
    if abort:
        say(f"ABORTED: {abort}")
    if rotation is not None:
        say(f"ROTATION: {rotation['verdict']} (replacement accepted: {rotation['replacement_accepted']}, "
            f"retired refused: {rotation['retired_refused']})")
    total = len(checks_for(rotation is not None))
    say(f"RESULT: {verdict} ({sum(r['verdict'] == 'PASS' for r in results)}/{total} automatic checks passed)")
    return code


if __name__ == "__main__":
    sys.exit(main())
