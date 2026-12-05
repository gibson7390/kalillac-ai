"""What the emergency spending control has, and has not, established (docs/OWNER_DASHBOARD.md). Pure; no I/O.

The hold is one row in finance_spending_holds. It is consulted in exactly one place: Financial Safeguards'
admission (finance_ledger.reserve -> require_spending_open), which refuses new reservations while the hold is
paused. So the hold alone proves much less than "provider spending stopped":

* where Financial Safeguards are off, nothing consults the hold: a requested hold blocks nothing;
* where they are on, a paused hold blocks NEW financial admissions only; reservations admitted before it (state
  `reserved`) are provider calls that may still be running and spending;
* this administration server reads its own configuration, not the application's processes, and sees only spending
  that goes through the ledger.

`spending_control` therefore reports each fact separately, says "unknown" whenever an input is unreadable, and
never reports that provider spending has stopped: `provider_spending_stopped` is always "not_established".
"""
from __future__ import annotations

STATES = ("unknown", "protection_disabled", "hold_requested_not_enforced", "open", "admissions_blocked",
          "admissions_blocked_operations_outstanding", "admissions_blocked_outstanding_unknown")


def _hold(hold):
    if isinstance(hold, dict) and type(hold.get("paused")) is bool and "unavailable" not in hold:
        return "requested" if hold["paused"] else "not_requested"
    return "unknown"


def _outstanding(outstanding):
    if (isinstance(outstanding, dict) and "unavailable" not in outstanding
            and type(outstanding.get("count")) is int and outstanding["count"] >= 0
            and type(outstanding.get("microusd")) is int and outstanding["microusd"] >= 0):
        return {"count": outstanding["count"], "microusd": outstanding["microusd"],
                "oldest": outstanding.get("oldest")}
    return "unknown"


def spending_control(hold, protection, outstanding):
    """hold: finance_spending_hold.status() or {"unavailable": ...}; protection: "on" | "off" | "invalid" (this
    server's Financial Safeguards configuration); outstanding: {"count", "microusd", "oldest"} of reservations
    still `reserved`, or {"unavailable": ...} / None."""
    requested = _hold(hold)
    enabled = {"on": "enabled", "off": "disabled"}.get(protection, "unknown")
    pending = _outstanding(outstanding)
    if requested == "unknown" or enabled == "unknown":
        state, admissions = "unknown", "unknown"
        summary = "Unknown: the hold or the Financial Safeguards configuration could not be read."
    elif enabled == "disabled":
        admissions = "not_controlled"
        if requested == "requested":
            state = "hold_requested_not_enforced"
            summary = ("Emergency hold requested, but Financial Safeguards are off in this configuration, so no "
                       "admission consults it: new provider spending is NOT blocked by the hold.")
        else:
            state = "protection_disabled"
            summary = "Spending protection is disabled (Financial Safeguards off): no ceiling or hold applies."
    elif requested == "not_requested":
        state, admissions = "open", "admitted_within_limits"
        summary = "No emergency hold: new financial admissions are allowed within the configured limits."
    else:
        admissions = "blocked"
        if pending == "unknown":
            state = "admissions_blocked_outstanding_unknown"
            summary = ("Emergency hold requested; new financial admissions are blocked. Whether previously "
                       "admitted operations are still outstanding could not be read.")
        elif pending["count"]:
            state = "admissions_blocked_operations_outstanding"
            summary = (f"Emergency hold requested; new financial admissions are blocked. {pending['count']} "
                       "previously admitted operation(s) are still outstanding and may still spend.")
        else:
            state = "admissions_blocked"
            summary = ("Emergency hold requested; new financial admissions are blocked and no previously admitted "
                       "operation is outstanding in the ledger.")
    assert state in STATES
    return {
        "state": state,
        "protection": enabled,
        "hold": requested,
        "new_admissions": admissions,
        "outstanding": pending,
        "provider_spending_stopped": "not_established",
        "summary": summary,
        "basis": ("This administration server's Financial Safeguards configuration and the finance ledger. The "
                  "application's own configuration and any provider use outside the ledger are not visible here, "
                  "so a stop of all provider spending is never established by this view."),
    }
