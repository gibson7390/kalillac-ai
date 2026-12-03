"""The administration API's boundary to billing, finance and the V1 operator authority.

Each adapter turns every result and every failure into one stable outcome code, so the HTTP layer never
sees an exception text, a provider response or a SQL statement, and an uncertain result is reported as
`outcome_unknown`, never as success. Functions another workstream provides (billing cancellation, finance
anomalies and exposure) are looked up when called, so a release without them reports `not_available`
instead of failing to start.
"""
from __future__ import annotations

from dataclasses import dataclass
import uuid

INSUFFICIENT_PRIVILEGE = "42501"

RECONCILE_COMPLETED = frozenset({"subscription_reconciled", "checkout_recovered", "checkout_open",
                                 "checkout_expired", "nothing_to_reconcile"})
RECONCILE_REFUSALS = frozenset({"ownership_mismatch", "owner_metadata_missing", "owner_metadata_mismatch",
                                "checkout_state_unrecognized", "subscription_state_unrecognized"})
CANCEL_OUTCOMES = frozenset({"scheduled", "canceled", "already_canceled", "no_subscription",
                             "provider_unavailable", "outcome_unknown"})
CANCEL_COMPLETED = frozenset({"scheduled", "canceled", "already_canceled", "no_subscription"})
CLOSURE_OUTCOMES = frozenset({"requested", "already_requested", "not_found", "security_unavailable",
                              "billing_resolution_required"})
CLOSURE_COMPLETED = frozenset({"requested", "already_requested"})


class NotConfigured(Exception):
    """The capability is not configured for this process (a stable code, the only detail)."""

    def __init__(self, code="not_configured"):
        super().__init__(code)
        self.code = code


def sqlstate(error):
    code = getattr(getattr(error, "orig", None), "sqlstate", None)
    return code if type(code) is str else None


@dataclass(frozen=True)
class CancelResult:
    outcome: str
    access_until: object = None


class BillingActions:
    """Reconciliation and cancellation through kalillac_billing.service, with this process's Stripe
    gateway and its own session factory."""

    def __init__(self, *, gateway, session_factory, allowed_price_ids, service=None):
        self.gateway = gateway
        self.session_factory = session_factory
        self.allowed_price_ids = frozenset(allowed_price_ids)
        self._service = service

    def __repr__(self):
        return "BillingActions()"

    def service(self):
        if self._service is None:
            from kalillac_billing import service
            self._service = service
        return self._service

    def reconcile(self, account_id: uuid.UUID) -> str:
        from kalillac_billing.gateway import BillingProviderError
        service = self.service()
        try:
            outcome = service.reconcile_account(account_id, gateway=self.gateway,
                                                session_factory=self.session_factory,
                                                allowed_price_ids=self.allowed_price_ids)
        except BillingProviderError:
            return "provider_unavailable"
        except service.SubscriptionStateInvalid:
            return "subscription_state_invalid"
        except service.ReconciliationConflict:
            return "reconciliation_conflict"
        except service.ReconciliationRefused as refused:
            return refused.code if refused.code in RECONCILE_REFUSALS else "reconciliation_refused"
        except service.ReconciliationBusy:
            return "reconciliation_busy"
        except Exception:
            # A failure that may have followed a commit (or a provider write) is not proof of anything.
            return "outcome_unknown"
        result = getattr(outcome, "result", None)
        return result if result in RECONCILE_COMPLETED | {"account_not_found"} else "outcome_unknown"

    def cancel(self, account_id: uuid.UUID, *, at_period_end: bool, operation_id=None) -> CancelResult:
        """The operation id (when the service accepts one) makes Stripe's idempotency key, so a resumed
        administration operation repeats the same provider request."""
        import inspect
        from kalillac_billing.gateway import BillingProviderError
        cancel = getattr(self.service(), "cancel_subscription", None)
        if cancel is None:
            raise NotConfigured("not_available")
        options = {}
        try:
            if operation_id is not None and "operation_id" in inspect.signature(cancel).parameters:
                options["operation_id"] = operation_id
        except (TypeError, ValueError):
            pass
        try:
            result = cancel(account_id, gateway=self.gateway, session_factory=self.session_factory,
                            allowed_price_ids=self.allowed_price_ids, at_period_end=at_period_end, **options)
        except LookupError:
            return CancelResult("account_not_found")
        except BillingProviderError:
            # A provider failure on a write can follow an applied change: never reported as not done.
            return CancelResult("outcome_unknown")
        except Exception:
            return CancelResult("outcome_unknown")
        outcome = getattr(result, "outcome", None)
        if outcome not in CANCEL_OUTCOMES:
            return CancelResult("outcome_unknown")
        return CancelResult(outcome, getattr(result, "access_until", None))


class OperatorActions:
    """Closure requests through the existing V1 operator authority (role P). operator_factory() builds a
    verified V1Operator (tools/v1_account_support.operator_from_settings) or raises
    V1AuthorityUnavailable; None when no operator credentials are configured for this process."""

    def __init__(self, operator_factory=None):
        self.operator_factory = operator_factory

    @property
    def configured(self):
        return self.operator_factory is not None

    def open(self):
        if self.operator_factory is None:
            raise NotConfigured("not_configured")
        from kalillac_accounts.v1_authority import V1AuthorityUnavailable
        try:
            return self.operator_factory()
        except V1AuthorityUnavailable:
            raise NotConfigured("operator_unavailable") from None
        except Exception:
            raise NotConfigured("operator_unavailable") from None

    @staticmethod
    def request_deletion(operator, *, operation_id, account_id):
        """(outcome, replayed). `outcome_unknown` when the authority could not answer: the database may or
        may not have applied it. outcome_unknown is not final (kalillac_admin.actions.RETRYABLE): a retry with
        the same administration operation id runs a fresh attempt, and the authority replays its own record of
        that operation id, so it is never applied twice."""
        from kalillac_accounts.v1_authority import V1AuthorityUnavailable
        try:
            result = operator.operate("request_deletion", operation_id=operation_id, account_id=account_id)
        except V1AuthorityUnavailable:
            return "outcome_unknown", False
        except Exception:
            return "outcome_unknown", False
        finally:
            dispose = getattr(operator, "dispose", None)
            if dispose is not None:
                try:
                    dispose()
                except Exception:
                    pass
        outcome = getattr(result, "outcome", None)
        replayed = getattr(result, "replayed", False)
        if outcome not in CLOSURE_OUTCOMES or type(replayed) is not bool:
            return "outcome_unknown", False
        return outcome, replayed


def financial_limits():
    """(FinancialLimits or None, "on" | "off" | "invalid")."""
    try:
        from kalillac_finance.config import load_financial_config
        config = load_financial_config()
    except Exception:
        return None, "invalid"
    return (None, "off") if config is None else (config.limits, "on")


def _assume_owner(session):
    """The owner role, as the ledger tool's hold commands do, with fixed operator limits."""
    from sqlalchemy import text
    if session.get_bind().dialect.name != "postgresql":
        return
    from kalillac_db.migration_roles import migration_owner_role
    session.execute(text("SET LOCAL lock_timeout = '5s'"))
    session.execute(text("SET LOCAL statement_timeout = '30s'"))
    session.execute(text(f"SET LOCAL ROLE {migration_owner_role()}"))


def set_spending_hold(session_factory, paused: bool, now) -> str:
    """paused | resumed | unchanged | not_authorized_for_spending_hold | not_available | outcome_unknown."""
    try:
        from kalillac_db.repositories import finance_spending_hold
    except Exception:
        return "not_available"
    if not hasattr(finance_spending_hold, "set_paused"):
        return "not_available"
    try:
        with session_factory() as session, session.begin():
            _assume_owner(session)
            changed = finance_spending_hold.set_paused(session, paused, now)
    except Exception as error:
        if sqlstate(error) == INSUFFICIENT_PRIVILEGE:
            return "not_authorized_for_spending_hold"
        return "outcome_unknown"
    if not changed:
        return "unchanged"
    return "paused" if paused else "resumed"
