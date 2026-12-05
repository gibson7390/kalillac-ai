"""What THIS serving process enforces against provider spending, for the owner dashboard
(kalillac_admin.spending.serving_evidence; docs/OWNER_DASHBOARD.md).

Read at snapshot time from the very object the process's admission path consults: the provider-control service
the application set at startup from its own configuration (kalillac_routing.provider_controls.SERVICE, with its
Financial Safeguards configuration as `.finance`). Never from an environment another process could read
differently, and never by importing anything: the module is looked up among those the application has ALREADY
loaded, so monitoring loads no routing or response code. If it is not loaded, nothing is published (None) and
the dashboard says "unknown".

Provider attempt ceilings and Financial Safeguards (whose admission is the only place the emergency hold is
consulted) are published as separate values and never merged.
"""
from __future__ import annotations

import sys

SERVICE_MODULE = "kalillac_routing.provider_controls"
ENFORCED, OFF = "enforced", "off"


def spending_controls(modules=None) -> dict | None:
    module = (sys.modules if modules is None else modules).get(SERVICE_MODULE)
    if module is None or not hasattr(module, "SERVICE"):
        return None
    service = module.SERVICE
    ceilings = service is not None
    finance = ceilings and getattr(service, "finance", None) is not None
    accounts = ceilings and getattr(getattr(service, "config", None), "accounts", None) is not None
    return {"provider_attempt_ceilings": ENFORCED if ceilings else OFF,
            "financial_safeguards": ENFORCED if finance else OFF,
            "account_attempt_limits": ENFORCED if accounts else OFF}
