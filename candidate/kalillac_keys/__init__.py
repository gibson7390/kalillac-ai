"""Account keys, the service gate and the encrypting-process lifecycle (Phase 4C.3B stage S4).

This package is the application's single, reviewed consumer of three accepted mechanisms, and nothing else in the
application may reference them (its isolation test pins the exact file list):

* the process key-epoch and usage-budget authority (stage S3): every DEK wrap is one wrap ticket, consumed before the
  seal and never refunded;
* the helper-process broker (stage S3): started before activation, the only way a helper process is created;
* the encryption foundation (stage S1): read-side only here (unwrapping a stored DEK, the key check value and the
  known-answer self-test). New encryption is reached only through a ticket.

What it does: loads and checks the content keyring at startup; establishes the process boundary in the accepted order
(broker, activation, verification) before the service answers a request; gives an account its first data key
(`ensure_account_key`, ND-4) and reads keys back authenticated; keeps a bounded key cache that never decides anything.
No content is encrypted at this stage, and nothing here runs unless KALILLAC_ACCOUNT_KEYS is on.

Failures carry a fixed code only: never key material, a nonce, an epoch, a digest, SQL or a driver message.
"""
from .errors import KeyOutcomeUnknown, KeyStartupRefused, KeyUnavailable

FLAG = "KALILLAC_ACCOUNT_KEYS"

__all__ = ["FLAG", "KeyOutcomeUnknown", "KeyStartupRefused", "KeyUnavailable", "account_keys_enabled"]


def account_keys_enabled(environ) -> bool:
    """Default off. Exactly the usual spellings turn it on; anything else is off."""
    return str(environ.get(FLAG, "")).strip().lower() in {"1", "true", "yes", "on"}
