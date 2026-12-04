"""Preflight for an isolated commercial release candidate."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

CANDIDATE = Path(__file__).resolve().parents[2] / "candidate"
HEAD = "0034_commercial_checkout_fence"
ISOLATED_DB = re.compile(r"kalillac_commercial_dev_[a-z0-9_]+")
ISOLATED_DEPLOYMENT = re.compile(r"kalillac-commercial-dev-[a-z0-9-]+")
REPAIR_HINT = ("the installed commercial catalog is not this release's reviewed head; run"
               " candidate/tools/commercial_schema_repair.py (dry run) and see docs/COMMERCIAL_MIGRATION_RECOVERY.md")
REQUIRED = (
    "KALILLAC_DB_ENABLED", "KALILLAC_ACCOUNTS_ENABLED", "KALILLAC_V1_ACCOUNT_SECURITY_ENABLED",
    "KALILLAC_PROVIDER_CEILINGS_ENABLED", "KALILLAC_REQUEST_BUDGET_ENABLED", "KALILLAC_USAGE_METERING_ENABLED",
    "KALILLAC_USAGE_ENFORCEMENT_ENABLED", "KALILLAC_FINANCIAL_SAFEGUARDS_ENABLED",
    "KALILLAC_FINANCE_REQUIRE_ACCOUNT_LIMITS",
)


class PreflightError(ValueError):
    pass


def check(environ, state_root, heads, load_financial_config):
    for name in REQUIRED:
        if environ.get(name, "").strip().lower() != "true":
            raise PreflightError(f"{name} must be true")
    if list(heads) != [HEAD]:
        raise PreflightError("unexpected migration head")

    deployment = environ.get("KALILLAC_DEPLOYMENT_ID", "")
    state_root = Path(state_root)
    if not ISOLATED_DEPLOYMENT.fullmatch(deployment) or state_root.name != deployment:
        raise PreflightError("the state root must name this isolated commercial development deployment")
    if not state_root.is_absolute() or state_root.resolve() != state_root:
        raise PreflightError("the state root must be an absolute, resolved path")
    if Path(environ.get("KALILLAC_FILES_ROOT", "")).resolve() != state_root / "files":
        raise PreflightError("the file store must be under the isolated state root")

    if environ.get("KALILLAC_DATABASE_URL") or environ.get("CREDENTIALS_DIRECTORY"):
        raise PreflightError("database or system credential overrides are unavailable in this isolated profile")
    if environ.get("KALILLAC_DB_HOST") != "127.0.0.1" or environ.get("KALILLAC_COMMERCIAL_HOST") != "127.0.0.1":
        raise PreflightError("the development application and database must use loopback")
    for name in ("KALILLAC_DB_NAME", "KALILLAC_DB_USER"):
        if not ISOLATED_DB.fullmatch(environ.get(name, "")):
            raise PreflightError(f"{name} must identify an isolated commercial development principal")
    reserved_ports = {5432, 8001, 8002, 8003, 8040, 8041, 8060, 8061, 8070, 55433, 55437, 55440}
    ports = set()
    for name in ("KALILLAC_DB_PORT", "KALILLAC_COMMERCIAL_PORT"):
        try:
            port = int(environ.get(name, ""))
        except ValueError:
            raise PreflightError(f"{name} must be an isolated TCP port") from None
        if port in reserved_ports | ports or not 1024 <= port <= 65535:
            raise PreflightError(f"{name} must be a distinct isolated TCP port")
        ports.add(port)

    if environ.get("KALILLAC_ADMIN_ALLOW_NON_LOOPBACK", "").strip().lower() in {"1", "true", "yes", "on"}:
        raise PreflightError("the isolated owner API must use loopback")
    admin_url = environ.get("KALILLAC_ADMIN_DATABASE_URL")
    if admin_url:
        try:
            admin = urlsplit(admin_url)
            valid_admin_target = (
                admin.scheme == "postgresql+psycopg" and admin.hostname == environ["KALILLAC_DB_HOST"]
                and admin.port == int(environ["KALILLAC_DB_PORT"])
                and admin.path == "/" + environ["KALILLAC_DB_NAME"] and not admin.query and not admin.fragment
                and ISOLATED_DB.fullmatch(admin.username or "") and admin.username != environ["KALILLAC_DB_USER"]
            )
        except ValueError:
            valid_admin_target = False
        if not valid_admin_target:
            raise PreflightError("the owner API must use a separate login on the isolated commercial database")

    if environ.get("KALILLAC_BILLING_ENABLED", "").strip().lower() != "false":
        raise PreflightError("real Stripe billing must be disabled in this isolated profile")
    if any(environ.get(name) for name in ("KALILLAC_STRIPE_SECRET_KEY", "KALILLAC_STRIPE_WEBHOOK_SECRET")):
        raise PreflightError("Stripe credentials are unavailable in this isolated profile")

    config = load_financial_config(environ)
    if config is None or config.limits.account_exposure is None:
        raise PreflightError("financial pricing and both account-limit periods must be configured")
    if config.prices.openai.model != environ.get("OPENAI_MODEL", "").strip():
        raise PreflightError("the priced model must match the configured OpenAI model")
    pricing = {
        name: value for name, value in environ.items()
        if name.startswith(("KALILLAC_FINANCE_", "KALILLAC_PRICE_"))
    }
    digest = hashlib.sha256(json.dumps(pricing, sort_keys=True).encode()).hexdigest()
    return {"development_deployment": deployment, "migration_head": HEAD, "finance_configuration_sha256": digest}


def check_database_head(environ):
    """Use the validated loopback endpoint and a separate, read-only version login. Besides the revision
    and the two routine digests, the whole commercial catalog (kalillac_db.commercial_catalog: every
    0030-0034 object, owner, ACL, trigger, configuration and the administration role's grants) must be
    exactly this release's head, read from the same REPEATABLE READ snapshot."""
    import psycopg
    from kalillac_billing.closure import GUARD_SIGNATURE, GUARD_SOURCE_SHA256
    from kalillac_db import commercial_catalog
    from kalillac_db.admin_privileges import HOLD_FUNCTION, HOLD_SOURCE_SHA256

    reader = environ.get("KALILLAC_COMMERCIAL_DB_VERSION_USER", "")
    password = environ.get("KALILLAC_COMMERCIAL_DB_VERSION_PASSWORD", "")
    admin = environ.get("KALILLAC_ADMIN_DATABASE_URL", "")
    if (not ISOLATED_DB.fullmatch(reader) or not password.strip()
            or reader == environ["KALILLAC_DB_USER"] or (admin and reader == urlsplit(admin).username)):
        raise PreflightError("a separate isolated database version login is required")
    with psycopg.connect(host="127.0.0.1", hostaddr="127.0.0.1", port=int(environ["KALILLAC_DB_PORT"]),
                         dbname=environ["KALILLAC_DB_NAME"], user=reader, password=password,
                         connect_timeout=3, options="-c default_transaction_read_only=on -c statement_timeout=3000",
                         application_name="kalillac-commercial-preflight", sslmode="disable", gssencmode="disable") as db:
        db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        revisions = db.execute("SELECT version_num FROM kalillac.alembic_version").fetchall()
        if revisions != [(HEAD,)]:
            raise PreflightError("unexpected installed database migration head")
        for signature, digest in ((GUARD_SIGNATURE, GUARD_SOURCE_SHA256), (HOLD_FUNCTION, HOLD_SOURCE_SHA256)):
            routine = db.execute("""
                SELECT prosrc FROM pg_catalog.pg_proc WHERE oid = pg_catalog.to_regprocedure(%s)
            """, (signature,)).fetchone()
            if routine is None or hashlib.sha256(routine[0].encode()).hexdigest() != digest:
                raise PreflightError("the installed commercial migration differs from this release")
        state = commercial_catalog.fingerprint(db, [revision for (revision,) in revisions])
        if HEAD != commercial_catalog.HEAD_REVISION or state.classification != commercial_catalog.HEAD:
            raise PreflightError(REPAIR_HINT)
    return HEAD


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-root", required=True, type=Path)
    parser.add_argument("--offline", action="store_true", help="validate the build and settings before database provisioning")
    args = parser.parse_args()
    sys.path.insert(0, str(CANDIDATE))
    from alembic.script import ScriptDirectory
    from kalillac_finance.config import load_financial_config
    from kalillac_routing.provider_limits import load_controls
    try:
        heads = ScriptDirectory(str(CANDIDATE / "migrations")).get_heads()
        result = check(os.environ, args.state_root, heads, load_financial_config)
        if load_controls() is None:
            raise PreflightError("provider attempt controls must be configured")
        if not args.offline:
            result["database_migration_head"] = check_database_head(os.environ)
    except PreflightError as error:
        print(f"COMMERCIAL_PREFLIGHT_REFUSED {error}", file=sys.stderr)
        return 2
    except Exception as error:
        print(f"COMMERCIAL_PREFLIGHT_REFUSED {type(error).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
