"""Hashed sliding-window limits for support requests.

Every accepted submission counts against its keys (a request is a write, not a failed guess):
- client: the connection's client identifier (kalillac_accounts.rate_limit.client_identifier);
- email: the contact email of a signed-out request. When it is exhausted the request is still answered
  exactly like any other and still stored, flagged `throttled` for the operator: the limit reveals nothing
  about an address, and nobody can suppress another person's genuine requests by sending some with their
  address (the people writing signed out are often those whose account is closed);
- account: the signed-in account.

In-memory and single-process, like the other account limiters: replace the store with a shared atomic one
before running more than one worker. Only SHA-256 digests of the identifiers are kept.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import time

from kalillac_accounts.rate_limit import InMemoryFailureStore, LimitKey, LimitRule

CLIENT_RULE = LimitRule("support_client", 5, 3600)
EMAIL_RULE = LimitRule("support_email", 3, 3600)
ACCOUNT_RULE = LimitRule("support_account", 5, 3600)


@dataclass(frozen=True)
class SupportDecision:
    allowed: bool
    throttled: bool = False
    retry_after_seconds: int = 0


class SupportRateLimiter:
    def __init__(self, clock=time.monotonic, store=None, *, client_rule=CLIENT_RULE, email_rule=EMAIL_RULE,
                 account_rule=ACCOUNT_RULE):
        self._clock = clock
        self._store = store if store is not None else InMemoryFailureStore()
        self._rules = {"client": client_rule, "email": email_rule, "account": account_rule}

    def _key(self, kind, value):
        rule = self._rules[kind]
        digest = hashlib.sha256((rule.scope + "\0" + value).encode("utf-8")).hexdigest()
        return (LimitKey(rule, digest),)

    def _count(self, keys):
        now = self._clock()
        decision = self._store.begin(keys, now)
        if decision.allowed:
            self._store.finish(keys, now, failed=True)
        return decision

    def signed_out(self, client, email):
        public = self._count(self._key("client", client))
        if not public.allowed:
            return SupportDecision(False, retry_after_seconds=public.retry_after_seconds)
        return SupportDecision(True, throttled=not self._count(self._key("email", email)).allowed)

    def signed_in(self, client, account_id):
        public = self._count(self._key("client", client))
        if not public.allowed:
            return SupportDecision(False, retry_after_seconds=public.retry_after_seconds)
        account = self._count(self._key("account", str(account_id)))
        if not account.allowed:
            return SupportDecision(False, retry_after_seconds=account.retry_after_seconds)
        return SupportDecision(True)
