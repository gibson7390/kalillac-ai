"""List, and optionally reconcile, every account whose billing needs attention.

Operator command only; there is no HTTP route for this. A dry run (the default) reads the database
only and makes no Stripe call. With --apply each listed account is reconciled exactly as
tools/reconcile_billing_account.py does (kalillac_billing.service.reconcile_account: the account's own
stored ids, the account lock, the webhook policy, the fixed operator limits), one account per
transaction, so one failure never affects another. On an account whose deletion was requested,
reconciliation also schedules a still-live subscription's cancellation at period end and opens a
'closed_account' billing case (service._closure_cancellation).

Attention categories (an account may have several):
  subscription_unresolved      a linked subscription neither paying nor explicitly terminal
                               (incomplete, unpaid, paused, missing or unknown status)
  past_due                     paying in dunning
  checkout_pending             a Checkout attempt or session is stored
  period_lapsed                paying, but its recorded period plus the paid grace has passed
                               (a missed renewal or cancellation event)
  paid_without_subscription    paid entitlement in effect without a paying subscription of an allowed
                               Price (dry run: any paying subscription)
  subscription_without_paid    a paying subscription of an allowed Price without paid entitlement in
                               effect (dry run: any Price)
  closed_account_live          deletion requested, and a subscription not terminal and not set to end
--include-active adds every other linked subscription that is not terminal (a periodic full refresh).

Output: one line per account, its UUID and categories (dry run) or its outcome (--apply): reconciled,
unchanged, pending, escalated, busy, refused, provider_unavailable or outcome_unknown. Never an email, a Stripe
id, an amount or a secret.

Every account is examined: the accounts are read in bounded pages (keyset on the account id, PAGE_SIZE rows at
a time), on PostgreSQL inside one REPEATABLE READ snapshot, and the last line before the summary is the
enumeration's own evidence:
    enumeration: complete scanned=<N> total=<N> pages=<P>[ target=<identity>]
complete only when every account counted in that snapshot was examined and none needing attention was left out.
There is no default limit. --limit N stops after N listed accounts; if another account needed attention the line
says `incomplete` and the exit code is 9, whatever was reconciled: never silent, never success.

--expect-target <identity> (the restore handoff: '<cluster system identifier>:<database oid>', restorecheck.py's
target_identity) refuses before anything is read or reconciled unless the application's database connection
reaches exactly that restore target (another cluster or database: REFUSED target_mismatch).

An account is reconciled or unchanged only when reconciliation ended in a known resolving result AND the
account holds nothing that still waits on Stripe or on a person afterwards: no stored Checkout attempt or session
(pending: an open session, an attempt whose sessions cannot be proven yet) and no recorded escalation
(escalated: an identity conflict, insufficient or mismatched evidence, a closure needing billing resolution).
A result this tool does not know is outcome_unknown, never success.

Usage (from candidate/, with the application's environment):
    python tools/billing_reconcile_all.py [--include-active] [--limit N] [--expect-target <identity>]
    python tools/billing_reconcile_all.py --apply --expect-stripe-mode test [--include-active] [--limit N]
        [--expect-target <identity>]

Exit codes: 0 every account examined and listed, or every listed account reconciled or unchanged; 1 unexpected
error; 2 refused (arguments, missing --expect-stripe-mode with --apply, mode mismatch, billing disabled or
misconfigured, database disabled, another restore target); 3 some provider_unavailable; 4 some busy; 5 some
refused; 6 some outcome_unknown; 7 some pending; 8 some escalated; 9 the enumeration is incomplete (the highest
applicable code).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from pathlib import Path
import re
import sys
from typing import Callable, NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_INCOMPLETE = 0, 1, 2, 9
OUTCOME_EXIT = {"reconciled": 0, "unchanged": 0, "provider_unavailable": 3, "busy": 4, "refused": 5,
                "outcome_unknown": 6, "pending": 7, "escalated": 8}
# kalillac_billing.service.ReconcileOutcome.result, by what it proves. Anything else is outcome_unknown.
RESOLVED_RESULTS = frozenset({"subscription_reconciled", "checkout_recovered", "checkout_expired",
                              "checkout_attempt_absent", "nothing_to_reconcile", "no_unrecorded_attempt"})
PENDING_RESULTS = frozenset({"checkout_open", "checkout_attempt_pending", "checkout_attempt_changed",
                             "checkout_attempt_stored"})
ESCALATED_RESULTS = frozenset({"checkout_attempt_escalated", "checkout_attempt_unresolved",
                               "billing_resolution_required", "evidence_insufficient", "evidence_mismatch"})
PAGE_SIZE = 500
TARGET = re.compile(r"[0-9]{1,20}:[0-9]{1,10}")
TARGET_SQL = ("SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system())::text || ':' || d.oid::text"
              " FROM pg_catalog.pg_database d WHERE d.datname = pg_catalog.current_database()")

TERMINAL = frozenset({"canceled", "incomplete_expired"})
PAYING = frozenset({"active", "trialing", "past_due"})


class Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise Refused("invalid_arguments")      # argparse's own message can echo input.


def _aware(value):
    return value if value is None or value.tzinfo else value.replace(tzinfo=timezone.utc)


class Enumeration(NamedTuple):
    scanned: int        # accounts examined
    total: int          # accounts counted in the same snapshot
    pages: int
    complete: bool      # every counted account examined and none needing attention left out

    def line(self, target=None):
        return (f"enumeration: {'complete' if self.complete else 'incomplete'} scanned={self.scanned}"
                f" total={self.total} pages={self.pages}" + (f" target={target}" if target else ""))


def survey(session, *, allowed_price_ids=None, include_active=False, limit=None, now=None, page_size=PAGE_SIZE):
    """([(account id, categories)] in account-id order, Enumeration). Every account is examined, in pages of at most
    page_size (keyset on the account id; the session is cleared between pages), inside one REPEATABLE READ snapshot
    on PostgreSQL (the count and every page see the same accounts). With limit, at most `limit` accounts are listed
    and the enumeration is incomplete if any other needed attention. Database reads only."""
    from sqlalchemy import func, select
    from kalillac_db.models import AccountBilling, AccountEntitlement, User
    if page_size < 1 or (limit is not None and limit < 1):
        raise ValueError("page_size and limit must be positive")
    now = now or datetime.now(timezone.utc)
    if session.get_bind().dialect.name == "postgresql":
        session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    total = session.execute(select(func.count(User.id))).scalar_one()
    found, scanned, pages, last, truncated = [], 0, 0, None, False
    while not truncated:
        query = (select(User.id, User.deletion_requested_at, AccountBilling, AccountEntitlement.tier,
                        AccountEntitlement.expires_at)
                 .outerjoin(AccountBilling, AccountBilling.user_id == User.id)
                 .outerjoin(AccountEntitlement, AccountEntitlement.user_id == User.id)
                 .order_by(User.id).limit(page_size))
        if last is not None:
            query = query.where(User.id > last)
        rows = session.execute(query).all()
        if not rows:
            break
        pages += 1
        for user_id, deletion_requested_at, billing, tier, expires_at in rows:
            categories = _categories(billing, deletion_requested_at, tier, expires_at, now=now,
                                     allowed_price_ids=allowed_price_ids, include_active=include_active)
            if categories:
                if limit is not None and len(found) >= limit:
                    truncated = True
                    break
                found.append((user_id, categories))
            scanned += 1
            last = user_id
        session.expunge_all()
        if len(rows) < page_size:
            break
    return found, Enumeration(scanned, total, pages, not truncated and scanned == total)


def attention(session, *, allowed_price_ids=None, include_active=False, now=None):
    """[(account id, categories)] in account-id order, every account examined (survey). Database reads only."""
    return survey(session, allowed_price_ids=allowed_price_ids, include_active=include_active, now=now)[0]


def _categories(billing, deletion_requested_at, tier, expires_at, *, now, allowed_price_ids, include_active):
    from kalillac_billing.service import PAID_ENTITLEMENT_GRACE
    expires_at = _aware(expires_at)
    paid = tier == "paid" and (expires_at is None or expires_at > now)
    status = billing.subscription_status if billing else None
    linked = billing is not None and billing.stripe_subscription_id is not None
    allowed = allowed_price_ids is None or (billing is not None and billing.stripe_price_id in allowed_price_ids)
    paying = linked and status in PAYING and allowed
    categories = []
    if linked and status not in PAYING and status not in TERMINAL:
        categories.append("subscription_unresolved")
    if linked and status == "past_due":
        categories.append("past_due")
    if billing is not None and (billing.checkout_attempt_id is not None
                                or billing.stripe_checkout_session_id is not None):
        categories.append("checkout_pending")
    period_end = _aware(billing.current_period_end) if billing else None
    if linked and status in PAYING and (period_end is None or period_end + PAID_ENTITLEMENT_GRACE < now):
        categories.append("period_lapsed")
    if paid and not paying:
        categories.append("paid_without_subscription")
    if paying and not paid and deletion_requested_at is None:
        categories.append("subscription_without_paid")
    if (deletion_requested_at is not None and linked and status not in TERMINAL
            and not billing.cancel_at_period_end):
        categories.append("closed_account_live")
    if include_active and linked and status not in TERMINAL and not categories:
        categories.append("active")
    return tuple(categories)


def _holds(session_factory, user_id):
    """What the account still holds after reconciliation: 'escalated' (a recorded checkout escalation),
    'pending' (a stored Checkout attempt or session), or None."""
    from kalillac_db.models import AccountBilling
    with session_factory() as session:
        billing = session.get(AccountBilling, user_id)
        if billing is None:
            return None
        if billing.checkout_escalation is not None:
            return "escalated"
        if billing.checkout_attempt_id is not None or billing.stripe_checkout_session_id is not None:
            return "pending"
        return None


def _snapshot(session_factory, user_id):
    """What reconciliation can change, to tell reconciled from unchanged."""
    from kalillac_db.models import AccountBilling, AccountEntitlement, BillingCase
    from sqlalchemy import select
    with session_factory() as session:
        billing = session.get(AccountBilling, user_id)
        entitlement = session.get(AccountEntitlement, user_id)
        cases = session.execute(select(BillingCase.kind, BillingCase.provider_object_id, BillingCase.provider_status,
                                       BillingCase.reason, BillingCase.review_status)
                                .where(BillingCase.user_id == user_id).order_by(BillingCase.id)).all()
        return (None if billing is None else (
                    billing.stripe_subscription_id, billing.subscription_status, billing.cancel_at_period_end,
                    _aware(billing.current_period_end), billing.stripe_price_id, billing.checkout_attempt_id,
                    billing.stripe_checkout_session_id),
                None if entitlement is None else (entitlement.tier, _aware(entitlement.expires_at)),
                tuple(tuple(c) for c in cases))


def reconcile_one(user_id, *, gateway, session_factory, allowed_price_ids) -> str:
    """One account's outcome; never raises. Never reconciled or unchanged while the result is a hold, an
    unknown result, or the account still holds a Checkout or an escalation (see the module docstring)."""
    from kalillac_billing.gateway import BillingProviderError
    from kalillac_billing.service import (ReconciliationBusy, ReconciliationConflict, ReconciliationRefused,
                                          SubscriptionStateInvalid, reconcile_account)
    try:
        before = _snapshot(session_factory, user_id)
        outcome = reconcile_account(user_id, gateway=gateway, session_factory=session_factory,
                                    allowed_price_ids=allowed_price_ids)
    except BillingProviderError:
        return "provider_unavailable"
    except ReconciliationBusy:
        return "busy"
    except (ReconciliationRefused, ReconciliationConflict, SubscriptionStateInvalid):
        return "refused"
    except Exception:
        # Rolled back, or a commit whose result is not known: never reported as success.
        return "outcome_unknown"
    if outcome.result == "account_not_found":
        return "refused"
    if outcome.closure == "cancellation_unconfirmed":
        return "outcome_unknown"
    if outcome.closure == "cancellation_refused":
        return "provider_unavailable"
    if outcome.result in ESCALATED_RESULTS:
        return "escalated"
    if outcome.result in PENDING_RESULTS:
        return "pending"
    if outcome.result not in RESOLVED_RESULTS:
        return "outcome_unknown"
    try:
        held = _holds(session_factory, user_id)
        after = _snapshot(session_factory, user_id)
    except Exception:
        return "outcome_unknown"
    if held is not None:
        return held
    return "unchanged" if after == before else "reconciled"


def identify_target(session_factory):
    """The restore target the application's connection reaches: '<cluster system identifier>:<database oid>' (the
    value restorecheck.py reports as target_identity)."""
    from sqlalchemy import text
    with session_factory() as session:
        value = session.execute(text(TARGET_SQL)).scalar_one()
        session.rollback()
    if not isinstance(value, str) or not TARGET.fullmatch(value):
        raise ValueError("no target identity")
    return value


def open_database():
    from kalillac_db.config import DatabaseConfigError
    from kalillac_db.engine import get_engine, get_session_factory
    try:
        engine = get_engine()
    except DatabaseConfigError:
        raise Refused("database_config_invalid") from None
    if engine is None:
        raise Refused("database_disabled")
    return get_session_factory(), engine.dispose


def billing_config(expected_mode):
    from kalillac_billing.config import BillingConfigError, billing_enabled, load_billing_config
    if not billing_enabled():
        raise Refused("billing_disabled")
    try:
        config = load_billing_config()
    except BillingConfigError:
        raise Refused("billing_config_invalid") from None
    if config.mode != expected_mode:
        raise Refused("stripe_mode_mismatch")
    return config


def make_gateway(config):
    from kalillac_billing.stripe_gateway import StripeGateway
    return StripeGateway(config)


def main(argv=None, *, open_database: Callable = open_database, billing_config: Callable = billing_config,
         make_gateway: Callable = make_gateway, identify_target: Callable = identify_target) -> int:
    from kalillac_billing.config import STRIPE_MODES
    parser = _Parser(prog="billing_reconcile_all.py", allow_abbrev=False)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expect-stripe-mode", choices=STRIPE_MODES)
    parser.add_argument("--include-active", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--expect-target")
    try:
        args = parser.parse_args(argv)
        if args.limit is not None and args.limit < 1:
            raise Refused("invalid_arguments")
        if args.expect_target is not None and not TARGET.fullmatch(args.expect_target):
            raise Refused("invalid_arguments")
        config = None
        if args.apply:
            if not args.expect_stripe_mode:
                raise Refused("expect_stripe_mode_required")
            config = billing_config(args.expect_stripe_mode)
        session_factory, dispose = open_database()
    except Refused as refused:
        print(f"REFUSED: {refused.code}")
        return EXIT_REFUSED

    try:
        target = None
        if args.expect_target is not None:
            # Before anything is read or reconciled: the application's connection reaches the qualified target.
            try:
                target = identify_target(session_factory)
            except Exception:
                print("REFUSED: target_unidentified")
                return EXIT_REFUSED
            if target != args.expect_target:
                print("REFUSED: target_mismatch")
                return EXIT_REFUSED
        with session_factory() as session:
            listed, enumeration = survey(session, allowed_price_ids=config.allowed_price_ids if config else None,
                                         include_active=args.include_active, limit=args.limit)
        incomplete = EXIT_OK if enumeration.complete else EXIT_INCOMPLETE
        if not args.apply:
            for user_id, categories in listed:
                print(f"{user_id} {','.join(categories)}")
            print(enumeration.line(target))
            print(f"dry run: {len(listed)} account{'s' if len(listed) != 1 else ''} need attention;"
                  " add --apply --expect-stripe-mode <mode> to reconcile")
            return incomplete
        gateway = make_gateway(config)
        worst, counts = EXIT_OK, {}
        for user_id, categories in listed:
            outcome = reconcile_one(user_id, gateway=gateway, session_factory=session_factory,
                                    allowed_price_ids=config.allowed_price_ids)
            counts[outcome] = counts.get(outcome, 0) + 1
            worst = max(worst, OUTCOME_EXIT[outcome])
            print(f"{user_id} {outcome} ({','.join(categories)})")
        print(enumeration.line(target))
        print("summary: " + (", ".join(f"{name} {counts[name]}" for name in sorted(counts)) or "nothing to do"))
        return max(worst, incomplete)
    except Exception as error:
        print(f"FAILED: unexpected_error {type(error).__name__}")
        return EXIT_FAILED
    finally:
        try:
            dispose()
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
