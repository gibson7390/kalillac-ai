"""PostgreSQL role handling for Alembic migrations.

The migration login role (for example kalillac_migrate) is NOINHERIT and
holds explicit membership in the owner role. Before migrating it must assume
that role, so every migrated object (including alembic_version) is owned by
the NOLOGIN owner rather than by the login role. If SET ROLE fails, the
error propagates and the migration aborts; there is no fallback.

Role names are per environment so staging can use its own database and
roles (kalillac_staging_owner / kalillac_staging_app):

- KALILLAC_MIGRATION_OWNER_ROLE: role assumed with SET ROLE
  (default kalillac_owner)
- KALILLAC_MIGRATION_APP_ROLE: runtime role granted table DML
  (default kalillac_app)

Each name is validated as a simple lowercase PostgreSQL identifier before it
is placed in SQL. An invalid name raises InvalidRoleName and the migration
fails; it never falls back to the default.

The V1 private-authority roles are operator-provisioned and have no default
at all; an unset or blank setting raises RoleNameRequired:

- KALILLAC_V1_SECURITY_SERVICE_ROLE: NOLOGIN service role S, the only
  grantee of the fixed V1 security functions
- KALILLAC_V1_SECURITY_EXECUTOR_ROLE: NOLOGIN executor role E that owns them
- KALILLAC_V1_SECURITY_OPERATOR_ROLE: NOLOGIN operator role P, the only grantee
  of the operator functions (quarantine, reinstatement), never S

The key-maintenance role (Phase 4C.3B stage S4) is operator-provisioned in the
same way and has no default either:

- KALILLAC_KEY_MAINTENANCE_ROLE: NOLOGIN role K that owns the fixed account-key
  and service-gate functions (migration 0030); reachable only through the
  operator's single owner->K SET edge
"""

from __future__ import annotations

import os
import re

from sqlalchemy.engine import Connection


DEFAULT_MIGRATION_OWNER_ROLE = "kalillac_owner"
DEFAULT_MIGRATION_APP_ROLE = "kalillac_app"

OWNER_ROLE_ENV = "KALILLAC_MIGRATION_OWNER_ROLE"
APP_ROLE_ENV = "KALILLAC_MIGRATION_APP_ROLE"
V1_SECURITY_SERVICE_ROLE_ENV = "KALILLAC_V1_SECURITY_SERVICE_ROLE"
V1_SECURITY_EXECUTOR_ROLE_ENV = "KALILLAC_V1_SECURITY_EXECUTOR_ROLE"
V1_SECURITY_OPERATOR_ROLE_ENV = "KALILLAC_V1_SECURITY_OPERATOR_ROLE"
KEY_MAINTENANCE_ROLE_ENV = "KALILLAC_KEY_MAINTENANCE_ROLE"

# Unquoted PostgreSQL identifier, lowercase only (unquoted names fold to
# lowercase, so uppercase would silently name a different role), at most
# 63 bytes (NAMEDATALEN - 1).
_ROLE_NAME_RE = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class InvalidRoleName(ValueError):
    """A configured role name is not a safe simple identifier."""


class RoleNameRequired(InvalidRoleName):
    """A role setting without a default was not configured."""


def validate_role_name(name: str, setting: str) -> str:
    if not _ROLE_NAME_RE.fullmatch(name):
        raise InvalidRoleName(
            f"{setting} must be a lowercase PostgreSQL identifier "
            "(letters, digits, underscores; at most 63 characters)."
        )

    return name


def _configured_role(setting: str, default: str) -> str:
    # Unset or blank means "use the default"; any other value must be valid.
    value = os.getenv(setting, "").strip()
    return validate_role_name(value or default, setting)


def migration_owner_role() -> str:
    return _configured_role(OWNER_ROLE_ENV, DEFAULT_MIGRATION_OWNER_ROLE)


def migration_app_role() -> str:
    return _configured_role(APP_ROLE_ENV, DEFAULT_MIGRATION_APP_ROLE)


def _required_role(setting: str) -> str:
    value = os.getenv(setting, "").strip()
    if not value:
        raise RoleNameRequired(f"{setting} must be set; it has no default.")
    return validate_role_name(value, setting)


def v1_security_service_role() -> str:
    return _required_role(V1_SECURITY_SERVICE_ROLE_ENV)


def v1_security_executor_role() -> str:
    return _required_role(V1_SECURITY_EXECUTOR_ROLE_ENV)


def v1_security_operator_role() -> str:
    return _required_role(V1_SECURITY_OPERATOR_ROLE_ENV)


def key_maintenance_role() -> str:
    return _required_role(KEY_MAINTENANCE_ROLE_ENV)


def assume_migration_owner(connection: Connection) -> None:
    """SET ROLE to the configured owner on PostgreSQL; no-op elsewhere."""

    if connection.dialect.name != "postgresql":
        return

    connection.exec_driver_sql(f"SET ROLE {migration_owner_role()}")
