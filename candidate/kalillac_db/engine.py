"""Lazy synchronous SQLAlchemy engine for optional PostgreSQL features."""

from __future__ import annotations

from contextlib import contextmanager
from threading import Lock
from typing import Iterator

from sqlalchemy import URL, create_engine, make_url
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .config import load_database_config, load_database_url


_ENGINE: Engine | None = None
_SESSION_FACTORY: sessionmaker[Session] | None = None
_ENGINE_LOCK = Lock()
# (the ordinary engine it was derived from, billing's factory)
_BILLING: tuple[Engine, sessionmaker[Session]] | None = None
_BILLING_LOCK = Lock()


def get_engine() -> Engine | None:
    """Return the lazy engine, or None when DB support is disabled.

    Importing this module and calling this function while DB support is
    disabled performs no database I/O.

    Engine/session-factory initialization is published atomically so another
    thread cannot observe a partially initialized database layer.
    """

    global _ENGINE
    global _SESSION_FACTORY

    database_url = load_database_url()
    config = None if database_url else load_database_config()

    if database_url is None and config is None:
        return None

    if _ENGINE is not None and _SESSION_FACTORY is not None:
        return _ENGINE

    with _ENGINE_LOCK:
        if _ENGINE is None or _SESSION_FACTORY is None:
            if database_url is not None:
                url = make_url(database_url)
            else:
                url = URL.create(
                    drivername="postgresql+psycopg",
                    username=config.user,
                    password=config.password,
                    host=config.host,
                    port=config.port,
                    database=config.database,
                )

            new_engine = create_engine(
                url,
                pool_size=2,
                max_overflow=2,
                pool_timeout=2,
                pool_pre_ping=True,
                pool_recycle=1800,
                echo=False,
                hide_parameters=True,
                connect_args={
                    "connect_timeout": 3,
                    "application_name": "kalillac-v31",
                },
            )

            new_session_factory = sessionmaker(
                bind=new_engine,
                expire_on_commit=False,
            )

            # Publish the factory first and the engine last. The fast path
            # requires both, so callers can never observe half-initialized state.
            _SESSION_FACTORY = new_session_factory
            _ENGINE = new_engine

    return _ENGINE


@contextmanager
def session_scope() -> Iterator[Session]:
    """Provide a short-lived transaction.

    Callers must never hold this open across model/search calls or while
    holding Kalillac's global session lock.
    """

    engine = get_engine()

    if engine is None or _SESSION_FACTORY is None:
        raise RuntimeError("Kalillac database support is disabled.")

    session = _SESSION_FACTORY()

    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session_factory() -> sessionmaker[Session] | None:
    """Return the session factory, or None when DB support is disabled."""

    if get_engine() is None:
        return None

    return _SESSION_FACTORY


def get_billing_session_factory() -> sessionmaker[Session] | None:
    """Billing's own session factory, or None when DB support is disabled (docs/COMMERCIAL_LIFECYCLE_DESIGN.md,
    A4).

    The database and credentials of get_session_factory(), on a separate small pool: a billing operation keeps
    its connection while it waits for Stripe, so billing alone can exhaust only these connections, never the
    ones sign-in and every other account route use. A request that finds them all taken fails within
    BILLING_POOL_TIMEOUT_SECONDS (billing's 503 "busy" answer). Every billing transaction sets its own limits
    explicitly, shortened to the operation's remaining time (kalillac_billing.service.apply_billing_limits and
    kalillac_billing.deadlines.apply_deadline_limits); nothing is registered on this engine.
    A non-PostgreSQL factory (test databases) is returned as it is. Nothing billing-specific is imported unless
    billing asks for this factory."""

    global _BILLING

    ordinary = get_session_factory()
    if ordinary is None:
        return None
    bind = ordinary.kw.get("bind")
    if not isinstance(bind, Engine) or bind.dialect.name != "postgresql":
        return ordinary
    current = _BILLING
    if current is not None and current[0] is bind:
        return current[1]

    from kalillac_billing import deadlines

    with _BILLING_LOCK:
        if _BILLING is None or _BILLING[0] is not bind:
            engine = create_engine(
                bind.url,
                pool_size=deadlines.BILLING_POOL_SIZE,
                max_overflow=deadlines.BILLING_POOL_OVERFLOW,
                pool_timeout=deadlines.BILLING_POOL_TIMEOUT_SECONDS,
                pool_pre_ping=True,
                pool_recycle=1800,
                echo=False,
                hide_parameters=True,
                connect_args={
                    "connect_timeout": 3,
                    "application_name": "kalillac-v31-billing",
                },
            )
            _BILLING = (bind, sessionmaker(bind=engine, expire_on_commit=False))

    return _BILLING[1]


def get_spaces_session_factory():
    """The Space router's session factory.

    Exactly get_session_factory() unless KALILLAC_GOVERNED_SPACES is on. Then it is the same P1 factory for every
    ordinary caller, carrying the dedicated governed engine that kalillac_spaces.router.run_transaction uses for
    its transactions (Phase 4C.3B S2). The governed module is imported only in that case."""

    factory = get_session_factory()
    if factory is None:
        return None
    from .config import governed_spaces_enabled
    if not governed_spaces_enabled():
        return factory
    from . import governed
    return governed.GovernedSessionFactory(factory, governed.get_governed_engine())
