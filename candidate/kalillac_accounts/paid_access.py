"""The one seam from a verified subscription to the PAID financial scope (Milestone 3, blueprint B2).

A request is paid only when all of these hold, decided per request and never cached:

1. V1 account security is on, and the request's cookie authorizes its exact original session through
   V1-01's read (fresh READ COMMITTED reads under the account row lock: live session, epoch, active,
   verified, not quarantined; deletion-requested accounts have no live session);
2. inside that same read, the account's effective entitlement (kalillac_accounts.entitlements) is the
   paid tier with higher-usage access: Stripe-verified, unexpired, never inferred from a cookie, an id,
   a sign-in or the existence of billing rows;
3. the account the request was resolved to (the usage meter, quota or a Space binding) is exactly that
   account;
4. the evidence is issued for this request's own provider-control state and nothing else
   (kalillac_finance.traffic.issue_paid_entitlement), so it cannot leak to another request.

Anything else (V1 off, no cookie, any refusal, an unavailable read, a mismatch) is not paid, and the
request keeps its FREE classification. Failures carry the exception class only. The one exception is a request that
names the account it expects (X-Kalillac-Account): a mismatch there is refused, never treated as anonymous or free
(verified_account).
"""
from __future__ import annotations

from dataclasses import dataclass
import uuid


@dataclass(frozen=True, repr=False)
class VerifiedAccount:
    """A V1-authorized account and its effective entitlement, read in one authorized transaction."""

    account_id: uuid.UUID
    effective: object                  # kalillac_accounts.entitlements.EffectiveEntitlement

    def __repr__(self):
        return "VerifiedAccount()"

    @property
    def paid(self) -> bool:
        from kalillac_accounts.entitlements import EffectiveEntitlement
        from kalillac_db.models.account_entitlement import TIER_PAID
        return (type(self.effective) is EffectiveEntitlement and self.effective.tier == TIER_PAID
                and self.effective.higher_usage_access is True)


async def verified_account(request, v1_security, cookie_name):
    """The request's V1-authorized account with its effective entitlement, or None.

    Without the expected-account header (X-Kalillac-Account, kalillac_accounts/expected_account.py) it never raises
    (cancellation aside): any refusal or failure is "not paid", as before.

    With the header, an account mismatch is never downgraded to "not paid" or anonymous (Phase 4C.2 chat account
    binding): it raises RequestRejected(409, account_changed), and the caller refuses the request before any work.
    A request that expects an account also raises when there is no live session for it (401) or the read cannot
    answer (503): it must not run anonymously instead. A request that expects no account (anonymous) is refused only
    when it presents a live session; otherwise it is anonymous, as without the header."""
    from kalillac_accounts.auth import RequestRejected, session_token_hash
    from kalillac_accounts.entitlements import effective_entitlement
    from kalillac_accounts.expected_account import ACCOUNT_CHANGED, expected_account, expects_an_account
    from kalillac_accounts.v1_security import V1SecurityUnavailable
    from kalillac_db.repositories.entitlements import get_entitlement
    if v1_security is None:
        return None
    strict = expects_an_account()
    try:
        token_hash = session_token_hash(request.cookies, cookie_name)
        if token_hash is None:
            if strict:
                raise RequestRejected(401, "not_authenticated")
            return None

        def work(session, account):
            return VerifiedAccount(account.id, effective_entitlement(get_entitlement(session, account.id),
                                                                     account.authorized_at))
        found = await v1_security.read_async(token_hash, work)
        if type(found) is VerifiedAccount and type(found.account_id) is uuid.UUID:
            return found
        if strict:
            raise RequestRejected(503, "account_unavailable")
        return None
    except RequestRejected as refused:
        if refused.code == ACCOUNT_CHANGED or (strict and expected_account() is not None):
            raise
        return None
    except V1SecurityUnavailable:
        if strict:
            raise RequestRejected(503, "account_unavailable") from None
        return None
    except Exception as error:
        print("WARN: PAID_ACCESS_READ_FAILED", type(error).__name__)
        if strict:
            raise RequestRejected(503, "account_unavailable") from None
        return None


def legacy_expectation_refusal(request, cookie_name, session_factory, now):
    """Legacy account mode (V1 off) only, and only for a request that carries the expected-account header: the
    chat's own check, in one read of the session's account (get_signed_in_user, as every legacy account route).
    None when the request may go on (as without the header), else (status, code): 409 account_changed for another
    account than expected (or a live session when none was expected), 401 when an account is expected but the
    session is not live. Synchronous: run it in a worker thread."""
    from kalillac_accounts.auth import RequestRejected, session_token_hash
    from kalillac_accounts.expected_account import expected_account, expects_an_account, refuse_unexpected_account
    from kalillac_db.repositories.accounts import get_signed_in_user
    if expected_account() is None:
        return None
    token_hash = session_token_hash(request.cookies, cookie_name)
    if token_hash is None:
        return (401, "not_authenticated") if expects_an_account() else None
    factory = session_factory()
    if factory is None:
        return (503, "account_unavailable") if expects_an_account() else None
    with factory() as session, session.begin():
        user = get_signed_in_user(session, token_hash, now)
        if user is None:
            return (401, "not_authenticated") if expects_an_account() else None
        try:
            refuse_unexpected_account(user.id)
        except RequestRejected as refused:
            return refused.status, refused.code
    return None


def resolved_account(meter_account_id, verified):
    """The account a chat request runs for: the meter's or quota's, else the V1-verified one."""
    return meter_account_id if meter_account_id is not None else (verified.account_id if verified else None)


def paid_evidence(control_request, verified, account_id):
    """PaidEntitlement evidence bound to control_request, or None unless the verified account is paid
    and is exactly account_id."""
    from kalillac_finance.traffic import issue_paid_entitlement
    if (control_request is None or type(verified) is not VerifiedAccount or account_id is None
            or account_id != verified.account_id or not verified.paid):
        return None
    return issue_paid_entitlement(control_request, verified.effective)
