"""An account's profile: its display name (Phase 4C.2) and its preferences (Phase 4C.3, migration 0029): the
default reasoning mode (NULL: the deployment's default) and the response length ('standard': today's behaviour).

Kept apart from users, as entitlements are: users carries identity and the V1 security state, whose grants are
pinned exactly, and the registration authority may write nothing but identity. One row per account, created with
a generated name by the migration (accounts that existed then) or at the account's first sign-in (every
account since, whichever way it registered), and changed only by the customer, through the account's own
session. Deleting the account deletes it.

The display name is not unique and never identifies, finds or authorizes an account.
"""
from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base
from .user import utc_now


class AccountProfile(Base):
    __tablename__ = "account_profiles"
    __table_args__ = (
        CheckConstraint("length(display_name) BETWEEN 1 AND 32", name="display_name_length"),
        CheckConstraint("reasoning_mode IS NULL OR reasoning_mode IN ('quick', 'balanced', 'deep')",
                        name="reasoning_mode"),
        CheckConstraint("response_length IN ('concise', 'standard', 'detailed')", name="response_length"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("kalillac.users.id", ondelete="CASCADE"), primary_key=True,
    )
    display_name: Mapped[str] = mapped_column(String(32), nullable=False)
    reasoning_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # The database's default only (no Python-side default): an insert that names neither column, such as naming an
    # account at sign-in, stays valid on a database still at 0028, where the columns do not exist yet.
    response_length: Mapped[str] = mapped_column(String(16), nullable=False, server_default="standard")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now(),
    )
