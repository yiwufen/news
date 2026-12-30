"""Unit tests for SQLite sync schema/repository and Neo4j direct-edge repository."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from neo4j.exceptions import ServiceUnavailable

from src.entities import Entity, EntityRepository
from src.knowledge_base import (
    EntityRef,
    EvidenceSpan,
    KnowledgeUnit,
    KnowledgeUnitRepository,
    SourceRef,
    TimeRef,
)
from src.sync_api.cursor import SyncCursor, decode_sync_cursor, encode_sync_cursor
from src.sync_api.errors import GraphUnavailableError, SyncAPIError
from src.sync_api.repository import SyncEventRepository, SyncRelationRepository


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_entity(entity_id: str, name: str, entity_type: str = "Company") -> Entity:
    now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    return Entity(
        entity_id=entity_id,
        entity_type=entity_type,  # type: ignore[arg-type]
        canonical_name=name,
        aliases=[],
        identifiers={},
        source_ku_ids=[],
        created_at=now,
        updated_at=now,
    )


def _make_ku(
    ku_id: str,
    *,
    entity_ids: list[str],
    unit_type: str = "financial_performance",
    status: str = "active",
    published_at: datetime | None = None,
) -> KnowledgeUnit:
    pub = published_at or datetime(2026, 6, 10, 8, 0, tzinfo=UTC)
    return KnowledgeUnit(
        ku_id=ku_id,
        unit_kind="event",
        unit_type=unit_type,
        summary=f"Summary for {ku_id}",
        entities=[
            EntityRef(entity_id=eid, mention=f"M-{eid}", entity_type="Company")
            for eid in entity_ids
        ],
        source=SourceRef(doc_id=f"doc_{ku_id}", source_name="test-source"),
        evidence=[EvidenceSpan(text=f"Evidence text for {ku_id}")],
        time=TimeRef(event_time=pub, published_at=pub, extracted_at=pub),
        confidence=0.9,
        status=status,  # type: ignore[arg-type]
    )


def _create_legacy_db(db_path: Path) -> None:
    """Create a pre-Issue-30 SQLite DB lacking ingested_at and ku_entity_map."""
    ku = _make_ku("ku_legacy_1", entity_ids=["ent_a"])
    with sqlite3.connect(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE knowledge_units (
                ku_id TEXT PRIMARY KEY,
                doc_id TEXT NOT NULL,
                unit_kind TEXT NOT NULL,
                unit_type TEXT NOT NULL,
                summary TEXT NOT NULL,
                primary_mentions TEXT NOT NULL,
                entity_ids TEXT NOT NULL DEFAULT '[]',
                event_time TEXT,
                published_at TEXT NOT NULL,
                cluster_id TEXT,
                conflict_status TEXT NOT NULL,
                status TEXT NOT NULL,
                payload TEXT NOT NULL,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "CREATE INDEX idx_knowledge_units_doc_id ON knowledge_units(doc_id)"
        )
        conn.execute(
            "CREATE INDEX idx_knowledge_units_cluster_id ON knowledge_units(cluster_id)"
        )
        conn.execute(
            "CREATE INDEX idx_knowledge_units_unit_type ON knowledge_units(unit_type)"
        )
        conn.execute(
            """
            CREATE VIRTUAL TABLE knowledge_units_fts USING fts5(
                ku_id UNINDEXED, summary, unit_type, source_name,
                evidence_text, entity_mentions, entity_names, tags
            )
            """
        )
        conn.execute(
            """
            INSERT INTO knowledge_units (
                ku_id, doc_id, unit_kind, unit_type, summary, primary_mentions, entity_ids,
                event_time, published_at, cluster_id, conflict_status, status, payload, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ku.ku_id,
                ku.source.doc_id,
                ku.unit_kind,
                ku.unit_type,
                ku.summary,
                json.dumps(["M-ent_a"]),
                json.dumps(["ent_a"]),
                ku.time.event_time.isoformat() if ku.time.event_time else None,
                ku.time.published_at.isoformat(),
                None,
                ku.conflict_status,
                ku.status,
                json.dumps(ku.model_dump(mode="json")),
                "2026-06-18 06:39:38",
            ),
        )
        conn.execute(
            """
            INSERT INTO knowledge_units_fts (
                ku_id, summary, unit_type, source_name, evidence_text,
                entity_mentions, entity_names, tags
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ku.ku_id, ku.summary, ku.unit_type, "test", "ev", "M-ent_a", "M-ent_a", ""),
        )
        conn.commit()


def test_legacy_db_readonly_init_preserves_sha256(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    _create_legacy_db(db_path)
    before_hash = _sha256(db_path)

    repo = KnowledgeUnitRepository(str(db_path))
    assert repo._sync_schema_ready is False
    assert _sha256(db_path) == before_hash

    # Explicit ensure_sync_schema migrates and backfills idempotently
    stats1 = repo.ensure_sync_schema()
    assert stats1["ingested_at_backfilled"] == 1
    assert stats1["entity_map_inserted"] == 1
    assert repo._sync_schema_ready is True

    with sqlite3.connect(db_path) as conn:
        ingested = conn.execute(
            "SELECT ingested_at FROM knowledge_units WHERE ku_id = 'ku_legacy_1'"
        ).fetchone()[0]
        assert ingested == "2026-06-18T06:39:38.000000Z"
        mapped = conn.execute(
            "SELECT entity_id, ku_id, ingested_at FROM ku_entity_map"
        ).fetchall()
        assert mapped == [("ent_a", "ku_legacy_1", "2026-06-18T06:39:38.000000Z")]

    # Second call is a no-op
    stats2 = repo.ensure_sync_schema()
    assert stats2 == {"ingested_at_backfilled": 0, "entity_map_inserted": 0}


def test_ensure_sync_schema_normalizes_existing_non_canonical_ingested_at(tmp_path: Path) -> None:
    """Existing non-27-char ingested_at is normalized in place rather than overwritten by updated_at."""
    db_path = tmp_path / "non_canonical.db"
    repo = KnowledgeUnitRepository(str(db_path))
    ku = _make_ku("ku_nc_1", entity_ids=["ent_a"])
    repo.save_batch([ku], ingested_at=datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC))

    # Simulate a legacy row with a non-canonical Z timestamp distinct from updated_at
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            UPDATE knowledge_units
            SET ingested_at = '2026-05-01T08:15:30Z',
                updated_at = '2026-06-20 12:00:00'
            WHERE ku_id = 'ku_nc_1'
            """
        )
        conn.commit()

    stats = repo.ensure_sync_schema()
    assert stats["ingested_at_backfilled"] == 1
    assert stats["entity_map_inserted"] == 1

    with sqlite3.connect(db_path) as conn:
        ingested = conn.execute(
            "SELECT ingested_at FROM knowledge_units WHERE ku_id = 'ku_nc_1'"
        ).fetchone()[0]
        assert ingested == "2026-05-01T08:15:30.000000Z"
        mapped = conn.execute(
            "SELECT entity_id, ku_id, ingested_at FROM ku_entity_map WHERE ku_id = 'ku_nc_1'"
        ).fetchall()
        assert mapped == [("ent_a", "ku_nc_1", "2026-05-01T08:15:30.000000Z")]


def test_save_batch_preserves_ingested_at_and_updates_entity_map_on_merge(tmp_path: Path) -> None:
    db_path = tmp_path / "news.db"
    ku_repo = KnowledgeUnitRepository(str(db_path))
    t1 = datetime(2026, 6, 1, 10, 0, 0, tzinfo=UTC)
    t2 = datetime(2026, 6, 2, 10, 0, 0, tzinfo=UTC)

    ku_v1 = _make_ku("ku_1", entity_ids=["ent_old"])
    ku_repo.save_batch([ku_v1], ingested_at=t1)

    # Simulate entity merge updating the same ku_id to ent_new at a later time
    ku_v2 = _make_ku("ku_1", entity_ids=["ent_new"])
    ku_repo.save_batch([ku_v2], ingested_at=t2)

    with sqlite3.connect(db_path) as conn:
        ingested = conn.execute(
            "SELECT ingested_at FROM knowledge_units WHERE ku_id = 'ku_1'"
        ).fetchone()[0]
        assert ingested == "2026-06-01T10:00:00.000000Z"
        rows = conn.execute(
            "SELECT entity_id, ku_id, ingested_at FROM ku_entity_map"
        ).fetchall()
        assert rows == [("ent_new", "ku_1", "2026-06-01T10:00:00.000000Z")]


def test_same_timestamp_tie_break_and_concurrent_append(tmp_path: Path) -> None:
    db_path = tmp_path / "news.db"
    entity_repo = EntityRepository(str(db_path))
    entity_repo.save_batch([_make_entity("ent_a", "宁德时代")])
    ku_repo = KnowledgeUnitRepository(str(db_path))

    same_ts = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    kus = [_make_ku(f"ku_{i:02d}", entity_ids=["ent_a"]) for i in range(5)]
    ku_repo.save_batch(kus, ingested_at=same_ts)

    sync_repo = SyncEventRepository(str(db_path), ku_repo=ku_repo, entity_repo=entity_repo)

    collected: list[str] = []
    cursor: SyncCursor | None = None
    pages = 0
    while True:
        _, items, has_more = sync_repo.get_entity_events("ent_a", cursor=cursor, limit=2)
        pages += 1
        collected.extend(item.ku_id for item in items)
        if pages == 1:
            # Concurrently append a newer KU while paginating
            newer_ts = same_ts + timedelta(seconds=10)
            ku_repo.save_batch([_make_ku("ku_99", entity_ids=["ent_a"])], ingested_at=newer_ts)
        if not has_more:
            break
        last = items[-1]
        cursor = decode_sync_cursor(encode_sync_cursor(last.ingested_at, last.ku_id))

    assert collected == ["ku_00", "ku_01", "ku_02", "ku_03", "ku_04", "ku_99"]
    assert len(collected) == len(set(collected))


def test_150_events_initial_sync_in_two_requests_then_empty_incremental(tmp_path: Path) -> None:
    db_path = tmp_path / "news.db"
    entity_repo = EntityRepository(str(db_path))
    entity_repo.save_batch([_make_entity("ent_a", "宁德时代")])
    ku_repo = KnowledgeUnitRepository(str(db_path))

    base_ts = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    for i in range(150):
        ku_repo.save_batch(
            [_make_ku(f"ku_{i:04d}", entity_ids=["ent_a"])],
            ingested_at=base_ts + timedelta(seconds=i),
        )

    sync_repo = SyncEventRepository(str(db_path), ku_repo=ku_repo, entity_repo=entity_repo)

    _, page1, has_more1 = sync_repo.get_entity_events("ent_a", limit=100)
    assert len(page1) == 100
    assert has_more1 is True
    c1 = decode_sync_cursor(encode_sync_cursor(page1[-1].ingested_at, page1[-1].ku_id))

    _, page2, has_more2 = sync_repo.get_entity_events("ent_a", cursor=c1, limit=100)
    assert len(page2) == 50
    assert has_more2 is False
    c2 = decode_sync_cursor(encode_sync_cursor(page2[-1].ingested_at, page2[-1].ku_id))

    _, page3, has_more3 = sync_repo.get_entity_events("ent_a", cursor=c2, limit=100)
    assert page3 == []
    assert has_more3 is False

    all_ids = [item.ku_id for item in page1 + page2]
    assert all_ids == [f"ku_{i:04d}" for i in range(150)]


def test_events_feed_dedupes_multi_entity_and_reports_unknown_ids(tmp_path: Path) -> None:
    db_path = tmp_path / "news.db"
    entity_repo = EntityRepository(str(db_path))
    entity_repo.save_batch([
        _make_entity("ent_a", "宁德时代"),
        _make_entity("ent_b", "比亚迪"),
    ])
    ku_repo = KnowledgeUnitRepository(str(db_path))
    t0 = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC)
    ku_repo.save_batch(
        [_make_ku("ku_shared", entity_ids=["ent_a", "ent_b"], unit_type="strategic_cooperation")],
        ingested_at=t0,
    )
    ku_repo.save_batch(
        [_make_ku("ku_superseded", entity_ids=["ent_a"], status="superseded")],
        ingested_at=t0 + timedelta(seconds=1),
    )

    sync_repo = SyncEventRepository(str(db_path), ku_repo=ku_repo, entity_repo=entity_repo)

    items, has_more, unknown = sync_repo.get_events_feed(
        entity_ids=["ent_a", "ent_b", "ent_missing"],
        include_superseded=False,
    )
    assert [it.ku_id for it in items] == ["ku_shared"]
    assert has_more is False
    assert unknown == ["ent_missing"]

    # include_superseded=True includes superseded rows
    items_all, _, _ = sync_repo.get_events_feed(
        entity_ids=["ent_a"],
        include_superseded=True,
    )
    assert [it.ku_id for it in items_all] == ["ku_shared", "ku_superseded"]

    # Global feed (entity_ids=None)
    global_items, _, global_unknown = sync_repo.get_events_feed(include_superseded=False)
    assert [it.ku_id for it in global_items] == ["ku_shared"]
    assert global_unknown == []


class _FakeNeo4jSession:
    def __init__(self, responses: list[Any]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def run(self, query: str, **params: Any) -> Any:
        self.calls.append((query, params))
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class _FakeNeo4jConnection:
    def __init__(self, session: _FakeNeo4jSession) -> None:
        self._session = session

    @contextmanager
    def session(self):
        yield self._session


def test_sync_relations_all_types_dedupe_direction_and_guardrails(tmp_path: Path) -> None:
    db_path = tmp_path / "news.db"
    entity_repo = EntityRepository(str(db_path))
    entity_repo.save_batch([_make_entity("ent_a", "宁德时代")])

    records = [
        {
            "relation_type": "OWNERSHIP",
            "subtype": "股权控制",
            "source_entity_id": "ent_a",
            "target_entity_id": "ent_b",
            "direction": "outgoing",
            "counterpart_entity_id": "ent_b",
            "counterpart_name": "子公司B",
            "counterpart_entity_type": "Company",
            "counterpart_primary_identifier": "300001",
            "first_seen": "2026-01-01T00:00:00Z",
            "last_seen": "2026-06-01T00:00:00Z",
            "source_ku_ids": ["ku_1", "ku_2", "ku_1"],  # duplicate ku_1
            "confidence": 0.92,
        },
        {
            "relation_type": "COMMERCIAL",
            "subtype": "供应",
            "source_entity_id": "ent_b",
            "target_entity_id": "ent_a",
            "direction": "incoming",
            "counterpart_entity_id": "ent_b",
            "counterpart_name": "子公司B",
            "counterpart_entity_type": "Company",
            "counterpart_primary_identifier": None,
            "first_seen": None,
            "last_seen": "2026-05-01T00:00:00Z",
            "source_ku_ids": None,
            "confidence": None,
        },
    ]
    fake_session = _FakeNeo4jSession([records])
    rel_repo = SyncRelationRepository(
        str(db_path),
        entity_repo=entity_repo,
        connection=_FakeNeo4jConnection(fake_session),
    )

    entity, relations, has_more = rel_repo.get_entity_relations(
        "ent_a", direction="both", limit=10
    )
    assert entity.entity_id == "ent_a"
    assert has_more is False
    assert len(relations) == 2

    # Check Cypher self-loop and DISTINCT protection
    cypher, params = fake_session.calls[0]
    assert "other.id <> e.id" in cypher
    assert "WITH DISTINCT r" in cypher
    assert params["entity_id"] == "ent_a"
    assert params["limit_plus_one"] == 11

    # Check deduped source_ku_ids & bidirectional preservation
    r0, r1 = relations
    assert r0.relation_type == "OWNERSHIP"
    assert r0.direction == "outgoing"
    assert r0.source_ku_ids == ["ku_1", "ku_2"]
    assert r0.evidence_count == 2
    assert r0.counterpart.canonical_name == "子公司B"

    assert r1.relation_type == "COMMERCIAL"
    assert r1.direction == "incoming"
    assert r1.source_ku_ids == []
    assert r1.evidence_count == 0
    assert r1.confidence == 0.0


def test_sync_relations_404_empty_retry_and_503(tmp_path: Path) -> None:
    db_path = tmp_path / "news.db"
    entity_repo = EntityRepository(str(db_path))
    entity_repo.save_batch([_make_entity("ent_a", "宁德时代")])

    # 404 when entity not in SQLite
    empty_session = _FakeNeo4jSession([])
    rel_repo = SyncRelationRepository(
        str(db_path),
        entity_repo=entity_repo,
        connection=_FakeNeo4jConnection(empty_session),
    )
    with pytest.raises(SyncAPIError) as exc_404:
        rel_repo.get_entity_relations("ent_missing")
    assert exc_404.value.status_code == 404
    assert exc_404.value.code == "ENTITY_NOT_FOUND"

    # Transient failure retries once and succeeds with empty list
    retry_session = _FakeNeo4jSession([ServiceUnavailable("blip"), []])
    rel_repo_retry = SyncRelationRepository(
        str(db_path),
        entity_repo=entity_repo,
        connection=_FakeNeo4jConnection(retry_session),
    )
    _, rels, has_more = rel_repo_retry.get_entity_relations("ent_a", direction="outgoing")
    assert rels == []
    assert has_more is False
    assert len(retry_session.calls) == 2

    # Persistent failure raises 503 GRAPH_UNAVAILABLE (retryable=True)
    fail_session = _FakeNeo4jSession(
        [ServiceUnavailable("down1"), ServiceUnavailable("down2")]
    )
    rel_repo_fail = SyncRelationRepository(
        str(db_path),
        entity_repo=entity_repo,
        connection=_FakeNeo4jConnection(fail_session),
    )
    with pytest.raises(GraphUnavailableError) as exc_503:
        rel_repo_fail.get_entity_relations("ent_a", direction="incoming")
    assert exc_503.value.status_code == 503
    assert exc_503.value.code == "GRAPH_UNAVAILABLE"
    assert exc_503.value.retryable is True
