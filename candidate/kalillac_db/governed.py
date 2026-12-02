"""Governed database execution for the Space transaction runner (Phase 4C.3B S2).

The application implementation of the independently accepted ND-5F contract
(encryption-nd5-batch-atomicity-correction/IMPLEMENTATION_CONTRACT.md), adapted from its accepted prototype.

Scope: only the Space transaction runner (kalillac_spaces.router.run_transaction) uses this module, and only when
KALILLAC_GOVERNED_SPACES is on. The application's existing engines (P1 runtime, P2 V1 authority, P3 registration)
are never modified. This module is imported only when governed Spaces are enabled; while it is not imported there is
no process-wide change at all.

Model
-----
* A dedicated governed engine owns its own small pool. Every physical connection in it is a GovernedConnection
  (a psycopg Connection subclass) created by this module's connector. No ungoverned caller borrows from it.
* Every connection-level command passes G1 (GovernedConnection._exec_command). Every statement send passes G2. The
  only process-wide changes are pass-through wrappers on four pinned psycopg methods (BaseCursor._execute_send,
  ClientCursorMixin._execute_send, BasePipeline.__init__ and BasePipeline._enter_gen), each acting only on a
  GovernedConnection. They are installed only when the version and signature pins match.
* In the active phase a statement is sent only under an approval bound to the exact cursor, statement object,
  parameter object and SQLAlchemy context, created by the governed dialect's do_execute and cleared in finally.
* Every other driver entry point that can send or change driver state is refused before it does anything.
  SQLAlchemy executemany runs as one approved statement per parameter set, for rowcount-only INSERT, UPDATE and
  DELETE only; any failure inside a batch makes the attempt irreversibly ineligible for COMMIT.
* COMMIT is sent only under a one-shot token created by the governed dialect's do_commit while the owner has armed
  its root transaction after the final flush; both do_commit and G1 refuse an ineligible attempt.
* Record ownership lives in the pool's own map and is cleared in both directions before a record is queued again.

Not claimed: protection against hostile code running inside the same process (raw access to the driver connection
is excluded by the static boundary check, tools/check_governed_boundary.py, not at run time).
"""
from __future__ import annotations

import contextvars
import inspect
import ipaddress
import math
import os
import re
import sys
import threading
import time
import types
import weakref
from dataclasses import dataclass, field
from importlib import metadata as _metadata

import psycopg
import sqlalchemy
from psycopg import _connection_base, _cursor_base, _pipeline_base, client_cursor, pq
from psycopg._conninfo_attempts import conninfo_attempts
from psycopg.conninfo import make_conninfo
from sqlalchemy import create_engine, event, text
from sqlalchemy import exc as sa_exc
from sqlalchemy.dialects import registry
from sqlalchemy.dialects.postgresql.psycopg import PGDialect_psycopg
from sqlalchemy.orm import Session
from sqlalchemy.pool import QueuePool
from sqlalchemy.util import queue as sqla_queue

# --- Pins -----------------------------------------------------------------------------------------------------
# The accepted runtime: these distributions at exactly these versions, and psycopg running its binary backend (the
# psycopg-binary wheel's compiled pq module). Every wrapper below and every governed engine depends on all of them.
PINNED = {"psycopg": "3.3.6", "sqlalchemy": "2.0.54"}
PINNED_DISTRIBUTIONS = {"psycopg": "3.3.6", "psycopg-binary": "3.3.6", "SQLAlchemy": "2.0.54"}
PINNED_IMPL = "binary"
PINNED_PQ_MODULE = "psycopg_binary.pq"
PINNED_SIGNATURES = {
    "BaseCursor._execute_send": (_cursor_base.BaseCursor._execute_send,
        "(self, query: 'PostgresQuery', *, force_extended: 'bool' = False, binary: 'bool | None' = None) -> 'None'"),
    "BaseCursor._start_query": (_cursor_base.BaseCursor._start_query,
        "(self, query: 'Query | None' = None) -> 'PQGen[None]'"),
    "BaseCursor._convert_query": (_cursor_base.BaseCursor._convert_query,
        "(self, query: 'Query', params: 'Params | None' = None) -> 'PostgresQuery'"),
    "ClientCursorMixin._execute_send": (client_cursor.ClientCursorMixin._execute_send,
        "(self, query: 'PostgresQuery', *, force_extended: 'bool' = False, binary: 'bool | None' = None) -> 'None'"),
    "BasePipeline.__init__": (_pipeline_base.BasePipeline.__init__, "(self, conn: 'BaseConnection[Any]') -> 'None'"),
    "BasePipeline._enter_gen": (_pipeline_base.BasePipeline._enter_gen, "(self) -> 'PQGen[None]'"),
    "BaseConnection._exec_command": (_connection_base.BaseConnection._exec_command,
        "(self, command: 'QueryNoTemplate', result_format: 'pq.Format' = <Format.TEXT: 0>) -> 'PQGen[PGresult | None]'"),
    "Connection.pipeline": (psycopg.Connection.pipeline, "(self) -> 'Iterator[Pipeline]'"),
    "Connection._pipeline_nolock": (psycopg.Connection._pipeline_nolock, "(self) -> 'Iterator[Pipeline]'"),
    "QueuePool._do_get": (QueuePool._do_get, "(self) -> 'ConnectionPoolEntry'"),
    "QueuePool._do_return_conn": (QueuePool._do_return_conn, "(self, record: 'ConnectionPoolEntry') -> 'None'"),
    "PGDialect_psycopg.do_execute": (PGDialect_psycopg.do_execute, "(self, cursor, statement, parameters, context=None)"),
    "PGDialect_psycopg.do_execute_no_params": (PGDialect_psycopg.do_execute_no_params,
                                               "(self, cursor, statement, context=None)"),
    "PGDialect_psycopg.do_executemany": (PGDialect_psycopg.do_executemany,
                                         "(self, cursor, statement, parameters, context=None)"),
    "PGDialect_psycopg.do_commit": (PGDialect_psycopg.do_commit, "(self, dbapi_connection)"),
}


def _distribution_version(name: str):
    try:
        return _metadata.version(name)
    except _metadata.PackageNotFoundError:
        return None


def _pin_problems() -> list[str]:
    """Every way the running stack differs from the accepted one. Messages carry versions and identifiers only."""
    problems = []
    if psycopg.__version__ != PINNED["psycopg"]:
        problems.append(f"psycopg {psycopg.__version__} (pinned {PINNED['psycopg']})")
    if sqlalchemy.__version__ != PINNED["sqlalchemy"]:
        problems.append(f"sqlalchemy {sqlalchemy.__version__} (pinned {PINNED['sqlalchemy']})")
    for dist, want in PINNED_DISTRIBUTIONS.items():
        got = _distribution_version(dist)
        if got != want:
            problems.append(f"distribution {dist} {got or 'missing'} (pinned {want})")
    impl = getattr(pq, "__impl__", None)
    if impl != PINNED_IMPL:
        problems.append(f"psycopg implementation {impl!r} (pinned {PINNED_IMPL!r})")
    # The backend actually in use, not only its self-reported name: the libpq wrapper classes must come from the
    # psycopg-binary wheel's compiled module, and that wheel must report the pinned version.
    pq_module = getattr(getattr(pq, "PGconn", None), "__module__", None)
    if pq_module != PINNED_PQ_MODULE:
        problems.append(f"psycopg backend module {pq_module!r} (pinned {PINNED_PQ_MODULE!r})")
    binary = sys.modules.get("psycopg_binary")
    binary_version = getattr(binary, "__version__", None) if binary is not None else None
    if binary_version != PINNED_DISTRIBUTIONS["psycopg-binary"]:
        problems.append(f"psycopg_binary module {binary_version or 'not loaded'} "
                        f"(pinned {PINNED_DISTRIBUTIONS['psycopg-binary']})")
    for name, (fn, expected) in PINNED_SIGNATURES.items():
        try:
            actual = str(inspect.signature(fn))
        except (TypeError, ValueError):
            actual = "<unavailable>"
        if actual != expected:
            problems.append(f"signature of {name} changed")
    return problems


PIN_PROBLEMS = tuple(_pin_problems())
PINS_OK = not PIN_PROBLEMS          # if False: no wrapper is installed and every governed engine refuses

_TEST_MODE = os.environ.get("KALILLAC_GOVERNED_TEST_CONTROLS") == "1"
TRACE = os.environ.get("KALILLAC_GOVERNED_TRACE") == "1"

# Negative controls flip these, only in a test process started with KALILLAC_GOVERNED_TEST_CONTROLS=1. In every other
# process they are read-only mappings, so no runtime code can weaken a mechanism.
_DEFAULT_CONTROLS = {
    "approval_binding": True,         # G2 requires the approval's converted query, not only the cursor
    "begin_requires_approval": True,  # G1 admits the active-phase BEGIN only for the approved statement
    "pipeline_refusal": True,         # the subclass pipeline overrides refuse
    "endpoint_validation": True,      # the effective target is validated at every connect
    "owner_token": True,              # COMMIT requires the owner token
    "clear_before_put": True,         # ownership is cleared before a record re-enters the queue
    "absolute_deadline": True,        # every admission checks the uncapped absolute deadline
    "refresh_resample": True,         # the refresh re-samples after each delayed reply
    "refresh_compensation": True,     # the refresh lowers the value sent by the smallest observed round trip
    "per_row_executemany": True,      # SQLAlchemy executemany runs as one approved statement per parameter set
    "pipeline_init_guard": True,      # BasePipeline.__init__ refuses governed connections (every entry route)
    "pipeline_enter_guard": True,     # BasePipeline._enter_gen refuses governed connections (second layer)
    "owner_map": True,                # record ownership lives in the pool's own map, not in record.info
    "refresh_final_comparison": True, # the refresh compares the sample taken after its last reply
    "executemany_scope": True,        # per-row executemany only for rowcount-only INSERT/UPDATE/DELETE
    "batch_failure_marker": True,     # a failed governed batch makes the attempt irreversibly COMMIT-ineligible
}
_DEFAULT_HOOKS = {"after_put_before_clear": None, "on_queue_get": None}
CONTROLS = dict(_DEFAULT_CONTROLS) if _TEST_MODE else types.MappingProxyType(dict(_DEFAULT_CONTROLS))
TEST_HOOKS = dict(_DEFAULT_HOOKS) if _TEST_MODE else types.MappingProxyType(dict(_DEFAULT_HOOKS))


def reset_test_controls() -> None:
    """Tests only: restore every control and hook (refused outside a test-controls process)."""
    if not _TEST_MODE:
        raise RuntimeError("governed test controls are not enabled in this process")
    CONTROLS.clear()
    CONTROLS.update(_DEFAULT_CONTROLS)
    TEST_HOOKS.clear()
    TEST_HOOKS.update(_DEFAULT_HOOKS)


# Diagnostics (the opt-in trace, refusal messages, governed exception messages and reprs) use a closed vocabulary:
# constant phrases, phases, numbers, type names and one of these statement keywords. They never carry SQL text,
# parameter values, credentials, customer content or connection targets. A statement whose first word is not one
# of these keywords is labelled OTHER, so not even a single word of free text can reach a diagnostic.
_KEYWORDS = frozenset({
    "ABORT", "ALTER", "ANALYZE", "BEGIN", "CALL", "CHECKPOINT", "CLOSE", "CLUSTER", "COMMENT", "COMMIT", "COPY",
    "CREATE", "DEALLOCATE", "DECLARE", "DELETE", "DISCARD", "DO", "DROP", "END", "EXECUTE", "EXPLAIN", "FETCH",
    "GRANT", "IMPORT", "INSERT", "LISTEN", "LOAD", "LOCK", "MERGE", "MOVE", "NOTIFY", "PREPARE", "REASSIGN",
    "REFRESH", "REINDEX", "RELEASE", "RESET", "REVOKE", "ROLLBACK", "SAVEPOINT", "SECURITY", "SELECT", "SET",
    "SHOW", "START", "TABLE", "TRUNCATE", "UNLISTEN", "UPDATE", "VACUUM", "VALUES", "WITH"})


def _kw(statement) -> str:
    """The statement's first keyword from a closed vocabulary (or OTHER, or ? for none): never its text."""
    if isinstance(statement, (bytes, bytearray)):
        statement = bytes(statement).decode("ascii", "replace")
    if not isinstance(statement, str):
        return "OTHER"
    m = re.match(r"\s*([A-Za-z]+)", statement)
    if not m:
        return "?"
    word = m.group(1).upper()
    return word if word in _KEYWORDS else "OTHER"


_SETLOCAL_ANY_LIMIT = re.compile(r"\s*SET\s+LOCAL\s+(lock_timeout|statement_timeout)\b", re.I)
_SETLOCAL_LIMIT = re.compile(r"\s*SET\s+LOCAL\s+(lock_timeout|statement_timeout)\s*=\s*'(\d+)ms'\s*$", re.I)

COLD_PROBES = frozenset({b"select pg_catalog.version()", b"select current_schema()",
                         b"show transaction isolation level", b"show standard_conforming_strings"})
PING = b";"
_ALLOWED = re.compile(r"\s*(?:(?:SELECT|INSERT|UPDATE|DELETE|WITH)\b|SET\s+(?:LOCAL|TRANSACTION)\b)", re.I)
_SET = re.compile(r"\s*SET\b", re.I)
_ROWCOUNT_DML = re.compile(r"\s*(?:INSERT|UPDATE|DELETE)\b", re.I)
_RETURNING = re.compile(r"\bRETURNING\b", re.I)
MIN_REMAINING = 0.001          # admissions need at least 1 ms of the absolute deadline
REFRESH_TOLERANCE_MS = 2
REFRESH_ROUNDS = 3
COMPENSATION_CAP_MS = 5
SLICE = 0.05


# --- Errors and their public meaning ----------------------------------------------------------------------------
class GovernedError(Exception):
    public = (503, "database_unavailable")


class Refused(GovernedError):
    pass


class Ungovernable(Refused):
    pass


class CommitIneligible(Refused):
    """The root COMMIT was refused because an earlier governed batch in this attempt failed."""


class DeadlineExceeded(GovernedError):
    public = (504, "request_timeout")


class Cancelled(GovernedError):
    public = (499, "request_cancelled")


class UnknownCommit(GovernedError):
    pass


_CURRENT: contextvars.ContextVar["Attempt | None"] = contextvars.ContextVar("kalillac_attempt", default=None)


def current_attempt():
    return _CURRENT.get()


@dataclass(repr=False)
class Approval:
    cursor: weakref.ref
    statement: object
    params: object
    context: object
    converted: object = None
    begin_ok: bool = False

    def __repr__(self):                         # never the statement, its parameters or the converted query
        return f"Approval({_kw(self.statement)}, begin_ok={self.begin_ok})"


@dataclass(repr=False)
class Attempt:
    engine: "GovernedEngine"
    kind: str = "request"                 # request | cleanup | startup
    deadline_s: float = 5.0
    cap: float = 3.0
    cancelled: object = field(default=lambda: False)
    clock: object = time.monotonic
    budget: object = None                 # a RequestBudget: its absolute deadline, clock and cancellation govern
    deadline_error: object = None         # exception class raised on expiry (the budget's own, for Space requests)
    cancel_error: object = None           # exception class raised on cancellation
    absolute_deadline: float | None = None  # without a budget: one absolute deadline shared by warm-up and work
    # state
    phase: str = "acquire"                # setup | acquire | active | committing | commit_admitted | done
    record: object = None
    pool: object = None                   # the governed pool whose owner map holds this attempt's record
    current: object = None                # the one current physical connection
    sa_conn: object = None
    approval: Approval | None = None
    begun: set = field(default_factory=set)
    setup_seen: set = field(default_factory=set)
    ended: bool = False
    active_admissions: int = 0
    armed: bool = False
    token: object = None
    commit_admitted: bool = False
    commit_result: tuple | None = None
    commit_error: BaseException | None = None
    rollback_ack: bool = False
    no_work: bool = False
    refusals: list = field(default_factory=list)
    limits_ms: int | None = None
    checkout_started: bool = False
    cancel_sent: bool = False
    trace: list = field(default_factory=list)
    post_ack_failures: list = field(default_factory=list)
    _ineligible: tuple | None = None      # (reason, first failure); write-once, never cleared in this attempt

    def __repr__(self):
        # Content-free: no approval, trace, stored failure, budget or connection object is rendered (S2-4).
        return (f"Attempt(kind={self.kind}, phase={self.phase}, admissions={self.active_admissions}, "
                f"outcome={self.outcome_evidence()}, refusals={len(self.refusals)})")

    def __post_init__(self):
        if self.budget is not None:
            budget = self.budget
            self.clock = budget.clock
            self.cancelled = lambda: budget.cancelled
            self.deadline = budget.deadline           # the request's absolute deadline, never reset
        elif self.absolute_deadline is not None:
            self.deadline = self.absolute_deadline
        else:
            self.deadline = self.clock() + self.deadline_s
        self.limit_values = {}

    # COMMIT eligibility
    @property
    def commit_ineligible(self):
        """(reason, original failure) once anything made this attempt ineligible for COMMIT, otherwise None.
        Read-only: there is no setter and no reset path, so neither application exception handling nor later
        successful statements can restore eligibility within the attempt."""
        return self._ineligible

    def mark_commit_ineligible(self, reason: str, failure: BaseException):
        if not CONTROLS["batch_failure_marker"]:
            return                                # negative control: the original, reversible behaviour
        if self._ineligible is None:              # the first failure is kept: it is the original classification
            self._ineligible = (reason, failure)
            self.note("ineligible", reason, type(failure).__name__)

    def refuse_ineligible_commit(self, where: str):
        why = f"COMMIT refused at the {where}: {self._ineligible[0]} earlier in this attempt"
        self.refusals.append(why)
        self.note("refuse", why)
        raise CommitIneligible(why)

    # time
    def remaining(self) -> float:
        return self.deadline - self.clock()

    def limit_ms(self) -> int:
        """Per-statement limit: the absolute remainder capped by the per-call cap (the baseline select_call_timeout)."""
        return max(1, math.ceil(min(self.remaining(), self.cap) * 1000))

    def check_time(self, what: str) -> None:
        if self.cancelled():
            self.note("refuse", what, "cancelled")
            raise self.cancel_error() if self.cancel_error is not None else Cancelled(what)
        if CONTROLS["absolute_deadline"] and self.remaining() < MIN_REMAINING:
            # Under 1 ms is refused even though the budget's own ensure_open() would still pass (> 0): 504.
            self.note("refuse", what, "deadline")
            raise self.deadline_error() if self.deadline_error is not None else DeadlineExceeded(what)

    def note(self, kind, what, detail=""):
        """Optional trace (KALILLAC_GOVERNED_TRACE=1): kinds, phases, keywords and timings only. Never SQL text,
        parameter values, credentials, customer content or connection targets."""
        if TRACE:
            self.trace.append((time.monotonic(), self.phase, kind, what, detail))

    def record_limit(self, name: str, ms: int) -> None:
        self.limit_values[name] = ms
        self.limits_ms = max(self.limit_values.values())

    def refuse(self, why: str, conn=None):
        self.refusals.append(why)
        self.note("refuse", why)
        raise Refused(why)

    # context
    def __enter__(self):
        if self.kind != "startup":
            self.engine.attempts += 1
        self._token = _CURRENT.set(self)
        return self

    def __exit__(self, *exc):
        try:
            if self.sa_conn is not None and not getattr(self, "released", False):
                self.release(force_dispose=True)
        finally:
            _CURRENT.reset(self._token)
        return False

    # acquisition
    def checkout(self):
        self.check_time("before checkout")
        self.engine.fence(self, "before checkout")
        conn = self.engine.sa.connect()
        self.sa_conn = conn
        dbapi = conn.connection.dbapi_connection
        try:
            self.check_time("on return to the owner")
        except GovernedError:
            self.release()
            raise
        if dbapi is not self.current or dbapi.pgconn.transaction_status != pq.TransactionStatus.IDLE \
                or dbapi.autocommit:
            self.refusals.append("connection not clean on return")
            self.release(force_dispose=True)
            raise Refused("connection not clean on return")
        try:
            self.engine.activate(self)            # the final admission decision for the ownership transfer
        except Exception:                         # Refused (503) and the budget's 499/504 alike
            self.release(force_dispose=True)
            raise
        return conn

    # the baseline bound_phase, recorded
    def apply_limits(self, session):
        ms = self.limit_ms()
        session.execute(text(f"SET LOCAL lock_timeout = '{ms}ms'"))
        self.check_time("after lock_timeout")
        ms2 = self.limit_ms()
        session.execute(text(f"SET LOCAL statement_timeout = '{ms2}ms'"))
        self.check_time("after statement_timeout")
        self.limits_ms = max(ms, ms2)
        self.limit_values = {"lock_timeout": ms, "statement_timeout": ms2}

    # ownership
    def unbind(self, why: str):
        """Clear this attempt's ownership in both directions. Idempotent, and it only ever removes entries that
        name this attempt, so a former owner can never clear a later borrower's ownership."""
        rec, cur, pool = self.record, self.current, getattr(self, "pool", None)
        if rec is not None and pool is not None:
            pool._kalillac_forget(rec, self)
        if rec is not None and rec.info.get("kalillac_owner") is self:
            rec.info.pop("kalillac_owner", None)
        if cur is not None and getattr(cur, "_kalillac_owner", None) is self:
            cur._kalillac_owner = None
        self.record, self.current = None, None
        self.note("unbind", why)
        self.unbound_at = time.monotonic()

    def _released_by_pool(self, record):
        """Called by the pool, before the record is queued, when it takes the record back from this attempt."""
        if self.record is record or self.record is None:
            self.unbind("pool return")

    def outcome_evidence(self) -> str:
        if self.commit_result is not None and self.commit_result == (pq.ExecStatus.COMMAND_OK, b"COMMIT"):
            return "committed"
        if self.commit_admitted:
            return "unknown"
        if self.no_work:
            return "no_work"
        return "confirmed_rollback" if self.rollback_ack else "not_committed"

    def release(self, force_dispose: bool = False):
        """Fix evidence, unbind, then return or invalidate. Never raises after a verified commit."""
        self.released = True
        if getattr(self.engine, "closed", False):
            force_dispose = True                  # after shutdown nothing is returned to the pool
        conn, dbapi = self.sa_conn, self.current
        outcome = self.outcome_evidence()
        clean = (not force_dispose and not self.refusals and not self.cancel_sent and dbapi is not None
                 and not dbapi.closed and dbapi.pgconn.transaction_status == pq.TransactionStatus.IDLE
                 and not dbapi.autocommit)
        # IDLE alone is not enough after work: reuse needs a verified COMMIT or an acknowledged ROLLBACK.
        reusable = clean and (self.active_admissions == 0 or outcome in ("committed", "confirmed_rollback"))
        self.disposition = "returned" if reusable else "invalidated"
        self.unbind("release:" + self.disposition)
        try:
            if conn is not None:
                if not reusable:
                    conn.invalidate()
                conn.close()
        except Exception as failure:            # noqa: BLE001 - recorded, never masks a verified commit
            self.post_ack_failures.append(type(failure).__name__)
            self.note("post-release failure", type(failure).__name__)
        self.phase = "done"
        return outcome


# --- G2: the statement send (class-level, pass-through unless governed) --------------------------------------------
_orig_execute_send = _cursor_base.BaseCursor._execute_send
_orig_client_execute_send = client_cursor.ClientCursorMixin._execute_send


def _owner(conn):
    return getattr(conn, "_kalillac_owner", None)


def _resume(gen, step):
    """Continue a generator whose first step already ran (`yield from` semantics, values and exceptions forwarded)."""
    kind, value = step
    if kind == "return":
        return value
    while True:
        try:
            sent = yield value
        except GeneratorExit:
            gen.close()
            raise
        except BaseException as exc:                   # noqa: BLE001 - forwarded to the inner generator
            try:
                value = gen.throw(exc)
            except StopIteration as stop:
                return stop.value
        else:
            try:
                value = gen.send(sent)
            except StopIteration as stop:
                return stop.value


def _dispose_refusal(conn, why):
    a = _owner(conn)
    if a is not None:
        a.refuse(why)
    conn._kalillac_refused = True
    raise Refused(why)


def _g2(self, query, *, force_extended=False, binary=None):
    conn = self._conn
    if type(conn) is not GovernedConnection:
        return _orig_execute_send(self, query, force_extended=force_extended, binary=binary)
    a = _owner(conn)
    data = bytes(query.query)
    if a is None or a.current is not conn:
        _dispose_refusal(conn, "statement send on an unowned or non-current governed connection")
    a.check_time("statement send")
    if conn._pipeline is not None:
        a.refuse("statement send inside a pipeline")
    autocommit = conn.autocommit
    governed_cursor = type(self) is GovernedCursor
    if a.phase == "setup":
        if not (governed_cursor and not autocommit and data in COLD_PROBES and data not in a.setup_seen):
            a.refuse(f"setup send not in the cold-start contract: {_kw(data)}")
        a.setup_seen.add(data)
    elif a.phase == "acquire":
        ok = governed_cursor and ((data == PING and autocommit)
                                  or (data in a.engine.role_checks and not autocommit))
        if not ok:
            a.refuse(f"acquire send not allowed: {_kw(data)}")
    elif a.phase == "active":
        ap = a.approval
        bound = ap is not None and ap.cursor() is self and (
            ap.converted is query if CONTROLS["approval_binding"] else True)
        if not (governed_cursor and not autocommit and bound):
            a.refuse(f"unapproved statement send: {_kw(data)}")
        a.approval = None                         # single use: a second send in the same call is refused
        a.active_admissions += 1
    else:
        a.refuse(f"statement send in phase {a.phase}")
    if a.phase in ("setup", "acquire"):
        # A pending acquisition (first-connect initialization, the checkout ping, a role check): admitted only
        # through the engine's shutdown boundary, which holds its state lock across the closed check and the
        # driver's non-blocking submission, never while waiting for the reply.
        def submit():
            _orig_execute_send(self, query, force_extended=True, binary=binary)
            conn.pgconn.flush()                   # one non-blocking flush attempt; the rest is psycopg's own wait
        a.engine.admit_send(a, conn, a.phase, "statement send", _kw(data), submit)
        return None
    a.note("admit", "statement", _kw(data))      # an owned transaction (active phase) drains: no shutdown lock
    return _orig_execute_send(self, query, force_extended=True, binary=binary)


def _g2_client(self, query, *, force_extended=False, binary=None):
    if type(self._conn) is GovernedConnection:
        _dispose_refusal(self._conn, "ClientCursor send on a governed connection")
    return _orig_client_execute_send(self, query, force_extended=force_extended, binary=binary)


if PINS_OK:
    _cursor_base.BaseCursor._execute_send = _g2
    client_cursor.ClientCursorMixin._execute_send = _g2_client


# --- The shared pipeline entry (class-level, pass-through unless governed) ---------------------------------------
# Every route into pipeline mode constructs a BasePipeline and enters it through BasePipeline._enter_gen:
# Connection.pipeline(), the internal executemany _pipeline_nolock(), and the public psycopg.Pipeline(conn)
# constructor. Refusing in the constructor means no pipeline object exists, so its __exit__ (which queues Sync and
# Flush) can never run; the enter guard is a second layer for an object built by any other means.
_orig_pipeline_init = _pipeline_base.BasePipeline.__init__
_orig_pipeline_enter_gen = _pipeline_base.BasePipeline._enter_gen


def _pipeline_init(self, conn, *args, **kwargs):
    if type(conn) is GovernedConnection and CONTROLS["pipeline_init_guard"]:
        _dispose_refusal(conn, "pipeline entry on a governed connection")
    return _orig_pipeline_init(self, conn, *args, **kwargs)


def _pipeline_enter_gen(self):
    if type(self._conn) is GovernedConnection and CONTROLS["pipeline_enter_guard"]:
        _dispose_refusal(self._conn, "pipeline entry on a governed connection")
    return (yield from _orig_pipeline_enter_gen(self))


if PINS_OK:
    _pipeline_base.BasePipeline.__init__ = _pipeline_init
    _pipeline_base.BasePipeline._enter_gen = _pipeline_enter_gen


# --- The governed cursor and connection (subclasses: only governed connections are affected) ---------------------
class GovernedCursor(psycopg.Cursor):
    _kalillac_many_rowcount = None

    @property
    def rowcount(self):
        many = self._kalillac_many_rowcount
        return many if many is not None else psycopg.Cursor.rowcount.__get__(self)

    def _start_query(self, query=None):
        a = _owner(self._conn)
        if a is not None and a.phase == "active":
            ap = a.approval
            if ap is not None and ap.cursor() is self and query is ap.statement:
                ap.begin_ok = True
        yield from super()._start_query(query)

    def _convert_query(self, query, params=None):
        pgq = super()._convert_query(query, params)
        a = _owner(self._conn)
        if a is not None and a.phase == "active":
            ap = a.approval
            if ap is not None and ap.cursor() is self and query is ap.statement and params is ap.params:
                ap.converted = pgq
        return pgq

    def executemany(self, *a, **k):
        _dispose_refusal(self._conn, "executemany on a governed connection")

    def stream(self, *a, **k):
        _dispose_refusal(self._conn, "stream on a governed connection")

    def copy(self, *a, **k):
        _dispose_refusal(self._conn, "copy on a governed connection")


class GovernedConnection(psycopg.Connection):
    _kalillac_owner = None
    _kalillac_refused = False

    # G1: every connection-level command, checked on first resume
    def _exec_command(self, command, result_format=pq.Format.TEXT):
        a = _owner(self)
        cmd = command if isinstance(command, bytes) else None
        if cmd == b"ROLLBACK":
            result = yield from super()._exec_command(command, result_format)
            if a is not None:
                if result is not None and result.command_status == b"ROLLBACK":
                    a.rollback_ack = True
                if a.phase in ("active", "committing"):
                    a.ended = True
                a.note("admit", "ROLLBACK", "acknowledged" if a.rollback_ack else "")
            return result
        # The label is derived before any check, so every refusal below (expiry, cancellation, interface) and its
        # trace carry the keyword only, never the command text (S2-4).
        label = "command " + _kw(cmd if cmd is not None else command)
        if a is None or a.current is not self:
            _dispose_refusal(self, "command on an unowned or non-current governed connection")
        a.check_time(label)
        if cmd is not None and cmd == self._get_tx_start_command():
            if a.phase in ("setup", "acquire"):
                if a.phase in a.begun:
                    a.refuse(f"second BEGIN in {a.phase}")
            elif a.phase == "active":
                if a.ended:
                    a.refuse("BEGIN after the business transaction ended")
                ap = a.approval
                if CONTROLS["begin_requires_approval"] and not (ap is not None and ap.begin_ok):
                    a.refuse("implicit BEGIN without an approved statement")
                if "active" in a.begun:
                    a.refuse("second BEGIN in active")
                a.active_admissions += 1
            else:
                a.refuse(f"BEGIN in phase {a.phase}")
            a.begun.add(a.phase)
            if a.phase in ("setup", "acquire"):
                # A pending acquisition: the closed check and psycopg's synchronous, non-blocking send_query (its
                # generator's first step, before any wait) happen under the engine's state lock; the reply is
                # awaited outside it.
                gen = super()._exec_command(command, result_format)
                step = a.engine.admit_command(a, self, a.phase, label, gen)
                return (yield from _resume(gen, step))
            a.note("admit", "BEGIN")
            return (yield from super()._exec_command(command, result_format))
        if cmd == b"COMMIT":
            if CONTROLS["batch_failure_marker"] and a.commit_ineligible is not None:
                a.token = None                      # the authoritative send boundary refuses as well
                a.refuse_ineligible_commit("G1")
            if CONTROLS["owner_token"] and a.token is not self:
                a.refuse("COMMIT without the owner's token")
            a.token = None
            if self.pgconn.transaction_status != pq.TransactionStatus.INTRANS:
                a.refuse("COMMIT outside an open transaction")
            a.commit_admitted, a.phase = True, "commit_admitted"
            a.note("admit", "COMMIT")
            try:
                result = yield from super()._exec_command(command, result_format)
            except BaseException as failure:
                a.commit_error = failure
                raise
            a.commit_result = (result.status, result.command_status) if result is not None else None
            a.ended = True
            a.note("ack", "COMMIT", repr(a.commit_result))
            return result
        a.refuse("connection command not allowed: " + label)

    # entry points refused before any state change or send
    def _refuse_entry(self, what):
        _dispose_refusal(self, f"{what} on a governed connection")

    @staticmethod
    def _gen_refuse(conn, what):
        _dispose_refusal(conn, what)
        yield  # pragma: no cover

    def pipeline(self):
        if CONTROLS["pipeline_refusal"]:
            self._refuse_entry("pipeline")
        return super().pipeline()

    def _pipeline_nolock(self):
        if CONTROLS["pipeline_refusal"]:
            self._refuse_entry("pipeline (internal executemany)")
        return super()._pipeline_nolock()

    def transaction(self, *a, **k):
        self._refuse_entry("transaction()")

    def tpc_begin(self, *a, **k):
        self._refuse_entry("tpc_begin")

    def tpc_prepare(self, *a, **k):
        self._refuse_entry("tpc_prepare")

    def tpc_commit(self, *a, **k):
        self._refuse_entry("tpc_commit")

    def tpc_rollback(self, *a, **k):
        self._refuse_entry("tpc_rollback")

    def tpc_recover(self, *a, **k):
        self._refuse_entry("tpc_recover")

    def execute(self, *a, **k):
        self._refuse_entry("Connection.execute")

    def _deallocate(self, name):
        return self._gen_refuse(self, "DEALLOCATE")

    def cursor(self, name="", *, binary=False, row_factory=None, scrollable=None, withhold=False):
        if name or scrollable is not None or withhold:
            self._refuse_entry("server-side cursor")
        return super().cursor(binary=binary, row_factory=row_factory)

    def cancel(self):
        a = _owner(self)
        if a is not None:
            a.cancel_sent = True                  # fence: never reused
        return super().cancel()

    def cancel_safe(self, *a, **k):
        o = _owner(self)
        if o is not None:
            o.cancel_sent = True
        return super().cancel_safe(*a, **k)


# --- Endpoint validation (validated before candidate expansion; the checked target is what is connected) ---------
_SSL_OK = {"disable", "require", "verify-ca", "verify-full"}


def validate_endpoint(params: dict, environ=None) -> dict:
    environ = os.environ if environ is None else environ
    p = {k: str(v) for k, v in params.items()}
    problems = []
    if p.get("service") or environ.get("PGSERVICE"):
        problems.append("a connection service is in effect (service key or PGSERVICE)")
    host, port, hostaddr = p.get("host"), p.get("port"), p.get("hostaddr")
    if not host or "," in host:
        problems.append("host must be one explicit value")
    if not port or "," in port:
        problems.append("port must be one explicit value")
    if host and host.startswith("/"):
        if hostaddr != "":
            problems.append("a socket target must set hostaddr explicitly empty")
        if p.get("sslmode") not in ("disable",):
            problems.append("a socket target must set sslmode=disable")
    else:
        try:
            if not hostaddr or "," in hostaddr:
                raise ValueError
            ipaddress.ip_address(hostaddr)
        except ValueError:
            problems.append("a TCP target must set hostaddr to one literal IP address (host keeps the TLS name)")
        if p.get("sslmode") not in _SSL_OK:
            problems.append("sslmode must be explicit and have no fallback leg")
    for key, want in (("target_session_attrs", "any"), ("load_balance_hosts", "disable"), ("gssencmode", "disable")):
        if p.get(key) != want:
            problems.append(f"{key} must be explicitly {want}")
    if problems:
        raise Ungovernable("; ".join(problems))
    attempts = conninfo_attempts(p)
    if len(attempts) != 1:
        raise Ungovernable(f"candidate expansion produced {len(attempts)} candidates")
    return p


# --- The governed dialect --------------------------------------------------------------------------------------
class GovernedDialect(PGDialect_psycopg):
    supports_statement_cache = True

    def do_execute(self, cursor, statement, parameters, context=None):
        return _governed_execute(cursor, statement, parameters, context, has_params=True)

    def do_execute_no_params(self, cursor, statement, context=None):
        return _governed_execute(cursor, statement, None, context, has_params=False)

    def do_executemany(self, cursor, statement, parameters, context=None):
        """A governed executemany is one approved, deadline-checked statement per parameter set.

        The driver's own executemany (an internal pipeline) is never used. The ORM issues executemany for a
        flush that updates several rows of one table, so refusing it would break ordinary flushes. The summed
        row count is reported so that SQLAlchemy's stale-data check still applies.

        Supported only for rowcount-only INSERT, UPDATE and DELETE. Anything with a result (RETURNING, a SELECT,
        or a compiled statement with effective RETURNING) is refused before the first row, because a per-row
        loop cannot reproduce a combined result. SQLAlchemy's insertmanyvalues batches are not affected: they
        arrive through do_execute, one approved statement per batch.

        Batch atomicity: if anything fails inside a governed batch (a refusal, a client-side conversion error, a
        server error, a deadline or a cancellation), the attempt is marked irreversibly ineligible for COMMIT
        before the exception propagates. Catching the exception, or running further successful statements,
        cannot restore eligibility; the root COMMIT boundary refuses (do_commit and G1)."""
        conn = cursor.connection
        if type(conn) is not GovernedConnection:
            return super().do_executemany(cursor, statement, parameters, context)
        try:
            if not CONTROLS.get("per_row_executemany", True):
                _dispose_refusal(conn, "SQLAlchemy executemany on a governed connection")
            if CONTROLS["executemany_scope"]:
                compiled = getattr(context, "compiled", None)
                returning = bool(getattr(compiled, "effective_returning", None)) or bool(
                    getattr(compiled, "returning", None))
                if (not isinstance(statement, str) or not _ROWCOUNT_DML.match(statement)
                        or _RETURNING.search(statement) or returning):
                    _dispose_refusal(conn,
                                     "executemany is supported only for rowcount-only INSERT, UPDATE or DELETE")
            total = 0
            for params in parameters:
                _governed_execute(cursor, statement, params, context, has_params=True)
                count = psycopg.Cursor.rowcount.__get__(cursor)
                if count < 0 and CONTROLS["executemany_scope"]:
                    _dispose_refusal(conn, "executemany row with an unknown row count")
                total += max(count, 0)
            cursor._kalillac_many_rowcount = total
            return None
        except BaseException as failure:
            a = _owner(conn)
            if a is not None:
                a.mark_commit_ineligible("a governed batch failed", failure)
            raise

    def do_commit(self, dbapi_connection):
        # SQLAlchemy passes the pool's proxy; the physical connection is behind it.
        dbapi_connection = getattr(dbapi_connection, "dbapi_connection", dbapi_connection)
        if type(dbapi_connection) is not GovernedConnection:
            return super().do_commit(dbapi_connection)
        a = _owner(dbapi_connection)
        if a is None or a.current is not dbapi_connection or not a.armed:
            if a is not None:
                a.refuse("commit without the owner's root authorization")
            raise Refused("commit on an unowned governed connection")
        a.armed = False                           # one-shot
        if CONTROLS["batch_failure_marker"] and a.commit_ineligible is not None:
            a.refuse_ineligible_commit("root commit")
        if dbapi_connection.pgconn.transaction_status == pq.TransactionStatus.IDLE:
            if a.active_admissions == 0:
                a.no_work = True
                a.note("commit", "no work")
                return None
            a.refuse("the business transaction ended before the owner's commit")
        a.phase = "committing"
        a.token = dbapi_connection
        try:
            dbapi_connection.commit()
        finally:
            a.token = None


registry.register("postgresql.kalillacgoverned", "kalillac_db.governed", "GovernedDialect")


def _governed_execute(cursor, statement, parameters, context, *, has_params):
    conn = cursor.connection
    def run():
        return cursor.execute(statement, parameters) if has_params else cursor.execute(statement)
    if type(conn) is not GovernedConnection:
        return run()
    a = _owner(conn)
    if a is None:
        _dispose_refusal(conn, "execution on an unowned governed connection")
    if a.phase in ("setup", "acquire"):
        return run()                               # G2 holds these phases to exact bytes
    if a.phase != "active":
        a.refuse(f"execution in phase {a.phase}")
    if type(cursor) is not GovernedCursor:
        a.refuse("execution on a cursor not created by the governed connection")
    if not isinstance(statement, str) or not _ALLOWED.match(statement):
        a.refuse(f"statement not in the allow-list: {_kw(str(statement))}")
    if conn.autocommit:
        a.refuse("execution on an autocommit connection")
    a.check_time("admission")
    if not _SET.match(statement):
        _refresh(a, conn)
    a.check_time("admission after refresh")
    a.note("approve", _kw(statement), f"limit={a.limits_ms}ms target={a.limit_ms()}ms")
    cursor._kalillac_many_rowcount = None
    a.approval = Approval(weakref.ref(cursor), statement, parameters, context)
    try:
        result = run()
    finally:
        a.approval = None                          # cleared on every exit: no abandoned approval survives
    limit = _SETLOCAL_LIMIT.match(statement)
    if limit:                                      # bound_phase's own limits, recorded once the server applied them
        a.record_limit(limit.group(1).lower(), int(limit.group(2)))
    elif _SETLOCAL_ANY_LIMIT.match(statement):
        # A timeout set in any other form (for example '3s'): the value in force is unknown, so the next statement
        # is refreshed first rather than trusting a recorded value.
        a.limit_values.clear()
        a.limits_ms = None
    return result


def _refresh(a, conn):
    """Keep the transaction-local limits within REFRESH_TOLERANCE_MS above min(remaining, cap).

    The check is made after every refresh reply (a delayed reply is re-sampled, never trusted). The value sent
    is lowered by the smallest refresh round trip already observed in this attempt, so that the limit is still
    within the tolerance when the reply arrives. Lowering a limit is always safe: at worst a statement is
    cancelled by PostgreSQL slightly before the deadline.

    At most REFRESH_ROUNDS refreshes are sent. The sample taken after the last reply is still compared (the
    final comparison) before refusing, so a last refresh that lands within the tolerance is accepted. The
    absolute admission check is separate and unchanged: it runs again after this function returns."""
    checks = REFRESH_ROUNDS + (1 if CONTROLS["refresh_final_comparison"] else 0)
    for round_ in range(checks):
        target = a.limit_ms()                       # sampled after the previous reply returned
        a.note("refresh-check", f"limit={a.limits_ms} target={target}")
        if a.limits_ms is not None and a.limits_ms <= target + REFRESH_TOLERANCE_MS:
            return
        if round_ == REFRESH_ROUNDS:
            break                                   # the final comparison failed: refuse below
        a.check_time("refresh")
        rtt = getattr(a, "rtt_min_ms", 0.0) if CONTROLS.get("refresh_compensation", True) else 0.0
        # Compensation is for ordinary jitter only: a delayed reply must not lower the next limit by its delay.
        value = max(1, target - math.ceil(min(rtt, COMPENSATION_CAP_MS)))
        rc = conn.cursor()
        # One round trip sets both transaction-local limits (set_config(..., true) is SET LOCAL).
        stmt = (f"SELECT set_config('lock_timeout', '{value}ms', true), "
                f"set_config('statement_timeout', '{value}ms', true)")
        a.approval = Approval(weakref.ref(rc), stmt, None, "refresh")
        started = time.monotonic()
        try:
            rc.execute(stmt)
        finally:
            a.approval = None
        took = (time.monotonic() - started) * 1000
        a.rtt_min_ms = min(getattr(a, "rtt_min_ms", took), took)
        a.check_time("after refresh reply")
        a.limit_values = {"lock_timeout": value, "statement_timeout": value}
        a.limits_ms = value
        a.refresh_rounds = getattr(a, "refresh_rounds", 0) + 1
        a.note("refresh", f"{value}ms (target {target}ms, round trip {took:.2f}ms)")
        if not CONTROLS["refresh_resample"]:
            return
    a.refuse("limits could not be refreshed within the tolerance")


# --- The governed pool ------------------------------------------------------------------------------------------
class GovernedQueuePool(QueuePool):
    """QueuePool whose checkouts belong to exactly one attempt, with ownership cleared before re-queueing."""

    def recreate(self):
        new = super().recreate()                    # Engine.dispose() replaces the pool; keep its engine link
        new._kalillac_engine = getattr(self, "_kalillac_engine", None)
        return new

    def _do_get(self):
        a = _CURRENT.get()
        eng = getattr(self, "_kalillac_engine", None)
        if a is None:
            raise Refused("governed pool used outside a governed attempt")
        if eng is None or a.engine is not eng:
            a.refuse("checkout from a pool other than the attempt's own")
        if a.checkout_started:
            a.refuse("second checkout inside one attempt")
        a.checkout_started = True
        if eng.closed:
            a.refuse("checkout from a closed governed engine")
        if not eng.warmed and a.kind != "startup":
            a.refuse("request attempt on an engine that has not completed warm-up")
        started = time.monotonic()
        while True:
            a.check_time("checkout wait")
            if eng.closed:
                a.refuse("checkout wait on a closed governed engine")
            ceiling_left = self._timeout - (time.monotonic() - started)
            if ceiling_left <= 0:
                raise sa_exc.TimeoutError(
                    f"QueuePool limit of size {self.size()} overflow {self._overflow} reached, "
                    f"connection timed out, timeout {self._timeout:.2f}", code="3o7r")
            can_create = self._max_overflow == -1 or self._overflow < self._max_overflow
            rec = None
            try:
                if can_create:
                    rec = self._pool.get(False)
                else:
                    rec = self._pool.get(True, max(0.001, min(SLICE, ceiling_left, max(a.remaining(), 0.001))))
            except sqla_queue.Empty:
                rec = None
            if rec is not None:
                hook = TEST_HOOKS["on_queue_get"]
                if hook:
                    hook(self, rec)
                break
            if can_create and self._inc_overflow():
                try:
                    rec = self._create_connection()
                except BaseException:
                    self._dec_overflow()
                    raise
                break
        self._bind(a, rec)
        return rec

    # Ownership of a record is held in this pool's own map, keyed by the record object. SQLAlchemy clears
    # record.info whenever a record reconnects (recycle, failed ping, after invalidation), so record.info is only
    # an observability marker, re-established at every handoff; the map is what return and borrow consult.
    def _kalillac_map(self):
        m = self.__dict__.get("_kalillac_owner_map")
        if m is None:
            m = self.__dict__.setdefault("_kalillac_owner_map", {})
            self.__dict__.setdefault("_kalillac_lock", threading.Lock())
        return m

    def _kalillac_owner_of(self, rec):
        if not CONTROLS["owner_map"]:                # negative control: the original record.info bookkeeping
            return rec.info.get("kalillac_owner")
        m = self._kalillac_map()
        with self.__dict__["_kalillac_lock"]:
            return m.get(rec)

    def _kalillac_forget(self, rec, owner):
        """Remove `owner`'s entry for `rec`, only if the entry still names that owner."""
        m = self._kalillac_map()
        with self.__dict__["_kalillac_lock"]:
            if m.get(rec) is owner:
                del m[rec]

    def _bind(self, a, rec):
        if self._kalillac_owner_of(rec) is not None or rec.info.get("kalillac_owner") is not None:
            rec.invalidate()
            a.refuse("record still owned when borrowed")
        if CONTROLS["owner_map"]:
            m = self._kalillac_map()
            with self.__dict__["_kalillac_lock"]:
                m[rec] = a
        rec.info["kalillac_owner"] = a
        a.record, a.pool = rec, self
        dbapi = rec.dbapi_connection
        if dbapi is not None:
            if _owner(dbapi) not in (None, a):
                a.refuse("physical connection still owned when borrowed")
            dbapi._kalillac_owner = a
            a.current = dbapi
        if a.phase == "setup":
            a.phase = "acquire"
        a.note("bind", f"record {id(rec):x}")

    def _do_return_conn(self, record):
        if CONTROLS["clear_before_put"]:
            self._clear(record)
            super()._do_return_conn(record)
        else:                                       # negative control: the record is visible before clearing
            super()._do_return_conn(record)
            hook = TEST_HOOKS["after_put_before_clear"]
            if hook:
                hook(record)
            self._clear(record)

    def _clear(self, record):
        """Clear both directions of ownership for `record`; idempotent."""
        if CONTROLS["owner_map"]:
            m = self._kalillac_map()
            with self.__dict__["_kalillac_lock"]:
                owner = m.pop(record, None)
        else:
            owner = record.info.get("kalillac_owner")
        record.info.pop("kalillac_owner", None)
        dbapi = record.dbapi_connection
        if dbapi is not None and getattr(dbapi, "_kalillac_owner", None) is not None:
            dbapi._kalillac_owner = None
        if owner is not None:
            owner._released_by_pool(record)         # clears the owner's record, current physical and back-reference


# --- The governed engine ------------------------------------------------------------------------------------------
class GovernedEngine:
    def __init__(self, params: dict, *, pool_size=1, max_overflow=0, pool_timeout=2.0, pool_recycle=1800,
                 pool_pre_ping=True, connect_timeout=3, role_checks=(), environ=None):
        if not PINS_OK:
            raise Ungovernable("governed execution is unavailable: " + "; ".join(PIN_PROBLEMS))
        self.params = dict(params)
        self.environ = environ
        validate_endpoint(self.params, environ)    # refused at construction too; re-validated at each connect
        self.connect_timeout = connect_timeout
        self.role_checks = frozenset(role_checks)
        self.warmed = False
        self.closed = False                        # set by close() at shutdown; a closed engine admits nothing
        self._state_lock = threading.Lock()        # orders close() against checkout completion (the fence)
        self._warm_lock = threading.Lock()         # one first-use gate per engine, shared by every factory wrapper
        self.attempts = 0                          # request and cleanup attempts started (evidence, not control)
        self.connect_log = []
        self.sa = create_engine("postgresql+kalillacgoverned://", creator=self._connect,
                                poolclass=GovernedQueuePool, pool_size=pool_size, max_overflow=max_overflow,
                                pool_timeout=pool_timeout, pool_recycle=pool_recycle, pool_pre_ping=pool_pre_ping,
                                use_native_hstore=False, hide_parameters=True)
        self.sa.pool._kalillac_engine = self
        event.listen(self.sa.pool, "connect", self._after_connect)   # after first_connect: setup -> acquire

    def _connect(self):
        a = _CURRENT.get()
        if a is None:
            raise Refused("connect outside a governed attempt")
        a.check_time("before connect")
        self.fence(a, "before connect")
        checked = validate_endpoint(self.params, self.environ) if CONTROLS["endpoint_validation"] else self.params
        timeout = min(self.connect_timeout, max(2, math.ceil(a.remaining())))
        conninfo = make_conninfo("", **checked, connect_timeout=str(timeout))
        if _TEST_MODE:                              # tests only, and never the credentials
            self.connect_log.append(make_conninfo("", **{k: v for k, v in checked.items()
                                                         if k not in ("password", "user")},
                                                  connect_timeout=str(timeout)))
        conn = GovernedConnection.connect(conninfo, prepare_threshold=None, cursor_factory=GovernedCursor,
                                          autocommit=False)
        try:
            a.check_time("late connect result")      # the attempt's own errors: 504/499 for a Space request
            self.fence(a, "connect result")          # a connection returned after shutdown is never used
        except BaseException:
            conn.close()                             # closed before any listener or setup SQL
            raise
        old = a.current
        if old is not None and old is not conn:
            if getattr(old, "_kalillac_owner", None) is a:
                old._kalillac_owner = None          # same-record handoff (failed ping or recycle)
            a.note("handoff", f"{id(old):x} -> {id(conn):x}")
        conn._kalillac_owner = a
        a.current = conn
        if a.record is not None and CONTROLS["owner_map"]:
            # SQLAlchemy cleared record.info just before reconnecting; the pool's map still names this attempt
            # (checked here), and the observability marker is re-established.
            pool = getattr(a, "pool", None)
            if pool is not None and pool._kalillac_owner_of(a.record) is not a:
                a.refuse("reconnect handoff for a record this attempt does not own")
            a.record.info["kalillac_owner"] = a
        a.phase = "setup" if (a.kind == "startup" and not self.warmed) else "acquire"
        a.note("connect", "physical connection")
        return conn

    @staticmethod
    def _after_connect(dbapi_connection, record):
        a = _owner(dbapi_connection)
        if a is not None and a.phase == "setup":
            a.phase = "acquire"
            a.note("phase", "acquire (after first-connect)")

    def warm_up(self, deadline_s=5.0, **bounds):
        """The startup attempt: the first physical connection and SQLAlchemy's first-connect initialization.

        `bounds` bind it to the caller (S2-1): a Space request passes its RequestBudget (absolute deadline, clock,
        cancellation and error classes), cleanup passes its absolute deadline. Then the late-connect check refuses a
        connection returned after expiry or cancellation before any listener runs, and G1/G2 refuse BEGIN and every
        initialization probe after expiry or cancellation. Without bounds (tests, tools) the deadline is now plus
        deadline_s."""
        bounds.setdefault("cap", deadline_s)
        with Attempt(self, kind="startup", deadline_s=deadline_s, **bounds) as a:
            if self.closed:
                a.refuse("warm-up of a closed governed engine")
            a.checkout()
            a.release()
            if self.sa.dialect.server_version_info is None:
                raise Refused("warm-up did not complete first-connect")
        self.warmed = True
        return a

    # --- the shutdown fence -------------------------------------------------------------------------------------
    # An attempt that completed checkout (activate) before close() owns its transaction and drains under the
    # accepted policy: its statements, its ROLLBACK and its admitted COMMIT's result proceed, and its connection is
    # invalidated on release. Every acquisition still pending at close() is refused wherever it is: entering or
    # waiting in the queue, connecting, at the physical connection return, during first-connect initialization,
    # the checkout ping and role checks (G1/G2 refuse setup and acquire sends), and at checkout completion.
    #
    # The authoritative points all hold `_state_lock`, the one lock that seal() takes, so every pending acquisition's
    # command admission and its transfer to owned state are totally ordered against shutdown:
    #   admit_send / admit_command   the final admission decision (_decide, below) plus the driver's non-blocking
    #                                submission of every setup or acquire command (initialization probes, the setup
    #                                BEGIN, the checkout ping and role checks); the reply is awaited outside the lock;
    #   activate                     the same decision for the transfer to owned state at checkout completion.
    # Every other submission needs no lock: an owned transaction's statements, BEGIN and COMMIT are checked inside
    # G1/G2 after psycopg's own connection lock is held, so nothing waits between their check and their submission;
    # ROLLBACK is deliberately unchecked (cleanup must always be possible).
    # If seal() comes first, nothing is submitted and nothing becomes owned. If an admission comes first, that one
    # submission precedes the seal, and every later admission and the activation are refused. fence() is an early
    # exit only (queue entry and wait slices, connect, the physical connection return): correctness never depends
    # on it. ROLLBACK and an owned transaction's commands never take the lock, so cleanup and drain are never
    # blocked. Lock order: process _ENGINE_LOCK, then an engine's _state_lock; nothing is acquired while holding
    # _state_lock, and no database reply is awaited while holding either.
    #
    # The final admission decision (S2 admission correction). Every check that a pending acquisition passed before
    # waiting for `_state_lock` is repeated after acquiring it, immediately before the non-blocking driver call (or
    # the ownership transfer), in one place (`_decide`):
    #   1. ownership      the connection is still this attempt's current, owned, unrefused connection;
    #   2. authorization  the attempt is still in the phase whose contract authorized the command;
    #   3. cancellation   the request (RequestBudget.cancel) has not been cancelled;
    #   4. deadline       at least MIN_REMAINING of the absolute deadline remains: the request's own, or the
    #                     cleanup cap's for a cleanup attempt;
    #   5. shutdown       the engine is not sealed.
    # The order matches the pre-lock checks, so the public classification of a refused command is unchanged
    # (ownership/authorization/shutdown 503, cancellation 499, deadline 504). Cancellation is published by setting
    # the budget's event and the deadline by the clock; both are read inside the critical section, so a
    # cancellation or expiry that happened before the read refuses the command, and one after it is ordered after
    # an admission that has already been made. "Admission" means a NEW submission: the command is queued in libpq
    # (plus one non-blocking flush) only after the decision. Continued transport of those bytes and the processing
    # of the reply belong to that already admitted command and happen outside the lock, as before.
    def _decide(self, a, conn, phase: str, what: str) -> None:
        if conn is not None and (_owner(conn) is not a or a.current is not conn
                                 or getattr(conn, "_kalillac_refused", False)):
            a.refuse("ownership changed before admission: " + what)
        if a.phase != phase:
            a.refuse(f"phase changed before admission ({phase} -> {a.phase}): {what}")
        a.check_time(what)                       # cancellation (499), then the absolute deadline (504)
        if self.closed:
            a.refuse("governed engine is closed: " + what)

    def fence(self, a, where: str) -> None:
        if self.closed:
            a.refuse("governed engine is closed: " + where)

    def admit_send(self, a, conn, phase: str, label: str, keyword: str, submit) -> None:
        with self._state_lock:
            self._decide(a, conn, phase, label)
            a.note("admit", "statement", keyword)
            submit()

    def admit_command(self, a, conn, phase: str, label: str, gen):
        with self._state_lock:
            try:
                self._decide(a, conn, phase, label)
            except BaseException:
                gen.close()                      # the generator never ran: nothing was submitted
                raise
            a.note("admit", label)
            try:
                return ("yield", gen.send(None))
            except StopIteration as stop:
                return ("return", stop.value)

    def activate(self, a) -> None:
        with self._state_lock:
            self._decide(a, a.current, "acquire", "checkout completion")
            a.phase = "active"
        a.note("phase", "active")

    def seal(self) -> None:
        """The shutdown linearization point: after it, no pending acquisition is admitted or becomes owned."""
        with self._state_lock:
            self.closed = True

    def close(self):
        """Shutdown: seal (nothing more is admitted; every pending acquisition is refused), then close idle
        connections outside every lock; already-owned transactions drain and are invalidated on release."""
        self.seal()
        self.sa.dispose()


# --- The owner: the Space runner's shape -----------------------------------------------------------------------
class GovernedSession(Session):
    def commit(self):
        a = _CURRENT.get()
        if a is not None:
            a.refuse("Session.commit() called by business code; only the owner commits")
        raise Refused("Session.commit() on a governed session")


@dataclass(repr=False)
class Outcome:
    outcome: str
    result: object = None
    error: BaseException | None = None
    attempt: Attempt | None = None

    def __repr__(self):                         # never the work's result or the stored failure's text
        return f"Outcome({self.outcome}, error={type(self.error).__name__ if self.error else None})"


def _owned_transaction(a: Attempt, steps):
    """The owner protocol for one attempt. `steps(session)` runs every statement of the transaction; the owner then
    makes the final flush, arms its root COMMIT and commits. Never retries.

    Returns (outcome, result, failure) for a committed or no-work attempt; otherwise rolls back, releases the
    connection and raises: UnknownCommit for an admitted COMMIT without a verified acknowledgement, the original
    batch failure for an attempt made COMMIT-ineligible, or the failure itself."""
    try:
        conn = a.checkout()
    except BaseException:
        if a.sa_conn is not None and not getattr(a, "released", False):
            a.release(force_dispose=True)
        raise
    outer = conn.begin()
    session = GovernedSession(bind=conn, expire_on_commit=False)
    failure = None
    result = None
    try:
        result = steps(session)
        session.flush()                                    # the final flush
        if session.new or session.dirty or session.deleted:
            a.refuse("objects pending after the final flush")
        a.armed = True
        try:
            outer.commit()                                 # -> GovernedDialect.do_commit -> token -> G1
        finally:
            a.armed = False
    except BaseException as exc:                           # noqa: BLE001
        failure = exc
    outcome = a.outcome_evidence()
    if outcome in ("not_committed", "confirmed_rollback"):
        try:
            if outer.is_active:
                outer.rollback()
            elif a.current is not None and not a.current.closed and \
                    a.current.pgconn.transaction_status != pq.TransactionStatus.IDLE:
                a.current.rollback()
        except Exception as rb:                            # noqa: BLE001
            a.note("rollback failed", type(rb).__name__)
        outcome = a.outcome_evidence()
    try:
        session.close()
    except Exception as closing:                           # noqa: BLE001
        a.post_ack_failures.append(type(closing).__name__)
    a.release()
    a.final_outcome = outcome
    if outcome in ("committed", "no_work"):
        return outcome, result, failure                    # a verified COMMIT outranks any later failure
    if outcome == "unknown":
        raise UnknownCommit("COMMIT admitted without a verified acknowledgement") from failure
    if a.commit_ineligible is not None and failure is not None:
        original = a.commit_ineligible[1]
        if failure is not original and getattr(failure, "orig", None) is not original:
            # The application caught the batch failure; whatever failed afterwards (the COMMIT refusal, or a
            # statement on the aborted transaction) is a consequence. Raise the original failure so that its
            # classification (503, 504 or 499) is preserved.
            raise original from failure
    if isinstance(failure, GovernedError):
        raise failure
    raise failure if failure is not None else Refused("no outcome")


def run_governed(engine: GovernedEngine, work, *, deadline_s=5.0, cap=3.0, cancelled=lambda: False,
                 clock=time.monotonic, kind="request", space_shape=True) -> Outcome:
    """One governed transaction with an explicit deadline (the accepted prototype's interface, kept for the ported
    verification suite). Never retries. Raises the mapped error unless committed or no work."""
    with Attempt(engine, kind=kind, deadline_s=deadline_s, cap=cap, cancelled=cancelled, clock=clock) as a:
        def steps(session):
            if space_shape:
                session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
                a.apply_limits(session)
            result = work(session)
            if space_shape:
                a.apply_limits(session)
            return result
        outcome, result, failure = _owned_transaction(a, steps)
        return Outcome(outcome, result, failure, a)


def _ensure_warm(engine: GovernedEngine, bounds: dict) -> None:
    """Complete the engine's first-use initialization inside the caller's own bounds (S2-1).

    Lazy, as P1's pool is: nothing connects before the first Space transaction, so no runtime-role session exists
    while V1 ingress is closed. One gate per engine: a caller that finds another warming waits in slices of at most
    SLICE, and its wait ends at its own deadline (504 for a request), its cancellation (499) or engine shutdown
    (503). If the warmer failed, the next caller warms within its own bounds."""
    if engine.closed:
        raise Refused("governed engine is closed")
    if engine.warmed:
        return
    gate = Attempt(engine, kind="startup", **bounds)          # not entered: its deadline, clock and cancellation only
    while not engine._warm_lock.acquire(timeout=max(0.0, min(SLICE, gate.remaining()))):
        gate.check_time("waiting for warm-up")
        if engine.closed:
            raise Refused("governed engine is closed")
        if engine.warmed:
            return
    try:
        gate.check_time("warm-up admission")
        if engine.closed:
            raise Refused("governed engine is closed")
        if not engine.warmed:
            engine.warm_up(**bounds)
    finally:
        engine._warm_lock.release()


def run_space_transaction(engine: GovernedEngine, work, budget, cap: float, phased: bool, bound_phase):
    """The Space runner's transaction under governance (kalillac_spaces.router.run_transaction).

    The same sequence as the baseline runner: SET TRANSACTION ISOLATION LEVEL READ COMMITTED, bound_phase, the
    work (phased work calls bound_phase between its phases), bound_phase, then the owner's root COMMIT. With a
    RequestBudget, its absolute deadline, clock and cancellation govern every admission and wait, and refusals raise
    the budget's own RequestDeadlineExceeded or RequestCancelled (504, 499). Without one (cleanup), the deadline is
    now plus the cap, and a refusal is a database failure (503). Returns the work's result."""
    from kalillac_routing.request_budget import RequestCancelled, RequestDeadlineExceeded
    if budget is not None:
        bounds = {"cap": cap, "budget": budget, "deadline_error": RequestDeadlineExceeded,
                  "cancel_error": RequestCancelled}
        kind = "request"
    else:
        bounds = {"cap": cap, "absolute_deadline": time.monotonic() + cap}   # warm-up and cleanup share it
        kind = "cleanup"
    _ensure_warm(engine, bounds)                          # first use: inside this caller's deadline and cancellation
    with Attempt(engine, kind=kind, **bounds) as a:
        def steps(session):
            session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
            bound_phase(session, budget, cap)
            if phased:
                result = work(session, lambda phase: bound_phase(session, budget, cap))
            else:
                result = work(session)
            bound_phase(session, budget, cap)           # ends with the final budget check
            return result
        _outcome, result, _failure = _owned_transaction(a, steps)
        return result


# --- Configuration and lifecycle -------------------------------------------------------------------------------
class GovernedSessionFactory:
    """The Space router's session factory when governed Spaces are on.

    Calling it, or any other attribute, is exactly the ordinary P1 session factory: every caller other than
    kalillac_spaces.router.run_transaction is unchanged. run_transaction recognises `governed_engine` and runs its
    transaction there instead.

    Like P1's own pool, the governed engine opens its first connection lazily: the warm-up (the startup attempt
    that completes first-connect) runs inside the first Space transaction's own deadline and cancellation
    (run_space_transaction), never when the factory is built or this property is read."""

    def __init__(self, factory, engine: GovernedEngine):
        self._factory = factory
        self._engine = engine

    @property
    def governed_engine(self) -> GovernedEngine:
        return self._engine

    def __call__(self, *args, **kwargs):
        return self._factory(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._factory, name)


def load_governed_params(environ=None) -> dict:
    """The governed engine's target from the component database settings, validated by ND-5F section 4.

    Requires KALILLAC_DB_HOSTADDR (one literal IP, with KALILLAC_DB_HOST kept as the TLS name) for TCP, or an
    absolute socket directory as KALILLAC_DB_HOST; and an explicit KALILLAC_DB_SSLMODE with no fallback leg.
    Raises DatabaseConfigError naming the setting, never its value."""
    return _component_params(environ, "KALILLAC_GOVERNED_SPACES", "kalillac-spaces-governed")


def _component_params(environ, setting: str, application_name: str) -> dict:
    from .config import DatabaseConfigError, load_database_config, load_database_url
    environ = os.environ if environ is None else environ
    if not PINS_OK:
        # The accepted runtime is required before anything governed starts (versions and identifiers only).
        raise DatabaseConfigError(setting + " requires the pinned database runtime ("
                                  + "; ".join(PIN_PROBLEMS) + ").")
    if load_database_url() is not None:
        raise DatabaseConfigError(setting + " requires the component database settings "
                                  "(KALILLAC_DB_HOST, KALILLAC_DB_HOSTADDR, ...), not KALILLAC_DATABASE_URL.")
    config = load_database_config()
    if config is None:
        raise DatabaseConfigError(setting + " requires KALILLAC_DB_ENABLED.")
    sslmode = environ.get("KALILLAC_DB_SSLMODE", "").strip()
    if not sslmode:
        raise DatabaseConfigError(setting + " requires KALILLAC_DB_SSLMODE.")
    params = {"host": config.host, "port": str(config.port), "dbname": config.database, "user": config.user,
              "password": config.password, "target_session_attrs": "any", "load_balance_hosts": "disable",
              "gssencmode": "disable", "sslmode": sslmode, "application_name": application_name}
    if config.host.startswith("/"):
        params["hostaddr"] = ""
    else:
        hostaddr = environ.get("KALILLAC_DB_HOSTADDR", "").strip()
        if not hostaddr:
            raise DatabaseConfigError(setting + " requires KALILLAC_DB_HOSTADDR for a TCP target.")
        params["hostaddr"] = hostaddr
    rootcert = environ.get("KALILLAC_DB_SSLROOTCERT", "").strip()
    if rootcert:
        params["sslrootcert"] = rootcert
    try:
        validate_endpoint(params, environ)
    except Ungovernable as refused:
        raise DatabaseConfigError(setting + ": the database target is not governable ("
                                  + str(refused) + ").") from None
    return params


# P1's own pool settings, so the governed Space pool behaves like the pool it replaces for those transactions.
GOVERNED_POOL = {"pool_size": 2, "max_overflow": 0, "pool_timeout": 2.0, "pool_recycle": 1800,
                 "pool_pre_ping": True, "connect_timeout": 3}
_ENGINE: GovernedEngine | None = None
_ENGINE_LOCK = threading.Lock()
_SHUT_DOWN = False         # set by dispose_governed_engine(); cleared only by begin_governed_lifecycle()


def get_governed_engine() -> GovernedEngine:
    """The process's governed Space engine, created (without any connection) on first use. The first Space
    transaction warms it up inside its own deadline and cancellation (run_space_transaction); a failed warm-up raises
    there and is retried by the next transaction, and request attempts refuse on an engine that has not completed
    warm-up."""
    global _ENGINE
    with _ENGINE_LOCK:
        if _SHUT_DOWN:
            # After process shutdown nothing recreates the engine; only an explicit application lifecycle start
            # (begin_governed_lifecycle, the application's startup event) does. The router maps this to 503.
            raise Refused("governed Spaces are shut down in this process")
        if _ENGINE is None:
            _ENGINE = GovernedEngine(load_governed_params(), **GOVERNED_POOL)
        return _ENGINE


def dispose_governed_engine() -> None:
    """Shutdown: the engine admits nothing more (new and waiting Space transactions are refused, 503), its idle
    connections are closed, and connections still checked out are invalidated when their owners release them."""
    global _ENGINE, _SHUT_DOWN
    with _ENGINE_LOCK:
        engine, _ENGINE = _ENGINE, None
        _SHUT_DOWN = True
        if engine is not None:
            engine.seal()                  # no instant exists where the accessor refuses but the engine admits
    if engine is not None:
        engine.close()                     # pool disposal (I/O) outside both locks


def begin_governed_lifecycle() -> None:
    """The application's startup event: the explicit, authorized start of a lifecycle in which a governed engine
    may be created (lazily, by the first Space transaction). Clears a previous shutdown; creates nothing."""
    global _SHUT_DOWN
    with _ENGINE_LOCK:
        _SHUT_DOWN = False


# --- Stage S4 adoption: the account-key and V1 account authorities (Phase 4C.3B) ----------------------------------
# The S2 closure left the adoption of these semantics by the account-key service and the V1 account authority to S4.
# Nothing above changes: the entry points below reuse the accepted owner protocol (_owned_transaction), admission
# boundary (G1/G2), warm-up (_ensure_warm) and endpoint validation for an engine created for one database login. They
# are used only by S4's callers, which exist only while KALILLAC_ACCOUNT_KEYS is on; the Space boundary is unchanged.
OWNED_POOL = {"max_overflow": 0, "pool_timeout": 2.0, "pool_recycle": 1800, "pool_pre_ping": True,
              "connect_timeout": 3}


def load_owned_params(environ=None, *, setting: str, application_name: str, user=None, password=None) -> dict:
    """The validated component target (exactly as load_governed_params), for `setting`'s own engine. `user` and
    `password` replace the runtime login's for an engine that logs in as another role (the V1 service role). Raises
    DatabaseConfigError naming the setting, never a value."""
    params = _component_params(environ, setting, application_name)
    if user is not None:
        params["user"] = user
    if password is not None:
        params["password"] = password
    return params


def create_owned_engine(params: dict, *, pool_size: int = 2) -> GovernedEngine:
    """A governed engine for one database login. It opens no connection: the first owned transaction warms it up
    inside that transaction's own deadline and cancellation. Raises Ungovernable when the running driver stack or
    the target is not the accepted one."""
    if type(pool_size) is not int or not 1 <= pool_size <= 8:
        raise Refused("owned engine pool size")
    return GovernedEngine(params, pool_size=pool_size, **OWNED_POOL)


def run_owned_transaction(engine: GovernedEngine, work, *, deadline: float, clock=time.monotonic,
                          cancelled=lambda: False, cap: float = 3.0, read_only: bool = False):
    """One owned transaction under one absolute monotonic deadline, fixed by the caller before acquisition.

    The deadline and `cancelled` govern every admission: the first-use warm-up (cold acquisition), the checkout, the
    BEGIN, every statement (limits refreshed to the remaining time first) and the root COMMIT. `work(session)` runs
    every statement; the owner then commits. Never retries.

    Returns (outcome, result): 'committed' (the server acknowledged COMMIT) or 'no_work' (nothing was sent, nothing to
    commit). Raises UnknownCommit when COMMIT was admitted without a verified acknowledgement. Every other exception
    means COMMIT was never admitted, so nothing was committed: DeadlineExceeded or Cancelled (a command was refused
    before it was sent), Refused (any other governed refusal), or the failure raised by `work` or by the server."""
    if type(deadline) is not float or not math.isfinite(deadline):
        raise Refused("an owned transaction needs one absolute deadline")
    if type(cap) not in (int, float) or not 0 < cap <= 60:
        raise Refused("an owned transaction needs a per-statement cap")
    bounds = {"cap": float(cap), "absolute_deadline": deadline, "clock": clock, "cancelled": cancelled}
    _ensure_warm(engine, bounds)
    with Attempt(engine, kind="request", **bounds) as a:
        def steps(session):
            session.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED" + (", READ ONLY" if read_only else "")))
            a.apply_limits(session)
            return work(session)
        outcome, result, _failure = _owned_transaction(a, steps)
        return outcome, result
