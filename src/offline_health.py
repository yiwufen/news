"""Small, process-local observations and one fenced SQLite snapshot per offline loop."""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt

logger = logging.getLogger(__name__)
HISTORY = 12
Role = Literal["embedding", "llm"]
Status = Literal["ok", "auth_401", "auth_403", "quota_429", "upstream", "failure"]


def category(error: BaseException) -> Status:
    """Only use structured SDK/httpx status codes, including chained exceptions."""
    for _ in range(8):
        code = getattr(error, "status_code", None) or getattr(getattr(error, "response", None), "status_code", None)
        if code == 401:
            return "auth_401"
        if code == 403:
            return "auth_403"
        if code == 429:
            return "quota_429"
        if isinstance(code, int) and 500 <= code < 600:
            return "upstream"
        if error.__cause__ is None:
            break
        error = error.__cause__
    return "failure"


@dataclass(frozen=True)
class BreakerState:
    tripped: bool = False
    consecutive_failures: NonNegativeInt = 0
    last_reason: Annotated[str, Field(pattern=r"^(embedding|llm):(auth_401|auth_403|quota_429|upstream|failure)$")] | None = None


class Observation(BaseModel):
    status: Status
    observed_at: AwareDatetime


class Run(BaseModel):
    finished_at: AwareDatetime
    documents: NonNegativeInt
    units: NonNegativeInt
    backlog: NonNegativeInt | None


class Snapshot(BaseModel):
    model_config = ConfigDict(strict=True)
    worker_started_at: AwareDatetime
    heartbeat_at: AwareDatetime
    processing: bool
    circuit_breaker: BreakerState
    dependencies: dict[Role, Observation] = Field(default_factory=dict)
    recent_runs: list[Run] = Field(default_factory=list, max_length=HISTORY)


# Scope observations to this loop. The Admin rerun, --once and online providers
# must never publish a healthy heartbeat on behalf of the daemon.
active_monitor: ContextVar[OfflineMonitor | None] = ContextVar("offline_monitor", default=None)


def observe(role: Role, status: Status) -> None:
    monitor = active_monitor.get()
    if monitor:
        previous = monitor.state.dependencies.get(role)
        monitor.state.dependencies[role] = Observation(status=status, observed_at=datetime.now(UTC))
        # Publish status changes even in a long provider cooldown. Never
        # manufacture fresh evidence from a timer or a halted cycle.
        if not previous or previous.status != status:
            monitor.publish(monitor.state.circuit_breaker, force=True)


def failure_marker(db_path: str) -> Path:
    return Path(f"{db_path}.offline-unavailable")


def readonly(db_path: str) -> sqlite3.Connection:
    return sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)


def document_progress(db_path: str) -> tuple[int, int | None, int | None]:
    """All incremental inputs, regardless of an optional CLI time slice.

    The article and processing log both have a unique doc_id index. Only
    matching successes count, including documents yielding zero units.
    Fetch ingestion times by rowid only for pending rows so the outer
    scan can stay on the covering doc_id index, away from article bodies.
    """
    with closing(readonly(db_path)) as db:
        return db.execute("""
            SELECT count(*) FILTER (WHERE l.doc_id IS NULL),
                   min(unixepoch((SELECT created_at FROM news_articles WHERE rowid = a.rowid)))
                       FILTER (WHERE l.doc_id IS NULL),
                   max(unixepoch(l.updated_at))
              FROM news_articles a LEFT JOIN knowledge_processing_log l
                ON l.doc_id = a.doc_id AND l.status = 'success'
        """).fetchone()


class OfflineMonitor:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.generation = time.time_ns()
        now = datetime.now(UTC)
        self.state = Snapshot(worker_started_at=now, heartbeat_at=now,
                              processing=True, circuit_breaker=BreakerState())
        self._ready = False
        self._superseded = False

    def publish(self, breaker: BreakerState, *, force: bool = False) -> None:
        if self._superseded:
            return
        now = datetime.now(UTC)
        if not force and breaker == self.state.circuit_breaker and (now - self.state.heartbeat_at).total_seconds() < 30:
            return
        self.state.heartbeat_at = now
        self.state.circuit_breaker = breaker
        try:
            with closing(sqlite3.connect(self.db_path, timeout=0.2)) as db, db:
                if not self._ready:
                    db.execute("""CREATE TABLE IF NOT EXISTS offline_pipeline_health (
                        id INTEGER PRIMARY KEY CHECK (id=1), generation INTEGER NOT NULL,
                        snapshot TEXT NOT NULL)""")
                    self._ready = True
                # The newer loop owns all future updates, including if a stalled
                # old process wakes up after a restart.
                changed = db.execute("""
                    INSERT INTO offline_pipeline_health VALUES(1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        generation=excluded.generation, snapshot=excluded.snapshot
                    WHERE excluded.generation >= offline_pipeline_health.generation
                """, (self.generation, self.state.model_dump_json())).rowcount
                if not changed:
                    self._superseded = True
                    logger.warning("Offline heartbeat superseded by a newer worker")
            if changed:
                failure_marker(self.db_path).unlink(missing_ok=True)
        except (sqlite3.Error, OSError):
            self._ready = False
            logger.warning("Offline heartbeat write unavailable")
            # A failed transaction leaves the previous, possibly idle, row
            # readable. Invalidate it until the next successful commit.
            try:
                failure_marker(self.db_path).touch()
            except OSError:
                logger.warning("Cannot invalidate heartbeat on disk; expiry still applies")

    def complete(self, breaker: BreakerState, documents: int, units: int) -> None:
        try:
            backlog, _, _ = document_progress(self.db_path)
        except (sqlite3.Error, OSError):
            logger.warning("Offline backlog sample unavailable")
            backlog = None
        self.state.processing = False
        self.state.recent_runs.append(Run(finished_at=datetime.now(UTC), documents=documents,
                                          units=units, backlog=backlog))
        self.state.recent_runs = self.state.recent_runs[-HISTORY:]
        self.publish(breaker, force=True)
