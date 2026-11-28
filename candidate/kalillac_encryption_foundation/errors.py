"""Failure classes of the isolated encryption foundation.

Every failure is content-free: an exception carries a short fixed code and never a plaintext, a key, a
nonce or a ciphertext fragment. Exceptions raised while authenticating are raised ``from None``, so no
library exception (and nothing it may hold) is chained to them.

Mapping to the failure classes of the accepted architecture (correction ENCRYPTION_ARCHITECTURE.md §7, as
amended by the resolution's SUPERSEDED_SECTIONS.md):

* ``UnsupportedFormat``  -> ``UnsupportedFormat``: an unknown format byte, magic, suite or purpose.
* ``IntegrityFailure``   -> ``IntegrityFailure``: a tag failure, a size or bound violation, a decoded-field
  mismatch, a KF2 size mismatch.
* ``AlgorithmUnavailable`` -> the "refuse startup" rule of §1: the OpenSSL build lacks AES-256-GCM-SIV or a
  known-answer vector failed. There is no fallback algorithm.
* ``RandomnessUnavailable`` -> the RNG-failure rule (acceptance plan K-8): the seal is refused and nothing
  is returned.
* ``InvalidInput``       -> a caller error on the sealing side (a wrong key length, a value outside its
  purpose's bounds, a malformed context field). It is refused before any encryption.

``KeyUnavailable``, ``OwnershipMismatch``, ``StaleWriteKey`` and ``BudgetUnavailable`` belong to the key,
ownership, fence and budget authorities, which this package does not implement.
"""

from __future__ import annotations


class FoundationError(Exception):
    """Base class. ``code`` is a short fixed identifier, safe to log."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class UnsupportedFormat(FoundationError):
    pass


class IntegrityFailure(FoundationError):
    pass


class AlgorithmUnavailable(FoundationError):
    pass


class RandomnessUnavailable(FoundationError):
    pass


class InvalidInput(FoundationError, ValueError):
    pass
