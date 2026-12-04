"""Alert evaluation and delivery (docs/OPERATIONS_MONITORING.md, package 4).

Inputs: one `Observation` per run (component results from a health report, plus derived numbers such as
the server-error ratio). Each `Rule` is a predicate over it. `Evaluator.evaluate` then, under an exclusive
lock on the state file:

  * opens an alert only after its condition held for `sustain` consecutive runs (no flapping on one bad
    sample), and resolves it only after `clear` consecutive clean runs (a recovery notification is sent);
  * deduplicates: an open alert is never re-announced, except as one reminder per `repeat_seconds`;
  * groups: alerts of one `group` that are open together share one incident id, and every run sends at most
    one notification (a batch) however many alerts changed;
  * limits floods: at most `max_notifications_per_hour`; past that, changes are counted and one summary is
    sent when the window allows;
  * survives delivery failure: a notification is queued with a stable id before it is sent, retried with
    growing delays (the id is reused, so a receiver can drop duplicates), and the queue is bounded (oldest
    dropped and counted). Consecutive failures open `alert_delivery_failing`, which is recorded as an event
    and written to the fallback outbox, since the failing channel cannot carry it.

Notifications contain fixed codes, severities, incident ids, timestamps and the deployment id, nothing
else. No channel sends anything outside the host: `FileOutbox` writes files for a later, owner-approved
bridge (email, chat), and is the only adapter provided. Choosing and enabling an external channel is an
owner decision.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
from typing import Callable, Mapping

from . import model, storefile
from .events import EventLog, new_id

STATE_FORMAT = 1
MAX_PENDING = 50
RETRY_DELAYS = (60, 300, 900, 3600)
DELIVERY_FAILURES_TO_ALERT = 3


# --- observations and rules -----------------------------------------------------------------------------

@dataclass(frozen=True)
class Observation:
    components: Mapping[str, model.CheckResult]
    # Derived numbers, e.g. server_error_ratio and requests (from metrics deltas); codes as keys.
    numbers: Mapping[str, float] = field(default_factory=dict)
    delivery_failures: int = 0

    def status(self, component: str) -> str | None:
        found = self.components.get(component)
        return None if found is None else found.status

    def code(self, component: str) -> str | None:
        found = self.components.get(component)
        return None if found is None else found.code

    def fact(self, component: str, name: str, default=None):
        found = self.components.get(component)
        return default if found is None else found.facts.get(name, default)


@dataclass(frozen=True)
class Rule:
    id: str
    severity: str                   # warning | critical
    component: str
    group: str
    condition: Callable[[Observation], bool]
    sustain: int = 1
    clear: int = 2
    repeat_seconds: int = 6 * 3600


def _is(component, *statuses):
    return lambda o: o.status(component) in statuses


def _code(component, *codes):
    return lambda o: o.code(component) in codes


def _any(*conditions):
    return lambda o: any(c(o) for c in conditions)


def default_rules(*, error_ratio: float = 0.05, minimum_requests: int = 50) -> tuple:
    def elevated(o: Observation) -> bool:
        return (o.numbers.get("requests", 0) >= minimum_requests
                and o.numbers.get("server_error_ratio", 0.0) >= error_ratio)

    def billing_reconciliation(o: Observation) -> bool:
        return "billing_reconcile" in (o.fact("jobs", "failed", ()) or ()) or o.status("billing") == model.UNSAFE

    return (
        Rule("app_unavailable", "critical", "app", "availability", _is("app", model.UNAVAILABLE, model.UNKNOWN)),
        Rule("database_unavailable", "critical", "database", "availability",
             _is("database", model.UNAVAILABLE, model.UNKNOWN)),
        Rule("error_rate_elevated", "warning", "app", "availability", elevated, sustain=3),
        Rule("storage_capacity_low", "warning", "storage", "capacity", _is("storage", model.DEGRADED), sustain=2),
        Rule("storage_capacity_exhausted", "critical", "storage", "capacity", _is("storage", model.UNAVAILABLE)),
        Rule("storage_not_encrypted", "critical", "encryption", "security", _is("encryption", model.UNSAFE)),
        Rule("storage_encryption_unverifiable", "warning", "encryption", "security",
             _is("encryption", model.UNKNOWN), sustain=2),
        Rule("crypto_configuration_unsafe", "critical", "crypto", "security",
             _any(_is("crypto", model.UNSAFE), _is("keys", model.UNSAFE, model.UNAVAILABLE))),
        Rule("financial_safeguard_failure", "critical", "finance", "finance", _is("finance", model.UNSAFE)),
        Rule("spending_hold_active", "warning", "finance", "finance",
             lambda o: o.fact("finance", "spending_hold", False) is True),
        Rule("provider_cost_anomaly", "warning", "finance", "finance",
             lambda o: o.code("finance") == "provider_cost_anomaly" or bool(o.fact("finance", "latch_count", 0)),
             sustain=2),
        Rule("billing_reconciliation_failure", "warning", "billing", "billing", billing_reconciliation),
        Rule("backup_failed", "critical", "backup", "backup",
             _code("backup", "backup_failed", "backup_verification_failed")),
        Rule("backup_verified_missing", "critical", "backup", "backup", _code("backup", "backup_verified_missing")),
        Rule("backup_age_excessive", "warning", "backup", "backup", _code("backup", "backup_age_excessive")),
        Rule("recovery_rehearsal_failed", "critical", "recovery", "backup",
             _code("recovery", "recovery_rehearsal_failed")),
        Rule("recovery_rehearsal_overdue", "warning", "recovery", "backup",
             _code("recovery", "recovery_rehearsal_overdue"), repeat_seconds=7 * 86400),
        Rule("deployment_configuration_unsafe", "critical", "deployment", "security",
             _any(_is("deployment", model.UNSAFE), _is("configuration", model.UNSAFE), _is("schema", model.UNSAFE),
                  _is("maintenance", model.UNSAFE), _is("monitoring", model.UNSAFE))),
        Rule("alert_delivery_failing", "warning", "alerting", "meta",
             lambda o: o.delivery_failures >= DELIVERY_FAILURES_TO_ALERT),
    )


RULE_IDS = tuple(rule.id for rule in default_rules())

# --- delivery -------------------------------------------------------------------------------------------


class DeliveryFailed(Exception):
    """The channel did not accept the notification (it stays queued)."""


class FileOutbox:
    """Writes each notification as <id>.json into a private directory (atomic; an existing id is left as
    is, so a retried notification is never duplicated). Nothing leaves the host."""

    name = "file_outbox"

    def __init__(self, directory):
        self.directory = Path(directory)

    def deliver(self, notification: dict) -> None:
        if not self.directory.is_dir() or self.directory.is_symlink():
            raise DeliveryFailed()
        target = self.directory / f"{notification['notification_id']}.json"
        if target.exists():
            return
        try:
            storefile.write_json(target, notification)
        except (OSError, storefile.StateError):
            raise DeliveryFailed() from None


class NullChannel:
    """No channel configured: notifications are kept in the event log only."""

    name = "none"

    def deliver(self, notification: dict) -> None:
        return None


# --- state ----------------------------------------------------------------------------------------------


@contextmanager
def exclusive(lock_path):
    """One evaluator at a time per state directory (a second concurrent run raises AlertStateBusy)."""
    lock_path = Path(lock_path)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        try:
            if os.name == "nt":
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b"\0")
                os.lseek(fd, 0, 0)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise AlertStateBusy() from None
        yield
    finally:
        os.close(fd)


class AlertStateBusy(Exception):
    pass


def _empty_state() -> dict:
    return {"format": STATE_FORMAT, "alerts": {}, "incidents": {}, "sent_at": [], "pending": [],
            "dropped": 0, "suppressed": 0, "delivery_failures": 0, "previous": {}}


def _valid_state(value) -> bool:
    return (isinstance(value, dict) and value.get("format") == STATE_FORMAT
            and all(isinstance(value.get(k), t) for k, t in (("alerts", dict), ("incidents", dict),
                                                             ("sent_at", list), ("pending", list))))


@dataclass
class Outcome:
    opened: list
    resolved: list
    reminded: list
    sent: list
    failed: list
    suppressed: int
    active: list


class Evaluator:
    def __init__(self, state_dir, *, rules=None, channel=None, fallback: FileOutbox | None = None,
                 events: EventLog | None = None, deployment: str | None = None,
                 max_notifications_per_hour: int = 6, clock: Callable[[], datetime] | None = None):
        self.state_dir = Path(state_dir)
        self.rules = tuple(rules or default_rules())
        if len({r.id for r in self.rules}) != len(self.rules):
            raise ValueError("duplicate rule")
        for rule in self.rules:
            model.code(rule.id)
            model.code(rule.group)
        self.channel = channel or NullChannel()
        self.fallback = fallback
        self.events = events
        self.deployment = deployment
        self.max_per_hour = max_notifications_per_hour
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    # -- persistence

    def _load(self) -> dict:
        try:
            state = storefile.read_json(self.state_dir / "alert-state.json")
        except storefile.StateError:
            state = None
            self._event("alert_notification_suppressed", "warning", "alerting", "alert_state_reset")
        return state if _valid_state(state) else _empty_state()

    def _save(self, state: dict) -> None:
        storefile.write_json(self.state_dir / "alert-state.json", state)

    def _event(self, kind, severity, component, code_, **kwargs):
        if self.events is not None:
            try:
                self.events.emit(kind, severity, component, code_, **kwargs)
            except Exception:
                pass                                 # The event log never stops alerting.

    # -- evaluation

    def evaluate(self, observation_for: Callable[[dict], Observation]) -> Outcome:
        """observation_for(state) builds the run's observation (it may read and update state['previous'],
        e.g. for metric deltas) after the lock is held."""
        with exclusive(self.state_dir / "alert-state.lock"):
            state = self._load()
            observation = observation_for(state)
            observation = Observation(observation.components, observation.numbers, state.get("delivery_failures", 0))
            outcome = self._apply(state, observation)
            self._save(state)
            return outcome

    def _apply(self, state: dict, observation: Observation) -> Outcome:
        now = self.clock()
        stamp = model.utc_timestamp(now)
        opened, resolved, reminded = [], [], []
        for rule in self.rules:
            entry = state["alerts"].setdefault(rule.id, {"active": False, "streak": 0, "clear_streak": 0})
            try:
                holds = bool(rule.condition(observation))
            except Exception:
                holds = False
            if holds:
                entry["streak"] = entry.get("streak", 0) + 1
                entry["clear_streak"] = 0
                if not entry["active"] and entry["streak"] >= rule.sustain:
                    entry.update(active=True, since=stamp, incident=self._incident(state, rule, stamp),
                                 last_notified=None)
                    opened.append(rule)
                elif entry["active"] and entry.get("last_notified") and (
                        now - model.parse_timestamp(entry["last_notified"])).total_seconds() >= rule.repeat_seconds:
                    reminded.append(rule)
            else:
                entry["streak"] = 0
                if entry["active"]:
                    entry["clear_streak"] = entry.get("clear_streak", 0) + 1
                    if entry["clear_streak"] >= rule.clear:
                        entry["active"] = False
                        resolved.append((rule, entry.get("incident"), entry.get("since")))
                        self._close_incident(state, entry.get("incident"), stamp)
        by_id = {r.id: r for r in self.rules}
        for rule in opened:
            entry = state["alerts"][rule.id]
            self._event("alert_opened", rule.severity, rule.component, rule.id, incident=entry["incident"],
                        incident_state="open")
        for rule, incident, _since in resolved:
            self._event("alert_resolved", "info", rule.component, rule.id, incident=incident,
                        incident_state="resolved", resolution="recovered")
        alerts = ([self._item(state, r, "opened") for r in opened] + [self._item(state, r, "reminder") for r in reminded]
                  + [{"rule": r.id, "severity": r.severity, "change": "resolved", "incident": inc, "since": since}
                     for r, inc, since in resolved])
        if alerts:
            self._queue(state, {"notification_id": new_id(), "created_at": stamp, "deployment": self.deployment,
                                "alerts": alerts})
            for rule in opened + reminded:
                state["alerts"][rule.id]["last_notified"] = stamp
        sent, failed = self._deliver(state, now)
        active = sorted(rule_id for rule_id, entry in state["alerts"].items() if entry.get("active") and rule_id in by_id)
        return Outcome([r.id for r in opened], [r.id for r, _, _ in resolved], [r.id for r in reminded],
                       sent, failed, state.get("suppressed", 0), active)

    def _item(self, state, rule: Rule, change: str) -> dict:
        entry = state["alerts"][rule.id]
        return {"rule": rule.id, "severity": rule.severity, "change": change, "incident": entry["incident"],
                "since": entry["since"]}

    def _incident(self, state: dict, rule: Rule, stamp: str) -> str:
        """Join the open incident of this rule's group, or open a new one."""
        for incident_id, incident in state["incidents"].items():
            if incident.get("group") == rule.group and incident.get("state") == "open":
                incident["rules"] = sorted(set(incident.get("rules", [])) | {rule.id})
                return incident_id
        incident_id = new_id()
        state["incidents"][incident_id] = {"group": rule.group, "state": "open", "opened_at": stamp,
                                           "rules": [rule.id]}
        return incident_id

    def _close_incident(self, state: dict, incident_id, stamp: str) -> None:
        incident = state["incidents"].get(incident_id)
        if incident is None:
            return
        still_open = any(entry.get("active") and entry.get("incident") == incident_id
                         for entry in state["alerts"].values())
        if not still_open:
            incident.update(state="resolved", resolved_at=stamp)
        # Keep only the most recent resolved incidents (bounded state).
        resolved = sorted((i for i, v in state["incidents"].items() if v.get("state") == "resolved"),
                          key=lambda i: state["incidents"][i].get("resolved_at", ""))
        for old in resolved[:-100]:
            del state["incidents"][old]

    # -- delivery with flood control and retries

    def _queue(self, state: dict, notification: dict) -> None:
        for item in notification["alerts"]:
            _check_item(item)
        state["pending"].append({"notification": notification, "attempts": 0, "next_at": notification["created_at"]})
        while len(state["pending"]) > MAX_PENDING:
            state["pending"].pop(0)
            state["dropped"] = state.get("dropped", 0) + 1

    def _deliver(self, state: dict, now: datetime):
        window = now - timedelta(hours=1)
        state["sent_at"] = [s for s in state["sent_at"] if model.parse_timestamp(s) > window]
        sent, failed, keep = [], [], []
        for item in state["pending"]:
            notification = item["notification"]
            if model.parse_timestamp(item["next_at"]) > now:
                keep.append(item)
                continue
            if len(state["sent_at"]) >= self.max_per_hour:
                state["suppressed"] = state.get("suppressed", 0) + 1
                keep.append(item)                           # Held, not lost: sent when the window allows.
                continue
            if state.get("suppressed") and not notification.get("flood_summary"):
                notification["flood_summary"] = {"held_runs": state["suppressed"]}
                self._event("notification_flood_suppressed", "warning", "alerting", "notifications_held",
                            facts={"held_runs": state["suppressed"]})
            try:
                self.channel.deliver(notification)
            except Exception:
                item["attempts"] += 1
                delay = RETRY_DELAYS[min(item["attempts"] - 1, len(RETRY_DELAYS) - 1)]
                item["next_at"] = model.utc_timestamp(now + timedelta(seconds=delay))
                state["delivery_failures"] = state.get("delivery_failures", 0) + 1
                failed.append(notification["notification_id"])
                self._event("alert_delivery_failed", "warning", "alerting", "channel_refused",
                            facts={"attempts": item["attempts"]})
                self._fallback(notification)
                keep.append(item)
                continue
            state["sent_at"].append(model.utc_timestamp(now))
            state["delivery_failures"] = 0
            state["suppressed"] = 0
            sent.append(notification["notification_id"])
            self._event("alert_notification_sent", "info", "alerting", "notification_sent",
                        facts={"alerts": len(notification["alerts"])})
        state["pending"] = keep
        return sent, failed

    def _fallback(self, notification: dict) -> None:
        if self.fallback is None or self.fallback is self.channel:
            return
        try:
            self.fallback.deliver(notification)
        except Exception:
            pass


def _check_item(item: dict) -> None:
    """A notification line holds a rule id, a severity, a change, an incident id and a timestamp only."""
    from .events import HEX32
    if set(item) != {"rule", "severity", "change", "incident", "since"}:
        raise model.UnsafeValue("notification fields")
    model.code(item["rule"])
    if item["severity"] not in ("warning", "critical") or item["change"] not in ("opened", "reminder", "resolved"):
        raise model.UnsafeValue("notification values")
    if item["incident"] is not None and not HEX32.fullmatch(item["incident"]):
        raise model.UnsafeValue("incident")
    if item["since"] is not None:
        model.parse_timestamp(item["since"])
