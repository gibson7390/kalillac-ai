"""Stage S4 test support: governed engines for the disposable test world, and a registered synthetic keyring.

Every engine here is the accepted governed engine (kalillac_db.governed), logged in as the role named, against the
disposable cluster on 127.0.0.1 (a literal address and an explicit sslmode, as the engine requires). Nothing here
activates a cryptographic authority: tests that need one run it in a fresh child process (account_keys_scenarios).
Every key, keyring and account is synthetic.
"""
from __future__ import annotations

import os
import uuid

from sqlalchemy import make_url, text


def owned_params(url, application_name, **changes) -> dict:
    """Governed-engine parameters for a SQLAlchemy URL of the disposable cluster (127.0.0.1, no TLS)."""
    url = make_url(url) if isinstance(url, str) else url
    assert url.host == "127.0.0.1"
    params = {"host": "127.0.0.1", "hostaddr": "127.0.0.1", "port": str(url.port or 5432), "dbname": url.database,
              "user": url.username, "password": url.password or "", "sslmode": "disable",
              "target_session_attrs": "any", "load_balance_hosts": "disable", "gssencmode": "disable",
              "application_name": application_name}
    params.update(changes)
    return params


def admin_url(w):
    return make_url(os.environ["KALILLAC_REGISTRATION_TEST_POSTGRES_URL"]).set(database=w.migration.url.database)


def runtime_owned(w, application_name="kalillac-s4-test-runtime", port=None):
    """A governed engine logged in as the runtime login R (the key service's own login)."""
    from kalillac_db.governed import create_owned_engine
    changes = {} if port is None else {"port": str(port)}
    return create_owned_engine(owned_params(w.runtime_engine.url, application_name, **changes), pool_size=2)


def admin_owned(w, application_name="kalillac-s4-test-admin", port=None):
    """A governed engine logged in as the disposable superuser (an operator tool's administrative login)."""
    from kalillac_db.governed import create_owned_engine
    changes = {} if port is None else {"port": str(port)}
    return create_owned_engine(owned_params(admin_url(w), application_name, **changes), pool_size=1)


def keyring_env(path) -> dict:
    return {"KALILLAC_CONTENT_KEYRING_FILE": str(path), "KALILLAC_CONTENT_KEYRING_SYNTHETIC": "1"}


def instance_of(w):
    with w.admin_engine.connect() as c:
        return c.scalar(text("SELECT database_instance_id FROM kalillac.account_registration_activation"))


def write_keyring(w, tmp_path, *, deployment=None, instance=None, name="content-keyring.json"):
    """A fresh synthetic keyring for this database (or for another deployment or instance); returns (keyring, path)."""
    from kalillac_keys.keyring import load_keyring
    from tools.provision_content_keys import synthetic_keyring
    path = tmp_path / name
    synthetic_keyring(path, str(deployment or uuid.uuid4()), str(instance or instance_of(w)))
    keyring, _synthetic = load_keyring(keyring_env(path))
    return keyring, path


def register_keyring(w, keyring):
    """Record the keyring's deployment and KEK in the database, through the real registration tool."""
    from tools.provision_content_keys import register
    engine = admin_owned(w, "kalillac-s4-test-register")
    try:
        return register(engine, keyring, synthetic=True, apply=True)
    finally:
        engine.close()


def key_service(w, keyring, *, engine=None, login=None):
    """The real account-key service on a governed runtime engine, without an activated authority (it can check,
    read and authenticate; it cannot wrap). The caller closes service._engine."""
    from kalillac_keys.service import AccountKeys
    return AccountKeys(keyring, None, engine or runtime_owned(w), login=login or w.names["app"])
