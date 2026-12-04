"""Append-only record of owner administration actions (migration 0032).

Every mutating action of the private owner administration API (kalillac_admin) appends rows here: an
`intent` row before an action whose effect lies outside one database transaction (a Stripe call, the V1
operator authority, the spending hold), then an `outcome` row with the stable outcome code. Actions that
are one local transaction append both rows in that transaction. (operation_id, attempt, phase) is unique,
so a retried operation id is recognised and never applied twice. An external action whose recorded outcome
was not final (outcome_unknown, provider_unavailable, ...) may be attempted again under the same operation
id: each attempt is claimed by inserting its own intent row, so concurrent retries cannot both run.

A row names only who acted (a fixed actor label), the action, the target's kind and id, a fixed detail
code (a status or mode), the outcome code and the time. Never an email address, a message, a note, a
token, a provider response or an exception text. The runtime grants are SELECT and INSERT only.
"""
from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import CheckConstraint, DateTime, Index, SmallInteger, String, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .user import utc_now

PHASES = ("intent", "outcome")
MAX_ATTEMPTS = 10
ACTIONS = (
    "support_status", "support_note", "billing_case_acknowledge", "billing_case_close", "account_reconcile",
    "subscription_cancel", "account_closure_request", "spending_pause", "spending_resume",
    "checkout_attempt_resolve",   # Added by migration 0033.
)
TARGET_KINDS = ("support_request", "billing_case", "account", "spending_hold")


def _among(column, values):
    return f"{column} IN (" + ", ".join(f"'{value}'" for value in values) + ")"


class AdminAuditEvent(Base):
    __tablename__ = "admin_audit_events"
    __table_args__ = (
        UniqueConstraint("operation_id", "attempt", "phase", name="uq_admin_audit_events_operation_attempt_phase"),
        CheckConstraint(_among("phase", PHASES), name="phase"),
        CheckConstraint(_among("action", ACTIONS), name="action"),
        CheckConstraint(_among("target_kind", TARGET_KINDS), name="target_kind"),
        CheckConstraint("(phase = 'intent') = (outcome IS NULL)", name="outcome_phase"),
        CheckConstraint("length(actor) BETWEEN 1 AND 64", name="actor_length"),
        CheckConstraint(f"attempt BETWEEN 1 AND {MAX_ATTEMPTS}", name="attempt_range"),
        Index("ix_admin_audit_events_occurred_at", "occurred_at"),
        Index("ix_admin_audit_events_target", "target_kind", "target_id"),
        {"schema": "kalillac"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    operation_id: Mapped[uuid.UUID] = mapped_column(Uuid, nullable=False)
    attempt: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=1, server_default="1")
    phase: Mapped[str] = mapped_column(String(8), nullable=False)
    actor: Mapped[str] = mapped_column(String(64), nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    target_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    target_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    detail: Mapped[str | None] = mapped_column(String(48), nullable=True)
    outcome: Mapped[str | None] = mapped_column(String(48), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now,
                                                  server_default=func.now())
