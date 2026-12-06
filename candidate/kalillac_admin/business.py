"""The owner's business estimate: subscription revenue against provider cost (GET /admin/v1/revenue).

Everything here is an ESTIMATE from two local sources and is labelled so:
  * revenue: active subscriptions x the owner's configured list price (KALILLAC_ADMIN_PLAN_PRICE_USD). The
    database stores no amounts; Stripe is authoritative for what was actually charged, refunded or discounted;
  * provider cost: the finance ledger's settled charges this UTC month, with in-flight reservations shown
    separately. The ledger prices each call with the CONFIGURED prices, conservatively (an unknown outcome is
    charged its full reservation): it is authoritative for what the service admitted and reserved, not for what
    the providers charged. Their invoices and usage pages are the authority for cost (`authoritative`), and
    `finance_ledger_admin.py compare-provider` measures the gap.
Stripe fees, taxes, refunds, discounts, hosting and other costs are not included. Pure functions only.
"""
from __future__ import annotations

from calendar import monthrange
from decimal import ROUND_HALF_UP, Decimal

PROVIDERS = ("openai", "brave", "tavily")
EXCLUDES = ("stripe_fees", "taxes", "refunds", "discounts", "hosting", "other_costs")
CENT = Decimal("0.01")


def usd_from_micro(value: int) -> str:
    return str((Decimal(int(value)) / Decimal(1_000_000)).quantize(CENT, rounding=ROUND_HALF_UP))


def usd_from_cents(value: int) -> str:
    return str((Decimal(int(value)) / 100).quantize(CENT))


def estimate(by_status, cancel_scheduled, finance_summary, price_cents, now):
    """by_status: subscription status -> count (queries.subscription_summary). finance_summary:
    finance_admin.summary(...) or a section's {"unavailable": code}. price_cents: the configured monthly list
    price in cents, or None. now: an aware UTC datetime."""
    active = int(by_status.get("active", 0))
    subscriptions = {"active": active, "trialing": int(by_status.get("trialing", 0)),
                     "past_due": int(by_status.get("past_due", 0)), "cancel_scheduled": int(cancel_scheduled)}
    revenue_cents = None if price_cents is None else active * int(price_cents)

    cost = {"unavailable": finance_summary["unavailable"]} if "unavailable" in finance_summary else None
    projected_micro = None
    if cost is None:
        month = finance_summary["providers"]["month"]
        settled = sum(int(month[p]["settled"]) for p in PROVIDERS if p in month)
        in_flight = sum(int(month[p]["reserved"]) for p in PROVIDERS if p in month)
        days = monthrange(now.year, now.month)[1]
        elapsed = max((now - now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)).total_seconds(), 3600)
        projected_micro = int(Decimal(settled) * Decimal(days * 86400) / Decimal(elapsed))
        cost = {"month_to_date_usd": usd_from_micro(settled), "in_flight_usd": usd_from_micro(in_flight),
                "projected_month_usd": usd_from_micro(projected_micro),
                "by_provider_month_to_date_usd": {p: usd_from_micro(month[p]["settled"])
                                                  for p in PROVIDERS if p in month}}

    margin = None
    if revenue_cents is not None and projected_micro is not None:
        margin = str((Decimal(revenue_cents) / 100 - Decimal(projected_micro) / Decimal(1_000_000))
                     .quantize(CENT, rounding=ROUND_HALF_UP))
    return {
        "basis": "estimate",
        "authoritative": {"revenue": "stripe_dashboard", "provider_cost": "provider_invoices"},
        "estimated_from": {"revenue": "active_subscriptions_x_configured_price",
                           "provider_cost": "finance_ledger_configured_prices"},
        "excludes": list(EXCLUDES),
        "month": now.strftime("%Y-%m"),
        "price_per_month_usd": None if price_cents is None else usd_from_cents(price_cents),
        "price_configured": price_cents is not None,
        "subscriptions": subscriptions,
        "estimated_monthly_revenue_usd": None if revenue_cents is None else usd_from_cents(revenue_cents),
        "provider_cost": cost,
        "estimated_monthly_margin_usd": margin,
    }
