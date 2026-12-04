"""Operational monitoring, reliability and incident support (docs/OPERATIONS_MONITORING.md).

Importing this package performs no I/O and changes nothing in the application. The only hook into the
public application is kalillac_ops.integration.install, called from the end of app_fastapi_candidate.py,
which does nothing unless KALILLAC_OPS_METRICS_ENABLED or KALILLAC_OPS_READINESS_ENABLED is on.
"""
