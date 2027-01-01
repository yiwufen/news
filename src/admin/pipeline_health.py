"""Read-only interpretation of the offline worker's heartbeat and document progress."""
from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.admin.config import AdminSettings
from src.admin.schemas import PipelineServiceStatus
from src.vector_coverage import vector_coverage
from src.offline_health import Progress, Snapshot, document_progress, failure_marker, readonly

logger = logging.getLogger(__name__)


@lru_cache(maxsize=8)
def _progress(
    path: str, generation: int, minute: int, completed_at: datetime | None,
    database: tuple[int, int, int],
) -> Progress:
    # Share the aggregate between polling clients, but invalidate on restart.
    return document_progress(path)


def _snapshot(path: str) -> tuple[int, Snapshot | None]:
    try:
        with closing(readonly(path)) as db:
            row = db.execute("""
                SELECT generation, snapshot FROM offline_pipeline_health
                WHERE id=1 AND length(snapshot) <= 16384
            """).fetchone()
        if row and not failure_marker(path).exists():
            return row[0], Snapshot.model_validate_json(row[1])
    except (sqlite3.Error, ValueError, TypeError, OSError):
        logger.warning("Offline heartbeat read unavailable or invalid")
        return 0, None
    logger.warning("Offline heartbeat missing or invalidated")
    return 0, None


def offline_health(settings: AdminSettings, service: PipelineServiceStatus) -> dict[str, Any]:
    generation, sample = _snapshot(settings.db_path)
    now = datetime.now(UTC)
    alerts: list[str] = []
    try:
        completed = sample.recent_runs[-1].finished_at if sample and sample.recent_runs else None
        # Validate the schema on every poll, including cache hits. A replaced
        # DB or changed schema must invalidate even a very recent idle result.
        stat = Path(settings.db_path).stat()
        with closing(readonly(settings.db_path)) as db:
            db.execute("""SELECT a.doc_id, a.created_at, l.status, l.updated_at
                          FROM news_articles a JOIN knowledge_processing_log l USING(doc_id) LIMIT 0""")
            schema = db.execute("PRAGMA schema_version").fetchone()[0]
        identity = (stat.st_dev, stat.st_ino, schema)
        backlog, oldest, last, invalid = _progress(
            settings.db_path, generation, int(time.monotonic() // 60), completed, identity,
        )
        if invalid:
            alerts.append("unknown_success")
    except (OSError, sqlite3.Error):
        logger.warning("Offline document metrics unavailable")
        backlog = oldest = last = None
        alerts.append("metrics_unavailable")

    age = max(0, int(now.timestamp() - oldest)) if oldest is not None else None
    if backlog and age is None:
        alerts.append("unknown_age")
    threshold = settings.pipeline_stall_hours * 3600
    inactive = now.timestamp() - last if last is not None else age
    if backlog and inactive is not None and inactive >= threshold:
        alerts.append("stalled")

    heartbeat = sample.heartbeat_at if sample else None
    if not service.detection_available:
        alerts.append("detection_unavailable")
    elif not service.running:
        alerts.append("stopped")
    if not sample:
        state = "unknown"
        alerts.append("heartbeat_unavailable")
    elif not 0 <= (now - sample.heartbeat_at).total_seconds() <= settings.pipeline_stale_seconds:
        state = "stale"
        alerts.append("stale")
        sample = None
    else:
        try:
            started = datetime.fromisoformat(service.started_at) if service.started_at else None
            restarted = started and started > sample.worker_started_at
        except (ValueError, TypeError):
            restarted = True
        if not service.detection_available:
            state = "unknown"
            sample = None
        elif restarted or not service.running:
            state = "recovering" if service.running else "stopped"
            if service.running:
                alerts.append("heartbeat_unavailable")
            sample = None
        elif sample.circuit_breaker.tripped:
            state = "tripped"
            alerts.append("tripped")
        elif backlog is None:
            state = "unknown"
        elif sample.processing:
            state = "processing" if sample.recent_runs or sample.dependencies else "recovering"
        elif not backlog:
            state = "idle"
        elif sample.recent_runs and sample.recent_runs[-1].documents:
            state = "progressing"
        else:
            state = "waiting"

    runs = sample.recent_runs if sample else []
    if sample:
        if sample.circuit_breaker.consecutive_failures >= settings.pipeline_fail_fast_threshold:
            alerts.append("fail_fast")
        for role, obs in sample.dependencies.items():
            if obs.status != "ok":
                alerts.append(role)
        counts = [run.backlog for run in runs[-4:]]
        if backlog and len(counts) == 4 and all(
            a is not None and b is not None and a < b for a, b in zip(counts, counts[1:])
        ):
            alerts.append("backlog_growing")
    coverage = vector_coverage(settings.db_path)
    if coverage.state in ("incomplete", "unverified") and "index" not in alerts:
        alerts.append("index")
    if "index" in alerts and state in ("idle", "waiting"):
        state = "index_incomplete" if coverage.state == "incomplete" else "index_error"
    if coverage.state == "unknown":
        alerts.append("coverage_unavailable")
    if "stalled" in alerts and state in ("progressing", "waiting"):
        state = "stalled"
    critical = {"tripped", "stalled", "stopped", "backlog_growing", "fail_fast", "index"}
    return {
        "state": state,
        "vector_coverage": coverage._asdict(),
        "severity": "error" if critical.intersection(alerts) else "warning" if alerts else "info",
        "alerts": alerts,
        "last_success_at": datetime.fromtimestamp(last, UTC) if last is not None else None,
        "backlog": backlog,
        "oldest_pending_age": age,
        "heartbeat_at": heartbeat,
        "worker_started_at": sample.worker_started_at if sample else None,
        "circuit_breaker": sample.circuit_breaker if sample else None,
        "dependencies": sample.dependencies if sample else {},
        "recent_runs": runs,
        "units_per_run": round(sum(r.units for r in runs) / len(runs), 2) if runs else None,
    }
