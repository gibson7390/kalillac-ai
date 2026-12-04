# Isolated commercial development profile

Use settings.env.template for a freshly provisioned commercial development environment with
its own database, listener, and file root. The required migration head is
0033_commercial_closure_terminal.

Export that environment's settings and run
    python deploy/commercial/preflight.py --state-root <isolated-state-root>

The preflight checks the release migration graph and the installed revision on the validated
loopback database. Provision a distinct login for `KALILLAC_COMMERCIAL_DB_VERSION_USER` with
`CONNECT` on the isolated database, `USAGE` on schema `kalillac`, and `SELECT` on
`kalillac.alembic_version`. Supply `KALILLAC_COMMERCIAL_DB_VERSION_PASSWORD` separately. The
release check uses a read-only transaction and verifies the installed closure and spending-hold
routines, which distinguish this release from earlier development builds with revision `0032`.
A database at 0030-0032 still carries 0030's closure guard body; this release refuses it (the
V1 classifier and the preflight accept only 0033's body) until `alembic upgrade head` installs 0033.
Use `--offline` for build and configuration
checks before provisioning. The release output must include `database_migration_head`.

The preflight also checks provider attempt controls, provider pricing, daily and monthly
account limits, the priced model, and isolation settings. Retain its finance-configuration
digest with verification results and compare the digest across workers.

Use synthetic billing fixtures with this profile. Stripe test-mode account operations require
separate authorization. Provision the dedicated owner role using the owner API runbook. Rehearse
the upgrade, configured role grants, and rollback of a failed migration on disposable PostgreSQL.

Capture the database and file-store state at the same checkpoint. Restore to a second isolated
target and verify the application revision, billing history, file contents, and role boundaries.
The older application release rollback covers the service configuration and release pointer.
Commercial data recovery also requires a verified data restore or forward migration.
