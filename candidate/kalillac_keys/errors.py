"""Fixed-code failures of the account-key layer. No message ever carries a value."""
from __future__ import annotations


class _Coded(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class KeyStartupRefused(_Coded):
    """The process must not serve: a startup check or the process boundary failed (fatal, L-2)."""


class KeyUnavailable(_Coded):
    """No key can be returned for this request: refused before anything was written or decided."""


class KeyOutcomeUnknown(_Coded):
    """A provisioning transaction's COMMIT was sent and its outcome is not known. Nothing is assumed; the same call
    may be repeated, because provisioning is idempotent and reports the durable state."""
