"""SQLite event-stream and Neo4j direct-edge repositories for the sync plane."""

from __future__ import annotations

import json
import logging
import sqlite3
import time
from typing import Any, Iterable, Literal, Sequence, cast

from src.admin.observability import mark_degraded
from src.entities import Entity, EntityRepository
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
