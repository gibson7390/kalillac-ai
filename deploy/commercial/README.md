# Isolated commercial development profile

Use settings.env.template for a freshly provisioned commercial development environment with
its own database, listener, and file root. The required migration head is
0032_commercial_support_admin.

Export that environment's settings and run
    python deploy/commercial/preflight.py --state-root <isolated-state-root>

The preflight evaluates the release migration graph and configuration offline. It checks the
provider attempt controls, provider pricing, daily and monthly account limits, priced model,
and isolation settings. Retain its finance-configuration digest with verification results and
compare the digest across workers.

Use synthetic billing fixtures with this profile. Stripe test-mode account operations require
separate authorization. Provision the dedicated owner role using the owner API runbook. Rehearse
the upgrade, configured role grants, and rollback of a failed migration on disposable PostgreSQL.

Capture the database and file-store state at the same checkpoint. Restore to a second isolated
target and verify the application revision, billing history, file contents, and role boundaries.
The older application release rollback covers the service configuration and release pointer.
Commercial data recovery also requires a verified data restore or forward migration.
