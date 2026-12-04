# Isolated commercial development profile

Use settings.env.template for a freshly provisioned commercial development environment with
its own database, listener, and file root. The required migration head is
0034_commercial_checkout_fence.

Export that environment's settings and run
    python deploy/commercial/preflight.py --state-root <isolated-state-root>

The preflight checks the release migration graph and the installed revision on the validated
loopback database. Provision a distinct login for `KALILLAC_COMMERCIAL_DB_VERSION_USER` with
`CONNECT` on the isolated database, `USAGE` on schema `kalillac`, and `SELECT` on
`kalillac.alembic_version`. Supply `KALILLAC_COMMERCIAL_DB_VERSION_PASSWORD` separately. The
release check uses one read-only REPEATABLE READ transaction. It verifies the installed revision,
the closure and spending-hold routine digests, and then the whole commercial catalog
(`kalillac_db.commercial_catalog`, catalog reads only, so the version login needs no further
grant): every 0030-0034 table, column, constraint, index, routine (body digest, owner, SECURITY
DEFINER, configuration, ACL), the closure trigger (definition, enabled), the runtime grants, the
administration role's exact grants and isolation, and no PUBLIC grant. It accepts only the
`head` classification. Revisions 0030 and 0032 were redefined under the same ids during
development, so a database may record a revision whose objects differ from this release's; the
preflight then refuses with a pointer to `candidate/tools/commercial_schema_repair.py`. Run that
tool as a dry run first; the procedure, the supported predecessors and the recovery of unsupported
states are in docs/COMMERCIAL_MIGRATION_RECOVERY.md. A database at a reviewed earlier revision
still carries an earlier closure guard body; this release refuses it until `alembic upgrade head`
installs the head.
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
