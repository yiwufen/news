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
from typing import Annotated, Literal, NamedTuple, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt, field_validator, model_validator

logger = logging.getLogger(__name__)
HISTORY = 12
TRIP_THRESHOLD = 5
Role = Literal["embedding", "llm", "index"]
Status = Literal["ok", "auth_401", "auth_403", "quota_429", "upstream", "malformed", "rebuild_required", "failure"]


class IndexRebuildRequired(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Unverified or incompatible vector index. Run knowledge-cli index-vectors --rebuild")


class InvalidEmbedding(RuntimeError):
    def __init__(self) -> None:
        super().__init__("Embedding provider returned malformed vectors")


def category(error: BaseException) -> Status:
    """Only use structured SDK/httpx status codes, including chained exceptions."""
    for _ in range(8):
        if isinstance(error, IndexRebuildRequired):
            return "rebuild_required"
        if isinstance(error, InvalidEmbedding):
            return "malformed"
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
    last_reason: Annotated[str, Field(pattern=r"^(embedding|llm):(auth_401|auth_403|quota_429|upstream|malformed|failure)$")] | None = None


class _StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Observation(_StrictModel):
    status: Status
    observed_at: AwareDatetime


class Run(_StrictModel):
    finished_at: AwareDatetime
    documents: NonNegativeInt
    units: NonNegativeInt
    backlog: NonNegativeInt | None


class Snapshot(_StrictModel):
    schema_version: Literal[1]
    worker_started_at: AwareDatetime
    heartbeat_at: AwareDatetime
    processing: bool
    circuit_breaker: BreakerState
    dependencies: dict[Role, Observation]
    recent_runs: list[Run] = Field(max_length=HISTORY)

    @field_validator("circuit_breaker", mode="before")
    @classmethod
    def require_breaker_fields(cls, data: object) -> object:
        # The in-memory dataclass has convenience defaults. Disk input must
        # provide every field explicitly, including a null reason.
        if isinstance(data, dict) and set(data) != {"tripped", "consecutive_failures", "last_reason"}:
            raise ValueError("Incomplete breaker")
        return data

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_version_number(cls, data: object) -> object:
        if type(data) is not int:
            raise ValueError("Unknown schema")
        return data

    @model_validator(mode="after")
    def check_snapshot(self) -> Self:
        breaker = self.circuit_breaker
        count = breaker.consecutive_failures
        if breaker.tripped != (count >= TRIP_THRESHOLD) or bool(count) != bool(breaker.last_reason):
            raise ValueError("Inconsistent breaker")
        if not self.processing and not self.recent_runs:
            raise ValueError("Missing completed run")
        times = [self.worker_started_at, *(r.finished_at for r in self.recent_runs), self.heartbeat_at]
        if times != sorted(times) or self.heartbeat_at > datetime.now(UTC):
            raise ValueError("Invalid heartbeat chronology")
        if any(not self.worker_started_at <= obs.observed_at <= self.heartbeat_at
               for obs in self.dependencies.values()):
            raise ValueError("Invalid observation time")
        return self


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


class Progress(NamedTuple):
    backlog: int
    oldest: int | None
    last: int | None
    invalid_success: bool


def invalid_epoch_sql(column: str) -> str:
    """Internal SQL expression for null, pre-year-one or future timestamps."""
    return f"coalesce({column}, -62135596801) NOT BETWEEN -62135596800 AND unixepoch('now')"


def document_progress(db_path: str) -> Progress:
    """All incremental inputs, regardless of an optional CLI time slice.

    The article and processing log both have a unique doc_id index. Only
    matching successes count, including documents yielding zero units.
    Fetch ingestion times by rowid only for pending rows so the outer
    scan can stay on the covering doc_id index, away from article bodies.
    """
    with closing(readonly(db_path)) as db:
        # SQLite accepts year zero. Reject epochs outside Python's datetime
        # range, future values and nulls instead of silently skipping them.
        backlog, oldest, last, invalid = db.execute(f"""
            WITH progress AS (
                SELECT l.doc_id IS NULL AS pending,
                       CASE WHEN l.doc_id IS NULL
                            THEN unixepoch((SELECT created_at FROM news_articles WHERE rowid = a.rowid))
                            ELSE unixepoch(l.updated_at) END AS stamp
                  FROM news_articles a LEFT JOIN knowledge_processing_log l
                    ON l.doc_id = a.doc_id AND l.status = 'success'
            )
            SELECT count(*) FILTER (WHERE pending),
                   CASE WHEN count(*) FILTER (WHERE pending AND {invalid_epoch_sql("stamp")}) = 0
                        THEN min(stamp) FILTER (WHERE pending) END,
                   max(stamp) FILTER (WHERE NOT pending),
                   count(*) FILTER (WHERE NOT pending AND {invalid_epoch_sql("stamp")})
            FROM progress
        """).fetchone()
        return Progress(backlog, oldest, None if invalid else last, bool(invalid))


class OfflineMonitor:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self.generation = time.time_ns()
        now = datetime.now(UTC)
        self.state = Snapshot(schema_version=1, worker_started_at=now, heartbeat_at=now,
                              processing=True, circuit_breaker=BreakerState(), dependencies={}, recent_runs=[])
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
            backlog = document_progress(self.db_path).backlog
        except (sqlite3.Error, OSError):
            logger.warning("Offline backlog sample unavailable")
            backlog = None
        self.state.processing = False
        self.state.recent_runs.append(Run(finished_at=datetime.now(UTC), documents=documents,
                                          units=units, backlog=backlog))
        self.state.recent_runs = self.state.recent_runs[-HISTORY:]
        self.publish(breaker, force=True)
