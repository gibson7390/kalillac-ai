"""An account's profile: its display name (Phase 4C.2), and nothing else.

Kept apart from users, as entitlements are: users carries identity and the V1 security state, whose grants are
pinned exactly, and the registration authority may write nothing but identity. One row per account, created with
a generated name by the migration (accounts that existed then) or on the account's first signed-in account read
(every account since, whichever way it registered), and changed only by the customer, through the account's own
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
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("kalillac.users.id", ondelete="CASCADE"), primary_key=True,
    )
    display_name: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=func.now(),
    )
