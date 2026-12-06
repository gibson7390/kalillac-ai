"""candidate/tools/stripe_probes.py against an in-memory fake Stripe: no network, no SDK, no key anywhere."""
from __future__ import annotations

from email.utils import formatdate
import json
import os
from pathlib import Path
import stat
import sys

import pytest

CANDIDATE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CANDIDATE / "tools"))

import stripe_probes as tool  # noqa: E402

KEY = "sk_" + "test_SECRETVALUEdoNotLeak1234567890"   # split: never a scannable literal
PRICE = "price_probe0001"
CUSTOMER = "cus_probe0001"
NOW = 1_800_000_000


# --------------------------------------------------------------------------- the fake


class FakeStripe:
    """Enough of Stripe's REST semantics for the probes, with switches that break one rule each."""

    def __init__(self, **breaks):
        self.now = NOW
        self.breaks = breaks
        self.calls = []
        self.counter = 0
        self.idempotency = {}
        self.sessions = []           # newest first
        self.subscriptions = []
        self.invoices = []
        self.payment_intents = []
        for status in ("active", "trialing", "past_due", "incomplete", "paused", "canceled", "active"):
            self.subscriptions.insert(0, self._obj("sub_", status=status, customer=CUSTOMER))
        for status in ("paid", "open", "draft"):
            self.invoices.insert(0, self._obj("in_", status=status, customer=CUSTOMER,
                                              amount_remaining=0 if status == "paid" else 900))
        for status in ("succeeded", "requires_payment_method", "canceled"):
            self.payment_intents.insert(0, self._obj("pi_", status=status, customer=CUSTOMER))
        # Another customer's objects: never part of CUSTOMER's listings.
        self.subscriptions.insert(0, self._obj("sub_", status="active", customer="cus_other0001"))
        self.invoices.insert(0, self._obj("in_", status="open", customer="cus_other0001", amount_remaining=5))

    def _obj(self, prefix, **fields):
        self.counter += 1
        return {"id": f"{prefix}{self.counter:06d}x", "livemode": self.breaks.get("livemode_all", False), **fields}

    @staticmethod
    def _error(status, type_, code=None, param=None):
        return tool.Response(status, {"error": {"type": type_, "code": code, "param": param,
                                                "message": f"contains {KEY[:3]}... never recorded"}})

    def _ok(self, body, **headers):
        return tool.Response(200, body, {"date": formatdate(self.now, usegmt=True), **headers})

    def request(self, method, path, params, idempotency_key):
        self.calls.append((method, path, list(params), idempotency_key))
        if self.breaks.get("transport_fails_at") == len(self.calls):
            raise ConnectionError("boom")
        response = self._route(method, path, dict(params), list(params), idempotency_key)
        if self.breaks.get("livemode_true_at") == len(self.calls) and response.status == 200:
            body = dict(response.body)
            if body.get("object") != "list":
                body["livemode"] = True
            elif body["data"]:
                body["data"] = [dict(body["data"][0], livemode=True)] + body["data"][1:]
            response = tool.Response(200, body, response.headers)
        return response

    def _route(self, method, path, params, ordered, key):
        parts = path.strip("/").split("/")
        if method == "POST":
            if key in self.idempotency:
                saved_params, saved = self.idempotency[key]
                if saved_params != ordered and not self.breaks.get("changed_params_accepted"):
                    return self._error(400, "idempotency_error", "idempotency_key_in_use")
                if self.breaks.get("replay_new_session") and parts[-1] == "sessions":
                    return self._create_session(params)
                return tool.Response(saved.status, saved.body, {**saved.headers, "idempotent-replayed": "true"})
            if parts[-1] == "sessions":
                response = self._create_session(params)
            elif parts[-1] == "expire":
                response = self._expire(parts[-2])
            else:
                response = self._error(404, "invalid_request_error", "resource_missing")
            self.idempotency[key] = (ordered, response)
            return response
        if parts[1] == "prices":
            if self.breaks.get("price_inactive"):
                return self._ok({"id": parts[2], "object": "price", "livemode": False, "active": False,
                                 "recurring": None})
            return self._ok({"id": parts[2], "object": "price", "livemode": self.breaks.get("livemode_all", False),
                             "active": True, "recurring": {"interval": "month"}})
        if parts[1] == "customers":
            return self._ok({"id": parts[2], "object": "customer", "livemode": False})
        if parts[1] == "checkout" and len(parts) == 4:
            found = [s for s in self.sessions if s["id"] == parts[3]]
            return self._ok(found[0]) if found else self._error(404, "invalid_request_error", "resource_missing")
        if parts[1] == "checkout":
            items = [s for s in self.sessions
                     if ("customer" not in params or s.get("customer") == params["customer"])
                     and ("status" not in params or s["status"] == params["status"])
                     and int(params.get("created[gte]", 0)) <= s["created"] <= int(params.get("created[lte]", 1e12))]
            return self._page(items, params)
        if parts[1] == "subscriptions":
            items = [s for s in self.subscriptions if s["customer"] == params["customer"]]
            if params.get("status") != "all" and not self.breaks.get("default_lists_canceled"):
                items = [s for s in items if s["status"] != "canceled"]
            return self._page(items, params)
        if parts[1] == "invoices":
            return self._page([i for i in self.invoices if i["customer"] == params["customer"]
                               or self.breaks.get("foreign_items")], params)
        if parts[1] == "payment_intents":
            return self._page([p for p in self.payment_intents if p["customer"] == params["customer"]], params)
        return self._error(404, "invalid_request_error", "resource_missing")

    def _page(self, items, params):
        limit = int(params["limit"])
        start = 0
        if "starting_after" in params:
            start = [i["id"] for i in items].index(params["starting_after"]) + 1
            if self.breaks.get("skip_on_paging") and limit == 1:
                start += 1
        data = items[start:start + limit]
        has_more = start + limit < len(items)
        if self.breaks.get("more_without_cursor"):
            data, has_more = [], True
        return self._ok({"object": "list", "data": data, "has_more": has_more})

    def _create_session(self, params):
        expires_at = int(params["expires_at"])
        allowed = (self.now + 1800 <= expires_at <= self.now + 86400)
        if self.breaks.get("accept_any_expiry"):
            allowed = True
        if not allowed:
            return self._error(400, "invalid_request_error", "parameter_invalid_integer", "expires_at")
        session = self._obj("cs_test_", object="checkout.session", status="open", expires_at=expires_at,
                            created=self.now, payment_status="unpaid",
                            url="https://checkout.stripe.com/c/pay/cs_test_x",
                            customer=params.get("customer"),
                            metadata={k[9:-1]: v for k, v in params.items() if k.startswith("metadata[")})
        if self.breaks.get("no_expiry_echo"):
            session["expires_at"] = expires_at + 1
        self.sessions.insert(0, session)
        return self._ok(dict(session))

    def _expire(self, session_id):
        found = [s for s in self.sessions if s["id"] == session_id]
        if not found:
            return self._error(404, "invalid_request_error", "resource_missing")
        session = found[0]
        if session["status"] == "open" and not self.breaks.get("expire_does_nothing"):
            session["status"] = "expired"
            return self._ok(dict(session))
        if self.breaks.get("expire_anything"):
            session["status"] = "expired"
            return self._ok(dict(session))
        return self._error(400, "invalid_request_error", "checkout_session_not_open")

    def add_session(self, status, payment_status="unpaid"):
        session = self._obj("cs_test_", object="checkout.session", status=status, expires_at=NOW + 3600,
                            created=NOW - 60, payment_status=payment_status, customer=None, metadata={},
                            url="https://checkout.stripe.com/c/pay/cs_test_y")
        self.sessions.append(session)
        return session["id"]


# --------------------------------------------------------------------------- helpers


@pytest.fixture
def key_file(tmp_path):
    path = tmp_path / "stripe_secret_key"
    path.write_text(KEY + "\n", encoding="ascii")
    os.chmod(path, 0o600)
    return path


def run_tool(tmp_path, fake, key_file, *extra, environ=None, evidence="evidence.json"):
    lines = []
    keys_seen = []

    def factory(key, version):
        keys_seen.append((key, version))
        return fake

    argv = ["--expect-mode", "test", "--i-am-authorized", "--key-file", str(key_file), "--price", PRICE,
            "--customer", CUSTOMER, "--evidence", str(tmp_path / evidence), "--stripe-version", "2026-09-30.endive",
            *extra]
    code = tool.main(argv, environ or {}, transport_factory=factory, clock=lambda: fake.now, say=lines.append)
    path = tmp_path / evidence
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
    return code, lines, data, keys_seen


def probes_of(evidence):
    return {p["probe"]: p for p in evidence["probes"]}


def assert_no_key(lines, evidence_path):
    text = "\n".join(lines)
    assert KEY not in text and "SECRETVALUE" not in text
    if evidence_path.exists():
        content = evidence_path.read_text(encoding="utf-8")
        assert KEY not in content and "SECRETVALUE" not in content and "never recorded" not in content


# --------------------------------------------------------------------------- refusals


def test_dry_run_is_the_default_and_touches_nothing(tmp_path):
    lines = []

    def factory(key, version):
        raise AssertionError("no transport in a dry run")

    code = tool.main(["--expect-mode", "test"], {}, transport_factory=factory, say=lines.append)
    assert code == 0
    assert lines[0].startswith("DRY RUN")
    for name in tool.ALL_PROBES:
        assert any(line.strip().startswith(f"{name}:") for line in lines)
    assert tool.main(["--expect-mode", "test", "--i-am-authorized", "--dry-run", "--key-file", "missing"], {},
                     transport_factory=factory, say=lines.append) == 0
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("argv, environ, code", [
    ([], {}, "expect_mode_test_required"),
    (["--expect-mode", "live", "--i-am-authorized"], {}, "expect_mode_test_required"),
    (["--expect-mode", "test", "--i-am-authorized"], {"CI": "true"}, "ci_environment"),
    (["--expect-mode", "test"], {"GITHUB_ACTIONS": "true"}, "ci_environment"),
    (["--expect-mode", "test", "--only", "P9"], {}, "invalid_probe_selection"),
    (["--expect-mode", "test", "--price", "sk_test_x"], {}, "invalid_price_id"),
    (["--expect-mode", "test", "--p2c-session", "cs_live_abcdef"], {}, "invalid_session_id"),
    (["--expect-mode", "test", "--p2c-session", "cs_test_abcdef"], {}, "p2c_attestation_required"),
    (["--expect-mode", "test", "--bogus"], {}, "invalid_arguments"),
    (["--expect-mode", "test", "--i-am-authorized", "--customer", CUSTOMER], {}, "price_required"),
    (["--expect-mode", "test", "--i-am-authorized", "--price", PRICE], {}, "customer_required"),
    (["--expect-mode", "test", "--i-am-authorized", "--price", PRICE, "--customer", CUSTOMER], {},
     "key_file_required"),
])
def test_refusals_before_any_call(argv, environ, code):
    lines = []

    def factory(key, version):
        raise AssertionError("refused runs build no transport")

    assert tool.main(argv, environ, transport_factory=factory, say=lines.append) == 2
    assert lines == [f"REFUSED: {code}"]


@pytest.mark.parametrize("content, code", [
    ("sk_live_abcdefghijkl1234", "secret_not_test_mode"),
    ("rk_live_abcdefghijkl1234", "secret_not_test_mode"),
    ("pk_test_abcdefghijkl1234", "secret_not_test_mode"),
    ("rk_test_short", "secret_not_test_mode"),
    ("sk_test_short", "secret_not_test_mode"),
    ("", "secret_not_test_mode"),
])
def test_only_a_test_mode_secret_or_restricted_key_is_accepted(tmp_path, content, code):
    path = tmp_path / "key"
    path.write_text(content, encoding="ascii")
    os.chmod(path, 0o600)
    lines = []
    assert tool.main(["--expect-mode", "test", "--i-am-authorized", "--key-file", str(path), "--price", PRICE,
                      "--customer", CUSTOMER, "--evidence", str(tmp_path / "e.json")], {},
                     transport_factory=lambda k, v: pytest.fail("no transport"), say=lines.append) == 2
    assert lines == [f"REFUSED: {code}"]
    assert content[8:] not in "\n".join(lines) or not content


def test_key_comes_from_the_credentials_directory_when_no_file_is_named(tmp_path):
    fake = FakeStripe()
    (tmp_path / "stripe_secret_key").write_text(KEY, encoding="ascii")
    os.chmod(tmp_path / "stripe_secret_key", 0o600)  # as systemd mounts it; the tool refuses a group-readable key
    seen = []
    code = tool.main(["--expect-mode", "test", "--i-am-authorized", "--only", "P6d", "--customer", CUSTOMER,
                      "--evidence", str(tmp_path / "e.json"), "--stripe-version", "v"],
                     {"CREDENTIALS_DIRECTORY": str(tmp_path)},
                     transport_factory=lambda k, v: seen.append(k) or fake, clock=lambda: NOW, say=lambda _: None)
    assert code == 0 and seen == [KEY]


def test_key_file_mode_rule():
    assert tool.key_file_mode_ok(stat.S_IFREG | 0o600)
    assert tool.key_file_mode_ok(stat.S_IFREG | 0o400)
    assert not tool.key_file_mode_ok(stat.S_IFREG | 0o640)
    assert not tool.key_file_mode_ok(stat.S_IFREG | 0o604)
    assert not tool.key_file_mode_ok(stat.S_IFLNK | 0o600)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")
def test_group_readable_key_file_is_refused(tmp_path, key_file):
    os.chmod(key_file, 0o640)
    with pytest.raises(tool.Refused) as refused:
        tool.read_secret_file(str(key_file), tool._KEY_RE)
    assert refused.value.code == "secret_file_mode_too_open"


def test_existing_evidence_file_is_refused(tmp_path, key_file):
    (tmp_path / "evidence.json").write_text("{}", encoding="ascii")
    code, lines, _, seen = run_tool(tmp_path, FakeStripe(), key_file)
    assert code == 2 and lines == ["REFUSED: evidence_exists"] and seen == []


# --------------------------------------------------------------------------- the whole run


def test_full_run_passes_with_manual_steps_pending(tmp_path, key_file):
    fake = FakeStripe()
    code, lines, evidence, seen = run_tool(tmp_path, fake, key_file)
    assert seen == [(KEY, "2026-09-30.endive")]
    results = probes_of(evidence)
    assert {name: r["verdict"] for name, r in results.items()} == {
        **{name: "PASS" for name in tool.ALL_PROBES}, "P2c": "MANUAL_PENDING", "P2d": "MANUAL_PENDING"}
    assert code == 3 and evidence["result"] == "INCOMPLETE"
    assert evidence["schema"] == tool.EVIDENCE_SCHEMA
    assert evidence["tool_sha256"] == tool.tool_sha256() and len(evidence["tool_sha256"]) == 64
    assert evidence["key"] == {"prefix": "sk_test_", "file_mode_checked": os.name == "posix",
                               "fingerprint": tool.key_fingerprint(KEY)}
    assert evidence["test_mode_identified"] is True and KEY not in json.dumps(evidence)
    assert evidence["started_at"] and evidence["finished_at"] and evidence["clock_offset_seconds"] == 0
    assert evidence["abort"] is None
    for result in evidence["probes"]:
        assert set(result) == {"probe", "request", "expected", "observed", "verdict", "reasons"}
    # The P2c/P2d session ids and URLs reach the terminal only.
    assert any(line.startswith("P1c Checkout URL") for line in lines)
    assert "checkout.stripe.com" not in json.dumps(evidence)
    assert "cs_test_0" not in json.dumps(evidence)
    assert_no_key(lines, tmp_path / "evidence.json")
    # Every POST had its own explicit Idempotency-Key, except P3's deliberate replay of P1c's.
    posts = [call for call in fake.calls if call[0] == "POST"]
    keys = [call[3] for call in posts]
    assert all(keys)
    p1c_key = posts[2][3]
    assert keys.count(p1c_key) == 3 and len(set(keys)) == len(keys) - 2
    assert os.name != "posix" or stat.S_IMODE(os.stat(tmp_path / "evidence.json").st_mode) == 0o600


def test_full_run_with_the_manual_follow_ups_passes(tmp_path, key_file):
    fake = FakeStripe()
    expired = fake.add_session("expired")
    complete = fake.add_session("complete", "paid")
    code, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--p2c-session", expired, "--p2c-browser-refused",
                                    "--p2d-session", complete)
    assert code == 0 and evidence["result"] == "PASS"
    results = probes_of(evidence)
    assert results["P2c"]["observed"]["object_status"] == "expired"
    assert results["P2d"]["observed"] == {"before": "complete", "after": "complete",
                                          "expire": {"http_status": 400, "error_type": "invalid_request_error",
                                                     "error_code": "checkout_session_not_open", "error_param": None}}


def test_a_restricted_test_key_runs_with_the_same_identification(tmp_path):
    """rk_test_ is accepted like sk_test_: Stripe's livemode:false answer still identifies it, the evidence names its
    prefix and binds its fingerprint, and the key itself is recorded nowhere."""
    restricted = "rk_test_" + KEY[len("sk_test_"):]
    path = tmp_path / "stripe_secret_key"
    path.write_text(restricted + "\n", encoding="ascii")
    os.chmod(path, 0o600)
    code, lines, evidence, seen = run_tool(tmp_path, FakeStripe(), path)
    assert seen == [(restricted, "2026-09-30.endive")] and code == 3
    assert evidence["key"] == {"prefix": "rk_test_", "file_mode_checked": os.name == "posix",
                               "fingerprint": tool.key_fingerprint(restricted)}
    assert evidence["test_mode_identified"] is True and evidence["abort"] is None
    assert restricted not in json.dumps(evidence) and restricted[8:] not in "\n".join(lines)


def test_only_selects_dependencies(tmp_path, key_file):
    assert tool.select_probes("P2b") == ("P1c", "P2a", "P2b")
    assert tool.select_probes("P5b") == ("P5a", "P5b")
    assert tool.select_probes("P1a,P6c") == ("P1a", "P1c", "P6c")
    code, _, evidence, _ = run_tool(tmp_path, FakeStripe(), key_file, "--only", "P3")
    assert code == 0 and evidence["selected"] == ["P1c", "P3"]


# --------------------------------------------------------------------------- abort rules


def test_livemode_true_in_the_first_answer_aborts_before_anything_else(tmp_path, key_file):
    fake = FakeStripe(livemode_true_at=1)
    code, lines, evidence, _ = run_tool(tmp_path, fake, key_file)
    assert code == 4 and evidence["abort"] == "livemode_not_false" and evidence["result"] == "ABORTED"
    assert evidence["test_mode_identified"] is False         # no test-mode confirmation for that key
    assert len(fake.calls) == 1 and evidence["calls"] == 1
    assert all(p["verdict"] == "NOT_RUN" for p in evidence["probes"])
    assert_no_key(lines, tmp_path / "evidence.json")


@pytest.mark.parametrize("at", [2, 7, 12, 20])
def test_livemode_true_in_any_later_object_aborts_immediately(tmp_path, key_file, at):
    fake = FakeStripe(livemode_true_at=at)
    code, _, evidence, _ = run_tool(tmp_path, fake, key_file)
    assert code == 4 and evidence["abort"] == "livemode_not_false"
    assert len(fake.calls) == at       # nothing after the offending answer
    assert any(p["verdict"] == "NOT_RUN" for p in evidence["probes"])


def test_livemode_true_in_a_list_item_aborts(tmp_path, key_file):
    fake = FakeStripe()
    fake.subscriptions[1]["livemode"] = True
    code, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P5a")
    assert code == 4 and evidence["abort"] == "livemode_not_false"


def test_a_failed_first_answer_aborts(tmp_path, key_file):
    fake = FakeStripe()
    fake._route = lambda *a: FakeStripe._error(401, "invalid_request_error")
    code, _, evidence, _ = run_tool(tmp_path, fake, key_file)
    assert code == 4 and evidence["abort"] == "first_answer_not_identified" and len(fake.calls) == 1


def test_transport_failure_aborts_without_retry(tmp_path, key_file):
    fake = FakeStripe(transport_fails_at=4)
    code, lines, evidence, _ = run_tool(tmp_path, fake, key_file)
    assert code == 4 and evidence["abort"] == "transport_error:ConnectionError" and len(fake.calls) == 4
    assert "boom" not in json.dumps(evidence)


def test_inactive_price_fails_the_preconditions(tmp_path, key_file):
    code, _, evidence, _ = run_tool(tmp_path, FakeStripe(price_inactive=True), key_file)
    assert code == 1 and evidence["abort"] == "precondition_failed"
    assert evidence["preconditions"]["problems"] == ["price_not_an_active_recurring_test_price"]


# --------------------------------------------------------------------------- each probe's fail path


@pytest.mark.parametrize("breaks, probe, reason", [
    ({"accept_any_expiry": True}, "P1a", "http_200"),
    ({"accept_any_expiry": True}, "P1b", "session_created"),
    ({"no_expiry_echo": True}, "P1c", "expires_at_echoed"),
    ({"replay_new_session": True}, "P3", "replay_not_the_same_session"),
    ({"changed_params_accepted": True}, "P3", "changed_parameters_not_refused"),
    ({"expire_does_nothing": True}, "P2a", "not_expired"),
    ({"expire_anything": True}, "P2b", "http_200"),
    ({"default_lists_canceled": True}, "P5a", "default_listing_differs_from_all_minus_canceled"),
    ({"default_lists_canceled": True}, "P6a", "canceled_in_default_listing"),
    ({"skip_on_paging": True}, "P5b", "single_paging_union_differs(missing=3,extra=0)"),
    ({"skip_on_paging": True}, "P6c", "single_paging_union_differs(missing=1,extra=0)"),
    ({"skip_on_paging": True}, "P6d", "single_paging_union_differs(missing=1,extra=0)"),
    ({"foreign_items": True}, "P6c", "item_of_another_customer"),
    ({"more_without_cursor": True}, "P6d", "full_more_without_cursor"),
])
def test_each_mismatch_is_a_blocker(tmp_path, key_file, breaks, probe, reason):
    code, _, evidence, _ = run_tool(tmp_path, FakeStripe(**breaks), key_file, "--only", probe)
    result = probes_of(evidence)[probe]
    assert result["verdict"] == "FAIL" and reason in result["reasons"], result
    assert code == 1 and evidence["result"] == "FAIL"


def test_p1a_needs_its_control(tmp_path, key_file):
    fake = FakeStripe()
    original = fake._create_session

    def no_valid_session(params):
        if params["metadata[kalillac_probe]"] == "P1c":
            return FakeStripe._error(400, "invalid_request_error", "parameter_invalid_integer", "price")
        return original(params)

    fake._create_session = no_valid_session
    code, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P1a")
    results = probes_of(evidence)
    assert results["P1c"]["verdict"] == "FAIL"
    assert results["P1a"]["verdict"] == "FAIL" and "control_P1c_did_not_pass" in results["P1a"]["reasons"]


def test_p1a_refused_for_another_parameter_fails(tmp_path, key_file):
    fake = FakeStripe()
    original = fake._create_session
    fake._create_session = lambda params: (FakeStripe._error(400, "invalid_request_error", None, "line_items")
                                           if params["metadata[kalillac_probe]"] == "P1a" else original(params))
    _, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P1a")
    assert "error_param" in probes_of(evidence)["P1a"]["reasons"]


def test_p5a_needs_every_prescribed_state(tmp_path, key_file):
    fake = FakeStripe()
    fake.subscriptions = [s for s in fake.subscriptions if s["status"] != "paused"]
    _, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P5a")
    result = probes_of(evidence)["P5a"]
    assert result["verdict"] == "FAIL" and result["observed"]["missing_states"] == ["paused"]


def test_p6_needs_two_items_to_exercise_paging(tmp_path, key_file):
    fake = FakeStripe()
    fake.payment_intents = fake.payment_intents[:1]
    _, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P6d")
    assert any(r.startswith("fewer_than_2_items") for r in probes_of(evidence)["P6d"]["reasons"])


def test_p6c_requires_integer_amount_remaining(tmp_path, key_file):
    fake = FakeStripe()
    fake.invoices[1]["amount_remaining"] = None
    _, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P6c")
    assert "amount_remaining_not_integer" in probes_of(evidence)["P6c"]["reasons"]


def test_p6b_lists_created_sessions_and_drops_them_after_expiry(tmp_path, key_file):
    fake = FakeStripe()
    code, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P6b")
    result = probes_of(evidence)["P6b"]
    assert code == 0 and result["observed"]["created_sessions_listed"] == 2
    assert result["observed"]["after_expiry"] == {"problem": None, "listed": 0}
    assert [s["status"] for s in fake.sessions if s.get("customer") == CUSTOMER] == ["expired", "expired"]

    broken = FakeStripe(expire_does_nothing=True)
    _, _, evidence, _ = run_tool(tmp_path, broken, key_file, "--only", "P6b", evidence="e2.json")
    reasons = probes_of(evidence)["P6b"]["reasons"]
    assert "cleanup_expiry_failed" in reasons and "expired_session_still_listed_open" in reasons


def test_p2d_refuses_a_session_that_is_not_complete(tmp_path, key_file):
    fake = FakeStripe()
    open_session = fake.add_session("open")
    _, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P2d", "--p2d-session", open_session)
    result = probes_of(evidence)["P2d"]
    assert result["verdict"] == "FAIL" and result["reasons"] == ["session_not_complete_before_expiry"]
    assert not [c for c in fake.calls if c[1].endswith("/expire")]


def test_p2d_expiring_a_completed_session_fails(tmp_path, key_file):
    fake = FakeStripe(expire_anything=True)
    complete = fake.add_session("complete", "paid")
    _, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P2d", "--p2d-session", complete)
    assert set(probes_of(evidence)["P2d"]["reasons"]) == {"expire_http_200", "no_longer_complete"}


def test_p2c_paid_or_open_session_fails(tmp_path, key_file):
    fake = FakeStripe()
    session = fake.add_session("open")
    _, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P2c", "--p2c-session", session,
                                 "--p2c-browser-refused")
    assert probes_of(evidence)["P2c"]["reasons"] == ["not_expired"]


# --------------------------------------------------------------------------- paging-union logic


def listing(pages, ids):
    return tool.Listing(items=[{"id": i} for i in ids], pages=pages)


ABC = ["a", "b", "c"]


@pytest.mark.parametrize("full, pages, ids, problems", [
    (ABC, [(1, True), (1, True), (1, False)], ABC, []),
    ([], [(0, False)], [], []),
    (ABC, [(1, True), (1, False)], ["a", "b"], ["single_paging_union_differs(missing=1,extra=0)"]),
    (ABC, [(1, True), (1, False)], ["a", "a"], ["single_paging_duplicate_ids",
                                                "single_paging_union_differs(missing=2,extra=0)"]),
    (ABC, [(2, True), (1, False)], ABC, ["single_paging_shape"]),
    (ABC, [(1, True), (1, True), (1, True)], ABC, ["single_paging_shape"]),
    (ABC, [(1, True), (1, True), (1, False)], ["a", "b", "x"], ["single_paging_union_differs(missing=1,extra=1)"]),
])
def test_single_paging_union(full, pages, ids, problems):
    assert tool.single_paging_problems(full, listing(pages, ids)) == problems


def test_single_paging_reports_a_listing_problem():
    broken = tool.Listing(pages=[(0, True)], problem="more_without_cursor")
    assert tool.single_paging_problems(ABC, broken) == ["single_paging_more_without_cursor"]


def test_listing_stops_at_the_a3_page_cap():
    class Endless:
        def request(self, method, path, params, key):
            after = dict(params).get("starting_after", "x0")
            return tool.Response(200, {"object": "list", "has_more": True,
                                       "data": [{"id": after + "1", "livemode": False}]},
                                 {"date": formatdate(NOW, usegmt=True)})

    stripe = tool.GuardedStripe(Endless(), lambda: NOW)
    result = stripe.list_all("/v1/invoices", [("customer", CUSTOMER)], limit=100, max_pages=5)
    assert result.problem == "more_pages_than_allowed" and len(result.pages) == 5 and stripe.calls == 5


def test_guarded_client_refuses_a_post_without_idempotency_key():
    stripe = tool.GuardedStripe(FakeStripe(), lambda: NOW)
    with pytest.raises(AssertionError):
        stripe.call("POST", "/v1/checkout/sessions", [])


def test_clock_offset_comes_from_stripe(tmp_path, key_file):
    fake = FakeStripe()
    code, _, evidence, _ = run_tool(tmp_path, fake, key_file, "--only", "P1c")
    assert evidence["clock_offset_seconds"] == 0
    stripe = tool.GuardedStripe(fake, lambda: NOW - 90)
    stripe.call("GET", f"/v1/prices/{PRICE}")
    assert stripe.clock_offset == 90 and stripe.now() == NOW


def test_urllib_transport_never_shows_the_key():
    transport = tool.UrllibTransport(KEY, "2026-09-30.endive")
    assert KEY not in repr(transport)
