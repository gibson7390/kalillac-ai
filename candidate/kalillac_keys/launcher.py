"""The serving process's start-up sequence when account keys are on (lifecycle contract L-1 to L-6).

prepare() is called once by the controlled launcher (kalillac_server.py), after it has refused every unsupported
process topology and acquired its singleton, and before the server accepts a connection:

    1. import the application, so everything it does at import time (process creation included) happens before
       activation;
    2. read and parse the content keyring (it needs no database and no authority);
    3. start the helper broker, then activate the process's cryptographic authority and verify the boundary;
    4. run the startup checks against the database, the catalog and the known-answer vectors;
    5. bind the document worker to the broker;
    6. install the service for request code.

Any failure raises KeyStartupRefused: the launcher prints a fixed line and exits non-zero. It never serves with
encryption deferred, without its broker, or with an unchecked keyring. With the feature off, prepare() returns None
and nothing in this package is used.
"""
from __future__ import annotations

import importlib

from . import account_keys_enabled, runtime
from .errors import KeyStartupRefused


class Started:
    """What the launcher holds until the process ends."""

    def __init__(self, process, service, synthetic: bool) -> None:
        self.process, self.service, self.synthetic = process, service, synthetic

    def close(self) -> None:
        self.process.close()


def prepare(environ, *, application: str | None = "app_fastapi_candidate", session_factory=None, helpers: bool = True):
    """None when the feature is off; otherwise the started service, or KeyStartupRefused."""
    if not account_keys_enabled(environ):
        return None
    from kalillac_db.config import database_enabled
    if session_factory is None and not database_enabled():
        raise KeyStartupRefused("database_disabled")
    if application:
        try:
            importlib.import_module(application)            # 1: before activation
        except Exception:
            raise KeyStartupRefused("application_import_failed") from None
    from .keyring import load_keyring
    keyring, synthetic = load_keyring(environ)              # 2
    from .process import start_encrypting_process
    process = start_encrypting_process(helpers=helpers)     # 3 (broker first, then activation)
    try:
        if session_factory is None:
            from kalillac_db.engine import get_session_factory
            session_factory = get_session_factory()
        if session_factory is None:
            raise KeyStartupRefused("database_disabled")
        from .service import AccountKeys
        service = AccountKeys(keyring, process, session_factory)
        service.startup_checks()                            # 4
        if helpers:
            process.bind_document_worker()                  # 5
        runtime.install(service)                            # 6
    except BaseException:
        process.close()
        raise
    return Started(process, service, synthetic)
