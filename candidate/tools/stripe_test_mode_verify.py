"""Scripted Stripe TEST-mode checklist, for a separately authorized run only. Never in CI.

Refuses, before any Stripe client or database connection exists, unless all of these hold:
  * --i-am-authorized is given (the run was authorized for this test environment);
  * no CI marker is set (CI, GITHUB_ACTIONS, BUILDKITE, GITLAB_CI, JENKINS_URL);
  * billing is enabled and its configuration loads, KALILLAC_STRIPE_MODE is test, and the secret key
    starts with sk_test_ or rk_test_ (a live or publishable key is refused). A restricted key needs the read
    permissions in docs/STRIPE_TEST_MODE_SETUP.md; one it lacks makes that check FAIL, never PASS.

Automatic checks (read-only against Stripe unless --exercise-account is given):
  price          the Checkout Price exists, is active and recurring; every allowed Price exists
  portal         a Customer Portal configuration is active
  webhook        an enabled webhook endpoint subscribes to every event type Kalillac reconciles
  account        (--exercise-account <uuid>, a synthetic test account with a test subscription)
                 reconcile, schedule cancellation at period end, resume it, reconcile again, and
                 compare Kalillac's recorded state with Stripe's after each step
Then it prints the manual exercises (test clocks, failed renewal, refunds, disputes, closure) from
docs/STRIPE_TEST_MODE_SETUP.md, which need the dashboard or the Stripe CLI.

Output names checks and outcomes only: never a key, an email, an amount or a customer id.

Usage (from candidate/, in the isolated test deployment's environment):
    python tools/stripe_test_mode_verify.py --i-am-authorized [--exercise-account <uuid>]

Exit codes: 0 every automatic check passed; 1 a check failed; 2 refused.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CI_MARKERS = ("CI", "GITHUB_ACTIONS", "BUILDKITE", "GITLAB_CI", "JENKINS_URL")

MANUAL_CHECKLIST = (
    "Register a synthetic account; start Checkout twice: one logical attempt, Free until the verified webhook.",
    "Complete a test purchase (4242 card): Premium once, expiry = period end + 7 days.",
    "Test clock: advance past renewal: invoice.paid reconciles, expiry moves forward.",
    "Test clock with a 4000 0000 0000 0341 card: invoice.payment_failed -> past_due (paid, dunning), then"
    " unpaid/canceled -> Free.",
    "POST /api/account/billing/cancel: cancellation_scheduled, access_until = period end; advance the clock"
    " past it: customer.subscription.deleted -> Free.",
    "Request closure with a live subscription: 409 billing_resolution_required, session and portal still work.",
    "After cancel-at-period-end (or a terminal subscription), request closure: 200, every session ends.",
    "Resend one event (stripe events resend): duplicate; deliver an older event after a newer one: state"
    " follows Stripe.",
    "Refund and dispute a test charge: one case each in tools/billing_cases.py, no entitlement change.",
    "Dry-run then apply tools/billing_reconcile_all.py: the listed synthetic accounts end reconciled or"
    " unchanged.",
)


class Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("invalid_arguments")


def preflight(argv, environ):
    """(args, config) or Refused. Nothing external is touched."""
    parser = _Parser(prog="stripe_test_mode_verify.py", allow_abbrev=False)
    parser.add_argument("--i-am-authorized", action="store_true", dest="authorized")
    parser.add_argument("--exercise-account")
    args = parser.parse_args(argv)
    if not args.authorized:
        raise Refused("authorization_flag_required")
    if any(environ.get(name, "").strip() for name in CI_MARKERS):
        raise Refused("ci_environment")
    if args.exercise_account is not None:
        try:
            args.exercise_account = uuid.UUID(args.exercise_account)
        except ValueError:
            raise Refused("invalid_account_id") from None
    from kalillac_billing.config import BillingConfigError, billing_enabled, load_billing_config
    if not billing_enabled():
        raise Refused("billing_disabled")
    try:
        config = load_billing_config()
    except BillingConfigError:
        raise Refused("billing_config_invalid") from None
    if config.mode != "test" or config.livemode:
        raise Refused("not_test_mode")
    if not config.secret_key.startswith(("sk_test_", "rk_test_")):
        raise Refused("not_a_test_secret_key")
    return args, config


def _check(name, passed):
    print(f"{'PASS' if passed else 'FAIL'}: {name}")
    return bool(passed)


def provider_checks(client, config):
    """Read-only checks through a stripe.StripeClient; True when all pass."""
    from kalillac_billing.service import RELEVANT_EVENT_TYPES
    results = []
    try:
        price = client.v1.prices.retrieve(config.price_id)
        results.append(_check("price", price.active and price.recurring is not None
                              and all(client.v1.prices.retrieve(p).id == p for p in config.allowed_price_ids)))
    except Exception:
        results.append(_check("price", False))
    try:
        portals = client.v1.billing_portal.configurations.list(params={"active": True, "limit": 10})
        results.append(_check("portal", bool(portals.data)))
    except Exception:
        results.append(_check("portal", False))
    try:
        endpoints = client.v1.webhook_endpoints.list(params={"limit": 100})
        covered = any(e.status == "enabled" and ("*" in e.enabled_events
                                                 or RELEVANT_EVENT_TYPES <= set(e.enabled_events))
                      for e in endpoints.data)
        results.append(_check("webhook", covered))
    except Exception:
        results.append(_check("webhook", False))
    return all(results)


def account_exercise(account_id, *, gateway, session_factory, config):
    """Reconcile, cancel at period end, resume, reconcile: Kalillac's record must match Stripe's."""
    from kalillac_billing import service
    from kalillac_db.repositories.billing import get_billing

    def recorded():
        with session_factory() as session:
            billing = get_billing(session, account_id)
            return None if billing is None else (billing.stripe_subscription_id, billing.subscription_status,
                                                 billing.cancel_at_period_end)

    def matches():
        mine = recorded()
        if mine is None or mine[0] is None:
            return False
        theirs = gateway.retrieve_subscription(mine[0])
        return (theirs.status, theirs.cancel_at_period_end) == mine[1:]

    allowed = config.allowed_price_ids
    results = [_check("account reconcile", service.reconcile_account(
        account_id, gateway=gateway, session_factory=session_factory, allowed_price_ids=allowed).result
        in ("subscription_reconciled", "checkout_recovered")) and matches()]
    cancelled = service.cancel_subscription(account_id, gateway=gateway, session_factory=session_factory,
                                            allowed_price_ids=allowed)
    results.append(_check(f"account cancel ({cancelled.outcome})", cancelled.outcome == "scheduled" and matches()))
    resumed = service.resume_subscription(account_id, gateway=gateway, session_factory=session_factory,
                                          allowed_price_ids=allowed)
    results.append(_check(f"account resume ({resumed.outcome})", resumed.outcome == "resumed" and matches()))
    return all(results)


def main(argv=None, environ=None):
    environ = os.environ if environ is None else environ
    try:
        args, config = preflight(sys.argv[1:] if argv is None else argv, environ)
    except Refused as refused:
        print(f"REFUSED: {refused.code}")
        return 2
    import stripe
    from kalillac_billing.stripe_gateway import StripeGateway
    passed = provider_checks(stripe.StripeClient(config.secret_key), config)
    if args.exercise_account is not None:
        from kalillac_db.engine import get_session_factory
        factory = get_session_factory()
        passed = _check("database", factory is not None) and passed
        if factory is not None:
            try:
                passed = account_exercise(args.exercise_account, gateway=StripeGateway(config),
                                          session_factory=factory, config=config) and passed
            except Exception as error:
                passed = _check(f"account exercise ({type(error).__name__})", False) and passed
    print("Manual exercises (docs/STRIPE_TEST_MODE_SETUP.md):")
    for number, step in enumerate(MANUAL_CHECKLIST, 1):
        print(f"  {number}. {step}")
    print("RESULT: " + ("automatic checks passed" if passed else "a check failed"))
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
