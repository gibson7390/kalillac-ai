"""Owned database transactions for stage S4: the accepted S2 semantics (kalillac_db.governed), with S4's outcome classes.

Every S4 transaction (the account-key service, the operator tools) runs through `run()`:

* **One absolute monotonic deadline**, fixed by the caller before acquisition and never extended. The governed engine
  checks it, and the caller's cancellation, at every command admission: the first-use warm-up (cold acquisition),
  the checkout, BEGIN, every statement (its lock and statement limits lowered to the remaining time first) and the
  root COMMIT. Nothing is sent once it has passed.
* **Ownership.** The governed owner begins, commits and releases; business code cannot commit; a connection in an
  unknown protocol state is never returned to the pool.
* **Four outcome classes**, decided by evidence (specification 11):

  | Class | Evidence | Raised as |
  |---|---|---|
  | committed | the server acknowledged COMMIT | the work's result is returned |
  | confirmed rollback | COMMIT was never admitted: a refusal before a send (deadline, cancellation, governance), a `40P01`, `40001`, `55P03` or `57014`, or any other failure before the COMMIT admission | `KeyUnavailable` with `retryable` set |
  | definitive refusal | a fixed `KL…` SQLSTATE before COMMIT, or a refusal the work itself raised from the database's answer | `KeyUnavailable` (the code says which), or the work's own exception unchanged |
  | unknown | COMMIT was admitted and its acknowledgement was not verified | `KeyOutcomeUnknown` |

  An expired deadline is never reported as proof that nothing committed unless COMMIT was never admitted, which the
  governed engine records at the driver boundary (G1), not by a flag set before calling commit.
"""
from __future__ import annotations

import time

from .errors import KeyOutcomeUnknown, KeyStartupRefused, KeyUnavailable

# Positively known rollbacks (NR-R1): the database rolled the transaction back before COMMIT was sent.
ROLLBACK_SQLSTATES = frozenset({"40P01", "40001", "55P03", "57014"})
DEFAULT_SECONDS = 5.0
STATEMENT_CAP = 3.0


def deadline_after(seconds: float, clock=time.monotonic) -> float:
    """An absolute deadline `seconds` from now on `clock`."""
    return float(clock() + seconds)


def _sqlstate(error) -> str | None:
    origin = getattr(error, "orig", error)
    state = getattr(origin, "sqlstate", None)
    return state if type(state) is str and len(state) == 5 and state.isascii() and state.isalnum() else None


def run(engine, work, *, deadline: float, cancelled=None, read_only: bool = False, clock=time.monotonic):
    """work(session) in one owned transaction; its result once COMMIT is acknowledged. Raises KeyUnavailable (nothing
    was committed) or KeyOutcomeUnknown (COMMIT admitted, acknowledgement not verified)."""
    from kalillac_db.governed import Cancelled, DeadlineExceeded, GovernedError, UnknownCommit, run_owned_transaction
    try:
        _outcome, result = run_owned_transaction(engine, work, deadline=deadline, clock=clock,
                                                 cancelled=cancelled if cancelled is not None else (lambda: False),
                                                 cap=STATEMENT_CAP, read_only=read_only)
        return result
    except UnknownCommit:
        raise KeyOutcomeUnknown("commit_unknown") from None
    except (KeyUnavailable, KeyOutcomeUnknown, KeyStartupRefused):
        raise                                     # the work's own answer, raised before COMMIT was admitted
    except DeadlineExceeded:
        raise KeyUnavailable("deadline_exceeded", retryable=True) from None
    except Cancelled:
        raise KeyUnavailable("cancelled", retryable=True) from None
    except GovernedError:
        raise KeyUnavailable("database_refused", retryable=True) from None
    except Exception as failure:                  # noqa: BLE001 - classified by evidence, never by message
        from sqlalchemy.exc import SQLAlchemyError
        if not isinstance(failure, SQLAlchemyError):
            raise                                 # the work's own exception, before COMMIT was admitted
        state = _sqlstate(failure)
        if state is not None and state.startswith("KL"):
            raise KeyUnavailable("refused_" + state.lower()) from None
        if state in ROLLBACK_SQLSTATES:
            raise KeyUnavailable("rolled_back", retryable=True) from None
        raise KeyUnavailable("database_unavailable", retryable=True) from None
