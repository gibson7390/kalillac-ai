"""Structured operational events (docs/OPERATIONS_MONITORING.md, package 3).

An event is one JSON line with a fixed schema:

    event_id      32 lowercase hex, random (uuid4), unique per event
    kind          a stable identifier from KINDS
    severity      info | warning | critical
    component     a model.COMPONENTS name
    code          a sanitized diagnostic code (model.code)
    occurred_at   UTC, seconds
    deployment    the deployment id (KALILLAC_DEPLOYMENT_ID syntax) or null
    release       a 40-hex commit or null
    correlation   32 hex or null: groups events of one ops_check run (never a request or account id)
    incident      32 hex or null: the incident an alert event belongs to
    incident_state  open | resolved | null
    resolution    null | recovered | superseded
    facts         model.safe_facts: codes, setting names, numbers, booleans, timestamps only

Construction refuses anything else, so credentials, keys, tokens, paths, emails, request bodies, prompts,
responses and exception text cannot be logged through this module. The log is bounded: size-based
rotation (max_bytes per file, keep rotated files) and an optional age limit for rotated files. Both bounds
come from the operator's configuration and are owner decisions (D-11); the defaults are conservative.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import uuid
from typing import Mapping

from . import model, storefile

SEVERITIES = ("info", "warning", "critical")
INCIDENT_STATES = ("open", "resolved")
RESOLUTIONS = ("recovered", "superseded")
KINDS = frozenset({
    "ops_check_completed", "ops_check_failed", "component_status_changed",
    "alert_opened", "alert_resolved", "alert_notification_sent", "alert_delivery_failed",
    "alert_notification_suppressed", "notification_flood_suppressed",
    "recovery_outcome_recorded", "recovery_outcome_refused",
})
HEX32 = re.compile(r"[0-9a-f]{32}")
SHA = re.compile(r"[0-9a-f]{40}")
DEPLOYMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
DEFAULT_MAX_BYTES = 1 << 20
DEFAULT_KEEP = 5
DEFAULT_MAX_AGE_DAYS = 30


def new_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class OperationalEvent:
    kind: str
    severity: str
    component: str
    code: str
    occurred_at: str = field(default_factory=model.utc_timestamp)
    event_id: str = field(default_factory=new_id)
    deployment: str | None = None
    release: str | None = None
    correlation: str | None = None
    incident: str | None = None
    incident_state: str | None = None
    resolution: str | None = None
    facts: Mapping = field(default_factory=dict)

    def __post_init__(self):
        if self.kind not in KINDS:
            raise model.UnsafeValue("kind")
        if self.severity not in SEVERITIES:
            raise model.UnsafeValue("severity")
        if self.component not in model.COMPONENTS:
            raise model.UnsafeValue("component")
        model.code(self.code)
        model.parse_timestamp(self.occurred_at)
        for name, pattern in (("event_id", HEX32), ("correlation", HEX32), ("incident", HEX32),
                              ("release", SHA), ("deployment", DEPLOYMENT)):
            value = getattr(self, name)
            if value is None and name != "event_id":
                continue
            if not isinstance(value, str) or not pattern.fullmatch(value):
                raise model.UnsafeValue(name)
        if self.incident_state not in (None, *INCIDENT_STATES):
            raise model.UnsafeValue("incident_state")
        if self.resolution not in (None, *RESOLUTIONS):
            raise model.UnsafeValue("resolution")
        object.__setattr__(self, "facts", model.safe_facts(self.facts))

    def as_dict(self) -> dict:
        return {"event_id": self.event_id, "kind": self.kind, "severity": self.severity,
                "component": self.component, "code": self.code, "occurred_at": self.occurred_at,
                "deployment": self.deployment, "release": self.release, "correlation": self.correlation,
                "incident": self.incident, "incident_state": self.incident_state, "resolution": self.resolution,
                "facts": {k: list(v) if isinstance(v, tuple) else v for k, v in self.facts.items()}}


def from_dict(value: Mapping) -> OperationalEvent:
    """Rebuild (and so re-validate) an event read back from the log."""
    facts = {k: tuple(v) if isinstance(v, list) else v for k, v in dict(value.get("facts") or {}).items()}
    return OperationalEvent(kind=value["kind"], severity=value["severity"], component=value["component"],
                            code=value["code"], occurred_at=value["occurred_at"], event_id=value["event_id"],
                            deployment=value.get("deployment"), release=value.get("release"),
                            correlation=value.get("correlation"), incident=value.get("incident"),
                            incident_state=value.get("incident_state"), resolution=value.get("resolution"),
                            facts=facts)


class EventLog:
    """A bounded JSON-lines event log in a private directory."""

    def __init__(self, path, *, max_bytes: int = DEFAULT_MAX_BYTES, keep: int = DEFAULT_KEEP,
                 max_age_days: int | None = DEFAULT_MAX_AGE_DAYS, deployment: str | None = None,
                 release: str | None = None):
        if max_bytes < 4096 or not 1 <= keep <= 50 or (max_age_days is not None and max_age_days < 1):
            raise ValueError("event log bounds")
        self.path = Path(path)
        self.max_bytes, self.keep, self.max_age_days = max_bytes, keep, max_age_days
        self.deployment, self.release = deployment, release

    def emit(self, kind, severity, component, code, **kwargs) -> OperationalEvent:
        event = OperationalEvent(kind=kind, severity=severity, component=component, code=code,
                                 deployment=kwargs.pop("deployment", self.deployment),
                                 release=kwargs.pop("release", self.release), **kwargs)
        storefile.append_line(self.path, event.as_dict(), max_bytes=self.max_bytes, keep=self.keep)
        return event

    def prune(self, now: datetime | None = None) -> int:
        """Remove rotated files older than max_age_days (never the live file). Returns how many."""
        if self.max_age_days is None:
            return 0
        cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=self.max_age_days)
        removed = 0
        for index in range(1, self.keep + 1):
            rotated = self.path.with_name(f"{self.path.name}.{index}")
            try:
                if not rotated.is_symlink() and datetime.fromtimestamp(rotated.stat().st_mtime, timezone.utc) < cutoff:
                    rotated.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
        return removed

    def read(self, *, limit: int = 1000) -> list:
        """Valid events, oldest first, across the rotated files; invalid or torn lines are skipped."""
        lines = []
        for index in range(self.keep, 0, -1):
            lines += storefile.read_lines(self.path.with_name(f"{self.path.name}.{index}"))
        lines += storefile.read_lines(self.path)
        events = []
        for line in lines:
            try:
                events.append(from_dict(line))
            except (KeyError, TypeError, ValueError):
                continue
        return events[-limit:]
