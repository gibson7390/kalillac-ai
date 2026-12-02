"""The serving process's start-up sequence when account keys are on (lifecycle contract L-1 to L-6).

prepare() is called once by the controlled launcher (kalillac_server.py), after it has refused every unsupported
process topology and acquired its singleton, and before the server accepts a connection:

    1. import the application, so everything it does at import time (process creation included) happens before
       activation;
    2. read and parse the content keyring (it needs no database and no authority);
    3. start the helper broker, then activate the process's cryptographic authority and verify the boundary;
    4. run the startup checks against the database (as the runtime login, through the governed engine), the catalog
       and the known-answer vectors;
    5. bind the document worker to the broker;
    6. install the service for request code, with the launcher's topology attestation (runtime.ready()).

Any failure raises KeyStartupRefused: the launcher prints a fixed line and exits non-zero. It never serves with
encryption deferred, without its broker, or with an unchecked keyring. With the feature off, prepare() returns None
and nothing in this package is used.

Enabled mode needs the component database settings (KALILLAC_DB_HOST, KALILLAC_DB_HOSTADDR or a socket directory, an
explicit KALILLAC_DB_SSLMODE, ...): the same governable target the accepted governed engine requires.
"""
from __future__ import annotations

import importlib

from . import account_keys_enabled, runtime
from .errors import KeyStartupRefused

SETTING = "KALILLAC_ACCOUNT_KEYS"
APPLICATION_NAME = "kalillac-account-keys"


class Started:
    """What the launcher holds until the process ends."""

    def __init__(self, process, service, synthetic: bool, engine) -> None:
        self.process, self.service, self.synthetic, self.engine = process, service, synthetic, engine

    def close(self) -> None:
        try:
            self.process.close()
        finally:
            if self.engine is not None:
                self.engine.close()


def key_engine(environ, params=None):
    """The governed engine of the key service, logged in as the runtime login, and that login."""
    from kalillac_db.config import DatabaseConfigError
    from kalillac_db.governed import GovernedError, create_owned_engine, load_owned_params
    try:
        if params is None:
            params = load_owned_params(environ, setting=SETTING, application_name=APPLICATION_NAME)
        return create_owned_engine(params, pool_size=2), params["user"]
    except (DatabaseConfigError, GovernedError):
        raise KeyStartupRefused("database_ungovernable") from None


def prepare(environ, *, application: str | None = "app_fastapi_candidate", params=None, helpers: bool = True,
            topology: str | None = None):
    """None when the feature is off; otherwise the started service, or KeyStartupRefused. `params` overrides the
    component database settings (tests and tools); `topology` is the launcher's attestation (runtime.ready)."""
    if not account_keys_enabled(environ):
        return None
    from kalillac_db.config import database_enabled
    if params is None and not database_enabled():
        raise KeyStartupRefused("database_disabled")
    if application:
        try:
            importlib.import_module(application)            # 1: before activation
        except Exception:
            raise KeyStartupRefused("application_import_failed") from None
    from .keyring import load_keyring
    keyring, synthetic = load_keyring(environ)              # 2
    engine, login = key_engine(environ, params)
    from .process import start_encrypting_process
    try:
        process = start_encrypting_process(helpers=helpers)  # 3 (broker first, then activation)
    except BaseException:
        engine.close()
        raise
    try:
        from .service import AccountKeys
        service = AccountKeys(keyring, process, engine, login=login)
        service.startup_checks()                            # 4
        if helpers:
            process.bind_document_worker()                  # 5
        runtime.install(service, process=process, topology=topology)   # 6
    except BaseException:
        try:
            process.close()
        finally:
            engine.close()
        raise
    return Started(process, service, synthetic, engine)
