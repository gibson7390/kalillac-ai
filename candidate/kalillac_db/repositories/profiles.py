"""Account profiles (Phase 4C.2): one row per account holding its display name.

Every function takes the account id from its caller, which has already authorized the request's own session in
the same transaction; nothing here accepts an id from a request. Writes are single statements keyed by the
account (INSERT ... ON CONFLICT on the primary key), so two concurrent first reads assign exactly one name and
two concurrent saves leave exactly one of them, never a mixture or a duplicate row.
"""
from __future__ import annotations

from datetime import datetime
import uuid

from sqlalchemy import select
from sqlalchemy.orm import Session

from kalillac_db.models import AccountProfile


def _insert(session: Session):
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    return insert(AccountProfile)


def read_display_name(session: Session, user_id: uuid.UUID) -> str | None:
    return session.scalar(select(AccountProfile.display_name).where(AccountProfile.user_id == user_id))


def assign_display_name(session: Session, user_id: uuid.UUID, name: str, now: datetime) -> str:
    """The account's name: the existing one, or `name` stored now if it has none. A concurrent first assignment
    wins or loses as a whole; either way every caller returns the one stored name."""
    session.execute(_insert(session).values(user_id=user_id, display_name=name, created_at=now, updated_at=now)
                    .on_conflict_do_nothing(index_elements=[AccountProfile.user_id]))
    return read_display_name(session, user_id)


def save_display_name(session: Session, user_id: uuid.UUID, name: str, now: datetime) -> str:
    """Stores the customer's chosen name (creating the row if the account has none yet) and returns it."""
    statement = _insert(session).values(user_id=user_id, display_name=name, created_at=now, updated_at=now)
    session.execute(statement.on_conflict_do_update(
        index_elements=[AccountProfile.user_id],
        set_={"display_name": statement.excluded.display_name, "updated_at": statement.excluded.updated_at}))
    return read_display_name(session, user_id)
