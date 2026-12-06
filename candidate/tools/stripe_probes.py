"""Stripe TEST-mode probes P1, P2, P3, P5 and the A3 customer listings (P6), for a separately authorized run.

The probes and their expected answers are prescribed in ci/commercial/stripe_probes.md; this tool runs them and
records the answers. Nothing in the repository runs it automatically and it is never run in CI.

Refuses (exit 2), before any Stripe call, unless all of these hold:
  * --expect-mode test is given;
  * no CI marker is set (CI, GITHUB_ACTIONS, BUILDKITE, GITLAB_CI, JENKINS_URL);
  * --i-am-authorized is given (without it the run is a dry run: the plan is printed, nothing is read or sent);
  * the secret key is read from a file (--key-file, else $CREDENTIALS_DIRECTORY/stripe_secret_key): a regular
    file, not a symbolic link, with no group or other permission bits (POSIX), whose content is a test-mode
    secret key (sk_test_...) or a test-mode restricted key (rk_test_..., with the permissions listed in
    ci/commercial/stripe_probes.md). The key is never taken from argv or the environment and never printed or
    recorded;
  * --evidence names a file that does not exist yet, in an existing directory;
  * --price (price_...) for P1/P2/P3/P6b and --customer (cus_..., operator-prepared, see the md) for P5/P6.

Positive test-mode identification: the first call reads the Price (or the Customer) and must answer 2xx with
`livemode: false`. From then on every returned object (each item of a list) must carry `livemode: false`; any
other answer aborts the run at once: no further call is made.

Nothing is retried and nothing is worked around: a transport failure aborts; any answer that differs from the
expected one is a FAIL and a blocker. Every POST carries an explicit Idempotency-Key. Each is fresh, except P3's
replay, which reuses P1c's key on purpose, and the second expire of P2b uses a NEW key (the same key would only
replay P2a's saved answer).

The evidence JSON records, per probe, the expected and the observed answer and PASS/FAIL: HTTP status, error
type/code/param, object id prefixes (cs_test_, sub_, ...), object statuses, counts and paging shape. Never the
key, never a full response body, never an email or an amount. Session ids and the P2c/P2d Checkout URLs are
printed to the terminal only, for the operator's browser steps.

Usage (from candidate/; see docs/STRIPE_TEST_MODE_SETUP.md section 4):
    python tools/stripe_probes.py --expect-mode test                        # dry run: the plan
    python tools/stripe_probes.py --expect-mode test --i-am-authorized --key-file <0600 file> \\
        --price price_... --customer cus_... --evidence <new file> [--only P1a,P3,...] \\
        [--p2c-session cs_test_... --p2c-browser-refused] [--p2d-session cs_test_...]

Exit codes: 0 every selected probe passed; 1 a probe failed (blocker); 2 refused (nothing sent);
3 every automatic probe passed but a manual step (P2c, P2d) is still pending; 4 aborted (livemode not false,
an unidentified first answer, or a transport failure).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.parse import urlencode

CI_MARKERS = ("CI", "GITHUB_ACTIONS", "BUILDKITE", "GITLAB_CI", "JENKINS_URL")
API_BASE = "https://api.stripe.com"
EVIDENCE_SCHEMA = "kalillac-stripe-probes v1"
DEFAULT_SUCCESS_URL = "https://example.com/kalillac-probe/success"
DEFAULT_CANCEL_URL = "https://example.com/kalillac-probe/cancel"
KEY_FILE_CREDENTIAL = "stripe_secret_key"
MAX_SECRET_FILE_BYTES = 4096

A3_PAGE_LIMIT = 100          # the gateway's page size
A3_MAX_PAGES = 5             # docs/COMMERCIAL_BILLING.md A3: each listing at most 5 pages of 100
SINGLE_PAGE_CAP = A3_PAGE_LIMIT * A3_MAX_PAGES + 1   # limit=1 paging: more pages than A3 could ever read fails
LISTING_WINDOW_SECONDS = 600  # P1a/P1b: the creation window searched for a session that must not exist
P5_STATES = ("active", "trialing", "past_due", "incomplete", "paused", "canceled")

ALL_PROBES = ("P1a", "P1b", "P1c", "P3", "P2a", "P2b", "P2c", "P2d", "P5a", "P5b", "P6a", "P6b", "P6c", "P6d")
NEEDS_PRICE = frozenset({"P1a", "P1b", "P1c", "P3", "P2a", "P2b", "P2d", "P6b"})
NEEDS_CUSTOMER = frozenset({"P5a", "P5b", "P6a", "P6b", "P6c", "P6d"})
DEPENDS = {"P1a": ("P1c",), "P1b": ("P1c",), "P3": ("P1c",), "P2a": ("P1c",), "P2b": ("P1c", "P2a"),
           "P5b": ("P5a",)}

PLAN = {
    "P1a": ("POST /v1/checkout/sessions mode=subscription, the test price, expires_at=T+29*60",
            "400 invalid_request_error (param expires_at when named); no session with this run's P1a metadata "
            "in a listing of the creation window"),
    "P1b": ("the same with expires_at=T+24*3600+60", "400 invalid_request_error; no session created"),
    "P1c": ("the same with expires_at=T+4*3600 (Idempotency-Key K)", "200, status=open, expires_at echoed"),
    "P3": ("P1c's request again with key K and identical parameters; then key K with expires_at+60",
           "the replay returns P1c's session id; the changed one 400 idempotency_error"),
    "P2a": ("POST /v1/checkout/sessions/{P1c}/expire", "200, status=expired"),
    "P2b": ("the same expire again, with a NEW Idempotency-Key", "400"),
    "P2c": ("manual: open P1c's URL after P2a, pay with 4242 4242 4242 4242; then rerun with "
            "--only P2c --p2c-session <id> --p2c-browser-refused",
            "Stripe refuses payment; GET the session: status=expired, payment_status not paid"),
    "P2d": ("create a fresh session (printed URL), complete it in a browser with 4242...; rerun with "
            "--only P2d --p2d-session <id>: GET, expire, GET",
            "GET status=complete; expire 400; GET still complete"),
    "P5a": ("GET /v1/subscriptions?customer=C&status=all and ?customer=C (no status), limit=100, all pages",
            "the prepared customer has active, trialing, past_due, incomplete, paused and canceled; the default "
            "listing is every subscription except the canceled ones"),
    "P5b": ("GET /v1/subscriptions?customer=C&limit=1, following starting_after until has_more=false",
            "the union equals P5a's default listing"),
    "P6a": ("A3 subscriptions: GET /v1/subscriptions?customer=C (no status), limit=100 (<=5 pages), and limit=1 "
            "paging", "every item C's and not canceled; >=2 items; has_more followed; limit=1 union = full"),
    "P6b": ("A3 open Checkout Sessions: create 2 sessions for C; GET /v1/checkout/sessions?customer=C&status=open "
            "limit=100 and limit=1; expire both; list again",
            "both listed, every item C's and open; union = full; after expiry neither is listed"),
    "P6c": ("A3 invoices: GET /v1/invoices?customer=C (every status), limit=100 (<=5 pages) and limit=1",
            "every item C's with a status and an integer amount_remaining; >=2 items; union = full"),
    "P6d": ("A3 PaymentIntents: GET /v1/payment_intents?customer=C, limit=100 (<=5 pages) and limit=1",
            "every item C's with a status; >=2 items; union = full"),
}

# A test-mode secret or restricted key: either prefix pins test mode before any call, and Stripe's own livemode:false
# answer still has to identify it. A restricted key lacking a permission fails closed: its 403 matches no expected
# answer (the first call's aborts the run), so it can never produce a PASS.
_KEY_RE = re.compile(r"(?:sk|rk)_test_[0-9A-Za-z]{8,}")
# A one-way fingerprint of the key, recorded with Stripe's test-mode identification so that the release tooling
# (deploy/release/credential_probe.py stripe-process --confirmation) can bind that confirmation to the exact key a
# staging service is handed. The same domain and hash there; never the key itself.
_FINGERPRINT_DOMAIN = b"kalillac-stripe-key-fingerprint-v1\0"


def key_fingerprint(key: str) -> str:
    return hashlib.sha256(_FINGERPRINT_DOMAIN + key.encode("utf-8")).hexdigest()
_PRICE_RE = re.compile(r"price_[0-9A-Za-z]{4,}")
_CUSTOMER_RE = re.compile(r"cus_[0-9A-Za-z]{4,}")
_SESSION_RE = re.compile(r"cs_test_[0-9A-Za-z]{4,}")
_SAFE_TOKEN = re.compile(r"[A-Za-z0-9_.\[\]-]{1,80}")
_PREFIX_RE = re.compile(r"([a-z]+_(?:test_|live_)?)")


# --------------------------------------------------------------------------- transport


@dataclass(frozen=True)
class Response:
    status: int
    body: Any                         # parsed JSON, or None
    headers: Mapping[str, str] = field(default_factory=dict)   # lower-case names


class Transport(Protocol):
    def request(self, method: str, path: str, params: Sequence[tuple[str, str]],
                idempotency_key: str | None) -> Response: ...


class TransportError(Exception):
    pass


class UrllibTransport:
    """Raw HTTPS to api.stripe.com: no retry, no redirect, the SDK's pinned API version. Holds the key; its repr
    never shows it."""

    def __init__(self, secret_key: str, api_version: str, timeout: float = 30.0) -> None:
        import urllib.request
        self._key = secret_key
        self._api_version = api_version
        self._timeout = timeout

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *args, **kwargs):
                return None

        self._opener = urllib.request.build_opener(_NoRedirect())

    def __repr__(self) -> str:
        return "UrllibTransport()"

    def request(self, method, path, params, idempotency_key):
        import urllib.error
        import urllib.request
        encoded = urlencode(list(params))
        url = API_BASE + path + (f"?{encoded}" if method == "GET" and encoded else "")
        data = encoded.encode("ascii") if method == "POST" else None
        headers = {"Authorization": f"Bearer {self._key}", "Stripe-Version": self._api_version,
                   "User-Agent": "kalillac-stripe-probes/1", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with self._opener.open(request, timeout=self._timeout) as answer:
                status, raw, got = answer.status, answer.read(4 * 1024 * 1024), answer.headers
        except urllib.error.HTTPError as error:
            status, raw, got = error.code, error.read(4 * 1024 * 1024), error.headers
        except Exception as error:    # the class name only: a message could carry a URL
            raise TransportError(type(error).__name__) from None
        try:
            body = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            body = None
        keep = {name: got.get(name) for name in ("date", "idempotent-replayed") if got.get(name) is not None}
        return Response(status, body, keep)


def default_api_version() -> str | None:
    """The API version the gateway's SDK sends, so the probes see what the gateway sees."""
    try:
        import stripe
    except ImportError:
        return None
    return getattr(stripe, "api_version", None)


# --------------------------------------------------------------------------- refusals and arguments


class Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Abort(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("invalid_arguments")      # argparse's own message can echo what was typed


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="stripe_probes.py", allow_abbrev=False, add_help=False)
    parser.add_argument("--expect-mode")
    parser.add_argument("--i-am-authorized", action="store_true", dest="authorized")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--key-file")
    parser.add_argument("--evidence")
    parser.add_argument("--price")
    parser.add_argument("--customer")
    parser.add_argument("--only")
    parser.add_argument("--p2c-session")
    parser.add_argument("--p2c-browser-refused", action="store_true")
    parser.add_argument("--p2d-session")
    parser.add_argument("--success-url", default=DEFAULT_SUCCESS_URL)
    parser.add_argument("--cancel-url", default=DEFAULT_CANCEL_URL)
    parser.add_argument("--stripe-version")
    return parser


def select_probes(only: str | None) -> tuple[str, ...]:
    if only is None:
        return ALL_PROBES
    wanted = {name.strip() for name in only.split(",") if name.strip()}
    if not wanted or not wanted <= set(ALL_PROBES):
        raise Refused("invalid_probe_selection")
    pending = list(wanted)
    while pending:
        for dependency in DEPENDS.get(pending.pop(), ()):
            if dependency not in wanted:
                wanted.add(dependency)
                pending.append(dependency)
    return tuple(name for name in ALL_PROBES if name in wanted)


def validate_arguments(args, environ: Mapping[str, str], *, dry_run: bool) -> tuple[str, ...]:
    if any(environ.get(name, "").strip() for name in CI_MARKERS):
        raise Refused("ci_environment")
    if args.expect_mode != "test":
        raise Refused("expect_mode_test_required")
    selected = select_probes(args.only)
    if args.price is not None and not _PRICE_RE.fullmatch(args.price):
        raise Refused("invalid_price_id")
    if args.customer is not None and not _CUSTOMER_RE.fullmatch(args.customer):
        raise Refused("invalid_customer_id")
    if not dry_run and NEEDS_PRICE & set(selected) and args.price is None:
        raise Refused("price_required")
    if not dry_run and NEEDS_CUSTOMER & set(selected) and args.customer is None:
        raise Refused("customer_required")
    for value in (args.p2c_session, args.p2d_session):
        if value is not None and not _SESSION_RE.fullmatch(value):
            raise Refused("invalid_session_id")
    if args.p2c_session is not None and not args.p2c_browser_refused:
        raise Refused("p2c_attestation_required")
    for url in (args.success_url, args.cancel_url):
        if not url.startswith("https://"):
            raise Refused("invalid_return_url")
    return selected


def key_file_mode_ok(st_mode: int) -> bool:
    """A regular file with no group or other permission bits (0600, 0400)."""
    return stat.S_ISREG(st_mode) and not (st_mode & 0o077)


def read_secret_file(path: str, pattern: re.Pattern, *, posix: bool | None = None,
                     mismatch: str = "secret_not_test_mode") -> tuple[str, bool]:
    """(secret, mode_checked). Refuses a missing, linked, non-regular or group/other-accessible file and any
    content not matching pattern. Messages never carry the content."""
    posix = (os.name == "posix") if posix is None else posix
    try:
        info = os.lstat(path)
    except OSError:
        raise Refused("secret_file_unreadable") from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise Refused("secret_file_not_regular")
    if posix and not key_file_mode_ok(info.st_mode):
        raise Refused("secret_file_mode_too_open")
    try:
        with open(path, "rb") as handle:
            raw = handle.read(MAX_SECRET_FILE_BYTES + 1)
    except OSError:
        raise Refused("secret_file_unreadable") from None
    if len(raw) > MAX_SECRET_FILE_BYTES:
        raise Refused("secret_file_malformed")
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise Refused("secret_file_malformed") from None
    if not pattern.fullmatch(value):
        raise Refused(mismatch)
    return value, posix


def check_evidence_path(path: str | None) -> Path:
    if not path:
        raise Refused("evidence_required")
    target = Path(path)
    if os.path.lexists(target):
        raise Refused("evidence_exists")
    if not target.parent.is_dir():
        raise Refused("evidence_directory_missing")
    return target


def write_evidence(target: Path, evidence: dict) -> None:
    data = (json.dumps(evidence, indent=2, sort_keys=True) + "\n").encode("utf-8")
    descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())


def tool_sha256() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


# --------------------------------------------------------------------------- recording helpers


def id_prefix(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    match = _PREFIX_RE.match(value)
    return match.group(1) if match else "unrecognized"


def _safe(value: Any) -> str | None:
    if isinstance(value, str) and _SAFE_TOKEN.fullmatch(value):
        return value
    return None if value is None else "unrecordable"


def error_of(response: Response) -> dict:
    observed = {"http_status": response.status}
    error = response.body.get("error") if isinstance(response.body, dict) else None
    if isinstance(error, dict):
        observed.update(error_type=_safe(error.get("type")), error_code=_safe(error.get("code")),
                        error_param=_safe(error.get("param")))
    return observed


def object_of(response: Response) -> dict:
    observed = {"http_status": response.status}
    if isinstance(response.body, dict) and 200 <= response.status < 300:
        observed.update(id_prefix=id_prefix(response.body.get("id")), object_status=_safe(response.body.get("status")))
    else:
        observed.update(error_of(response))
    return observed


def customer_of(item: Mapping) -> Any:
    value = item.get("customer")
    return value.get("id") if isinstance(value, dict) else value


def status_counts(items: Sequence[Mapping]) -> dict:
    counts: dict[str, int] = {}
    for item in items:
        key = _safe(item.get("status")) or "missing"
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


@dataclass
class Listing:
    items: list = field(default_factory=list)
    pages: list = field(default_factory=list)       # [items on the page, has_more]
    problem: str | None = None
    error: dict | None = None

    @property
    def ids(self) -> list[str]:
        return [item["id"] for item in self.items]

    def summary(self) -> dict:
        return {"count": len(self.items), "pages": [list(page) for page in self.pages],
                "final_has_more": self.pages[-1][1] if self.pages else None,
                "statuses": status_counts(self.items),
                "id_prefixes": sorted({id_prefix(i) for i in self.ids}),
                "problem": self.problem, **({"error": self.error} if self.error else {})}


def single_paging_problems(full_ids: Sequence[str], single: Listing) -> list[str]:
    """P5b and the P6 limit=1 checks: the limit=1 pages followed through starting_after must each hold one item
    with has_more=true, end on has_more=false, repeat nothing, and together equal the full listing."""
    problems = []
    if single.problem:
        problems.append(f"single_paging_{single.problem}")
        return problems
    for index, (count, has_more) in enumerate(single.pages):
        last = index == len(single.pages) - 1
        if not last and (count != 1 or has_more is not True):
            problems.append("single_paging_shape")
            break
        if last and (count > 1 or has_more is not False):
            problems.append("single_paging_shape")
    ids = single.ids
    if len(ids) != len(set(ids)):
        problems.append("single_paging_duplicate_ids")
    if set(ids) != set(full_ids):
        problems.append(f"single_paging_union_differs(missing={len(set(full_ids) - set(ids))},"
                        f"extra={len(set(ids) - set(full_ids))})")
    return problems


# --------------------------------------------------------------------------- the guarded Stripe client


class GuardedStripe:
    """Every call goes through here: abort on a transport failure, on a first answer that does not identify test
    mode, and on any returned object whose livemode is not False. After an abort no call is ever sent."""

    def __init__(self, transport: Transport, clock: Callable[[], float]) -> None:
        self._transport = transport
        self._clock = clock
        self.calls = 0
        self.aborted: str | None = None
        self.clock_offset: int | None = None
        self.identified = False     # Stripe's first answer was 2xx and livemode:false (the key is a test-mode key)

    def now(self) -> int:
        return int(self._clock() + (self.clock_offset or 0))

    def call(self, method: str, path: str, params: Sequence[tuple[str, str]] = (), *,
             idempotency_key: str | None = None) -> Response:
        if self.aborted:
            raise Abort(self.aborted)
        if method == "POST" and not idempotency_key:
            raise AssertionError("every POST carries an explicit Idempotency-Key")
        try:
            response = self._transport.request(method, path, list(params), idempotency_key)
        except Exception as error:
            self._abort(f"transport_error:{type(error).__name__}")
        first = self.calls == 0
        self.calls += 1
        if first:
            if not (200 <= response.status < 300):
                self._abort("first_answer_not_identified")
            self._learn_clock(response)
        if 200 <= response.status < 300 and not self._all_test_mode(response.body):
            self._abort("livemode_not_false")
        if first:
            self.identified = True
        return response

    def _abort(self, reason: str):
        self.aborted = reason
        raise Abort(reason)

    @staticmethod
    def _all_test_mode(body: Any) -> bool:
        if not isinstance(body, dict):
            return False
        if body.get("object") == "list":
            data = body.get("data")
            return isinstance(data, list) and all(isinstance(i, dict) and i.get("livemode") is False for i in data)
        return body.get("livemode") is False

    def _learn_clock(self, response: Response) -> None:
        stamp = response.headers.get("date")
        try:
            server = parsedate_to_datetime(stamp).timestamp() if stamp else None
        except (TypeError, ValueError):
            server = None
        self.clock_offset = int(round(server - self._clock())) if server is not None else 0

    def list_all(self, path: str, params: Sequence[tuple[str, str]], *, limit: int, max_pages: int) -> Listing:
        listing = Listing()
        after = None
        while True:
            query = list(params) + [("limit", str(limit))] + ([("starting_after", after)] if after else [])
            response = self.call("GET", path, query)
            if response.status != 200:
                listing.problem, listing.error = f"http_{response.status}", error_of(response)
                return listing
            data, has_more = response.body.get("data"), response.body.get("has_more")
            if not isinstance(data, list) or not isinstance(has_more, bool):
                listing.problem = "malformed_page"
                return listing
            if any(not isinstance(item.get("id"), str) for item in data):
                listing.problem = "malformed_item"
                return listing
            listing.pages.append((len(data), has_more))
            listing.items.extend(data)
            if not has_more:
                return listing
            if not data:
                listing.problem = "more_without_cursor"
                return listing
            if len(listing.pages) >= max_pages:
                listing.problem = "more_pages_than_allowed"
                return listing
            after = data[-1]["id"]


# --------------------------------------------------------------------------- probes


@dataclass
class ProbeResult:
    probe: str
    expected: dict
    observed: dict = field(default_factory=dict)
    verdict: str = "NOT_RUN"           # PASS, FAIL, MANUAL_PENDING, NOT_RUN
    reasons: list = field(default_factory=list)

    def decide(self, reasons: list[str]) -> "ProbeResult":
        self.reasons = list(reasons)
        self.verdict = "FAIL" if reasons else "PASS"
        return self

    def as_dict(self) -> dict:
        return {"probe": self.probe, "request": PLAN[self.probe][0], "expected": self.expected,
                "observed": self.observed, "verdict": self.verdict, "reasons": self.reasons}


class Probes:
    def __init__(self, stripe: GuardedStripe, *, price: str | None, customer: str | None, success_url: str,
                 cancel_url: str, nonce: str, say: Callable[[str], None]) -> None:
        self.stripe = stripe
        self.price = price
        self.customer = customer
        self.success_url = success_url
        self.cancel_url = cancel_url
        self.nonce = nonce
        self.say = say
        self.results: dict[str, ProbeResult] = {}
        self.p1c_session: dict | None = None   # id, url, params, key, expires_at
        self.p5_default: Listing | None = None

    # -- helpers

    def key(self, label: str) -> str:
        return f"kalillac-probe-{self.nonce}-{label}-{secrets.token_hex(4)}"

    def checkout_params(self, probe: str, expires_at: int, *, customer: str | None = None) -> list[tuple[str, str]]:
        params = [("mode", "subscription"), ("line_items[0][price]", self.price), ("line_items[0][quantity]", "1"),
                  ("success_url", self.success_url), ("cancel_url", self.cancel_url),
                  ("expires_at", str(expires_at)), ("metadata[kalillac_probe]", probe),
                  ("metadata[kalillac_probe_run]", self.nonce)]
        if customer:
            params.append(("customer", customer))
        return params

    def result(self, probe: str, expected: dict) -> ProbeResult:
        self.results[probe] = ProbeResult(probe, expected)
        return self.results[probe]

    def _ours(self, item: Mapping, probe: str) -> bool:
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        return metadata.get("kalillac_probe") == probe and metadata.get("kalillac_probe_run") == self.nonce

    # -- preconditions: the first call identifies test mode

    def preconditions(self, needs_price: bool, needs_customer: bool) -> dict:
        observed = {}
        if needs_price:
            price = self.stripe.call("GET", f"/v1/prices/{self.price}")
            body = price.body if isinstance(price.body, dict) else {}
            observed["price"] = {**object_of(price), "active": body.get("active") is True,
                                 "recurring": isinstance(body.get("recurring"), dict)}
        if needs_customer:
            customer = self.stripe.call("GET", f"/v1/customers/{self.customer}")
            body = customer.body if isinstance(customer.body, dict) else {}
            observed["customer"] = {**object_of(customer), "deleted": body.get("deleted") is True}
        return observed

    def precondition_problems(self, observed: dict) -> list[str]:
        problems = []
        price = observed.get("price")
        if price and not (price["http_status"] == 200 and price["active"] and price["recurring"]):
            problems.append("price_not_an_active_recurring_test_price")
        customer = observed.get("customer")
        if customer and not (customer["http_status"] == 200 and not customer["deleted"]):
            problems.append("customer_not_found")
        return problems

    # -- P1

    def _refused_create(self, probe: str, offset: int) -> None:
        result = self.result(probe, {"http_status": 400, "error_type": "invalid_request_error",
                                     "error_param": "expires_at or absent", "sessions_created_in_window": 0})
        start = self.stripe.now()
        expires_at = start + offset
        response = self.stripe.call("POST", "/v1/checkout/sessions", self.checkout_params(probe, expires_at),
                                    idempotency_key=self.key(probe))
        result.observed = {**error_of(response), "expires_at_offset_seconds": offset}
        reasons = []
        if response.status != 400:
            reasons.append(f"http_{response.status}")
        if result.observed.get("error_type") != "invalid_request_error":
            reasons.append("error_type")
        if result.observed.get("error_param") not in (None, "expires_at"):
            reasons.append("error_param")
        window = self.stripe.list_all("/v1/checkout/sessions",
                                      [("created[gte]", str(start - LISTING_WINDOW_SECONDS)),
                                       ("created[lte]", str(start + LISTING_WINDOW_SECONDS))],
                                      limit=A3_PAGE_LIMIT, max_pages=A3_MAX_PAGES)
        created = sum(1 for item in window.items if self._ours(item, probe))
        result.observed["window_listing"] = {"problem": window.problem, "pages": len(window.pages)}
        result.observed["sessions_created_in_window"] = created
        if window.problem:
            reasons.append(f"window_listing_{window.problem}")
        if created:
            reasons.append("session_created")
        result.decide(reasons)

    def p1a(self) -> None:
        self._refused_create("P1a", 29 * 60)

    def p1b(self) -> None:
        self._refused_create("P1b", 24 * 3600 + 60)

    def p1c(self) -> None:
        result = self.result("P1c", {"http_status": 200, "object_status": "open", "id_prefix": "cs_test_",
                                     "expires_at_echoed": True})
        expires_at = self.stripe.now() + 4 * 3600
        params = self.checkout_params("P1c", expires_at)
        key = self.key("P1c")
        response = self.stripe.call("POST", "/v1/checkout/sessions", params, idempotency_key=key)
        result.observed = object_of(response)
        body = response.body if isinstance(response.body, dict) else {}
        result.observed["expires_at_echoed"] = body.get("expires_at") == expires_at
        reasons = []
        if response.status != 200:
            reasons.append(f"http_{response.status}")
        for name in ("object_status", "id_prefix", "expires_at_echoed"):
            if result.observed.get(name) != result.expected[name]:
                reasons.append(name)
        if response.status == 200 and isinstance(body.get("id"), str):
            self.p1c_session = {"id": body["id"], "url": body.get("url"), "params": params, "key": key,
                        "expires_at": expires_at}
            self.say(f"P1c session (for P2c): {body['id']}")
            if isinstance(body.get("url"), str):
                self.say(f"P1c Checkout URL (P2c, after P2a; test mode, not recorded): {body['url']}")
        result.decide(reasons)

    def controls_p1(self) -> None:
        """P1a/P1b's 400 counts only if the identical request with an allowed expires_at succeeded (P1c)."""
        control = self.results.get("P1c")
        for probe in ("P1a", "P1b"):
            result = self.results.get(probe)
            if result and result.verdict == "PASS" and (control is None or control.verdict != "PASS"):
                result.decide(result.reasons + ["control_P1c_did_not_pass"])

    # -- P3

    def p3(self) -> None:
        result = self.result("P3", {"replay": {"http_status": 200, "same_session_id": True},
                                    "changed": {"http_status": 400, "error_type": "idempotency_error"}})
        if self.p1c_session is None:
            result.decide(["P1c_unavailable"])
            return
        replay = self.stripe.call("POST", "/v1/checkout/sessions", self.p1c_session["params"],
                                  idempotency_key=self.p1c_session["key"])
        body = replay.body if isinstance(replay.body, dict) else {}
        changed_params = [(name, str(self.p1c_session["expires_at"] + 60) if name == "expires_at" else value)
                          for name, value in self.p1c_session["params"]]
        changed = self.stripe.call("POST", "/v1/checkout/sessions", changed_params,
                                   idempotency_key=self.p1c_session["key"])
        result.observed = {
            "replay": {**object_of(replay), "same_session_id": body.get("id") == self.p1c_session["id"],
                       "idempotent_replayed_header": replay.headers.get("idempotent-replayed")},
            "changed": error_of(changed),
        }
        reasons = []
        if replay.status != 200 or not result.observed["replay"]["same_session_id"]:
            reasons.append("replay_not_the_same_session")
        if changed.status != 400 or result.observed["changed"].get("error_type") != "idempotency_error":
            reasons.append("changed_parameters_not_refused")
        result.decide(reasons)

    # -- P2

    def _expire(self, session_id: str, label: str) -> Response:
        return self.stripe.call("POST", f"/v1/checkout/sessions/{session_id}/expire", (),
                                idempotency_key=self.key(label))

    def p2a(self) -> None:
        result = self.result("P2a", {"http_status": 200, "object_status": "expired"})
        if self.p1c_session is None:
            result.decide(["P1c_unavailable"])
            return
        response = self._expire(self.p1c_session["id"], "P2a")
        result.observed = object_of(response)
        result.decide([] if (response.status, result.observed.get("object_status")) == (200, "expired")
                      else ["not_expired"])

    def p2b(self) -> None:
        result = self.result("P2b", {"http_status": 400, "idempotency_key": "new (not P2a's)"})
        if self.p1c_session is None:
            result.decide(["P1c_unavailable"])
            return
        response = self._expire(self.p1c_session["id"], "P2b")
        result.observed = {**error_of(response), "idempotency_key": "new (not P2a's)"}
        result.decide([] if response.status == 400 else [f"http_{response.status}"])

    def p2c(self, session_id: str | None) -> None:
        result = self.result("P2c", {"browser": "Stripe refuses payment (operator attests)",
                                     "http_status": 200, "object_status": "expired", "payment_status": "not paid"})
        if session_id is None:
            result.verdict = "MANUAL_PENDING"
            result.reasons = ["manual browser step: open the P1c Checkout URL after P2a, try 4242 4242 4242 4242; "
                              "then rerun --only P2c --p2c-session <P1c id> --p2c-browser-refused"]
            return
        response = self.stripe.call("GET", f"/v1/checkout/sessions/{session_id}")
        body = response.body if isinstance(response.body, dict) else {}
        result.observed = {**object_of(response), "payment_status": _safe(body.get("payment_status")),
                           "browser": "operator attested: Stripe refused payment"}
        reasons = []
        if response.status != 200 or result.observed.get("object_status") != "expired":
            reasons.append("not_expired")
        if body.get("payment_status") == "paid":
            reasons.append("paid")
        result.decide(reasons)

    def p2d(self, session_id: str | None) -> None:
        result = self.result("P2d", {"before": "complete", "expire": {"http_status": 400}, "after": "complete"})
        if session_id is None:
            response = self.stripe.call("POST", "/v1/checkout/sessions",
                                        self.checkout_params("P2d", self.stripe.now() + 4 * 3600),
                                        idempotency_key=self.key("P2d"))
            body = response.body if isinstance(response.body, dict) else {}
            result.observed = {"prepared": object_of(response)}
            if response.status != 200 or body.get("status") != "open":
                result.decide(["fresh_session_not_created"])
                return
            self.say(f"P2d session to complete: {body.get('id')}")
            if isinstance(body.get("url"), str):
                self.say(f"P2d Checkout URL (pay with 4242 4242 4242 4242; test mode, not recorded): {body['url']}")
            result.verdict = "MANUAL_PENDING"
            result.reasons = ["complete the printed session in a browser, then rerun --only P2d --p2d-session <id>"]
            return
        before = self.stripe.call("GET", f"/v1/checkout/sessions/{session_id}")
        if before.status != 200 or object_of(before).get("object_status") != "complete":
            result.observed = {"before": object_of(before)}
            result.decide(["session_not_complete_before_expiry"])
            return
        expire = self._expire(session_id, "P2d")
        after = self.stripe.call("GET", f"/v1/checkout/sessions/{session_id}")
        result.observed = {"before": object_of(before)["object_status"], "expire": error_of(expire),
                           "after": object_of(after).get("object_status")}
        reasons = []
        if expire.status != 400:
            reasons.append(f"expire_http_{expire.status}")
        if after.status != 200 or result.observed["after"] != "complete":
            reasons.append("no_longer_complete")
        result.decide(reasons)

    # -- P5

    def p5a(self) -> None:
        result = self.result("P5a", {"states_present": list(P5_STATES),
                                     "default_listing": "status=all minus canceled, same customer"})
        params = [("customer", self.customer)]
        everything = self.stripe.list_all("/v1/subscriptions", params + [("status", "all")],
                                          limit=A3_PAGE_LIMIT, max_pages=A3_MAX_PAGES)
        default = self.stripe.list_all("/v1/subscriptions", params, limit=A3_PAGE_LIMIT, max_pages=A3_MAX_PAGES)
        self.p5_default = default
        expected_ids = {item["id"] for item in everything.items if item.get("status") != "canceled"}
        missing_states = [state for state in P5_STATES if state not in {i.get("status") for i in everything.items}]
        result.observed = {"status_all": everything.summary(), "default": default.summary(),
                           "missing_states": missing_states,
                           "default_missing": len(expected_ids - set(default.ids)),
                           "default_extra": len(set(default.ids) - expected_ids)}
        reasons = []
        for name, listing in (("status_all", everything), ("default", default)):
            if listing.problem:
                reasons.append(f"{name}_{listing.problem}")
        if missing_states:
            reasons.append("customer_not_prepared_with_every_state")
        if set(default.ids) != expected_ids:
            reasons.append("default_listing_differs_from_all_minus_canceled")
        if any(customer_of(item) != self.customer for item in everything.items + default.items):
            reasons.append("item_of_another_customer")
        result.decide(reasons)

    def p5b(self) -> None:
        result = self.result("P5b", {"union_equals_P5a_default": True, "pages": "1 item, has_more=true ... last "
                                     "has_more=false"})
        if self.p5_default is None or self.p5_default.problem:
            result.decide(["P5a_listing_unavailable"])
            return
        single = self.stripe.list_all("/v1/subscriptions", [("customer", self.customer)], limit=1,
                                      max_pages=SINGLE_PAGE_CAP)
        result.observed = {"single": single.summary(), "full_count": len(self.p5_default.ids)}
        result.decide(single_paging_problems(self.p5_default.ids, single))

    # -- P6: the A3 customer listings

    def _a3_listing(self, probe: str, path: str, extra: Sequence[tuple[str, str]],
                    item_problem: Callable[[Mapping], str | None], expected: dict) -> tuple[ProbeResult, Listing]:
        result = self.result(probe, {"page_limit": A3_PAGE_LIMIT, "max_pages": A3_MAX_PAGES, "min_items": 2,
                                     "every_item_of_customer": True, "has_more": "followed to false",
                                     "limit_1_union_equals_full": True, **expected})
        params = [("customer", self.customer), *extra]
        full = self.stripe.list_all(path, params, limit=A3_PAGE_LIMIT, max_pages=A3_MAX_PAGES)
        reasons = []
        if full.problem:
            reasons.append(f"full_{full.problem}")
        single = self.stripe.list_all(path, params, limit=1, max_pages=SINGLE_PAGE_CAP)
        reasons += single_paging_problems(full.ids, single)
        if len(full.items) < 2:
            reasons.append("fewer_than_2_items: paging not exercised (prepare the customer)")
        if any(customer_of(item) != self.customer for item in full.items):
            reasons.append("item_of_another_customer")
        item_reasons = sorted({p for p in (item_problem(item) for item in full.items) if p})
        reasons += item_reasons
        result.observed = {"full": full.summary(), "single": single.summary()}
        result.reasons = reasons
        return result, full

    def p6a(self) -> None:
        def problem(item):
            if not item.get("status"):
                return "item_without_status"
            return "canceled_in_default_listing" if item.get("status") == "canceled" else None
        result, _ = self._a3_listing("P6a", "/v1/subscriptions", (), problem, {"statuses": "all except canceled"})
        result.decide(result.reasons)

    def p6b(self) -> None:
        created = []
        prepared = []
        for index in range(2):
            response = self.stripe.call("POST", "/v1/checkout/sessions",
                                        self.checkout_params("P6b", self.stripe.now() + 4 * 3600,
                                                             customer=self.customer),
                                        idempotency_key=self.key(f"P6b{index}"))
            prepared.append(object_of(response))
            body = response.body if isinstance(response.body, dict) else {}
            if response.status == 200 and isinstance(body.get("id"), str):
                created.append(body["id"])

        def problem(item):
            return None if item.get("status") == "open" else "item_not_open"
        result, full = self._a3_listing("P6b", "/v1/checkout/sessions", [("status", "open")], problem,
                                        {"statuses": "open only", "created_sessions_listed": 2,
                                         "after_expiry_listed": 0})
        reasons = list(result.reasons)
        if len(created) != 2:
            reasons.append("sessions_not_created")
        listed = sum(1 for session_id in created if session_id in full.ids)
        cleanup = [object_of(self._expire(session_id, "P6b-expire")) for session_id in created]
        if any((c["http_status"], c.get("object_status")) != (200, "expired") for c in cleanup):
            reasons.append("cleanup_expiry_failed")
        after = self.stripe.list_all("/v1/checkout/sessions", [("customer", self.customer), ("status", "open")],
                                     limit=A3_PAGE_LIMIT, max_pages=A3_MAX_PAGES)
        still = sum(1 for session_id in created if session_id in after.ids)
        result.observed.update(prepared=prepared, created_sessions_listed=listed, expired=cleanup,
                               after_expiry={"problem": after.problem, "listed": still})
        if listed != 2:
            reasons.append("created_sessions_not_listed")
        if after.problem:
            reasons.append(f"after_expiry_{after.problem}")
        if still:
            reasons.append("expired_session_still_listed_open")
        result.decide(reasons)

    def p6c(self) -> None:
        def problem(item):
            if not item.get("status"):
                return "item_without_status"
            remaining = item.get("amount_remaining")
            return None if isinstance(remaining, int) and not isinstance(remaining, bool) else \
                "amount_remaining_not_integer"
        result, _ = self._a3_listing("P6c", "/v1/invoices", (), problem,
                                     {"statuses": "every status", "amount_remaining": "integer"})
        result.decide(result.reasons)

    def p6d(self) -> None:
        def problem(item):
            return None if item.get("status") else "item_without_status"
        result, _ = self._a3_listing("P6d", "/v1/payment_intents", (), problem, {"statuses": "every status"})
        result.decide(result.reasons)


def run(selected: Sequence[str], probes: Probes, args) -> tuple[list[ProbeResult], dict, str | None]:
    """(results in execution order, preconditions, abort reason)."""
    steps = {
        "P1a": probes.p1a, "P1b": probes.p1b, "P1c": probes.p1c, "P3": probes.p3, "P2a": probes.p2a,
        "P2b": probes.p2b, "P2c": lambda: probes.p2c(args.p2c_session), "P2d": lambda: probes.p2d(args.p2d_session),
        "P5a": probes.p5a, "P5b": probes.p5b, "P6a": probes.p6a, "P6b": probes.p6b, "P6c": probes.p6c,
        "P6d": probes.p6d,
    }
    wanted = set(selected)
    needs_price = bool(NEEDS_PRICE & wanted)
    needs_customer = bool(NEEDS_CUSTOMER & wanted)
    preconditions: dict = {}
    abort = None
    try:
        preconditions = probes.preconditions(needs_price, needs_customer)
        problems = probes.precondition_problems(preconditions)
        if problems:
            preconditions["problems"] = problems
            abort = "precondition_failed"
        else:
            for name in ALL_PROBES:
                if name in wanted:
                    steps[name]()
                    probes.say(f"{name}: {probes.results[name].verdict}")
            probes.controls_p1()
    except Abort as error:
        abort = error.reason
    except Exception as error:      # never a message: it could carry data
        abort = f"internal_error:{type(error).__name__}"
    for name in ALL_PROBES:
        if name in wanted and name not in probes.results:
            probes.results[name] = ProbeResult(name, {}, verdict="NOT_RUN", reasons=["not reached"])
    ordered = [probes.results[name] for name in ALL_PROBES if name in wanted]
    return ordered, preconditions, abort


def outcome(results: Sequence[ProbeResult], abort: str | None) -> tuple[str, int]:
    if abort:
        return ("FAIL", 1) if abort == "precondition_failed" else ("ABORTED", 4)
    verdicts = {result.verdict for result in results}
    if verdicts & {"FAIL", "NOT_RUN"}:
        return "FAIL", 1
    if "MANUAL_PENDING" in verdicts:
        return "INCOMPLETE", 3
    return "PASS", 0


def print_plan(selected: Sequence[str], say: Callable[[str], None]) -> None:
    say("DRY RUN: no file is read and no Stripe call is made. Plan (ci/commercial/stripe_probes.md):")
    for name in selected:
        request, expected = PLAN[name]
        say(f"  {name}: {request}")
        say(f"        expect: {expected}")
    say("Run it only with the owner's authorization: --i-am-authorized --key-file <0600 sk_test_ file> "
        "--price price_... --customer cus_... --evidence <new file>")


def main(argv=None, environ=None, *, transport_factory: Callable[[str, str], Transport] | None = None,
         clock: Callable[[], float] = time.time, say: Callable[[str], None] = print) -> int:
    environ = os.environ if environ is None else environ
    try:
        args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
        dry_run = args.dry_run or not args.authorized
        selected = validate_arguments(args, environ, dry_run=dry_run)
        if dry_run:
            print_plan(selected, say)
            return 0
        key_path = args.key_file
        if key_path is None and environ.get("CREDENTIALS_DIRECTORY"):
            key_path = str(Path(environ["CREDENTIALS_DIRECTORY"]) / KEY_FILE_CREDENTIAL)
        if key_path is None:
            raise Refused("key_file_required")
        target = check_evidence_path(args.evidence)
        secret_key, mode_checked = read_secret_file(key_path, _KEY_RE)
        api_version = args.stripe_version or default_api_version()
        if not api_version:
            raise Refused("stripe_version_required")
    except Refused as refused:
        say(f"REFUSED: {refused.code}")
        return 2

    factory = transport_factory or (lambda key, version: UrllibTransport(key, version))
    transport = factory(secret_key, api_version)
    fingerprint = key_fingerprint(secret_key)
    key_prefix = secret_key[:len("sk_test_")]
    del secret_key
    stripe = GuardedStripe(transport, clock)
    nonce = secrets.token_hex(6)
    probes = Probes(stripe, price=args.price, customer=args.customer, success_url=args.success_url,
                    cancel_url=args.cancel_url, nonce=nonce, say=say)
    started = utc_now_iso()
    results, preconditions, abort = run(selected, probes, args)
    verdict, code = outcome(results, abort)
    evidence = {
        "schema": EVIDENCE_SCHEMA, "tool": "candidate/tools/stripe_probes.py", "tool_sha256": tool_sha256(),
        "started_at": started, "finished_at": utc_now_iso(), "expect_mode": "test",
        "key": {"prefix": key_prefix, "file_mode_checked": mode_checked, "fingerprint": fingerprint},
        "test_mode_identified": stripe.identified,
        "stripe_api_version": api_version, "clock_offset_seconds": stripe.clock_offset,
        "run_nonce": nonce, "selected": list(selected), "calls": stripe.calls,
        "preconditions": preconditions, "abort": abort,
        "probes": [result.as_dict() for result in results],
        "result": verdict,
        "rule": "Any FAIL is an acceptance blocker: record it, do not retry or work around it.",
    }
    try:
        write_evidence(target, evidence)
    except OSError:
        say("EVIDENCE NOT WRITTEN")
        code = code or 1
    if abort:
        say(f"ABORTED: {abort}")
    say(f"RESULT: {verdict} ({sum(r.verdict == 'PASS' for r in results)}/{len(results)} passed)")
    return code


if __name__ == "__main__":
    sys.exit(main())
