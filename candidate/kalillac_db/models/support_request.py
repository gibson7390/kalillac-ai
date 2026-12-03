"""Customer support requests and the operator's internal notes on them (migration 0032).

A request is what a customer wrote to support: a category, a short subject and a bounded message. It is
linked to the account when the customer was signed in, or carries only a contact email when not (for
example billing help after the account was closed and sign-in is no longer possible). It never holds a
password, card, provider id or anything from the customer's saved work.

Internal notes are the operator's, kept in their own table: the customer routes never read it, and the
runtime grants allow only SELECT and INSERT on it (a note cannot be edited or erased by the application).
Deleting an account clears the link (ON DELETE SET NULL), not the request.

`throttled` marks a signed-out request that arrived after its contact address exceeded the per-address
limit (kalillac_support.rate_limit). It is still stored, so nobody can suppress another person's genuine
requests by sending some with their address; the flag only lets the operator triage a flood.
"""
from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, Index, String, Text, Uuid, false, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .user import utc_now

CATEGORIES = ("billing", "billing_after_closure", "account_closure", "technical", "other")
STATUSES = ("open", "in_progress", "waiting_on_customer", "resolved", "closed")
SUBJECT_MAX = 200
BODY_MAX = 5000
NOTE_MAX = 2000
CONTACT_EMAIL_MAX = 320


def _among(column, values):
    return f"{column} IN (" + ", ".join(f"'{value}'" for value in values) + ")"


class SupportRequest(Base):
    __tablename__ = "support_requests"
    __table_args__ = (
        CheckConstraint(_among("category", CATEGORIES), name="category"),
        CheckConstraint(_among("status", STATUSES), name="status"),
        CheckConstraint(f"length(subject) BETWEEN 1 AND {SUBJECT_MAX}", name="subject_length"),
        CheckConstraint(f"length(body) BETWEEN 1 AND {BODY_MAX}", name="body_length"),
        CheckConstraint(f"contact_email IS NULL OR length(contact_email) BETWEEN 3 AND {CONTACT_EMAIL_MAX}",
                        name="contact_email_length"),
        CheckConstraint("user_id IS NULL OR signed_in", name="link"),
        CheckConstraint("signed_in OR contact_email IS NOT NULL", name="contact"),
        CheckConstraint("NOT (throttled AND signed_in)", name="throttled_signed_out"),
        Index("ix_support_requests_status_created", "status", "created_at"),
        Index("ix_support_requests_user_id", "user_id"),
        Index("ix_support_requests_category_created", "category", "created_at"),
        {"schema": "kalillac"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # Cleared if the account is deleted; signed_in keeps how the request arrived.
    user_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("kalillac.users.id", ondelete="SET NULL"), nullable=True)
    signed_in: Mapped[bool] = mapped_column(nullable=False)
    contact_email: Mapped[str | None] = mapped_column(String(CONTACT_EMAIL_MAX), nullable=True)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="open", server_default="open")
    subject: Mapped[str] = mapped_column(String(SUBJECT_MAX), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    throttled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now,
                                                 server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now,
                                                 server_default=func.now())


class SupportRequestNote(Base):
    __tablename__ = "support_request_notes"
    __table_args__ = (
        CheckConstraint(f"length(note) BETWEEN 1 AND {NOTE_MAX}", name="note_length"),
        CheckConstraint("length(author) BETWEEN 1 AND 64", name="author_length"),
        Index("ix_support_request_notes_request_id", "request_id"),
        {"schema": "kalillac"},
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    request_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("kalillac.support_requests.id", ondelete="CASCADE"), nullable=False)
    author: Mapped[str] = mapped_column(String(64), nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now,
                                                 server_default=func.now())
