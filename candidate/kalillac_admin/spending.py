"""What the emergency spending control has, and has not, established (docs/OWNER_DASHBOARD.md). Pure; no I/O.

The hold is one row in finance_spending_holds. It is consulted in exactly one place: Financial Safeguards'
admission (finance_ledger.reserve -> require_spending_open), which refuses new reservations while the hold is
paused. So the hold alone proves much less than "provider spending stopped":

* where Financial Safeguards are off, nothing consults the hold: a requested hold blocks nothing;
* where they are on, a paused hold blocks NEW financial admissions only; reservations admitted before it (state
  `reserved`) are provider calls that may still be running and spending;
* only spending that goes through the ledger is visible.

Whether Financial Safeguards are on is decided by the SERVING application, not by this administration server:
`serving_evidence` accepts only what the serving process itself published (kalillac_ops.integration
.spending_controls, read from its own provider-control objects, carried by the metrics snapshot through ops_check
to the loopback ops API), current, identified by release and deployment, and internally consistent. Anything
else (no ops token, ops unreachable, a stale report or snapshot, no identity, an invalid or contradictory value)
is "unknown", never "enabled". This server's own configuration is reported beside it, for comparison only.

Provider attempt ceilings (KALILLAC_PROVIDER_CEILINGS_*) are a separate control: they bound provider ATTEMPTS
per period whatever the hold says, and the hold does not change them. They are reported on their own and never
merged into the hold's state.

`spending_control` reports each fact separately, says "unknown" whenever an input is unreadable or unverified,
and never reports that provider spending has stopped: `provider_spending_stopped` is always "not_established".
"""
from __future__ import annotations

from datetime import datetime, timezone
import re

STATES = ("unknown", "protection_disabled", "hold_requested_not_enforced", "open", "admissions_blocked",
          "admissions_blocked_operations_outstanding", "admissions_blocked_outstanding_unknown")
CONTROL_VALUES = ("enforced", "off")
CONTROL_KEYS = ("financial_safeguards", "provider_attempt_ceilings", "account_attempt_limits")
# A serving-process observation older than this (by its own written_at) is not evidence of the present.
SERVING_EVIDENCE_MAX_AGE_SECONDS = 900
SERVING_CLOCK_SKEW_SECONDS = 60
_SHA = re.compile(r"[0-9a-f]{40}")
_DEPLOYMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def unverified(reason: str) -> dict:
    return {"status": "unknown", "reason": reason if isinstance(reason, str) and _CODE.fullmatch(reason)
            else "serving_evidence_invalid"}


def serving_evidence(document, now: datetime) -> dict:
    """Validate the ops API's /ops/v1/spending document. Returns {"status": "verified", <control>: "enforced" |
    "off", "release", "deployment", "written_at", "age_seconds"} or {"status": "unknown", "reason": code}."""
    if not isinstance(document, dict):
        return unverified("serving_evidence_invalid")
    if document.get("report_stale") is not False:
        return unverified("ops_report_stale")
    evidence = document.get("evidence")
    if evidence != "current":
        return unverified("serving_evidence_" + evidence if isinstance(evidence, str)
                          and _CODE.fullmatch(evidence) else "serving_evidence_invalid")
    release, deployment, written = document.get("release"), document.get("deployment"), document.get("written_at")
    if not (isinstance(release, str) and _SHA.fullmatch(release)
            and isinstance(deployment, str) and _DEPLOYMENT.fullmatch(deployment)):
        return unverified("serving_identity_missing")
    if not (isinstance(written, str) and _TIMESTAMP.fullmatch(written)):
        return unverified("serving_evidence_invalid")
    stamp = datetime.strptime(written, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    age = int((now - stamp).total_seconds())
    if age < -SERVING_CLOCK_SKEW_SECONDS:
        return unverified("serving_evidence_from_future")
    if age > SERVING_EVIDENCE_MAX_AGE_SECONDS:
        return unverified("serving_evidence_stale")
    values = {key: document.get(key) for key in CONTROL_KEYS}
    if any(value not in CONTROL_VALUES for value in values.values()):
        return unverified("serving_evidence_invalid")
    # The serving application refuses to start with Financial Safeguards and without provider ceilings, and
    # account attempt limits are part of the ceilings: evidence saying otherwise is contradictory.
    if values["provider_attempt_ceilings"] == "off" and "enforced" in (values["financial_safeguards"],
                                                                       values["account_attempt_limits"]):
        return unverified("serving_evidence_contradictory")
    return {"status": "verified", **values, "release": release, "deployment": deployment, "written_at": written,
            "age_seconds": max(0, age)}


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


def _serving(serving):
    if isinstance(serving, dict) and serving.get("status") == "verified" and all(
            serving.get(key) in CONTROL_VALUES for key in CONTROL_KEYS):
        return serving
    reason = serving.get("reason") if isinstance(serving, dict) else None
    return unverified(reason or "serving_evidence_invalid")


def spending_control(hold, serving, outstanding, admin_configuration=None):
    """hold: finance_spending_hold.status() or {"unavailable": ...}; serving: serving_evidence(...) (the serving
    application's own published controls) or unverified(reason); outstanding: {"count", "microusd", "oldest"} of
    reservations still `reserved`, or {"unavailable": ...} / None; admin_configuration: this server's own
    Financial Safeguards configuration ("on" | "off" | "invalid"), reported for comparison only."""
    requested = _hold(hold)
    evidence = _serving(serving)
    verified = evidence["status"] == "verified"
    enabled = ({"enforced": "enabled", "off": "disabled"}[evidence["financial_safeguards"]] if verified
               else "unknown")
    ceilings = evidence["provider_attempt_ceilings"] if verified else "unknown"
    pending = _outstanding(outstanding)
    own = admin_configuration if admin_configuration in ("on", "off", "invalid") else None
    agrees = None
    if verified and own in ("on", "off"):
        agrees = (own == "on") == (enabled == "enabled")
    if requested == "unknown" or enabled == "unknown":
        state, admissions = "unknown", "unknown"
        summary = ("Unknown: the hold could not be read, or there is no current, verified evidence from the "
                   "serving application of whether its Financial Safeguards are enforced.")
    elif enabled == "disabled":
        admissions = "not_controlled"
        if requested == "requested":
            state = "hold_requested_not_enforced"
            summary = ("Emergency hold requested, but the serving application runs with Financial Safeguards off, "
                       "so no admission consults it: new provider spending is NOT blocked by the hold.")
        else:
            state = "protection_disabled"
            summary = ("Financial Safeguards are off in the serving application: no financial ceiling or emergency "
                       "hold applies.")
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
    if agrees is False:
        summary += (" This administration server's own Financial Safeguards configuration differs from the serving "
                    "application's; the serving application's is the one in force.")
    assert state in STATES
    return {
        "state": state,
        "protection": enabled,
        "hold": requested,
        "new_admissions": admissions,
        "outstanding": pending,
        "provider_attempt_ceilings": ceilings,
        "provider_spending_stopped": "not_established",
        "serving_evidence": evidence,
        "admin_configuration": own,
        "admin_configuration_agrees": agrees,
        "summary": summary,
        "basis": ("Financial Safeguards and provider attempt ceilings: what the serving application itself "
                  "published (its release and deployment are named), current within "
                  f"{SERVING_EVIDENCE_MAX_AGE_SECONDS} s; otherwise unknown. The hold and outstanding operations: "
                  "the finance ledger. Provider attempt ceilings are a separate control from the emergency hold. "
                  "Provider use outside the ledger is not visible here, so a stop of all provider spending is "
                  "never established by this view."),
    }
