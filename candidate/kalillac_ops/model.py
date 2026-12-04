"""The vocabulary every operational check, event and alert shares (docs/OPERATIONS_MONITORING.md).

Nothing here may carry free text. A check result, an event or an alert holds only:
  * fixed codes (lowercase identifiers),
  * environment-variable NAMES (never values),
  * numbers, booleans, None,
  * UTC timestamps,
  * short tuples of the above.
`safe_value` enforces that at construction, so a credential, a path, an email, an exception message or a
customer identifier cannot enter an operational record by accident: the constructor raises instead.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
import re
from types import MappingProxyType
from typing import Mapping

# --- statuses -------------------------------------------------------------------------------------------

OK = "ok"
DEGRADED = "degraded"            # Working, with reduced function or margin (a latch, a hold, low disk).
UNAVAILABLE = "unavailable"      # A dependency cannot be reached or used.
UNSAFE = "unsafe"                # Running would bypass a safeguard: configuration, schema, keys. Operator only.
MAINTENANCE = "maintenance"      # Deliberately out of service.
DISABLED = "disabled"            # The feature is off by configuration; nothing to check.
UNKNOWN = "unknown"              # The check could not decide (timeout, no permission, no evidence).
STATUSES = (OK, DEGRADED, UNAVAILABLE, UNSAFE, MAINTENANCE, DISABLED, UNKNOWN)

# Overall states of a report.
READY = "ready"
NOT_READY = "not_ready"
OVERALL_STATES = (READY, DEGRADED, NOT_READY, MAINTENANCE, UNSAFE)

# --- components -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Component:
    name: str
    # A critical component that is not ok/degraded/disabled makes the service not ready.
    critical: bool


COMPONENTS = MappingProxyType({c.name: c for c in (
    Component("app", True),
    Component("database", True),
    Component("db_pool", True),
    Component("billing_pool", False),
    Component("schema", True),
    Component("configuration", True),
    Component("filestore", True),
    Component("storage", True),
    Component("encryption", False),     # Volume (at-rest) encryption: deploy/release/volumecheck.py.
    Component("crypto", True),
    Component("keys", True),
    Component("billing", False),
    Component("finance", False),
    Component("jobs", False),
    Component("backup", False),
    Component("recovery", False),
    Component("deployment", True),
    Component("maintenance", True),
    Component("alerting", False),
    Component("monitoring", False),      # The monitoring login and the app's metrics snapshot themselves.
)})

# --- safe values ----------------------------------------------------------------------------------------

CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
# Variable names only under the prefixes Kalillac's settings use: an all-capitals token (base32) never passes.
ENV_NAME = re.compile(r"(?:KALILLAC|WEB_CONCURRENCY|UVICORN|GUNICORN|CREDENTIALS_DIRECTORY)[A-Z0-9_]{0,55}")
# A lowercase code still could be an identifier or a token (hex session tokens, some provider ids): refuse
# hex runs and long segments that mix letters and digits.
_HEX_RUN = re.compile(r"[0-9a-f]{12,}")
TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")
MAX_SEQUENCE = 32
MAX_FACTS = 32


class UnsafeValue(ValueError):
    """A value that is not a fixed code, a variable name, a number, a boolean, None or a UTC timestamp."""


def safe_value(value):
    """Return value if it may enter an operational record; raise UnsafeValue otherwise."""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise UnsafeValue("non-finite number")
        return value
    if isinstance(value, str):
        if _is_code(value) or ENV_NAME.fullmatch(value) or TIMESTAMP.fullmatch(value):
            return value
        raise UnsafeValue("free text")
    if isinstance(value, (tuple, list)):
        if len(value) > MAX_SEQUENCE:
            raise UnsafeValue("sequence too long")
        return tuple(safe_value(item) for item in value)
    raise UnsafeValue(type(value).__name__)


def _is_code(value: str) -> bool:
    if not CODE.fullmatch(value) or _HEX_RUN.search(value):
        return False
    return not any(len(part) >= 10 and any(ch.isdigit() for ch in part) for part in value.split("_"))


def safe_facts(facts: Mapping | None) -> Mapping:
    facts = dict(facts or {})
    if len(facts) > MAX_FACTS:
        raise UnsafeValue("too many facts")
    for key in facts:
        if not isinstance(key, str) or not _is_code(key):
            raise UnsafeValue("fact name")
    return MappingProxyType({key: safe_value(value) for key, value in sorted(facts.items())})


def code(value: str) -> str:
    if not isinstance(value, str) or not _is_code(value):
        raise UnsafeValue("code")
    return value


def utc_timestamp(moment: datetime | None = None) -> str:
    moment = moment or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("naive datetime")
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not TIMESTAMP.fullmatch(value):
        raise ValueError("timestamp")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# --- check results --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class CheckResult:
    component: str
    status: str
    code: str
    facts: Mapping = field(default_factory=dict)
    duration_ms: int = 0

    def __post_init__(self):
        if self.component not in COMPONENTS:
            raise UnsafeValue("component")
        if self.status not in STATUSES:
            raise UnsafeValue("status")
        code(self.code)
        object.__setattr__(self, "facts", safe_facts(self.facts))
        if type(self.duration_ms) is not int or self.duration_ms < 0:
            raise UnsafeValue("duration")

    def as_dict(self) -> dict:
        return {"component": self.component, "status": self.status, "code": self.code,
                "facts": dict(self.facts), "duration_ms": self.duration_ms}


def result(component: str, status: str, code_: str, **facts) -> CheckResult:
    return CheckResult(component, status, code_, facts)
