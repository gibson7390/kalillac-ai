"""Audited, idempotent execution of the administration API's mutating actions.

Every action carries an operation id chosen by the caller. The audit (admin_audit_events) is both the
record and the idempotency store: (operation_id, attempt, phase) is unique.

local(...)     one database transaction: the change, its intent row and its outcome row commit together
               or not at all. A repeated operation id returns the recorded outcome (replayed) and changes
               nothing. A local outcome is always final.
external(...)  an effect outside one local transaction (Stripe, the V1 operator authority, or another independent service): the attempt's intent row commits first, then the call runs, then its outcome
               row is appended.
               - A repeated id whose latest outcome is final is replayed.
               - A repeated id whose latest outcome is not final (RETRYABLE: the effect is unknown, or the
                 provider or authority could not answer) starts a fresh attempt under the same id. The
                 attempt is claimed by inserting its own intent row, so two concurrent retries never both
                 run. After MAX_ATTEMPTS the last outcome is replayed and a new operation id is required.
               - A repeated id whose latest intent has no outcome yet is refused as in progress for
                 IN_PROGRESS_SECONDS (longer than any external operation's own deadline), and after that a
                 fresh attempt is claimed exactly like a retry: by inserting the next attempt's intent row
                 under the unique (operation_id, attempt, phase) key, so concurrent resumptions never both
                 run. The abandoned attempt keeps its own record (it may still append its outcome).
               - Uncertainty is sticky. While an earlier attempt's effect is unknown (it recorded
                 outcome_unknown, or never recorded an outcome), a later attempt that sent nothing
                 (NOT_SENT: provider, authority or database unavailable) reports outcome_unknown, never the
                 "nothing changed" of its own outcome. Only an authoritative outcome (one that read or
                 changed the provider) settles it. Each attempt's row records its own outcome truthfully.
               Every external action here is safe to repeat, which is what makes a late abandoned attempt
               harmless: reconciliation re-reads Stripe; cancellation reuses the operation id as Stripe's
               idempotency key and is bound to the subscription it was first sent for (a retry that finds a
               different linked subscription is refused: target_changed); the hold carries its revision;
               the V1 authority replays its own operation id.

Every result carries `retry`: null when the action completed; "same_operation_id" when its outcome is not
final and the same id may be sent again; "new_operation_id" when the outcome is final (or the attempts are
exhausted), so only a new operation id can act again (for example after the cause was fixed).

An operation id reused for a different action, target or parameter is refused (OperationConflict), never
applied. Outcome codes are fixed strings; no text, email, token or exception detail is recorded.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta, timezone

from sqlalchemy.exc import IntegrityError

from kalillac_db.models.admin_audit_event import MAX_ATTEMPTS
from kalillac_db.repositories import admin_audit

IN_PROGRESS_SECONDS = 300

# Outcomes that are not a final answer: the same operation id may be attempted again.
RETRYABLE = frozenset({"outcome_unknown", "provider_unavailable", "reconciliation_busy", "security_unavailable",
                       "billing_unavailable"})
# Retryable outcomes that mean this attempt sent nothing; they never settle an earlier unknown effect.
NOT_SENT = RETRYABLE - {"outcome_unknown"}


def _uncertain_before(stored, attempt):
    """An attempt before `attempt` whose effect is unknown: it recorded outcome_unknown, or no outcome."""
    return any(earlier < attempt and ("outcome" not in phases or phases["outcome"][4] == "outcome_unknown")
               for earlier, phases in stored.items())


def effective_outcome(outcome, stored, attempt):
    """The operation's outcome as reported: an earlier unknown effect is not erased by a later attempt that
    sent nothing."""
    if outcome in NOT_SENT and _uncertain_before(stored, attempt):
        return "outcome_unknown"
    return outcome


class OperationConflict(Exception):
    """The operation id was already used for another action, target or parameter."""


class OperationInProgress(Exception):
    """The operation id's latest intent is recorded and its outcome is not, and it is recent."""


class TargetNotFound(Exception):
    """A local action's target does not exist: nothing was changed or recorded."""


def retry_hint(outcome, completed, attempt):
    if completed:
        return None
    return "same_operation_id" if outcome in RETRYABLE and attempt < MAX_ATTEMPTS else "new_operation_id"


@dataclass
class Result:
    operation_id: object
    action: str
    target_kind: str
    target_id: str | None
    detail: str | None
    outcome: str
    completed: bool
    replayed: bool
    audit_recorded: bool = True
    extra: dict = field(default_factory=dict)
    attempt: int = 1
    retry: str | None = None

    def as_json(self):
        return {"operation_id": str(self.operation_id), "action": self.action,
                "target": {"kind": self.target_kind, "id": self.target_id}, "detail": None if self.action == "support_note" else self.detail,
                "outcome": self.outcome, "completed": self.completed, "replayed": self.replayed,
                "audit_recorded": self.audit_recorded, "attempt": self.attempt, "retry": self.retry,
                **self.extra}


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class Auditor:
    def __init__(self, session_factory, actor, clock):
        self.factory = session_factory
        self.actor = actor
        self.clock = clock

    @staticmethod
    def _matches(recorded, action, target_kind, target_id, detail):
        """recorded: (action, target kind, target id, detail) of a stored row."""
        if tuple(recorded[:4]) != (action, target_kind, target_id, detail):
            raise OperationConflict()

    def _stored(self, operation_id):
        """{attempt: {phase: (action, target kind, target id, detail, outcome, occurred_at)}}."""
        with self.factory() as session, session.begin():
            stored = admin_audit.for_operation(session, operation_id)
            return {attempt: {phase: (row.action, row.target_kind, row.target_id, row.detail, row.outcome,
                                      _aware(row.occurred_at)) for phase, row in phases.items()}
                    for attempt, phases in stored.items()}

    def _check(self, stored, action, target_kind, target_id, detail):
        for phases in stored.values():
            for row in phases.values():
                self._matches(row, action, target_kind, target_id, detail)

    def _result(self, operation_id, action, target_kind, target_id, detail, outcome, completed, attempt, *,
                replayed, audit_recorded=True, extra=None):
        done = outcome in completed
        return Result(operation_id, action, target_kind, target_id, detail, outcome, done, replayed,
                      audit_recorded=audit_recorded, extra=extra or {}, attempt=attempt,
                      retry=retry_hint(outcome, done, attempt))

    def _replay(self, stored, attempt, operation_id, action, target_kind, target_id, detail, completed):
        """This attempt's recorded outcome as a replay, after checking the id names this same action."""
        self._check(stored, action, target_kind, target_id, detail)
        outcome = effective_outcome(stored[attempt]["outcome"][4], stored, attempt)
        return self._result(operation_id, action, target_kind, target_id, detail, outcome, completed, attempt,
                            replayed=True)

    def _append(self, session, operation_id, phase, action, target_kind, target_id, detail, outcome, attempt=1):
        admin_audit.append(session, operation_id=operation_id, phase=phase, actor=self.actor, action=action,
                           target_kind=target_kind, target_id=target_id, detail=detail, outcome=outcome,
                           now=self.clock(), attempt=attempt)

    def local(self, *, operation_id, action, target_kind, target_id, detail, completed, work):
        """work(session) -> outcome code (raise TargetNotFound to record nothing)."""
        stored = self._stored(operation_id)
        if stored:
            self._check(stored, action, target_kind, target_id, detail)
            if len(stored) > 1 or "outcome" not in stored.get(1, {}):
                raise OperationConflict()              # Only external actions leave an intent alone.
            return self._replay(stored, 1, operation_id, action, target_kind, target_id, detail, completed)
        try:
            with self.factory() as session, session.begin():
                self._append(session, operation_id, "intent", action, target_kind, target_id, detail, None)
                outcome = work(session)
                self._append(session, operation_id, "outcome", action, target_kind, target_id, detail, outcome)
        except IntegrityError:
            # The same id committed concurrently: report what it recorded.
            stored = self._stored(operation_id)
            if "outcome" not in stored.get(1, {}):
                raise
            return self._replay(stored, 1, operation_id, action, target_kind, target_id, detail, completed)
        return self._result(operation_id, action, target_kind, target_id, detail, outcome, completed, 1,
                            replayed=False)

    def external(self, *, operation_id, action, target_kind, target_id, detail, completed, call):
        """call() -> (outcome code, extra dict). Each attempt: its intent recorded first, its outcome after."""
        stored = self._stored(operation_id)
        if stored:
            self._check(stored, action, target_kind, target_id, detail)
            attempt = max(stored)
            latest = stored[attempt]
            if "outcome" in latest:
                outcome = latest["outcome"][4]
                if outcome in completed or outcome not in RETRYABLE or attempt >= MAX_ATTEMPTS:
                    return self._replay(stored, attempt, operation_id, action, target_kind, target_id, detail,
                                        completed)
            elif self.clock() - latest["intent"][5] < timedelta(seconds=IN_PROGRESS_SECONDS):
                raise OperationInProgress()
            elif attempt >= MAX_ATTEMPTS:
                # Abandoned, and no attempt is left: its effect stays unknown.
                return self._result(operation_id, action, target_kind, target_id, detail, "outcome_unknown",
                                    completed, attempt, replayed=True)
            # A fresh attempt, after an outcome that is not final or an abandoned attempt, claimed atomically.
            attempt += 1
        else:
            attempt = 1
        try:
            with self.factory() as session, session.begin():
                self._append(session, operation_id, "intent", action, target_kind, target_id, detail, None,
                             attempt)
        except IntegrityError:
            # A concurrent request claimed this attempt: its outcome when recorded, else in progress.
            stored = self._stored(operation_id)
            if "outcome" in stored.get(attempt, {}):
                return self._replay(stored, attempt, operation_id, action, target_kind, target_id, detail,
                                    completed)
            raise OperationInProgress() from None
        outcome, extra = call()
        recorded = True
        try:
            with self.factory() as session, session.begin():
                self._append(session, operation_id, "outcome", action, target_kind, target_id, detail, outcome,
                             attempt)
        except IntegrityError:
            # A concurrent resumption recorded this attempt's outcome first: that is its record.
            stored = self._stored(operation_id)
            if "outcome" in stored.get(attempt, {}):
                return self._replay(stored, attempt, operation_id, action, target_kind, target_id, detail,
                                    completed)
            recorded = False
        except Exception:
            # The action ran; only its record failed. Report the outcome truthfully, flagged unrecorded.
            recorded = False
        return self._result(operation_id, action, target_kind, target_id, detail,
                            effective_outcome(outcome, stored, attempt), completed, attempt,
                            replayed=False, audit_recorded=recorded, extra=extra)
