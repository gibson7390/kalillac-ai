"""Run the private owner administration API (kalillac_admin) as its own process.

    python tools/owner_admin_server.py            (from candidate/, in the private deployment context)

Never part of the public application. Settings (docs/OWNER_ADMIN_API.md):
  KALILLAC_ADMIN_TOKEN_SHA256      required; the SHA-256 hex digest of the owner bearer token
  KALILLAC_ADMIN_DATABASE_URL      required; the administration login (not the serving application's)
  KALILLAC_ADMIN_HOST / _PORT      default 127.0.0.1:8070; a non-loopback host is refused unless
                                   KALILLAC_ADMIN_ALLOW_NON_LOOPBACK=true
  KALILLAC_BILLING_ENABLED + the billing settings: reconcile and cancel (otherwise not_configured)
  KALILLAC_V1_OPERATOR_CREDENTIALS_FILE + the V1 role settings: closure requests through the V1
                                   operator authority (otherwise not_configured)

Startup is refused (exit 2, the setting named, never its value) when any of these is missing or invalid,
or when the administration login lacks the grants of the KALILLAC_ADMIN_ROLE role (migration 0032).
Uvicorn's access log is off: requests are not logged, and the audit table records every action. The
token never appears in any output.
"""
from __future__ import annotations

import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.append(str(Path(__file__).resolve().parent))          # v1_account_support, for closure requests

EXIT_REFUSED = 2


def build(environ=os.environ):
    """(asgi app, ServerSettings, engine). Raises AdminConfigError (or a billing/database configuration
    error naming its setting) before anything connects."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from kalillac_admin.adapters import BillingActions, OperatorActions
    from kalillac_admin.app import build_admin_app
    from kalillac_admin.config import load_admin_settings, load_server_settings

    settings = load_admin_settings(environ)
    server = load_server_settings(environ)
    engine = create_engine(server.database_url, pool_size=2, max_overflow=2, pool_timeout=5, pool_pre_ping=True,
                           pool_recycle=1800, hide_parameters=True,
                           connect_args={"connect_timeout": 5, "application_name": "kalillac-owner-admin"})
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    billing = None
    from kalillac_billing.config import billing_enabled
    if billing_enabled():
        from kalillac_billing.config import load_billing_config
        from kalillac_billing.stripe_gateway import StripeGateway
        from kalillac_billing.deadlines import install_statement_deadlines
        config = load_billing_config()
        # Billing operations run from here are statement-bounded by their deadlines, as in the application.
        install_statement_deadlines(engine)
        billing = BillingActions(gateway=StripeGateway(config), session_factory=factory,
                                 allowed_price_ids=config.allowed_price_ids)

    operator = OperatorActions(None)
    if environ.get("KALILLAC_V1_OPERATOR_CREDENTIALS_FILE", "").strip():
        import v1_account_support
        operator = OperatorActions(lambda: v1_account_support.operator_from_settings(factory, environ))

    app = build_admin_app(settings=settings, session_factory=factory, billing=billing, operator=operator)
    return app, server, engine


def main(argv=None, environ=os.environ, serve=None, verify=None):
    """verify(engine) raises AdminConfigError when the login lacks its grants (default: the real check)."""
    from kalillac_admin.auth import AdminConfigError
    from kalillac_admin.config import verify_admin_grants
    try:
        app, server, engine = build(environ)
    except AdminConfigError as error:
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_REFUSED
    except Exception as error:   # A billing or database configuration error names its setting only.
        print(f"refused: {type(error).__name__}: {error}" if type(error).__name__.endswith("ConfigError")
              else f"refused: {type(error).__name__}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        if verify is None:
            verify_admin_grants(engine, environ)
        else:
            verify(engine)
    except AdminConfigError as error:
        engine.dispose()
        print(f"refused: {error}", file=sys.stderr)
        return EXIT_REFUSED
    try:
        if serve is None:
            import uvicorn
            uvicorn.run(app, host=server.host, port=server.port, access_log=False, log_level="warning",
                        proxy_headers=False, server_header=False, date_header=False)
        else:
            serve(app, server)
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
