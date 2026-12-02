"""Fixed-code failures of the account-key layer. No message ever carries a value."""
from __future__ import annotations

# The database's lifecycle answers: a decision about the account, not a failure. Repeating the same call gives the
# same answer until the account itself changes, so a backfill may record it and move on.
POLICY_REFUSALS = frozenset({"account_not_found", "deletion_pending", "account_suspended", "account_inactive"})


class _Coded(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class KeyStartupRefused(_Coded):
    """The process must not serve: a startup check or the process boundary failed (fatal, L-2)."""


class KeyUnavailable(_Coded):
    """No key can be returned for this request, and nothing was committed: a definitive refusal (`terminal` when the
    account's lifecycle refuses it) or a known rollback or temporary failure (`retryable`)."""

    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.retryable = bool(retryable)

    @property
    def terminal(self) -> bool:
        return self.code in POLICY_REFUSALS


class KeyOutcomeUnknown(_Coded):
    """A provisioning transaction's COMMIT was admitted and its outcome is not known. Nothing is assumed; the same call
    may be repeated, because provisioning is idempotent and reports the durable state."""
