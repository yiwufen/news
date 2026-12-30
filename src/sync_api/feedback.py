"""Isolated SQLite repository for downstream user feedback (``data/feedback.db``)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from src.knowledge_base import format_canonical_utc
from src.paths import DEFAULT_DB_PATH, derive_feedback_db_path
from src.schemas.enums import ENTITY_ROLES
from src.sync_api.constants import (
    FEEDBACK_COMMENT_MAX_LEN,
    FEEDBACK_CONTEXT_MAX_BYTES,
    FEEDBACK_EXTERNAL_ID_MAX_LEN,
    FEEDBACK_LABELS,
    FEEDBACK_STATUSES,
)
from src.sync_api.errors import SyncAPIError
from src.sync_api.schemas import (
    FeedbackCreateRequest,
    FeedbackCreateResponse,
    FeedbackRecordItem,
)

_REASON_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_VALID_ENTITY_ROLES: frozenset[str] = frozenset(ENTITY_ROLES)
_VALID_FEEDBACK_LABELS: frozenset[str] = frozenset(FEEDBACK_LABELS)
_VALID_FEEDBACK_STATUSES: frozenset[str] = frozenset(FEEDBACK_STATUSES)


def _sanitize_comment(comment: str | None) -> str | None:
    if comment is None:
        return None
    cleaned = _CONTROL_CHARS_RE.sub("", comment).strip()
    if not cleaned:
        return None
    if len(cleaned) > FEEDBACK_COMMENT_MAX_LEN:
        raise SyncAPIError(
            status_code=400,
            code="INVALID_FEEDBACK",
            detail=f"comment exceeds maximum length of {FEEDBACK_COMMENT_MAX_LEN} characters",
        )
    return cleaned


def _validate_and_serialize_context(source_context: dict[str, Any] | None) -> str:
    ctx = source_context if source_context is not None else {}
    try:
        serialized = json.dumps(ctx, ensure_ascii=False, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise SyncAPIError(
            status_code=400,
            code="INVALID_FEEDBACK",
            detail=f"source_context is not JSON serializable: {exc}",
        ) from exc
    if len(serialized.encode("utf-8")) > FEEDBACK_CONTEXT_MAX_BYTES:
        raise SyncAPIError(
            status_code=400,
            code="INVALID_FEEDBACK",
            detail=f"source_context exceeds {FEEDBACK_CONTEXT_MAX_BYTES} bytes limit",
        )
    return serialized


class SyncFeedbackRepository:
    """Stores KU feedback in an isolated SQLite DB while reading KU/Entity metadata read-only."""

    def __init__(
        self,
        *,
        db_path: str = DEFAULT_DB_PATH,
        feedback_db_path: str | None = None,
        ensure_schema: bool = False,
    ) -> None:
        self.kb_db_path = Path(db_path)
        self.feedback_db_path = Path(
            feedback_db_path if feedback_db_path is not None else derive_feedback_db_path(db_path)
        )
        self._schema_ready = False
        self._schema_lock = threading.Lock()
        if ensure_schema:
            self.ensure_schema()

    def _connect_feedback(self) -> sqlite3.Connection:
        self.feedback_db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.feedback_db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _connect_kb_readonly(self) -> sqlite3.Connection:
        """Open the main KB SQLite DB in strict read-only URI mode.

        Guarantees zero DDL or writes against ``news.db`` (or immutable
        ``tests/fixtures/eval_snapshot.db``).
        """
        if not self.kb_db_path.exists():
            raise SyncAPIError(
                status_code=503,
                code="STORAGE_UNAVAILABLE",
                detail=f"Knowledge base not found: {self.kb_db_path}",
                retryable=True,
            )
        uri = f"{self.kb_db_path.resolve().as_uri()}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def ensure_schema(self, conn: sqlite3.Connection | None = None) -> None:
        """Idempotently initialize ``ku_feedback`` schema in ``feedback.db`` (thread-safe)."""
        if self._schema_ready:
            return
        with self._schema_lock:
            if self._schema_ready:
                return
            own_conn = conn is None
            connection = conn or self._connect_feedback()
            try:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS ku_feedback (
                        feedback_id        TEXT PRIMARY KEY,
                        caller_id          TEXT NOT NULL,
                        external_id        TEXT,
                        ku_id              TEXT NOT NULL,
                        entity_id          TEXT,
                        cluster_id         TEXT,
                        label              TEXT NOT NULL CHECK (label IN ('useful', 'noise', 'wrong_attribution')),
                        expected_role      TEXT,
                        expected_entity_id TEXT,
                        reason_code        TEXT,
                        comment            TEXT,
                        source_context     TEXT NOT NULL DEFAULT '{}',
                        ku_snapshot_json   TEXT NOT NULL,
                        status             TEXT NOT NULL DEFAULT 'pending'
                                           CHECK (status IN ('pending', 'reviewed', 'exported', 'rejected')),
                        submitted_at       TEXT,
                        created_at         TEXT NOT NULL,
                        exported_at        TEXT
                    )
                    """
                )
                connection.execute(
                    """
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_ku_feedback_idempotency
                        ON ku_feedback(caller_id, external_id)
                        WHERE external_id IS NOT NULL AND external_id != ''
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_ku_feedback_status_created
                        ON ku_feedback(status, created_at)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_ku_feedback_label
                        ON ku_feedback(label, created_at)
                    """
                )
                connection.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_ku_feedback_ku_id
                        ON ku_feedback(ku_id)
                    """
                )
                if own_conn:
                    connection.commit()
                    self._schema_ready = True
            finally:
                if own_conn:
                    connection.close()

    def _fetch_ku_and_validate_entities(
        self,
        *,
        ku_id: str,
        entity_id: str | None,
        expected_entity_id: str | None,
    ) -> tuple[dict[str, Any], str | None]:
        """Validate KU and optional entity IDs in ``news.db`` (read-only) and build snapshot."""
        try:
            with self._connect_kb_readonly() as kb_conn:
                ku_row = kb_conn.execute(
                    "SELECT ku_id, cluster_id, payload FROM knowledge_units WHERE ku_id = ?",
                    (ku_id,),
                ).fetchone()
                if ku_row is None:
                    raise SyncAPIError(
                        status_code=404,
                        code="KU_NOT_FOUND",
                        detail=f"KnowledgeUnit not found: {ku_id}",
                    )

                for label_name, eid in (
                    ("entity_id", entity_id),
                    ("expected_entity_id", expected_entity_id),
                ):
                    if eid is not None:
                        ent_row = kb_conn.execute(
                            "SELECT 1 FROM entities WHERE entity_id = ?",
                            (eid,),
                        ).fetchone()
                        if ent_row is None:
                            raise SyncAPIError(
                                status_code=404,
                                code="ENTITY_NOT_FOUND",
                                detail=f"Entity not found for {label_name}: {eid}",
                            )
        except SyncAPIError:
            raise
        except sqlite3.Error as exc:
            raise SyncAPIError(
                status_code=503,
                code="STORAGE_UNAVAILABLE",
                detail=f"Failed reading knowledge base: {exc}",
                retryable=True,
            ) from exc

        try:
            raw_payload = json.loads(ku_row["payload"])
        except (TypeError, json.JSONDecodeError):
            raw_payload = {}

        snapshot = {
            "ku_id": ku_id,
            "summary": raw_payload.get("summary"),
            "unit_type": raw_payload.get("unit_type"),
            "unit_kind": raw_payload.get("unit_kind"),
            "entities": raw_payload.get("entities", []),
            "source": raw_payload.get("source"),
            "time": raw_payload.get("time"),
            "cluster_id": ku_row["cluster_id"],
        }
        return snapshot, ku_row["cluster_id"]

    def submit_feedback(
        self,
        req: FeedbackCreateRequest,
        *,
        caller_id: str,
    ) -> FeedbackCreateResponse:
        """Validate, snapshot KU context, and idempotently persist feedback."""
        clean_ku_id = req.ku_id.strip()
        if not clean_ku_id:
            raise SyncAPIError(400, "INVALID_FEEDBACK", "ku_id cannot be empty")

        if req.label not in _VALID_FEEDBACK_LABELS:
            raise SyncAPIError(
                400,
                "INVALID_FEEDBACK_LABEL",
                f"Invalid label {req.label!r}; valid values: {', '.join(FEEDBACK_LABELS)}",
            )

        expected_role: str | None = None
        if req.expected_role is not None:
            stripped_role = req.expected_role.strip()
            if stripped_role not in _VALID_ENTITY_ROLES:
                raise SyncAPIError(
                    status_code=400,
                    code="INVALID_ENTITY_ROLE",
                    detail=(
                        f"Invalid expected_role {req.expected_role!r}; "
                        f"valid values: {', '.join(ENTITY_ROLES)}"
                    ),
                )
            expected_role = stripped_role

        reason_code: str | None = None
        if req.reason_code is not None:
            stripped_reason = req.reason_code.strip()
            if not _REASON_CODE_RE.match(stripped_reason):
                raise SyncAPIError(
                    status_code=400,
                    code="INVALID_FEEDBACK",
                    detail="reason_code must match ^[a-z0-9_]{1,64}$",
                )
            reason_code = stripped_reason

        external_id: str | None = None
        if req.external_id is not None:
            stripped_ext = req.external_id.strip()
            if not stripped_ext or len(stripped_ext) > FEEDBACK_EXTERNAL_ID_MAX_LEN:
                raise SyncAPIError(
                    status_code=400,
                    code="INVALID_FEEDBACK",
                    detail=f"external_id must be 1..{FEEDBACK_EXTERNAL_ID_MAX_LEN} chars",
                )
            external_id = stripped_ext

        submitted_at_utc: str | None = None
        if req.submitted_at is not None:
            try:
                submitted_at_utc = format_canonical_utc(req.submitted_at)
            except ValueError as exc:
                raise SyncAPIError(
                    status_code=400,
                    code="INVALID_FEEDBACK",
                    detail=f"Invalid submitted_at timestamp: {exc}",
                ) from exc

        clean_entity_id = req.entity_id.strip() if req.entity_id else None
        clean_expected_entity_id = (
            req.expected_entity_id.strip() if req.expected_entity_id else None
        )
        clean_comment = _sanitize_comment(req.comment)
        context_json = _validate_and_serialize_context(req.source_context)

        # Validate KU & entities in news.db (read-only) before opening write tx
        ku_snapshot, ku_cluster_id = self._fetch_ku_and_validate_entities(
            ku_id=clean_ku_id,
            entity_id=clean_entity_id,
            expected_entity_id=clean_expected_entity_id,
        )
        resolved_cluster_id = (
            req.cluster_id.strip() if req.cluster_id else ku_cluster_id
        )

        feedback_id = f"fb_{uuid.uuid4().hex[:16]}"
        created_at = format_canonical_utc(datetime.now(UTC))
        snapshot_json = json.dumps(ku_snapshot, ensure_ascii=False)

        try:
            self.ensure_schema()
            with self._connect_feedback() as conn:
                if external_id is not None:
                    existing = conn.execute(
                        """
                        SELECT feedback_id, ku_id, entity_id, cluster_id, label,
                               expected_role, expected_entity_id, reason_code,
                               status, created_at
                        FROM ku_feedback
                        WHERE caller_id = ? AND external_id = ?
                        """,
                        (caller_id, external_id),
                    ).fetchone()
                    if existing is not None:
                        return FeedbackCreateResponse(
                            feedback_id=existing["feedback_id"],
                            ku_id=existing["ku_id"],
                            entity_id=existing["entity_id"],
                            cluster_id=existing["cluster_id"],
                            label=existing["label"],
                            expected_role=existing["expected_role"],
                            expected_entity_id=existing["expected_entity_id"],
                            reason_code=existing["reason_code"],
                            status=existing["status"],
                            deduplicated=True,
                            created_at=existing["created_at"],
                        )

                try:
                    conn.execute(
                        """
                        INSERT INTO ku_feedback (
                            feedback_id, caller_id, external_id, ku_id, entity_id,
                            cluster_id, label, expected_role, expected_entity_id,
                            reason_code, comment, source_context, ku_snapshot_json,
                            status, submitted_at, created_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                        """,
                        (
                            feedback_id,
                            caller_id,
                            external_id,
                            clean_ku_id,
                            clean_entity_id,
                            resolved_cluster_id,
                            req.label,
                            expected_role,
                            clean_expected_entity_id,
                            reason_code,
                            clean_comment,
                            context_json,
                            snapshot_json,
                            submitted_at_utc,
                            created_at,
                        ),
                    )
                    conn.commit()
                except sqlite3.IntegrityError:
                    if external_id is not None:
                        existing = conn.execute(
                            """
                            SELECT feedback_id, ku_id, entity_id, cluster_id, label,
                                   expected_role, expected_entity_id, reason_code,
                                   status, created_at
                            FROM ku_feedback
                            WHERE caller_id = ? AND external_id = ?
                            """,
                            (caller_id, external_id),
                        ).fetchone()
                        if existing is not None:
                            return FeedbackCreateResponse(
                                feedback_id=existing["feedback_id"],
                                ku_id=existing["ku_id"],
                                entity_id=existing["entity_id"],
                                cluster_id=existing["cluster_id"],
                                label=existing["label"],
                                expected_role=existing["expected_role"],
                                expected_entity_id=existing["expected_entity_id"],
                                reason_code=existing["reason_code"],
                                status=existing["status"],
                                deduplicated=True,
                                created_at=existing["created_at"],
                            )
                    raise
        except SyncAPIError:
            raise
        except sqlite3.Error as exc:
            raise SyncAPIError(
                status_code=503,
                code="STORAGE_UNAVAILABLE",
                detail=f"Failed writing feedback database: {exc}",
                retryable=True,
            ) from exc

        return FeedbackCreateResponse(
            feedback_id=feedback_id,
            ku_id=clean_ku_id,
            entity_id=clean_entity_id,
            cluster_id=resolved_cluster_id,
            label=req.label,
            expected_role=expected_role,  # type: ignore[arg-type]
            expected_entity_id=clean_expected_entity_id,
            reason_code=reason_code,
            status="pending",
            deduplicated=False,
            created_at=created_at,
        )

    def list_feedback(
        self,
        *,
        caller_id: str | None = None,
        status: str | None = None,
        label: str | None = None,
        ku_id: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[FeedbackRecordItem], int, bool, dict[str, int]]:
        """Query feedback records with optional filters, scoped by ``caller_id``."""
        if status is not None and status not in _VALID_FEEDBACK_STATUSES:
            raise SyncAPIError(
                status_code=400,
                code="INVALID_FEEDBACK",
                detail=f"Invalid status {status!r}; valid values: {', '.join(FEEDBACK_STATUSES)}",
            )
        if label is not None and label not in _VALID_FEEDBACK_LABELS:
            raise SyncAPIError(
                status_code=400,
                code="INVALID_FEEDBACK_LABEL",
                detail=f"Invalid label {label!r}; valid values: {', '.join(FEEDBACK_LABELS)}",
            )

        if not self.feedback_db_path.exists():
            return [], 0, False, {}

        clauses: list[str] = []
        params: list[Any] = []
        if caller_id is not None:
            clauses.append("caller_id = ?")
            params.append(caller_id)
        if status is not None:
            clauses.append("status = ?")
            params.append(status)
        if label is not None:
            clauses.append("label = ?")
            params.append(label)
        if ku_id is not None:
            clauses.append("ku_id = ?")
            params.append(ku_id.strip())
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("created_at <= ?")
            params.append(until)

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        try:
            with self._connect_feedback() as conn:
                table_exists = (
                    conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'ku_feedback'"
                    ).fetchone()
                    is not None
                )
                if not table_exists:
                    return [], 0, False, {}

                total = int(
                    conn.execute(
                        f"SELECT COUNT(*) FROM ku_feedback {where}",
                        params,
                    ).fetchone()[0]
                )

                summary_rows = conn.execute(
                    f"SELECT label, COUNT(*) AS cnt FROM ku_feedback {where} GROUP BY label",
                    params,
                ).fetchall()
                summary_by_label = {row["label"]: int(row["cnt"]) for row in summary_rows}

                rows = conn.execute(
                    f"""
                    SELECT feedback_id, caller_id, external_id, ku_id, entity_id,
                           cluster_id, label, expected_role, expected_entity_id,
                           reason_code, comment, source_context, status,
                           submitted_at, created_at, exported_at
                    FROM ku_feedback
                    {where}
                    ORDER BY created_at DESC, feedback_id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*params, limit, offset],
                ).fetchall()
        except sqlite3.Error as exc:
            raise SyncAPIError(
                status_code=503,
                code="STORAGE_UNAVAILABLE",
                detail=f"Failed reading feedback database: {exc}",
                retryable=True,
            ) from exc

        items: list[FeedbackRecordItem] = []
        for row in rows:
            try:
                ctx = json.loads(row["source_context"]) if row["source_context"] else {}
                if not isinstance(ctx, dict):
                    ctx = {}
            except json.JSONDecodeError:
                ctx = {}

            items.append(
                FeedbackRecordItem(
                    feedback_id=row["feedback_id"],
                    caller_id=row["caller_id"],
                    external_id=row["external_id"],
                    ku_id=row["ku_id"],
                    entity_id=row["entity_id"],
                    cluster_id=row["cluster_id"],
                    label=row["label"],
                    expected_role=row["expected_role"],
                    expected_entity_id=row["expected_entity_id"],
                    reason_code=row["reason_code"],
                    comment=row["comment"],
                    source_context=ctx,
                    status=row["status"],
                    submitted_at=row["submitted_at"],
                    created_at=row["created_at"],
                    exported_at=row["exported_at"],
                )
            )

        has_more = (offset + len(items)) < total
        return items, total, has_more, summary_by_label
