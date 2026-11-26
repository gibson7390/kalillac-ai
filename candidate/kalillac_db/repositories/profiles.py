"""Account profiles (Phase 4C.2): one row per account holding its display name.

Every function takes the account id from its caller, which has already authorized the request's own session in
the same transaction; nothing here accepts an id from a request. Writes are single statements keyed by the
account (INSERT ... ON CONFLICT on the primary key), so two concurrent sign-ins assign exactly one name and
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


def read_display_name_if_present(session: Session, user_id: uuid.UUID) -> str | None:
    """For GET /me, inside its one authorized read: the name, or None, including on a database still below 0028
    (the account is then greeted without a name). Reads only; a missing table is detected by a catalog lookup,
    never by a failing statement, so the read's transaction stays usable."""
    from sqlalchemy import inspect, text
    if session.get_bind().dialect.name == "postgresql":
        present = session.scalar(text("SELECT to_regclass('kalillac.account_profiles') IS NOT NULL"))
    else:
        present = inspect(session.connection()).has_table("account_profiles", schema="kalillac")
    return read_display_name(session, user_id) if present else None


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


# --- preferences (Phase 4C.3, migration 0029) -----------------------------------------------------------------------

DEFAULT_PREFERENCES = {"reasoning_mode": None, "response_length": "standard"}


def _preferences_present(session: Session) -> bool:
    """Whether this database has the preference columns (0029). A catalog lookup, never a failing statement, so a
    read's transaction stays usable on a database still at 0028."""
    from sqlalchemy import inspect, text
    if session.get_bind().dialect.name == "postgresql":
        return bool(session.scalar(text(
            "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = to_regclass('kalillac.account_profiles')"
            " AND attname = 'response_length' AND NOT attisdropped)")))
    inspector = inspect(session.connection())
    return (inspector.has_table("account_profiles", schema="kalillac")
            and any(c["name"] == "response_length" for c in inspector.get_columns("account_profiles", schema="kalillac")))


def read_preferences(session: Session, user_id: uuid.UUID) -> dict:
    """The account's preferences, or the defaults (today's behaviour) when it has no profile row yet."""
    row = session.execute(select(AccountProfile.reasoning_mode, AccountProfile.response_length)
                          .where(AccountProfile.user_id == user_id)).first()
    if row is None:
        return dict(DEFAULT_PREFERENCES)
    return {"reasoning_mode": row.reasoning_mode, "response_length": row.response_length}


def read_preferences_if_present(session: Session, user_id: uuid.UUID) -> dict | None:
    """For GET /me, inside its one authorized read: the preferences, or None on a database without them (below 0029).
    Reads only."""
    return read_preferences(session, user_id) if _preferences_present(session) else None


def save_preferences(session: Session, user_id: uuid.UUID, changes: dict, now: datetime, new_name: str) -> dict:
    """Stores the changed preferences (only the keys given) for the account and returns them all. An account without a
    profile row yet gets one, named `new_name` (a generated name, as at sign-in). One statement keyed by the account,
    so two concurrent saves leave exactly one value per field, never a duplicate row."""
    statement = _insert(session).values(user_id=user_id, display_name=new_name, created_at=now, updated_at=now,
                                        **{**DEFAULT_PREFERENCES, **changes})
    session.execute(statement.on_conflict_do_update(
        index_elements=[AccountProfile.user_id],
        set_={**{key: getattr(statement.excluded, key) for key in changes}, "updated_at": statement.excluded.updated_at}))
    return read_preferences(session, user_id)
