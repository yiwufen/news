"""Lightweight paginated SQL queries for admin list views.

These queries bypass Pydantic model deserialization for speed on list pages.
Detail endpoints load the full `payload` JSON column.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Any

from src.offline_health import invalid_epoch_sql


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


# ---------------------------------------------------------------------------
# Counts
# ---------------------------------------------------------------------------


def count_entities(db_path: str) -> int:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM entities").fetchone()
        return row["cnt"]


def count_knowledge_units(db_path: str) -> int:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM knowledge_units").fetchone()
        return row["cnt"]


def count_event_clusters(db_path: str) -> int:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM event_clusters").fetchone()
        return row["cnt"]


def count_articles(db_path: str) -> int:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM news_articles").fetchone()
        return row["cnt"]


# ---------------------------------------------------------------------------
# Paginated list queries
# ---------------------------------------------------------------------------


def paginated_entities(
    db_path: str,
    page: int,
    page_size: int,
    search: str = "",
    entity_type: str = "",
) -> tuple[int, list[dict[str, Any]]]:
    with _connect(db_path) as conn:
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(entities)").fetchall()
        }
        has_master_cols = {"short_name", "secid"} <= cols

        clauses: list[str] = []
        params: list[Any] = []
        if search:
            escaped = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            if has_master_cols:
                clauses.append(
                    "(canonical_name LIKE ? ESCAPE '\\' OR short_name LIKE ? ESCAPE '\\' OR secid LIKE ? ESCAPE '\\')"
                )
                params.extend([f"%{escaped}%", f"%{escaped}%", f"%{escaped}%"])
            else:
                clauses.append("canonical_name LIKE ? ESCAPE '\\'")
                params.append(f"%{escaped}%")
        if entity_type:
            clauses.append("entity_type = ?")
            params.append(entity_type)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        total = conn.execute(f"SELECT COUNT(*) AS cnt FROM entities {where}", params).fetchone()["cnt"]

        offset = (page - 1) * page_size
        select_cols = (
            "entity_id, canonical_name, short_name, secid, entity_type, updated_at"
            if has_master_cols
            else "entity_id, canonical_name, NULL AS short_name, NULL AS secid, entity_type, updated_at"
        )
        rows = conn.execute(
            f"""
            SELECT {select_cols}
            FROM entities {where}
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            params + [page_size, offset],
        ).fetchall()
        return total, [dict(r) for r in rows]


def paginated_knowledge_units(
    db_path: str,
    page: int,
    page_size: int,
    search: str = "",
    unit_type: str = "",
    unit_kind: str = "",
    entity_id: str = "",
) -> tuple[int, list[dict[str, Any]]]:
    with _connect(db_path) as conn:
        clauses: list[str] = []
        params: list[Any] = []

        if search:
            clauses.append("summary LIKE ?")
            params.append(f"%{search}%")
        if unit_type:
            clauses.append("unit_type = ?")
            params.append(unit_type)
        if unit_kind:
            clauses.append("unit_kind = ?")
            params.append(unit_kind)
        if entity_id:
            clauses.append("entity_ids LIKE ?")
            params.append(f'%"{entity_id}"%')

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        total = conn.execute(f"SELECT COUNT(*) AS cnt FROM knowledge_units {where}", params).fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            f"""
            SELECT ku_id, unit_kind, unit_type, summary, published_at, conflict_status, status
            FROM knowledge_units {where}
            ORDER BY published_at DESC
            LIMIT ? OFFSET ?
            """,
            params + [page_size, offset],
        ).fetchall()
        return total, [dict(r) for r in rows]


def paginated_event_clusters(
    db_path: str,
    page: int,
    page_size: int,
    cluster_type: str = "",
    entity_id: str = "",
) -> tuple[int, list[dict[str, Any]]]:
    import json

    with _connect(db_path) as conn:
        clauses: list[str] = []
        params: list[Any] = []

        if cluster_type:
            clauses.append("cluster_type = ?")
            params.append(cluster_type)
        if entity_id:
            # Search in cluster_entity_map for the entity
            clauses.append(
                "cluster_id IN (SELECT cluster_id FROM cluster_entity_map WHERE entity_id = ?)"
            )
            params.append(entity_id)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        total = conn.execute(f"SELECT COUNT(*) AS cnt FROM event_clusters {where}", params).fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            f"""
            SELECT cluster_id, cluster_type, conflict_status, updated_at, payload
            FROM event_clusters {where}
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            params + [page_size, offset],
        ).fetchall()

        items = []
        for r in rows:
            payload = json.loads(r["payload"])
            items.append({
                "cluster_id": r["cluster_id"],
                "cluster_type": r["cluster_type"],
                "title": payload.get("title", ""),
                "member_count": payload.get("member_count", 0),
                "source_count": payload.get("source_count", 0),
                "conflict_status": r["conflict_status"],
                "updated_at": r["updated_at"],
            })
        return total, items


def paginated_articles(
    db_path: str,
    page: int,
    page_size: int,
    search: str = "",
    category: str = "",
    source_name: str = "",
    date_from: str = "",
    date_to: str = "",
) -> tuple[int, list[dict[str, Any]]]:
    with _connect(db_path) as conn:
        clauses: list[str] = []
        params: list[Any] = []

        if search:
            clauses.append("title LIKE ?")
            params.append(f"%{search}%")
        if category:
            clauses.append("category = ?")
            params.append(category)
        if source_name:
            clauses.append("source_name = ?")
            params.append(source_name)
        if date_from:
            clauses.append("publish_time >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("publish_time <= ?")
            params.append(date_to)

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""

        total = conn.execute(f"SELECT COUNT(*) AS cnt FROM news_articles {where}", params).fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            f"""
            SELECT id, doc_id, title, publish_time, source_name, category, credibility_tier
            FROM news_articles {where}
            ORDER BY publish_time DESC
            LIMIT ? OFFSET ?
            """,
            params + [page_size, offset],
        ).fetchall()
        return total, [dict(r) for r in rows]


def _safe_processing_error(message: str | None) -> str | None:
    """Old rows may contain complete HTTP errors. Only return known labels."""
    if message is None:
        return None
    if not isinstance(message, str):
        return "processing failed"
    message = message[:2048].lower()
    stage = next((s for s in ("extract", "entity enhancement", "resolve", "cluster", "save", "index")
                  if message.startswith(s)), "processing")
    reason = re.search(r"(?:embedding:|llm:)?(?:auth_40[13]|quota_429|malformed|rebuild_required|upstream|failure)", message)
    if reason:
        return f"{stage} failed: {reason[0]}"
    code = re.search(r"\b(401|403|429)\b", message)
    if code:
        return f"{stage} failed: " + ("quota_429" if code[0] == "429" else "auth_" + code[0])
    return f"{stage} failed"


def paginated_processing_log(
    db_path: str,
    page: int,
    page_size: int,
) -> tuple[int, list[dict[str, Any]]]:
    with _connect(db_path) as conn:
        total = conn.execute("SELECT COUNT(*) AS cnt FROM knowledge_processing_log").fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            """
            SELECT doc_id, status, knowledge_units_count, entities_count, clusters_count,
                   error_message, updated_at
            FROM knowledge_processing_log
            ORDER BY updated_at DESC
            LIMIT ? OFFSET ?
            """,
            [page_size, offset],
        ).fetchall()
        return total, [{**dict(r), "error_message": _safe_processing_error(r["error_message"])} for r in rows]


# ---------------------------------------------------------------------------
# Detail queries (load full payload / row)
# ---------------------------------------------------------------------------


def get_entity_detail(db_path: str, entity_id: str) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT payload FROM entities WHERE entity_id = ?", [entity_id]).fetchone()
        if not row:
            return None
        import json
        return json.loads(row["payload"])


def get_ku_detail(db_path: str, ku_id: str) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT payload FROM knowledge_units WHERE ku_id = ?", [ku_id]).fetchone()
        if not row:
            return None
        import json
        return json.loads(row["payload"])


def get_cluster_detail(db_path: str, cluster_id: str) -> dict[str, Any] | None:
    import json

    with _connect(db_path) as conn:
        row = conn.execute("SELECT payload FROM event_clusters WHERE cluster_id = ?", [cluster_id]).fetchone()
        if not row:
            return None
        return json.loads(row["payload"])


def get_article_detail(db_path: str, doc_id: str) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM news_articles WHERE doc_id = ?", [doc_id]).fetchone()
        if not row:
            return None
        return dict(row)


# ---------------------------------------------------------------------------
# Cross-reference queries
# ---------------------------------------------------------------------------


def get_ku_related_entities(db_path: str, ku_id: str) -> list[dict[str, Any]]:
    """Return entities referenced by a knowledge unit via its entity_ids JSON column."""
    with _connect(db_path) as conn:
        row = conn.execute("SELECT entity_ids FROM knowledge_units WHERE ku_id = ?", [ku_id]).fetchone()
        if not row:
            return []
        import json
        try:
            ids = json.loads(row["entity_ids"])
        except (TypeError, json.JSONDecodeError):
            return []
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        rows = conn.execute(
            f"""SELECT e.entity_id, e.canonical_name, e.entity_type, e.updated_at
                FROM entities e WHERE e.entity_id IN ({placeholders})""",
            ids,
        ).fetchall()
        return [dict(r) for r in rows]


def get_entity_related_kus(
    db_path: str, entity_id: str, page: int, page_size: int,
) -> tuple[int, list[dict[str, Any]]]:
    """Return knowledge units that reference a given entity."""
    with _connect(db_path) as conn:
        total = conn.execute(
            """SELECT COUNT(*) AS cnt FROM knowledge_units ku, json_each(ku.entity_ids) je
               WHERE je.value = ?""",
            [entity_id],
        ).fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            """SELECT ku.ku_id, ku.unit_type, ku.unit_kind, ku.summary, ku.published_at, ku.conflict_status, ku.status
               FROM knowledge_units ku, json_each(ku.entity_ids) je
               WHERE je.value = ?
               ORDER BY ku.published_at DESC
               LIMIT ? OFFSET ?""",
            [entity_id, page_size, offset],
        ).fetchall()
        return total, [dict(r) for r in rows]


def get_entity_related_clusters(
    db_path: str, entity_id: str, page: int, page_size: int,
) -> tuple[int, list[dict[str, Any]]]:
    """Return event clusters that involve a given entity."""
    import json
    with _connect(db_path) as conn:
        total = conn.execute(
            """SELECT COUNT(*) AS cnt FROM cluster_entity_map WHERE entity_id = ?""",
            [entity_id],
        ).fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            """SELECT ec.cluster_id, ec.cluster_type, ec.conflict_status, ec.updated_at, ec.payload
               FROM event_clusters ec
               JOIN cluster_entity_map cem ON ec.cluster_id = cem.cluster_id
               WHERE cem.entity_id = ?
               ORDER BY ec.updated_at DESC
               LIMIT ? OFFSET ?""",
            [entity_id, page_size, offset],
        ).fetchall()

        items = []
        for r in rows:
            payload = json.loads(r["payload"])
            items.append({
                "cluster_id": r["cluster_id"],
                "cluster_type": r["cluster_type"],
                "title": payload.get("title", ""),
                "member_count": payload.get("member_count", 0),
                "source_count": payload.get("source_count", len(payload.get("source_doc_ids", []))),
                "conflict_status": r["conflict_status"],
                "updated_at": r["updated_at"],
            })
        return total, items


def get_cluster_member_kus(
    db_path: str, cluster_id: str, page: int, page_size: int,
) -> tuple[int, list[dict[str, Any]]]:
    """Return knowledge units that belong to a given cluster."""
    with _connect(db_path) as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS cnt FROM knowledge_units WHERE cluster_id = ?",
            [cluster_id],
        ).fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            """SELECT ku_id, unit_type, unit_kind, summary, published_at, conflict_status, status
               FROM knowledge_units
               WHERE cluster_id = ?
               ORDER BY published_at DESC
               LIMIT ? OFFSET ?""",
            [cluster_id, page_size, offset],
        ).fetchall()
        return total, [dict(r) for r in rows]


def get_cluster_related_entities(db_path: str, cluster_id: str) -> list[dict[str, Any]]:
    """Return entities associated with a given cluster."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            """SELECT e.entity_id, e.canonical_name, e.entity_type, e.updated_at
               FROM entities e
               JOIN cluster_entity_map cem ON e.entity_id = cem.entity_id
               WHERE cem.cluster_id = ?""",
            [cluster_id],
        ).fetchall()
        return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Article cross-reference queries
# ---------------------------------------------------------------------------


def get_article_related_kus(
    db_path: str, doc_id: str, page: int, page_size: int,
) -> tuple[int, list[dict[str, Any]]]:
    """Return knowledge units extracted from a given article."""
    with _connect(db_path) as conn:
        total = conn.execute(
            "SELECT COUNT(*) AS cnt FROM knowledge_units WHERE doc_id = ?",
            [doc_id],
        ).fetchone()["cnt"]

        offset = (page - 1) * page_size
        rows = conn.execute(
            """SELECT ku_id, unit_type, unit_kind, summary, published_at, conflict_status, status
               FROM knowledge_units
               WHERE doc_id = ?
               ORDER BY published_at DESC
               LIMIT ? OFFSET ?""",
            [doc_id, page_size, offset],
        ).fetchall()
        return total, [dict(r) for r in rows]


def get_article_related_entities(db_path: str, doc_id: str) -> list[dict[str, Any]]:
    """Return distinct entities referenced by all KUs of a given article."""
    import json

    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT entity_ids FROM knowledge_units WHERE doc_id = ? AND entity_ids IS NOT NULL",
            [doc_id],
        ).fetchall()

        seen: set[str] = set()
        for r in rows:
            try:
                ids = json.loads(r["entity_ids"])
            except (TypeError, json.JSONDecodeError):
                continue
            for eid in ids:
                seen.add(eid)

        if not seen:
            return []

        placeholders = ", ".join("?" for _ in seen)
        entity_rows = conn.execute(
            f"""SELECT entity_id, canonical_name, entity_type, updated_at
                FROM entities WHERE entity_id IN ({placeholders})
                ORDER BY canonical_name""",
            list(seen),
        ).fetchall()
        return [dict(r) for r in entity_rows]


# ---------------------------------------------------------------------------
# Dashboard / stats
# ---------------------------------------------------------------------------


def get_entity_type_counts(db_path: str) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT entity_type, COUNT(*) AS cnt FROM entities GROUP BY entity_type ORDER BY cnt DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def get_ku_kind_counts(db_path: str) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT unit_kind, COUNT(*) AS cnt FROM knowledge_units GROUP BY unit_kind"
        ).fetchall()
        return [dict(r) for r in rows]


def get_article_category_counts(db_path: str) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT category, COUNT(*) AS cnt FROM news_articles GROUP BY category ORDER BY cnt DESC"
        ).fetchall()
        return [dict(r) for r in rows]


def get_article_time_range(db_path: str) -> dict[str, str | None]:
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT MIN(publish_time) AS start, MAX(publish_time) AS end FROM news_articles"
        ).fetchone()
        return {"start": row["start"], "end": row["end"]}


def get_processing_summary(db_path: str) -> dict[str, Any]:
    with _connect(db_path) as conn:
        row = conn.execute(f"""
            SELECT count(*) FILTER (WHERE l.status = 'success') AS total_processed,
                   count(*) FILTER (WHERE l.status = 'failed') AS total_failed,
                   count(*) FILTER (WHERE l.status = 'pending') AS total_pending,
                   CASE WHEN count(*) FILTER (WHERE l.status = 'success'
                            AND {invalid_epoch_sql("unixepoch(l.updated_at)")}) = 0
                        THEN max(datetime(l.updated_at)) FILTER (WHERE l.status = 'success') END AS last_processed_at
              FROM news_articles a JOIN knowledge_processing_log l ON l.doc_id = a.doc_id
        """).fetchone()
        return dict(row)


# ---------------------------------------------------------------------------
# MCP call stats
# ---------------------------------------------------------------------------


def get_mcp_call_stats(db_path: str, days: int = 7) -> list[dict[str, Any]]:
    """Return daily MCP call stats for the last N days."""
    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mcp_call_log'"
        ).fetchone()
        if not exists:
            return []
        rows = conn.execute(
            """
            SELECT
                date(created_at) AS date,
                COUNT(*) AS total,
                SUM(CASE WHEN success = 1 THEN 1 ELSE 0 END) AS success,
                SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failed,
                CAST(AVG(duration_ms) AS INTEGER) AS avg_duration_ms
            FROM mcp_call_log
            WHERE created_at >= date('now', ?)
            GROUP BY date(created_at)
            ORDER BY date(created_at) ASC
            """,
            [f"-{days} days"],
        ).fetchall()
        return [dict(r) for r in rows]


def get_mcp_tool_breakdown(db_path: str, days: int = 7) -> list[dict[str, Any]]:
    """Return per-tool call counts for the last N days."""
    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mcp_call_log'"
        ).fetchone()
        if not exists:
            return []
        rows = conn.execute(
            """
            SELECT
                tool_name,
                COUNT(*) AS cnt
            FROM mcp_call_log
            WHERE created_at >= date('now', ?)
            GROUP BY tool_name
            ORDER BY cnt DESC
            """,
            [f"-{days} days"],
        ).fetchall()
        return [dict(r) for r in rows]


def get_mcp_intent_breakdown(db_path: str, days: int = 7) -> list[dict[str, Any]]:
    """Return per-intent call counts for the last N days."""
    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mcp_call_log'"
        ).fetchone()
        if not exists:
            return []
        rows = conn.execute(
            """
            SELECT
                intent,
                COUNT(*) AS cnt
            FROM mcp_call_log
            WHERE created_at >= date('now', ?) AND intent IS NOT NULL
            GROUP BY intent
            ORDER BY cnt DESC
            """,
            [f"-{days} days"],
        ).fetchall()
        return [dict(r) for r in rows]


def has_mcp_call_log(db_path: str) -> bool:
    """Return True iff *db_path* exists and contains an ``mcp_call_log`` table."""
    from pathlib import Path

    if not Path(db_path).exists():
        return False
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mcp_call_log'"
        ).fetchone()
        return row is not None


def get_mcp_caller_breakdown(db_path: str, days: int = 7) -> list[dict[str, Any]]:
    """Return per-caller call counts for the last N days."""
    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mcp_call_log'"
        ).fetchone()
        if not exists:
            return []
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(mcp_call_log)").fetchall()
        }
        if "caller_id" not in cols:
            total = conn.execute(
                "SELECT COUNT(*) FROM mcp_call_log WHERE created_at >= date('now', ?)",
                [f"-{days} days"],
            ).fetchone()[0]
            return [{"caller_id": "default", "cnt": total}] if total else []
        rows = conn.execute(
            """
            SELECT
                COALESCE(NULLIF(caller_id, ''), 'default') AS caller_id,
                COUNT(*) AS cnt
            FROM mcp_call_log
            WHERE created_at >= date('now', ?)
            GROUP BY COALESCE(NULLIF(caller_id, ''), 'default')
            ORDER BY cnt DESC
            """,
            [f"-{days} days"],
        ).fetchall()
        return [dict(r) for r in rows]


def get_mcp_observability_summary(db_path: str, days: int = 7) -> dict[str, Any]:
    """Return p50/p95 latency, cache hit rate, and degraded call count."""
    empty: dict[str, Any] = {
        "p50_duration_ms": None,
        "p95_duration_ms": None,
        "cache_hit_rate": 0.0,
        "degraded_calls": 0,
    }
    with _connect(db_path) as conn:
        exists = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='mcp_call_log'"
        ).fetchone()
        if not exists:
            return empty
        cols = {
            r[1] for r in conn.execute("PRAGMA table_info(mcp_call_log)").fetchall()
        }
        durations = [
            float(r[0])
            for r in conn.execute(
                """
                SELECT duration_ms
                FROM mcp_call_log
                WHERE created_at >= date('now', ?) AND duration_ms IS NOT NULL
                ORDER BY duration_ms ASC
                """,
                [f"-{days} days"],
            ).fetchall()
        ]
        if not durations:
            return empty

        def _pct(sorted_vals: list[float], q: float) -> float:
            idx = int(round((len(sorted_vals) - 1) * q))
            return sorted_vals[max(0, min(idx, len(sorted_vals) - 1))]

        cache_hit_rate = 0.0
        degraded_calls = 0
        if "cache_hit" in cols and "degraded" in cols:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END) AS hits,
                    SUM(CASE WHEN degraded = 1 THEN 1 ELSE 0 END) AS degs
                FROM mcp_call_log
                WHERE created_at >= date('now', ?)
                """,
                [f"-{days} days"],
            ).fetchone()
            total = int(row["total"] or 0)
            if total > 0:
                cache_hit_rate = round(float(row["hits"] or 0) / total, 4)
                degraded_calls = int(row["degs"] or 0)

        return {
            "p50_duration_ms": _pct(durations, 0.50),
            "p95_duration_ms": _pct(durations, 0.95),
            "cache_hit_rate": cache_hit_rate,
            "degraded_calls": degraded_calls,
        }
