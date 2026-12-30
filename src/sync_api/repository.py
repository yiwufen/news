"""SQLite event-stream and Neo4j direct-edge repositories for the sync plane."""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
import unicodedata
from typing import Any, Iterable, Literal, Sequence, cast

from src.admin.observability import mark_degraded
from src.entities import Entity, EntityRepository, normalize_entity_name
from src.entity_master import (
    IDENTIFIER_CODE_KEYS,
    clean_stock_short_name,
    extract_stock_core_name,
    format_ticker_from_secid,
    has_subsidiary_or_region_signal,
    is_subsidiary_or_branch_name,
    parse_secid_parts,
    parse_security_code,
)
from src.graph.connection import get_connection
from src.graph.knowledge_retrieval import (
    GraphConnectionLike,
    _TRANSIENT_EXC,
    _TRANSIENT_MAX_RETRIES,
    _TRANSIENT_RETRY_DELAY,
)
from src.knowledge_base import (
    KnowledgeUnit,
    KnowledgeUnitRepository,
    format_canonical_utc,
)
from src.paths import DEFAULT_DB_PATH
from src.sync_api.cursor import SyncCursor
from src.sync_api.errors import (
    GraphUnavailableError,
    StorageUnavailableError,
    SyncAPIError,
)
from src.sync_api.schemas import (
    DirectRelationType,
    EntityMatchReason,
    EntitySearchItem,
    RelationDirection,
    SyncCounterpartEntity,
    SyncEventItem,
    SyncRelationItem,
)

logger = logging.getLogger(__name__)

# Three static Cypher templates for Neo4j direct edges (no string interpolation
# of user input, no APOC dependency). Self-loops are excluded and DISTINCT r
# guards against duplicate undirected matches.
_CYPHER_DIRECT_EDGES: dict[str, str] = {
    "both": """
        MATCH (e:Entity {id: $entity_id})-[r:OWNERSHIP|GOVERNANCE|COMMERCIAL|RISK]-(other:Entity)
        WHERE other.id <> e.id
          AND ($relation_types IS NULL OR type(r) IN $relation_types)
          AND ($min_confidence IS NULL OR coalesce(r.confidence, 0.0) >= $min_confidence)
        WITH DISTINCT r, startNode(r) AS src, endNode(r) AS dst, other
        RETURN
            type(r) AS relation_type,
            coalesce(r.subtype, '') AS subtype,
            src.id AS source_entity_id,
            dst.id AS target_entity_id,
            CASE WHEN src.id = $entity_id THEN 'outgoing' ELSE 'incoming' END AS direction,
            other.id AS counterpart_entity_id,
            coalesce(other.name, other.id) AS counterpart_name,
            other.short_name AS counterpart_short_name,
            other.secid AS counterpart_secid,
            other.entity_type AS counterpart_entity_type,
            other.primary_identifier AS counterpart_primary_identifier,
            r.first_seen AS first_seen,
            r.last_seen AS last_seen,
            coalesce(r.source_ku_ids, []) AS source_ku_ids,
            r.confidence AS confidence
        ORDER BY
            coalesce(r.last_seen, '') DESC,
            coalesce(r.confidence, 0.0) DESC,
            relation_type ASC,
            subtype ASC,
            source_entity_id ASC,
            target_entity_id ASC
        LIMIT $limit_plus_one
    """,
    "outgoing": """
        MATCH (e:Entity {id: $entity_id})-[r:OWNERSHIP|GOVERNANCE|COMMERCIAL|RISK]->(other:Entity)
        WHERE other.id <> e.id
          AND ($relation_types IS NULL OR type(r) IN $relation_types)
          AND ($min_confidence IS NULL OR coalesce(r.confidence, 0.0) >= $min_confidence)
        WITH DISTINCT r, startNode(r) AS src, endNode(r) AS dst, other
        RETURN
            type(r) AS relation_type,
            coalesce(r.subtype, '') AS subtype,
            src.id AS source_entity_id,
            dst.id AS target_entity_id,
            'outgoing' AS direction,
            other.id AS counterpart_entity_id,
            coalesce(other.name, other.id) AS counterpart_name,
            other.short_name AS counterpart_short_name,
            other.secid AS counterpart_secid,
            other.entity_type AS counterpart_entity_type,
            other.primary_identifier AS counterpart_primary_identifier,
            r.first_seen AS first_seen,
            r.last_seen AS last_seen,
            coalesce(r.source_ku_ids, []) AS source_ku_ids,
            r.confidence AS confidence
        ORDER BY
            coalesce(r.last_seen, '') DESC,
            coalesce(r.confidence, 0.0) DESC,
            relation_type ASC,
            subtype ASC,
            source_entity_id ASC,
            target_entity_id ASC
        LIMIT $limit_plus_one
    """,
    "incoming": """
        MATCH (e:Entity {id: $entity_id})<-[r:OWNERSHIP|GOVERNANCE|COMMERCIAL|RISK]-(other:Entity)
        WHERE other.id <> e.id
          AND ($relation_types IS NULL OR type(r) IN $relation_types)
          AND ($min_confidence IS NULL OR coalesce(r.confidence, 0.0) >= $min_confidence)
        WITH DISTINCT r, startNode(r) AS src, endNode(r) AS dst, other
        RETURN
            type(r) AS relation_type,
            coalesce(r.subtype, '') AS subtype,
            src.id AS source_entity_id,
            dst.id AS target_entity_id,
            'incoming' AS direction,
            other.id AS counterpart_entity_id,
            coalesce(other.name, other.id) AS counterpart_name,
            other.short_name AS counterpart_short_name,
            other.secid AS counterpart_secid,
            other.entity_type AS counterpart_entity_type,
            other.primary_identifier AS counterpart_primary_identifier,
            r.first_seen AS first_seen,
            r.last_seen AS last_seen,
            coalesce(r.source_ku_ids, []) AS source_ku_ids,
            r.confidence AS confidence
        ORDER BY
            coalesce(r.last_seen, '') DESC,
            coalesce(r.confidence, 0.0) DESC,
            relation_type ASC,
            subtype ASC,
            source_entity_id ASC,
            target_entity_id ASC
        LIMIT $limit_plus_one
    """,
}


def _normalize_optional_utc(value: str | None) -> str | None:
    if not value or not isinstance(value, str):
        return None
    try:
        return format_canonical_utc(value)
    except ValueError:
        return value


def _row_to_sync_event_item(row: sqlite3.Row) -> SyncEventItem:
    unit = KnowledgeUnit.model_validate(json.loads(row["payload"]))
    raw_entity_ids: list[str] = []
    try:
        parsed_ids = json.loads(row["entity_ids"])
        if isinstance(parsed_ids, list):
            raw_entity_ids = [
                str(eid) for eid in parsed_ids if isinstance(eid, str) and eid
            ]
    except (TypeError, json.JSONDecodeError):
        raw_entity_ids = [e.entity_id for e in unit.entities if e.entity_id]
    deduped_entity_ids = list(dict.fromkeys(raw_entity_ids))

    ingested_at = row["ingested_at"]
    if not ingested_at:
        ingested_at = format_canonical_utc(unit.time.extracted_at)

    return SyncEventItem(
        ku_id=unit.ku_id,
        doc_id=unit.source.doc_id,
        unit_kind=unit.unit_kind,
        unit_type=unit.unit_type,
        summary=unit.summary,
        entities=unit.entities,
        entity_ids=deduped_entity_ids,
        source=unit.source,
        evidence=unit.evidence,
        time=unit.time,
        confidence=unit.confidence,
        tags=unit.tags,
        relation_hints=unit.relation_hints,
        cluster_id=unit.cluster_id,
        conflict_status=unit.conflict_status,
        status=unit.status,
        ingested_at=ingested_at,
        updated_at=_normalize_optional_utc(row["updated_at"]),
    )


class SyncEventRepository:
    """Deterministic cursor-paginated SQLite event stream repository."""

    def __init__(
        self,
        db_path: str = DEFAULT_DB_PATH,
        ku_repo: KnowledgeUnitRepository | None = None,
        entity_repo: EntityRepository | None = None,
        *,
        ensure_schema: bool = True,
    ) -> None:
        self.db_path = db_path
        self.ku_repo = ku_repo or KnowledgeUnitRepository(db_path)
        self.entity_repo = entity_repo or EntityRepository(db_path)
        if ensure_schema:
            self.ku_repo.ensure_sync_schema()
            self.entity_repo.ensure_master_schema()

    def _connect(self) -> sqlite3.Connection:
        return self.ku_repo._connect()

    def _get_entity_or_404(self, entity_id: str) -> Entity:
        try:
            found = self.entity_repo.get_by_ids([entity_id])
        except sqlite3.Error as exc:
            logger.error("SQLite error loading entity %s: %s", entity_id, exc)
            raise StorageUnavailableError() from exc
        if not found:
            raise SyncAPIError(
                status_code=404,
                code="ENTITY_NOT_FOUND",
                detail=f"Entity '{entity_id}' not found",
            )
        return found[0]

    def get_entity_events(
        self,
        entity_id: str,
        *,
        cursor: SyncCursor | None = None,
        limit: int = 100,
        since: str | None = None,
        until: str | None = None,
        event_types: Sequence[str] | None = None,
        include_superseded: bool = False,
    ) -> tuple[Entity, list[SyncEventItem], bool]:
        entity = self._get_entity_or_404(entity_id)

        where_clauses: list[str] = ["kem.entity_id = ?"]
        params: list[Any] = [entity_id]

        if cursor is not None:
            where_clauses.append("(kem.ingested_at, kem.ku_id) > (?, ?)")
            params.extend([cursor.ingested_at, cursor.ku_id])
        if since is not None:
            where_clauses.append("kem.ingested_at >= ?")
            params.append(since)
        if until is not None:
            where_clauses.append("kem.ingested_at <= ?")
            params.append(until)
        if not include_superseded:
            where_clauses.append("ku.status = 'active'")
        if event_types:
            placeholders = ", ".join("?" for _ in event_types)
            where_clauses.append(f"ku.unit_type IN ({placeholders})")
            params.extend(event_types)

        params.append(limit + 1)
        sql = f"""
            SELECT ku.ku_id, ku.doc_id, ku.unit_kind, ku.unit_type, ku.summary,
                   ku.entity_ids, ku.event_time, ku.published_at, ku.ingested_at,
                   ku.updated_at, ku.cluster_id, ku.conflict_status, ku.status, ku.payload
            FROM ku_entity_map kem
            JOIN knowledge_units ku ON ku.ku_id = kem.ku_id
            WHERE {' AND '.join(where_clauses)}
            ORDER BY kem.ingested_at ASC, kem.ku_id ASC
            LIMIT ?
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            logger.error("SQLite error querying entity events for %s: %s", entity_id, exc)
            raise StorageUnavailableError() from exc

        has_more = len(rows) > limit
        page_rows = rows[:limit]
        items = [_row_to_sync_event_item(row) for row in page_rows]
        return entity, items, has_more

    def get_events_feed(
        self,
        *,
        cursor: SyncCursor | None = None,
        limit: int = 100,
        entity_ids: Sequence[str] | None = None,
        since: str | None = None,
        until: str | None = None,
        event_types: Sequence[str] | None = None,
        include_superseded: bool = False,
    ) -> tuple[list[SyncEventItem], bool, list[str]]:
        if entity_ids is not None:
            clean_ids = list(dict.fromkeys(eid for eid in entity_ids if eid))
            if not clean_ids:
                return [], False, []
            try:
                existing_entities = self.entity_repo.get_by_ids(clean_ids)
            except sqlite3.Error as exc:
                logger.error("SQLite error validating feed entity_ids: %s", exc)
                raise StorageUnavailableError() from exc
            existing_set = {entity.entity_id for entity in existing_entities}
            unknown_ids = sorted(set(clean_ids) - existing_set)
            valid_ids = [eid for eid in clean_ids if eid in existing_set]
            if not valid_ids:
                return [], False, unknown_ids

            sub_where: list[str] = [
                f"kem.entity_id IN ({', '.join('?' for _ in valid_ids)})"
            ]
            params: list[Any] = list(valid_ids)
            if cursor is not None:
                sub_where.append("(kem.ingested_at, kem.ku_id) > (?, ?)")
                params.extend([cursor.ingested_at, cursor.ku_id])
            if since is not None:
                sub_where.append("kem.ingested_at >= ?")
                params.append(since)
            if until is not None:
                sub_where.append("kem.ingested_at <= ?")
                params.append(until)

            outer_where: list[str] = [
                f"""ku.ku_id IN (
                    SELECT kem.ku_id
                    FROM ku_entity_map kem
                    WHERE {' AND '.join(sub_where)}
                )"""
            ]
            if not include_superseded:
                outer_where.append("ku.status = 'active'")
            if event_types:
                placeholders = ", ".join("?" for _ in event_types)
                outer_where.append(f"ku.unit_type IN ({placeholders})")
                params.extend(event_types)

            params.append(limit + 1)
            sql = f"""
                SELECT ku.ku_id, ku.doc_id, ku.unit_kind, ku.unit_type, ku.summary,
                       ku.entity_ids, ku.event_time, ku.published_at, ku.ingested_at,
                       ku.updated_at, ku.cluster_id, ku.conflict_status, ku.status, ku.payload
                FROM knowledge_units ku
                WHERE {' AND '.join(outer_where)}
                ORDER BY ku.ingested_at ASC, ku.ku_id ASC
                LIMIT ?
            """
            try:
                with self._connect() as conn:
                    rows = conn.execute(sql, params).fetchall()
            except sqlite3.Error as exc:
                logger.error("SQLite error querying multi-entity events feed: %s", exc)
                raise StorageUnavailableError() from exc

            has_more = len(rows) > limit
            items = [_row_to_sync_event_item(row) for row in rows[:limit]]
            return items, has_more, unknown_ids

        # Global incremental event stream (no entity_ids filter)
        where_clauses: list[str] = ["1=1"]
        params = []
        if cursor is not None:
            where_clauses.append("(ku.ingested_at, ku.ku_id) > (?, ?)")
            params.extend([cursor.ingested_at, cursor.ku_id])
        if since is not None:
            where_clauses.append("ku.ingested_at >= ?")
            params.append(since)
        if until is not None:
            where_clauses.append("ku.ingested_at <= ?")
            params.append(until)
        if not include_superseded:
            where_clauses.append("ku.status = 'active'")
        if event_types:
            placeholders = ", ".join("?" for _ in event_types)
            where_clauses.append(f"ku.unit_type IN ({placeholders})")
            params.extend(event_types)

        params.append(limit + 1)
        sql = f"""
            SELECT ku.ku_id, ku.doc_id, ku.unit_kind, ku.unit_type, ku.summary,
                   ku.entity_ids, ku.event_time, ku.published_at, ku.ingested_at,
                   ku.updated_at, ku.cluster_id, ku.conflict_status, ku.status, ku.payload
            FROM knowledge_units ku
            WHERE {' AND '.join(where_clauses)}
            ORDER BY ku.ingested_at ASC, ku.ku_id ASC
            LIMIT ?
        """
        try:
            with self._connect() as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            logger.error("SQLite error querying global events feed: %s", exc)
            raise StorageUnavailableError() from exc

        has_more = len(rows) > limit
        items = [_row_to_sync_event_item(row) for row in rows[:limit]]
        return items, has_more, []


class SyncRelationRepository:
    """Direct structural edge repository backed by SQLite entity check + Neo4j."""

    def __init__(
        self,
        db_path: str = DEFAULT_DB_PATH,
        entity_repo: EntityRepository | None = None,
        connection: GraphConnectionLike | None = None,
    ) -> None:
        self.db_path = db_path
        self.entity_repo = entity_repo or EntityRepository(db_path)
        self._connection = connection

    def _get_connection(self) -> GraphConnectionLike:
        if self._connection is not None:
            return self._connection
        return get_connection()

    def _get_entity_or_404(self, entity_id: str) -> Entity:
        try:
            found = self.entity_repo.get_by_ids([entity_id])
        except sqlite3.Error as exc:
            logger.error("SQLite error loading entity %s: %s", entity_id, exc)
            raise StorageUnavailableError() from exc
        if not found:
            raise SyncAPIError(
                status_code=404,
                code="ENTITY_NOT_FOUND",
                detail=f"Entity '{entity_id}' not found",
            )
        return found[0]

    def get_entity_relations(
        self,
        entity_id: str,
        *,
        relation_types: Sequence[str] | None = None,
        direction: Literal["both", "outgoing", "incoming"] = "both",
        min_confidence: float | None = None,
        limit: int = 100,
    ) -> tuple[Entity, list[SyncRelationItem], bool]:
        entity = self._get_entity_or_404(entity_id)
        cypher = _CYPHER_DIRECT_EDGES[direction]
        rel_types_param = list(relation_types) if relation_types else None

        try:
            conn = self._get_connection()
            records: list[Any] = []
            for attempt in range(_TRANSIENT_MAX_RETRIES + 1):
                try:
                    with conn.session() as session:
                        records = list(
                            cast(
                                Iterable[Any],
                                session.run(
                                    cypher,
                                    entity_id=entity_id,
                                    relation_types=rel_types_param,
                                    min_confidence=min_confidence,
                                    limit_plus_one=limit + 1,
                                ),
                            )
                        )
                    break
                except _TRANSIENT_EXC as exc:
                    if attempt < _TRANSIENT_MAX_RETRIES:
                        logger.warning(
                            "Neo4j transient error (%s) on direct-edge query, retrying once",
                            type(exc).__name__,
                        )
                        time.sleep(_TRANSIENT_RETRY_DELAY)
                        continue
                    raise
        except Exception as exc:
            logger.warning(
                "Neo4j direct-edge query failed for entity %s (%s: %s)",
                entity_id,
                type(exc).__name__,
                exc,
            )
            mark_degraded(True)
            raise GraphUnavailableError(
                f"Knowledge graph unavailable ({type(exc).__name__}); please retry shortly"
            ) from exc

        has_more = len(records) > limit
        page_records = records[:limit]
        relations: list[SyncRelationItem] = []
        for rec in page_records:
            raw_kus = rec["source_ku_ids"]
            deduped_kus: list[str] = []
            if isinstance(raw_kus, list):
                deduped_kus = list(
                    dict.fromkeys(str(k) for k in raw_kus if k is not None and str(k))
                )
            raw_conf = rec["confidence"]
            confidence = float(raw_conf) if raw_conf is not None else 0.0
            confidence = max(0.0, min(1.0, confidence))

            relations.append(
                SyncRelationItem(
                    relation_type=cast(DirectRelationType, rec["relation_type"]),
                    subtype=str(rec["subtype"] or ""),
                    direction=cast(RelationDirection, rec["direction"]),
                    source_entity_id=str(rec["source_entity_id"]),
                    target_entity_id=str(rec["target_entity_id"]),
                    counterpart=SyncCounterpartEntity(
                        entity_id=str(rec["counterpart_entity_id"]),
                        canonical_name=str(
                            rec["counterpart_name"] or rec["counterpart_entity_id"]
                        ),
                        short_name=rec["counterpart_short_name"] if "counterpart_short_name" in rec else None,
                        secid=rec["counterpart_secid"] if "counterpart_secid" in rec else None,
                        entity_type=rec["counterpart_entity_type"],
                        primary_identifier=rec["counterpart_primary_identifier"],
                    ),
                    first_seen=rec["first_seen"],
                    last_seen=rec["last_seen"],
                    source_ku_ids=deduped_kus,
                    evidence_count=len(deduped_kus),
                    confidence=confidence,
                )
            )
        return entity, relations, has_more


MAX_SEARCH_CANDIDATES = 200
_PASS1_SUFFICIENT_THRESHOLD = 80

_MATCH_BASE_SCORES: dict[EntityMatchReason, float] = {
    "secid_exact": 120.0,
    "identifier_exact": 120.0,
    "short_name_exact": 100.0,
    "canonical_exact": 95.0,
    "cross_lingual_exact": 90.0,
    "alias_exact": 75.0,
    "prefix_match": 55.0,
    "contains_match": 30.0,
}

_SEARCH_IDENTIFIER_KEYS: tuple[str, ...] = tuple(sorted(IDENTIFIER_CODE_KEYS | {"hk_secid"}))


def _escape_like(value: str) -> str:
    """Escape SQLite LIKE wildcards ('%', '_', '\\') for literal matching."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_candidate_secids(q_clean: str) -> list[str]:
    """Derive possible EastMoney secids from a query string."""
    secids: list[str] = []
    parsed = parse_security_code(q_clean)
    if parsed:
        secids.append(parsed)
    if q_clean.isdigit() and len(q_clean) == 6:
        for m in ("1", "0"):
            cand = f"{m}.{q_clean}"
            if cand not in secids:
                secids.append(cand)
    elif q_clean.isdigit() and len(q_clean) == 5:
        cand = f"116.{q_clean}"
        if cand not in secids:
            secids.append(cand)
    return secids


class SyncEntitySearchRepository:
    """Pure-SQLite lightweight entity search repository (zero external calls).

    Automatically compatible with both migrated databases (having ``short_name`` /
    ``secid`` columns) and unmigrated read-only legacy databases.
    """

    def __init__(
        self,
        db_path: str = DEFAULT_DB_PATH,
        entity_repo: EntityRepository | None = None,
    ) -> None:
        self.db_path = db_path
        self.entity_repo = entity_repo or EntityRepository(db_path)

    def _connect(self) -> sqlite3.Connection:
        return self.entity_repo._connect()

    def search_entities(
        self,
        query: str,
        *,
        entity_type: str | None = None,
        listed_only: bool = False,
        limit: int = 10,
        offset: int = 0,
    ) -> tuple[list[EntitySearchItem], int, bool]:
        q_clean = unicodedata.normalize("NFKC", query).strip()
        q_lower = q_clean.lower()
        q_norm = normalize_entity_name(q_clean)
        q_core = extract_stock_core_name(q_clean)

        candidate_secids = _build_candidate_secids(q_clean)
        candidate_secid_set = set(candidate_secids)
        formatted_tickers = {
            t for s in candidate_secids if (t := format_ticker_from_secid(s)) is not None
        }

        cross_zh = EntityRepository._CROSS_LINGUAL_ALIASES.get(q_lower)
        cross_zh_norm = normalize_entity_name(cross_zh) if cross_zh else ""
        cross_zh_core = extract_stock_core_name(cross_zh) if cross_zh else ""

        has_master_cols = self.entity_repo._master_schema_ready
        candidates: dict[str, Entity] = {}

        def _extra_where(alias_prefix: str = "e.") -> tuple[str, list[Any]]:
            clauses: list[str] = []
            params: list[Any] = []
            if entity_type is not None:
                clauses.append(f"{alias_prefix}entity_type = ?")
                params.append(entity_type)
            if listed_only and has_master_cols:
                clauses.append(f"{alias_prefix}secid IS NOT NULL AND {alias_prefix}secid != ''")
            return (" AND " + " AND ".join(clauses)) if clauses else "", params

        def _collect(rows: list[sqlite3.Row]) -> None:
            for row in rows:
                if len(candidates) >= MAX_SEARCH_CANDIDATES:
                    break
                try:
                    ent = Entity.model_validate(json.loads(row["payload"]))
                except Exception:
                    continue
                if ent.entity_id in candidates:
                    continue
                if entity_type is not None and ent.entity_type != entity_type:
                    continue
                if listed_only and not ent.secid:
                    continue
                candidates[ent.entity_id] = ent

        try:
            with self._connect() as conn:
                extra_sql, extra_params = _extra_where("e.")

                # --- Pass 1: exact B-Tree index hits ---
                if has_master_cols and candidate_secids:
                    ph = ", ".join("?" for _ in candidate_secids)
                    rows = conn.execute(
                        f"SELECT e.payload FROM entities e WHERE e.secid IN ({ph}){extra_sql}",
                        [*candidate_secids, *extra_params],
                    ).fetchall()
                    _collect(rows)

                ident_probes = list(
                    dict.fromkeys(
                        [
                            q_clean,
                            q_clean.upper(),
                            q_clean.lower(),
                            *candidate_secids,
                            *formatted_tickers,
                        ]
                    )
                )
                if ident_probes and len(candidates) < MAX_SEARCH_CANDIDATES:
                    key_ph = ", ".join("?" for _ in _SEARCH_IDENTIFIER_KEYS)
                    val_ph = ", ".join("?" for _ in ident_probes)
                    rows = conn.execute(
                        f"""
                        SELECT DISTINCT e.payload
                        FROM entities e
                        JOIN entity_identifiers i ON e.entity_id = i.entity_id
                        WHERE i.identifier_key IN ({key_ph})
                          AND i.identifier_value IN ({val_ph}){extra_sql}
                        LIMIT ?
                        """,
                        [
                            *_SEARCH_IDENTIFIER_KEYS,
                            *ident_probes,
                            *extra_params,
                            MAX_SEARCH_CANDIDATES - len(candidates),
                        ],
                    ).fetchall()
                    _collect(rows)

                if has_master_cols and len(candidates) < MAX_SEARCH_CANDIDATES:
                    short_probes = list(
                        dict.fromkeys(
                            p
                            for p in (
                                q_clean,
                                f"{q_clean}A",
                                f"{q_clean}B",
                                f"{q_clean}-W",
                                f"{q_clean}-SW",
                                cross_zh or "",
                                f"{cross_zh}A" if cross_zh else "",
                                f"{cross_zh}-W" if cross_zh else "",
                            )
                            if p
                        )
                    )
                    if short_probes:
                        ph = ", ".join("?" for _ in short_probes)
                        rows = conn.execute(
                            f"SELECT e.payload FROM entities e WHERE e.short_name IN ({ph}){extra_sql} LIMIT ?",
                            [*short_probes, *extra_params, MAX_SEARCH_CANDIDATES - len(candidates)],
                        ).fetchall()
                        _collect(rows)

                norm_probes = list(
                    dict.fromkeys(
                        p for p in (q_norm, q_core, cross_zh_norm, cross_zh_core) if p
                    )
                )
                if norm_probes and len(candidates) < MAX_SEARCH_CANDIDATES:
                    ph = ", ".join("?" for _ in norm_probes)
                    rows = conn.execute(
                        f"SELECT e.payload FROM entities e WHERE e.normalized_name IN ({ph}){extra_sql} LIMIT ?",
                        [*norm_probes, *extra_params, MAX_SEARCH_CANDIDATES - len(candidates)],
                    ).fetchall()
                    _collect(rows)

                if norm_probes and len(candidates) < MAX_SEARCH_CANDIDATES:
                    ph = ", ".join("?" for _ in norm_probes)
                    rows = conn.execute(
                        f"""
                        SELECT DISTINCT e.payload
                        FROM entities e
                        JOIN entity_aliases a ON e.entity_id = a.entity_id
                        WHERE a.normalized_alias IN ({ph}){extra_sql}
                        LIMIT ?
                        """,
                        [*norm_probes, *extra_params, MAX_SEARCH_CANDIDATES - len(candidates)],
                    ).fetchall()
                    _collect(rows)

                # --- Pass 2: bounded prefix + contains fallback ---
                # Keep pagination total & candidate set deterministic across pages:
                # do not vary Pass 2 execution based on offset.
                need_pass2 = len(candidates) < _PASS1_SUFFICIENT_THRESHOLD
                if need_pass2 and len(candidates) < MAX_SEARCH_CANDIDATES:
                    prefix_targets = list(
                        dict.fromkeys(p for p in (q_clean, cross_zh or "") if p)
                    )
                    if has_master_cols:
                        for pt in prefix_targets:
                            if len(candidates) >= MAX_SEARCH_CANDIDATES:
                                break
                            rows = conn.execute(
                                f"SELECT e.payload FROM entities e WHERE e.short_name LIKE ? ESCAPE '\\'{extra_sql} LIMIT ?",
                                [f"{_escape_like(pt)}%", *extra_params, MAX_SEARCH_CANDIDATES - len(candidates)],
                            ).fetchall()
                            _collect(rows)

                    for np in norm_probes:
                        if len(candidates) >= MAX_SEARCH_CANDIDATES:
                            break
                        rows = conn.execute(
                            f"SELECT e.payload FROM entities e WHERE e.normalized_name LIKE ? ESCAPE '\\'{extra_sql} LIMIT ?",
                            [f"{_escape_like(np)}%", *extra_params, MAX_SEARCH_CANDIDATES - len(candidates)],
                        ).fetchall()
                        _collect(rows)

                    for np in norm_probes:
                        if len(candidates) >= MAX_SEARCH_CANDIDATES:
                            break
                        rows = conn.execute(
                            f"""
                            SELECT DISTINCT e.payload
                            FROM entities e
                            JOIN entity_aliases a ON e.entity_id = a.entity_id
                            WHERE a.normalized_alias LIKE ? ESCAPE '\\'{extra_sql}
                            LIMIT ?
                            """,
                            [f"{_escape_like(np)}%", *extra_params, MAX_SEARCH_CANDIDATES - len(candidates)],
                        ).fetchall()
                        _collect(rows)

                    if len(candidates) < MAX_SEARCH_CANDIDATES:
                        remaining = min(100, MAX_SEARCH_CANDIDATES - len(candidates))
                        contains_targets = list(
                            dict.fromkeys(p for p in (q_clean, cross_zh or "") if p)
                        )
                        for ct in contains_targets:
                            if remaining <= 0:
                                break
                            escaped_ct = _escape_like(ct)
                            if has_master_cols:
                                rows = conn.execute(
                                    f"""
                                    SELECT e.payload FROM entities e
                                    WHERE (e.short_name LIKE ? ESCAPE '\\' OR e.canonical_name LIKE ? ESCAPE '\\'){extra_sql}
                                    LIMIT ?
                                    """,
                                    [f"%{escaped_ct}%", f"%{escaped_ct}%", *extra_params, remaining],
                                ).fetchall()
                            else:
                                rows = conn.execute(
                                    f"""
                                    SELECT e.payload FROM entities e
                                    WHERE e.canonical_name LIKE ? ESCAPE '\\'{extra_sql}
                                    LIMIT ?
                                    """,
                                    [f"%{escaped_ct}%", *extra_params, remaining],
                                ).fetchall()
                            _collect(rows)
                            remaining = min(100, MAX_SEARCH_CANDIDATES - len(candidates))
        except sqlite3.Error as exc:
            logger.error("SQLite error searching entities for %r: %s", query, exc)
            raise StorageUnavailableError() from exc

        # Score and deterministically sort candidates
        ident_match_values = {
            v.lower()
            for v in (q_clean, *candidate_secids, *formatted_tickers)
            if v
        }
        # Detect whether the query itself looks like a subsidiary/region query
        query_has_sub_signal = has_subsidiary_or_region_signal(q_clean)

        scored_items: list[EntitySearchItem] = []
        for ent in candidates.values():
            reason = self._classify_match_reason(
                ent,
                q_clean=q_clean,
                q_lower=q_lower,
                q_norm=q_norm,
                q_core=q_core,
                candidate_secid_set=candidate_secid_set,
                ident_match_values=ident_match_values,
                cross_zh=cross_zh,
                cross_zh_norm=cross_zh_norm,
                cross_zh_core=cross_zh_core,
            )
            display_name = ent.short_name or ent.canonical_name
            market, symbol = parse_secid_parts(ent.secid)
            is_listed = ent.secid is not None
            ku_count = len(ent.source_ku_ids)

            score = _MATCH_BASE_SCORES[reason]
            if is_listed:
                score += 25.0
                if market in (0, 1):
                    score += 3.0
            if entity_type is None:
                if ent.entity_type == "Company":
                    score += 5.0
                elif ent.entity_type == "Organization":
                    score += 2.0
            score += min(12.0, 3.0 * math.log1p(ku_count))

            if not query_has_sub_signal and not is_listed:
                sub_probe_core = cross_zh_norm or q_norm or q_clean
                if sub_probe_core and is_subsidiary_or_branch_name(
                    ent.canonical_name,
                    sub_probe_core,
                    entity_type=ent.entity_type,
                ):
                    score -= 20.0

            score -= min(10.0, 0.4 * max(0, len(display_name) - len(q_clean)))
            score = round(score, 2)

            scored_items.append(
                EntitySearchItem(
                    entity_id=ent.entity_id,
                    canonical_name=ent.canonical_name,
                    short_name=ent.short_name,
                    display_name=display_name,
                    secid=ent.secid,
                    symbol=symbol,
                    market=market,
                    entity_type=ent.entity_type,
                    aliases=list(ent.aliases),
                    identifiers=dict(ent.identifiers),
                    is_listed=is_listed,
                    ku_count=ku_count,
                    match_reason=reason,
                    score=score,
                )
            )

        scored_items.sort(
            key=lambda item: (
                -item.score,
                0 if item.is_listed else 1,
                -item.ku_count,
                len(item.display_name),
                item.entity_id,
            )
        )

        total = len(scored_items)
        page = scored_items[offset : offset + limit]
        has_more = (offset + len(page)) < total
        return page, total, has_more

    @staticmethod
    def _classify_match_reason(
        ent: Entity,
        *,
        q_clean: str,
        q_lower: str,
        q_norm: str,
        q_core: str,
        candidate_secid_set: set[str],
        ident_match_values: set[str],
        cross_zh: str | None,
        cross_zh_norm: str,
        cross_zh_core: str,
    ) -> EntityMatchReason:
        if ent.secid and ent.secid in candidate_secid_set:
            return "secid_exact"

        for key, val in ent.identifiers.items():
            if key in _SEARCH_IDENTIFIER_KEYS and val and val.strip().lower() in ident_match_values:
                return "identifier_exact"

        if ent.short_name:
            sn_clean = clean_stock_short_name(ent.short_name).lower()
            sn_core = extract_stock_core_name(ent.short_name)
            if sn_clean == q_lower or (q_norm and sn_core == q_norm) or (q_core and sn_core == q_core):
                return "short_name_exact"

        cn_clean = clean_stock_short_name(ent.canonical_name).lower()
        cn_norm = normalize_entity_name(ent.canonical_name)
        if cn_clean == q_lower or (q_norm and cn_norm == q_norm):
            return "canonical_exact"

        if cross_zh:
            cz_lower = cross_zh.lower()
            if ent.short_name:
                sn_clean = clean_stock_short_name(ent.short_name).lower()
                sn_core = extract_stock_core_name(ent.short_name)
                if sn_clean == cz_lower or (cross_zh_norm and sn_core == cross_zh_norm) or (cross_zh_core and sn_core == cross_zh_core):
                    return "cross_lingual_exact"
            if cn_clean == cz_lower or (cross_zh_norm and cn_norm == cross_zh_norm):
                return "cross_lingual_exact"

        for alias in ent.aliases:
            al_clean = clean_stock_short_name(alias).lower()
            al_norm = normalize_entity_name(alias)
            if (
                al_clean == q_lower
                or (q_norm and al_norm == q_norm)
                or (cross_zh_norm and al_norm == cross_zh_norm)
            ):
                return "alias_exact"

        # Prefix check
        prefix_probes = [p for p in (q_lower, q_norm, cross_zh_norm) if p]
        for probe in prefix_probes:
            if ent.short_name and clean_stock_short_name(ent.short_name).lower().startswith(probe):
                return "prefix_match"
            if cn_clean.startswith(probe) or cn_norm.startswith(probe):
                return "prefix_match"
            for alias in ent.aliases:
                if clean_stock_short_name(alias).lower().startswith(probe) or normalize_entity_name(alias).startswith(probe):
                    return "prefix_match"

        return "contains_match"
