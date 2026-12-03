"""Settings of the private owner administration process (tools/owner_admin_server.py).

    KALILLAC_ADMIN_TOKEN_SHA256        required: SHA-256 hex digest of the owner bearer token
    KALILLAC_ADMIN_DATABASE_URL        required: postgresql+psycopg:// URL of the administration login, which
                                       must differ from the serving application's login (or the file
                                       kalillac_admin_database_url in $CREDENTIALS_DIRECTORY)
    KALILLAC_ADMIN_HOST                bind address, default 127.0.0.1
    KALILLAC_ADMIN_PORT                default 8070
    KALILLAC_ADMIN_ALLOW_NON_LOOPBACK  "true" to bind a non-loopback address (default refused)
    KALILLAC_ADMIN_ALLOWED_HOSTS       extra accepted Host header names, comma separated
    KALILLAC_ADMIN_ACTOR               the actor label written to the audit, default "owner"

Every error names the setting, never its value.
"""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
from pathlib import Path
import re

from .auth import TOKEN_HASH_ENV, AdminConfigError, parse_token_hash

DATABASE_URL_ENV = "KALILLAC_ADMIN_DATABASE_URL"
DATABASE_URL_CREDENTIAL = "kalillac_admin_database_url"
HOST_ENV = "KALILLAC_ADMIN_HOST"
PORT_ENV = "KALILLAC_ADMIN_PORT"
NON_LOOPBACK_ENV = "KALILLAC_ADMIN_ALLOW_NON_LOOPBACK"
ALLOWED_HOSTS_ENV = "KALILLAC_ADMIN_ALLOWED_HOSTS"
ACTOR_ENV = "KALILLAC_ADMIN_ACTOR"
DEFAULT_HOST, DEFAULT_PORT = "127.0.0.1", 8070
_ACTOR = re.compile(r"[a-z0-9][a-z0-9_.-]{0,31}")
_HOSTNAME = re.compile(r"[a-z0-9.-]{1,253}|\[[0-9a-f:]{2,39}\]")
_TRUE = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AdminSettings:
    token_sha256: bytes
    actor: str = "owner"
    allowed_hosts: frozenset = frozenset({"127.0.0.1", "localhost", "[::1]"})

    def __repr__(self):
        return f"AdminSettings(actor={self.actor!r})"


@dataclass(frozen=True)
class ServerSettings:
    host: str
    port: int
    database_url: str

    def __repr__(self):
        return f"ServerSettings(host={self.host!r}, port={self.port})"


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def load_admin_settings(environ=os.environ) -> AdminSettings:
    digest = parse_token_hash(environ.get(TOKEN_HASH_ENV))
    actor = environ.get(ACTOR_ENV, "").strip() or "owner"
    if not _ACTOR.fullmatch(actor):
        raise AdminConfigError(f"{ACTOR_ENV} must be a short lowercase label.")
    hosts = set(AdminSettings.__dataclass_fields__["allowed_hosts"].default)
    for name in (part.strip().lower() for part in environ.get(ALLOWED_HOSTS_ENV, "").split(",")):
        if not name:
            continue
        if not _HOSTNAME.fullmatch(name):
            raise AdminConfigError(f"{ALLOWED_HOSTS_ENV} must list host names.")
        hosts.add(name)
    return AdminSettings(token_sha256=digest, actor=actor, allowed_hosts=frozenset(hosts))


def _database_url(environ):
    directory = environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        try:
            value = (Path(directory) / DATABASE_URL_CREDENTIAL).read_text(encoding="utf-8").strip()
        except OSError:
            value = ""
        if value:
            return value
    return environ.get(DATABASE_URL_ENV, "").strip()


def _serving_usernames(environ):
    """The serving application's database login names, as far as this environment shows them."""
    from sqlalchemy import make_url
    from kalillac_db.migration_roles import DEFAULT_MIGRATION_APP_ROLE
    names = {DEFAULT_MIGRATION_APP_ROLE, environ.get("KALILLAC_MIGRATION_APP_ROLE", "").strip(),
             environ.get("KALILLAC_DB_USER", "").strip()}
    serving = environ.get("KALILLAC_DATABASE_URL", "").strip()
    if serving:
        try:
            names.add(make_url(serving).username or "")
        except Exception:
            pass
    return {name for name in names if name}


def load_server_settings(environ=os.environ) -> ServerSettings:
    from sqlalchemy import make_url
    host = environ.get(HOST_ENV, "").strip() or DEFAULT_HOST
    allow_remote = environ.get(NON_LOOPBACK_ENV, "").strip().lower() in _TRUE
    if not is_loopback(host) and not allow_remote:
        raise AdminConfigError(f"{HOST_ENV} must be a loopback address unless {NON_LOOPBACK_ENV} is true.")
    raw_port = environ.get(PORT_ENV, "").strip() or str(DEFAULT_PORT)
    if not raw_port.isdigit() or not 1 <= int(raw_port) <= 65535:
        raise AdminConfigError(f"{PORT_ENV} must be a TCP port.")
    url = _database_url(environ)
    if not url.startswith("postgresql+psycopg://"):
        raise AdminConfigError(f"{DATABASE_URL_ENV} must be a postgresql+psycopg:// URL.")
    try:
        parsed = make_url(url)
    except Exception:
        raise AdminConfigError(f"{DATABASE_URL_ENV} must be a postgresql+psycopg:// URL.") from None
    if not parsed.username or parsed.username in _serving_usernames(environ):
        raise AdminConfigError(f"{DATABASE_URL_ENV} must name the administration login, not the serving "
                               "application's.")
    if url == environ.get("KALILLAC_DATABASE_URL", "").strip():
        raise AdminConfigError(f"{DATABASE_URL_ENV} must differ from the serving application's database URL.")
    return ServerSettings(host=host, port=int(raw_port), database_url=url)


# The privileges the administration login must hold (through the NOLOGIN role named by KALILLAC_ADMIN_ROLE
# when migration 0032 ran, or granted by the operator afterwards: docs/OWNER_ADMIN_API.md).
REQUIRED_TABLE_PRIVILEGES = (
    ("kalillac.support_requests", "SELECT"),
    ("kalillac.support_request_notes", "SELECT"),
    ("kalillac.support_request_notes", "INSERT"),
    ("kalillac.admin_audit_events", "SELECT"),
    ("kalillac.admin_audit_events", "INSERT"),
)
REQUIRED_COLUMN_PRIVILEGES = (
    ("kalillac.support_requests", "status", "UPDATE"),
    ("kalillac.support_requests", "updated_at", "UPDATE"),
)


def missing_admin_grants(connection) -> list[str]:
    """The administration privileges this database login lacks ("table:privilege" or
    "table.column:privilege"); empty when it holds them all, and on databases without roles (SQLite)."""
    from sqlalchemy import text
    if connection.dialect.name != "postgresql":
        return []
    missing = [f"{table}:{privilege}" for table, privilege in REQUIRED_TABLE_PRIVILEGES
               if not connection.scalar(text("SELECT has_table_privilege(CAST(:t AS text), CAST(:p AS text))"),
                                        {"t": table, "p": privilege})]
    missing += [f"{table}.{column}:{privilege}" for table, column, privilege in REQUIRED_COLUMN_PRIVILEGES
                if not connection.scalar(text("SELECT has_column_privilege(CAST(:t AS text), CAST(:c AS text),"
                                              " CAST(:p AS text))"), {"t": table, "c": column, "p": privilege})]
    return missing


def verify_admin_grants(engine) -> None:
    """Refuse to serve (AdminConfigError) when the administration login lacks its grants or the database
    cannot be reached to check them."""
    try:
        with engine.connect() as connection:
            missing = missing_admin_grants(connection)
    except Exception:
        raise AdminConfigError(f"{DATABASE_URL_ENV}: the database could not be reached to check the "
                               "administration grants.") from None
    if missing:
        raise AdminConfigError(f"{DATABASE_URL_ENV} login lacks the administration grants (KALILLAC_ADMIN_ROLE, "
                               "migration 0032): " + ", ".join(missing))
