"""Background-job heartbeats: each scheduled job records how its last run ended (no database needed).

A job (ops_check itself, a billing reconciliation timer, a cleanup timer) calls `Heartbeats.record(name,
outcome)` at the end of a run; `checks.jobs` then reports a job whose last run failed, or that has not
succeeded within its expected interval. Only the job's name (a code), its outcome and a timestamp are kept.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from . import model, storefile

OUTCOMES = ("ok", "failed", "interrupted")


@dataclass(frozen=True)
class Heartbeat:
    job: str
    outcome: str
    finished_at: datetime


class Heartbeats:
    def __init__(self, directory, *, mode: int = 0o600):
        self.directory = Path(directory)
        self.mode = mode                     # 0o640 when a separate monitoring user reads them (finding F-1).

    def _path(self, job: str) -> Path:
        return self.directory / f"{model.code(job)}.json"

    def record(self, job: str, outcome: str, now: datetime | None = None) -> None:
        if outcome not in OUTCOMES:
            raise ValueError("outcome")
        storefile.write_json(self._path(job), {"job": job, "outcome": outcome,
                                               "finished_at": model.utc_timestamp(now)}, mode=self.mode)

    def read(self, job: str) -> Heartbeat | None:
        try:
            value = storefile.read_json(self._path(job))
        except storefile.StateError:
            return Heartbeat(job, "failed", datetime.now(timezone.utc))      # Unreadable is not success.
        if not isinstance(value, dict) or value.get("job") != job or value.get("outcome") not in OUTCOMES:
            return None if value is None else Heartbeat(job, "failed", datetime.now(timezone.utc))
        try:
            return Heartbeat(job, value["outcome"], model.parse_timestamp(value["finished_at"]))
        except (KeyError, ValueError):
            return Heartbeat(job, "failed", datetime.now(timezone.utc))
