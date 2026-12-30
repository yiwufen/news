"""End-to-end ASGI integration & resilience tests for /api/sync/v1/* mounted on FastMCP."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from neo4j.exceptions import ServiceUnavailable

from src.admin.mcp_logger import MCPCallLogger
from src.admin.mcp_middleware import MCPCallTrackingMiddleware
from src.entities import Entity, EntityRepository
from src.knowledge_base import (
    EntityRef,
    EvidenceSpan,
    KnowledgeUnit,
    KnowledgeUnitRepository,
    SourceRef,
    TimeRef,
)
from src.mcp_resilience import (
    BulkheadPool,
    CorpusEpochReader,
    LaneConfig,
    MultiKeyAuthConfig,
    TenantKeySpec,
    TokenBucketRateLimiter,
)
from src.mcp_server import (
    MCPApiKeyMiddleware,
    MCPRateLimitMiddleware,
    create_server,
)
from src.sync_api import create_sync_app
from src.sync_api.repository import SyncEventRepository, SyncRelationRepository


class _FakeSession:
    def __init__(self, records: list[dict[str, Any]] | None = None, error: Exception | None = None) -> None:
        self._records = records or []
        self._error = error

    def run(self, query: str, **params: Any) -> list[dict[str, Any]]:
        if self._error is not None:
            raise self._error
        return list(self._records)


class _FakeConnection:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    @contextmanager
    def session(self):
        yield self._session


def _seed_db(db_path: Path) -> None:
    now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    entity_repo = EntityRepository(str(db_path))
    entity_repo.save_batch([
        Entity(
            entity_id="ent_catl",
            entity_type="Company",
            canonical_name="宁德时代",
            aliases=["CATL"],
            identifiers={"ticker": "300750"},
            source_ku_ids=["ku_1"],
            created_at=now,
            updated_at=now,
        ),
        Entity(
            entity_id="ent_byd",
            entity_type="Company",
            canonical_name="比亚迪",
            aliases=["BYD"],
            identifiers={"ticker": "002594"},
            source_ku_ids=["ku_2"],
            created_at=now,
            updated_at=now,
        ),
    ])
    ku_repo = KnowledgeUnitRepository(str(db_path))
    for idx, (ku_id, eids, utype) in enumerate([
        ("ku_1", ["ent_catl"], "shareholding_change"),
        ("ku_2", ["ent_catl", "ent_byd"], "strategic_cooperation"),
        ("ku_3", ["ent_catl"], "financial_performance"),
    ]):
        pub = now + timedelta(hours=idx)
        ku_repo.save_batch(
            [
                KnowledgeUnit(
                    ku_id=ku_id,
                    unit_kind="event",
                    unit_type=utype,
                    summary=f"Summary {ku_id}",
                    entities=[
                        EntityRef(entity_id=eid, mention=eid, entity_type="Company")
                        for eid in eids
                    ],
                    source=SourceRef(doc_id=f"doc_{ku_id}", source_name="eastmoney"),
                    evidence=[EvidenceSpan(text=f"Evidence {ku_id}")],
                    time=TimeRef(event_time=pub, published_at=pub, extracted_at=pub),
                    confidence=0.88,
                )
            ],
            ingested_at=now + timedelta(seconds=idx),
        )


def _build_mounted_app(
    tmp_path: Path,
    *,
    auth_config: MultiKeyAuthConfig | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
    bulkhead: BulkheadPool | None = None,
    graph_records: list[dict[str, Any]] | None = None,
    graph_error: Exception | None = None,
):
    db_path = tmp_path / "news.db"
    metrics_path = tmp_path / "metrics.db"
    _seed_db(db_path)

    lanes = bulkhead or BulkheadPool()
    epochs = CorpusEpochReader(str(db_path))
    call_logger = MCPCallLogger(str(metrics_path))

    server = create_server(db_path=str(db_path), bulkhead=lanes, epoch_reader=epochs)
    starlette_app = server.streamable_http_app()

    event_repo = SyncEventRepository(str(db_path))
    relation_repo = SyncRelationRepository(
        str(db_path),
        entity_repo=event_repo.entity_repo,
        connection=_FakeConnection(_FakeSession(records=graph_records, error=graph_error)),
    )
    sync_app = create_sync_app(
        db_path=str(db_path),
        bulkhead=lanes,
        epoch_reader=epochs,
        call_logger=call_logger,
        event_repo=event_repo,
        relation_repo=relation_repo,
    )
    starlette_app.mount("/api/sync/v1", sync_app)

    starlette_app.add_middleware(MCPCallTrackingMiddleware, logger=call_logger)
    starlette_app.add_middleware(
        MCPRateLimitMiddleware,
        limiter=rate_limiter or TokenBucketRateLimiter(),
        logger=call_logger,
    )
    starlette_app.add_middleware(
        MCPApiKeyMiddleware,
        auth_config=auth_config or MultiKeyAuthConfig(),
    )
    return starlette_app, call_logger, metrics_path


def test_sync_and_mcp_coexist_with_auth_and_metrics(tmp_path: Path) -> None:
    auth = MultiKeyAuthConfig(
        tenants=[
            TenantKeySpec(caller_id="fin-trace-sync", api_key="secret-sync"),
            TenantKeySpec(caller_id="fin-trace-chat", api_key="secret-chat"),
        ]
    )
    app, call_logger, metrics_path = _build_mounted_app(
        tmp_path,
        auth_config=auth,
        graph_records=[
            {
                "relation_type": "COMMERCIAL",
                "subtype": "合作",
                "source_entity_id": "ent_catl",
                "target_entity_id": "ent_byd",
                "direction": "outgoing",
                "counterpart_entity_id": "ent_byd",
                "counterpart_name": "比亚迪",
                "counterpart_entity_type": "Company",
                "counterpart_primary_identifier": "002594",
                "first_seen": "2026-06-01T00:00:00Z",
                "last_seen": "2026-06-01T01:00:00Z",
                "source_ku_ids": ["ku_2", "ku_2"],
                "confidence": 0.9,
            }
        ],
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Missing token -> 401 (conforms to SyncErrorResponse)
            r_unauth = await client.get("/api/sync/v1/entities/ent_catl/events")
            assert r_unauth.status_code == 401
            unauth_body = r_unauth.json()
            assert unauth_body["detail"] == "Unauthorized"
            assert unauth_body["code"] == "UNAUTHORIZED"
            assert unauth_body["retryable"] is False

            # 2. Valid token + spoofed X-Caller-Id ignored -> 200
            headers = {
                "Authorization": "Bearer secret-sync",
                "X-Caller-Id": "spoofed-attacker",
            }
            r_ev = await client.get(
                "/api/sync/v1/entities/ent_catl/events",
                params={"limit": 2, "event_types": "减持,strategic_cooperation"},
                headers=headers,
            )
            assert r_ev.status_code == 200
            assert r_ev.headers.get("cache-control") == "no-store"
            body = r_ev.json()
            assert body["entity"]["entity_id"] == "ent_catl"
            assert [it["ku_id"] for it in body["items"]] == ["ku_1", "ku_2"]
            assert body["has_more"] is False
            assert body["next_cursor"] is None
            assert body["sync_cursor"] is not None

            # 3. Feed endpoint
            r_feed = await client.get(
                "/api/sync/v1/events/feed",
                params={"entity_ids": "ent_catl,ent_byd,ent_ghost"},
                headers=headers,
            )
            assert r_feed.status_code == 200
            feed_body = r_feed.json()
            assert [it["ku_id"] for it in feed_body["items"]] == ["ku_1", "ku_2", "ku_3"]
            assert feed_body["unknown_entity_ids"] == ["ent_ghost"]

            # 3b. Explicit empty entity_ids does NOT fall back to global feed
            for empty_param in ("", ",,,", " , "):
                r_empty = await client.get(
                    "/api/sync/v1/events/feed",
                    params={"entity_ids": empty_param},
                    headers=headers,
                )
                assert r_empty.status_code == 200
                empty_body = r_empty.json()
                assert empty_body["items"] == []
                assert empty_body["count"] == 0
                assert empty_body["has_more"] is False
                assert empty_body["next_cursor"] is None
                assert empty_body["unknown_entity_ids"] == []

            # 4. Relations endpoint
            r_rel = await client.get(
                "/api/sync/v1/entities/ent_catl/relations",
                params={"relation_types": "commercial"},
                headers=headers,
            )
            assert r_rel.status_code == 200
            rel_body = r_rel.json()
            assert rel_body["count"] == 1
            assert rel_body["relations"][0]["source_ku_ids"] == ["ku_2"]
            assert rel_body["relations"][0]["evidence_count"] == 1

    asyncio.run(_run())
    call_logger.stop()

    with sqlite3.connect(metrics_path) as conn:
        rows = conn.execute(
            "SELECT tool_name, caller_id, success FROM mcp_call_log ORDER BY id ASC"
        ).fetchall()
    assert rows == [
        ("sync:entity_events", "fin-trace-sync", 1),
        ("sync:events_feed", "fin-trace-sync", 1),
        ("sync:events_feed", "fin-trace-sync", 1),
        ("sync:events_feed", "fin-trace-sync", 1),
        ("sync:events_feed", "fin-trace-sync", 1),
        ("sync:entity_relations", "fin-trace-sync", 1),
    ]


def test_sync_error_branches_400_404_422_503(tmp_path: Path) -> None:
    app, call_logger, _ = _build_mounted_app(
        tmp_path,
        graph_error=ServiceUnavailable("neo4j down"),
    )

    async def _run() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 400 INVALID_CURSOR
            r = await client.get(
                "/api/sync/v1/entities/ent_catl/events", params={"cursor": "bad!!!"}
            )
            assert r.status_code == 400
            assert r.json()["code"] == "INVALID_CURSOR"
            assert r.json()["retryable"] is False

            # 400 INVALID_TIME_RANGE (since > until)
            r = await client.get(
                "/api/sync/v1/entities/ent_catl/events",
                params={"since": "2026-06-20", "until": "2026-06-01"},
            )
            assert r.status_code == 400
            assert r.json()["code"] == "INVALID_TIME_RANGE"

            # 400 INVALID_EVENT_TYPE
            r = await client.get(
                "/api/sync/v1/entities/ent_catl/events",
                params={"event_types": "not_a_real_type"},
            )
            assert r.status_code == 400
            assert r.json()["code"] == "INVALID_EVENT_TYPE"

            # 400 TOO_MANY_ENTITIES
            many_ids = ",".join(f"ent_{i}" for i in range(101))
            r = await client.get("/api/sync/v1/events/feed", params={"entity_ids": many_ids})
            assert r.status_code == 400
            assert r.json()["code"] == "TOO_MANY_ENTITIES"

            # 400 INVALID_RELATION_TYPE
            r = await client.get(
                "/api/sync/v1/entities/ent_catl/relations",
                params={"relation_types": "BOGUS"},
            )
            assert r.status_code == 400
            assert r.json()["code"] == "INVALID_RELATION_TYPE"

            # 404 ENTITY_NOT_FOUND
            r = await client.get("/api/sync/v1/entities/ent_nonexistent/events")
            assert r.status_code == 404
            assert r.json()["code"] == "ENTITY_NOT_FOUND"

            # 422 VALIDATION_ERROR (unified SyncErrorResponse)
            r = await client.get(
                "/api/sync/v1/entities/ent_catl/events", params={"limit": 999}
            )
            assert r.status_code == 422
            assert r.json()["code"] == "VALIDATION_ERROR"
            assert r.json()["retryable"] is False

            # 503 GRAPH_UNAVAILABLE
            r = await client.get("/api/sync/v1/entities/ent_catl/relations")
            assert r.status_code == 503
            assert r.json()["code"] == "GRAPH_UNAVAILABLE"
            assert r.json()["retryable"] is True

    asyncio.run(_run())
    call_logger.stop()


def test_sync_rate_limit_isolation_and_lane_overload(tmp_path: Path) -> None:
    auth = MultiKeyAuthConfig(
        tenants=[
            TenantKeySpec(caller_id="sync-tenant", api_key="k-sync", rps=1.0, burst=1.0),
            TenantKeySpec(caller_id="chat-tenant", api_key="k-chat", rps=10.0, burst=10.0),
        ]
    )
    now_holder = [100.0]
    limiter = TokenBucketRateLimiter(clock=lambda: now_holder[0])
    app, call_logger, _ = _build_mounted_app(
        tmp_path,
        auth_config=auth,
        rate_limiter=limiter,
    )

    async def _run_rate_limit() -> None:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.get(
                "/api/sync/v1/events/feed",
                headers={"Authorization": "Bearer k-sync"},
            )
            assert r1.status_code == 200
            r2 = await client.get(
                "/api/sync/v1/events/feed",
                headers={"Authorization": "Bearer k-sync"},
            )
            assert r2.status_code == 429
            assert "retry-after" in r2.headers
            rate_body = r2.json()
            assert rate_body["code"] == "RATE_LIMITED"
            assert rate_body["retryable"] is True
            assert rate_body["caller_id"] == "sync-tenant"

            # Other tenant is unaffected
            r3 = await client.get(
                "/api/sync/v1/events/feed",
                headers={"Authorization": "Bearer k-chat"},
            )
            assert r3.status_code == 200

    asyncio.run(_run_rate_limit())
    call_logger.stop()

    # Sync lane overload returns 503 LANE_OVERLOADED with Retry-After
    tight_bulkhead = BulkheadPool(
        configs={
            "market": LaneConfig(4, 4, 1.0),
            "fast": LaneConfig(4, 4, 1.0),
            "standard": LaneConfig(4, 4, 1.0),
            "heavy": LaneConfig(2, 2, 1.0),
            "sync": LaneConfig(1, 0, 0.05),
        }
    )
    app2, call_logger2, _ = _build_mounted_app(tmp_path / "b2", bulkhead=tight_bulkhead)

    async def _run_overload() -> None:
        transport = httpx.ASGITransport(app=app2)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            async with tight_bulkhead.acquire("sync"):
                r = await client.get("/api/sync/v1/events/feed")
                assert r.status_code == 503
                assert r.json()["code"] == "LANE_OVERLOADED"
                assert r.json()["retryable"] is True
                assert r.headers.get("retry-after") == "2"

    asyncio.run(_run_overload())
    call_logger2.stop()
