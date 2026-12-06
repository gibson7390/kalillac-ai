"""candidate/tools/stripe_webhook_check.py: Stripe's signature construction (checked offline against the stripe
library when installed), the checks against the REAL webhook route mounted in-process (no network), and fake
endpoints that break one rule each."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import time

import pytest

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE / "tools"))

import stripe_webhook_check as tool  # noqa: E402

SECRET = "whsec_" + "SECRETwebhookDoNotLeak0123456789"   # split: never a scannable literal
URL = "https://staging.example.test/api/billing/stripe/webhook"


@pytest.fixture
def secret_file(tmp_path):
    path = tmp_path / "stripe_webhook_secret"
    path.write_text(SECRET + "\n", encoding="ascii")
    os.chmod(path, 0o600)
    return path


def run_tool(tmp_path, transport, secret_file, *extra, url=URL, clock=time.time, evidence="evidence.json"):
    lines = []
    argv = ["--expect-mode", "test", "--i-am-authorized", "--url", url, "--secret-file", str(secret_file),
            "--evidence", str(tmp_path / evidence), *extra]
    code = tool.main(argv, {}, transport=transport, clock=clock, say=lines.append)
    path = tmp_path / evidence
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    if data is not None:
        text = path.read_text(encoding="utf-8")
        assert SECRET not in text and "SECRETwebhook" not in text and "v1=" not in text
    assert SECRET not in "\n".join(lines)
    return code, lines, data


# --------------------------------------------------------------------------- the signature


def test_signature_matches_stripes_documented_construction():
    payload = b'{"id":"evt_1"}'
    expected = __import__("hmac").new(SECRET.encode(), b"1700000000." + payload, "sha256").hexdigest()
    assert tool.signature_header(1700000000, payload, [SECRET]) == f"t=1700000000,v1={expected}"


def test_signature_is_accepted_by_the_stripe_library():
    stripe = pytest.importorskip("stripe")
    payload = tool.synthetic_event("evt_kalillac_check_x_1", livemode=False, created=int(time.time()))
    now = int(time.time())
    header = tool.signature_header(now, payload, [SECRET])
    assert stripe.WebhookSignature.verify_header(payload.decode(), header, SECRET, tolerance=300) is True
    assert header == stripe.WebhookSignature.generate_signature_header(payload.decode(), SECRET, timestamp=now)
    # The rotation overlap: several v1 signatures, any one of which matches, is accepted.
    both = tool.signature_header(now, payload, ["whsec_previousSecret0000", SECRET])
    assert both.count("v1=") == 2
    assert stripe.WebhookSignature.verify_header(payload.decode(), both, SECRET, tolerance=300) is True
    assert stripe.WebhookSignature.verify_header(payload.decode(), both, "whsec_previousSecret0000",
                                                 tolerance=300) is True
    # A stale timestamp and a foreign secret are refused.
    stale = tool.signature_header(now - tool.STALE_SECONDS, payload, [SECRET])
    with pytest.raises(stripe.SignatureVerificationError):
        stripe.WebhookSignature.verify_header(payload.decode(), stale, SECRET, tolerance=300)
    with pytest.raises(stripe.SignatureVerificationError):
        stripe.WebhookSignature.verify_header(
            payload.decode(), tool.signature_header(now, payload, ["whsec_other1234"]), SECRET, tolerance=300)
    event = stripe.Webhook.construct_event(payload, header, SECRET)
    assert event["type"] == tool.SYNTHETIC_TYPE and event["livemode"] is False


# --------------------------------------------------------------------------- the real route, in process


class RouteTransport:
    """POSTs to the application's own webhook route (build_billing_router with the real StripeGateway, whose
    parse_webhook is stripe's construct_event). Synthetic events never reach the session factory."""

    def __init__(self, mode="test", webhook_secret=SECRET):
        pytest.importorskip("fastapi")
        pytest.importorskip("stripe")
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from kalillac_accounts.router import AccountSettings
        from kalillac_billing.config import BillingConfig
        from kalillac_billing.router import build_billing_router
        from kalillac_billing.stripe_gateway import StripeGateway

        config = BillingConfig(secret_key=f"sk_{mode}_routeTransport0000", webhook_secret=webhook_secret,
                               price_id="price_route0001", success_url="https://kalillac.ai/s",
                               cancel_url="https://kalillac.ai/c", portal_return_url="https://kalillac.ai/a",
                               mode=mode, allowed_price_ids=frozenset({"price_route0001"}))

        def no_database():
            raise AssertionError("a synthetic event reached the database")

        app = FastAPI()
        app.include_router(build_billing_router(config=config, settings=AccountSettings(cookie_secure=True,
                                                                                        session_days=14),
                                                gateway=StripeGateway(config), session_factory=lambda: no_database))
        self.client = TestClient(app)
        self.sent = []

    def post(self, url, body, headers):
        self.sent.append(dict(headers))
        response = self.client.post(tool.WEBHOOK_PATH, content=body, headers=dict(headers))
        return response.status_code, response.content


def test_every_check_passes_against_the_real_test_mode_route(tmp_path, secret_file):
    transport = RouteTransport()
    code, lines, evidence = run_tool(tmp_path, transport, secret_file)
    assert code == 0 and evidence["result"] == "PASS", evidence
    observed = {c["check"]: c["observed"] for c in evidence["checks"]}
    assert observed == {
        "W1": {"http_status": 400, "error": "invalid_signature"},
        "W2": {"http_status": 400, "error": "invalid_signature"},
        "W3": {"http_status": 400, "error": "invalid_signature"},
        "W4": {"http_status": 400, "error": "livemode_mismatch"},
        "W5": {"http_status": 200, "received": True, "result": "ignored"},
        "W6": {"http_status": 200, "received": True, "result": "ignored"},
    }
    assert "Stripe-Signature" not in transport.sent[0]
    assert transport.sent[5]["Stripe-Signature"].count("v1=") == 2
    assert evidence["manual"]["check"] == "W7" and any("duplicate" in s for s in evidence["manual"]["steps"])
    assert evidence["endpoint"] == {"scheme": "https", "host": "staging.example.test", "port": None,
                                    "path": tool.WEBHOOK_PATH}
    assert len(evidence["tool_sha256"]) == 64 and evidence["secret"]["prefix"] == "whsec_"
    assert any(line.startswith("W7") for line in lines)


def test_a_live_mode_endpoint_is_detected(tmp_path, secret_file):
    code, _, evidence = run_tool(tmp_path, RouteTransport(mode="live"), secret_file)
    verdicts = {c["check"]: c["verdict"] for c in evidence["checks"]}
    assert code == 1 and evidence["result"] == "FAIL"
    assert verdicts == {"W1": "PASS", "W2": "PASS", "W3": "PASS", "W4": "FAIL", "W5": "FAIL", "W6": "FAIL"}


def test_the_wrong_secret_fails_the_positive_checks(tmp_path):
    other = tmp_path / "other"
    other.write_text("whsec_" + "notTheEndpointsSecret000", encoding="ascii")
    os.chmod(other, 0o600)
    code, _, evidence = run_tool(tmp_path, RouteTransport(), other)
    verdicts = {c["check"]: c["verdict"] for c in evidence["checks"]}
    assert code == 1 and verdicts["W4"] == verdicts["W5"] == verdicts["W6"] == "FAIL"


def test_a_skewed_clock_shows_as_failures_not_retries(tmp_path, secret_file):
    transport = RouteTransport()
    code, _, evidence = run_tool(tmp_path, transport, secret_file, clock=lambda: time.time() - 3600)
    assert code == 1 and len(transport.sent) == len(tool.CHECKS)


# --------------------------------------------------------------------------- fake endpoints


class FakeEndpoint:
    """The route's documented answers, with switches."""

    def __init__(self, *, accept_stale=False, accept_any_mode=False, first_only=False, status_403=False,
                 explode_at=None):
        self.accept_stale = accept_stale
        self.accept_any_mode = accept_any_mode
        self.first_only = first_only
        self.status_403 = status_403
        self.explode_at = explode_at
        self.calls = 0

    def post(self, url, body, headers):
        self.calls += 1
        if self.explode_at == self.calls:
            raise TimeoutError("secret-bearing message " + SECRET)
        if self.status_403:
            return 403, b"<html>Forbidden</html>"
        header = headers.get("Stripe-Signature")
        if not header:
            return 400, b'{"error":"invalid_signature"}'
        items = [part.split("=", 1) for part in header.split(",")]
        timestamp = int(dict(items)["t"])
        signatures = [value for name, value in items if name == "v1"][: 1 if self.first_only else None]
        if tool.compute_signature(SECRET, timestamp, body) not in signatures:
            return 400, b'{"error":"invalid_signature"}'
        if timestamp < time.time() - 300 and not self.accept_stale:
            return 400, b'{"error":"invalid_signature"}'
        if json.loads(body)["livemode"] is not False and not self.accept_any_mode:
            return 400, b'{"error":"livemode_mismatch"}'
        return 200, b'{"received":true,"result":"ignored"}'


@pytest.mark.parametrize("switch, failing", [
    ({}, set()),
    ({"accept_stale": True}, {"W3"}),
    ({"accept_any_mode": True}, {"W4"}),
    ({"first_only": True}, {"W6"}),
    ({"status_403": True}, {"W1", "W2", "W3", "W4", "W5", "W6"}),
])
def test_each_rule_is_checked(tmp_path, secret_file, switch, failing):
    code, _, evidence = run_tool(tmp_path, FakeEndpoint(**switch), secret_file)
    assert {c["check"] for c in evidence["checks"] if c["verdict"] == "FAIL"} == failing
    assert code == (1 if failing else 0)
    if switch.get("status_403"):
        assert evidence["checks"][0]["observed"]["body"] == "not_json" and "hint" in evidence["checks"][0]["observed"]


def test_transport_failure_aborts_without_retry(tmp_path, secret_file):
    endpoint = FakeEndpoint(explode_at=3)
    code, lines, evidence = run_tool(tmp_path, endpoint, secret_file)
    assert code == 4 and evidence["abort"] == "transport_error:TimeoutError" and endpoint.calls == 3
    assert len(evidence["checks"]) == 3 and evidence["result"] == "ABORTED"


def test_unrecordable_body_values_are_not_copied():
    assert tool.observe(400, b'{"error":"Contains Something <b>"}') == {"http_status": 400, "error": "unrecordable"}
    assert tool.observe(200, b'{"received":true,"result":"ignored","extra":"x"}') == {
        "http_status": 200, "result": "ignored", "received": True}


# --------------------------------------------------------------------------- refusals


@pytest.mark.parametrize("argv, environ, code", [
    ([], {}, "expect_mode_test_required"),
    (["--expect-mode", "live", "--i-am-authorized"], {}, "expect_mode_test_required"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", URL], {"CI": "1"}, "ci_environment"),
    (["--expect-mode", "test", "--i-am-authorized"], {}, "url_required"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", "http://staging.example.test/api/billing/stripe/webhook"],
     {}, "https_required"),
    (["--expect-mode", "test", "--i-am-authorized", "--allow-loopback-http",
      "--url", "http://staging.example.test/api/billing/stripe/webhook"], {}, "http_only_to_a_loopback_address"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", "http://127.0.0.1:8100/api/billing/stripe/webhook"],
     {}, "https_required"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", "https://u:p@h.test/api/billing/stripe/webhook"],
     {}, "invalid_url"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", URL + "?x=1"], {}, "invalid_url"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", "https://h.test/api/health"], {}, "not_the_webhook_path"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", URL], {}, "secret_file_required"),
    (["--expect-mode", "test", "--i-am-authorized", "--url", URL, "--secret-file", "x"], {}, "evidence_required"),
])
def test_refusals_send_nothing(argv, environ, code):
    lines = []

    class Never:
        def post(self, *a):
            raise AssertionError("refused runs send nothing")

    assert tool.main(argv, environ, transport=Never(), say=lines.append) == 2
    assert lines == [f"REFUSED: {code}"]


def test_a_non_webhook_secret_is_refused(tmp_path):
    path = tmp_path / "secret"
    path.write_text("sk_test_abcdefghijkl", encoding="ascii")
    os.chmod(path, 0o600)
    lines = []
    assert tool.main(["--expect-mode", "test", "--i-am-authorized", "--url", URL, "--secret-file", str(path),
                      "--evidence", str(tmp_path / "e.json")], {}, transport=FakeEndpoint(), say=lines.append) == 2
    assert lines == ["REFUSED: not_a_webhook_secret"] and not (tmp_path / "e.json").exists()


def test_loopback_http_is_accepted_only_with_the_flag(tmp_path, secret_file):
    code, _, evidence = run_tool(tmp_path, FakeEndpoint(), secret_file, "--allow-loopback-http",
                                 url="http://127.0.0.1:8100/api/billing/stripe/webhook")
    assert code == 0 and evidence["endpoint"]["scheme"] == "http" and evidence["endpoint"]["port"] == 8100


def test_dry_run_prints_the_plan_and_sends_nothing():
    lines = []

    class Never:
        def post(self, *a):
            raise AssertionError("a dry run sends nothing")

    assert tool.main(["--expect-mode", "test", "--url", URL], {}, transport=Never(), say=lines.append) == 0
    assert lines[0].startswith("DRY RUN")
    assert [line.split(":")[0].strip() for line in lines[1:7]] == ["W1", "W2", "W3", "W4", "W5", "W6"]


# --------------------------------------------------------------------------- rotation: replacement works, retired refused

RETIRED = "whsec_" + "RETIREDwebhookDoNotLeak012345678"


@pytest.fixture
def retired_file(tmp_path):
    path = tmp_path / "stripe_webhook_secret.retired"
    path.write_text(RETIRED + "\n", encoding="ascii")
    os.chmod(path, 0o600)
    return path


def test_a_rotation_is_verified_only_when_the_replacement_works_and_the_retired_secret_is_refused(
        tmp_path, secret_file, retired_file):
    transport = RouteTransport()                       # the service holds the replacement (SECRET)
    code, lines, evidence = run_tool(tmp_path, transport, secret_file, "--retired-secret-file", str(retired_file))
    assert code == 0 and evidence["result"] == "PASS", evidence
    observed = {c["check"]: c["observed"] for c in evidence["checks"]}
    assert observed["W8"] == {"http_status": 400, "error": "invalid_signature"}
    assert observed["W5"]["result"] == observed["W6"]["result"] == "ignored"
    assert evidence["rotation"]["verdict"] == "VERIFIED"
    assert evidence["rotation"]["replacement_accepted"] is True and evidence["rotation"]["retired_refused"] is True
    assert "ROTATION: VERIFIED" in "\n".join(lines) and lines[-1].endswith("(7/7 automatic checks passed)")
    assert RETIRED not in (tmp_path / "evidence.json").read_text(encoding="utf-8") and RETIRED not in "\n".join(lines)


def test_a_service_still_holding_the_retired_secret_fails_the_rotation(tmp_path, secret_file, retired_file):
    code, _, evidence = run_tool(tmp_path, RouteTransport(webhook_secret=RETIRED), secret_file,
                                 "--retired-secret-file", str(retired_file))
    verdicts = {c["check"]: c["verdict"] for c in evidence["checks"]}
    assert code == 1 and verdicts["W5"] == verdicts["W8"] == "FAIL"
    assert evidence["rotation"] == {**evidence["rotation"], "verdict": "NOT_VERIFIED", "replacement_accepted": False,
                                    "retired_refused": False}


def test_a_service_accepting_both_secrets_fails_the_rotation(tmp_path, secret_file, retired_file):
    class BothAccepted:
        def __init__(self):
            self.new, self.old = RouteTransport(), RouteTransport(webhook_secret=RETIRED)

        def post(self, url, body, headers):
            status, raw = self.new.post(url, body, headers)
            return (status, raw) if status == 200 else self.old.post(url, body, headers)

    code, _, evidence = run_tool(tmp_path, BothAccepted(), secret_file, "--retired-secret-file", str(retired_file))
    assert code == 1 and evidence["rotation"]["verdict"] == "NOT_VERIFIED"
    assert evidence["rotation"]["replacement_accepted"] is True and evidence["rotation"]["retired_refused"] is False


def test_the_retired_secret_must_differ_from_the_current_one(tmp_path, secret_file):
    code, lines, evidence = run_tool(tmp_path, RouteTransport(), secret_file, "--retired-secret-file", str(secret_file))
    assert code == 2 and evidence is None and lines == ["REFUSED: retired_secret_is_the_current_secret"]


def test_without_a_retired_secret_there_is_no_rotation_claim(tmp_path, secret_file):
    _, _, evidence = run_tool(tmp_path, RouteTransport(), secret_file)
    assert evidence["rotation"] is None and "W8" not in {c["check"] for c in evidence["checks"]}
