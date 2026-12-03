"""Owner bearer-token authentication for the private administration API.

The token itself is never configured, stored or logged: only its SHA-256 digest, as 64 lowercase hex
characters in KALILLAC_ADMIN_TOKEN_SHA256. A missing, malformed or trivially weak digest (the digest of the
empty string) refuses startup. Every request presents `Authorization: Bearer <token>`; the presented token
is hashed and compared with hmac.compare_digest, and the same hashing and comparison run when the header is
missing or malformed, so the time taken does not depend on how a guess is wrong.
"""
from __future__ import annotations

import hashlib
import hmac
import re

TOKEN_HASH_ENV = "KALILLAC_ADMIN_TOKEN_SHA256"
MIN_TOKEN_LENGTH = 32
MAX_TOKEN_LENGTH = 512
_HEX64 = re.compile(r"[0-9a-f]{64}")
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=-]+")
_WEAK = {hashlib.sha256(b"").hexdigest()}
_PLACEHOLDER = b"kalillac-admin-no-token-presented-placeholder-value"


class AdminConfigError(RuntimeError):
    """The administration configuration is missing or invalid. The message names the setting, never its
    value."""


def parse_token_hash(value) -> bytes:
    """The configured digest as bytes, or AdminConfigError."""
    if not isinstance(value, str) or not _HEX64.fullmatch(value) or value in _WEAK or len(set(value)) < 8:
        raise AdminConfigError(f"{TOKEN_HASH_ENV} must be the SHA-256 hex digest (64 lowercase hex characters) "
                               "of a strong owner token.")
    return bytes.fromhex(value)


class TokenVerifier:
    def __init__(self, digest: bytes):
        if type(digest) is not bytes or len(digest) != 32:
            raise AdminConfigError(f"{TOKEN_HASH_ENV} is not configured.")
        self._digest = digest

    def __repr__(self):
        return "TokenVerifier()"

    def verify(self, authorization) -> bool:
        """True only for exactly `Bearer <token>` whose SHA-256 equals the configured digest."""
        token = None
        if isinstance(authorization, str) and authorization.startswith("Bearer "):
            candidate = authorization[7:]
            if MIN_TOKEN_LENGTH <= len(candidate) <= MAX_TOKEN_LENGTH and _TOKEN.fullmatch(candidate):
                token = candidate
        presented = hashlib.sha256(token.encode("ascii") if token is not None else _PLACEHOLDER).digest()
        matched = hmac.compare_digest(presented, self._digest)
        return matched and token is not None
