"""End-to-end ASGI tests for GET /api/sync/v1/entities/search."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from src.entities import Entity, EntityRepository, normalize_entity_name
from src.mcp_resilience import (
    BulkheadPool,
    CorpusEpochReader,
    LaneConfig,
    MultiKeyAuthConfig,
    TenantKeySpec,
    TokenBucketRateLimiter,
)
from src.mcp_server import MCPApiKeyMiddleware, MCPRateLimitMiddleware, create_server
from src.sync_api import create_sync_app
from src.sync_api.repository import SyncEntitySearchRepository


def _seed_entities(db_path: Path) -> None:
    now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
    repo = EntityRepository(str(db_path))
    repo.save_batch(
        [
            Entity(
                entity_id="ent_boe_a",
                entity_type="Company",
                canonical_name="京东方科技集团股份有限公司",
                short_name="京东方A",
                secid="0.000725",
                aliases=["京东方", "京东方A", "BOE"],
                identifiers={"secid": "0.000725", "ticker": "000725.SZ"},
                source_ku_ids=["ku_1", "ku_2", "ku_3"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_boe_hk",
                entity_type="Company",
                canonical_name="京东方精电",
                short_name="京东方精电",
                secid="116.00710",
                aliases=["京东方精电"],
                identifiers={"secid": "116.00710", "ticker": "00710.HK"},
                source_ku_ids=["ku_4"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_boe_sub",
                entity_type="Company",
                canonical_name="合肥京东方光电科技有限公司",
                short_name=None,
                secid=None,
                aliases=["合肥京东方光电科技有限公司"],
                identifiers={},
                source_ku_ids=["ku_5", "ku_6", "ku_7", "ku_8", "ku_9"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_tesla",
                entity_type="Company",
                canonical_name="特斯拉",
                short_name="特斯拉",
                secid=None,
                aliases=["特斯拉", "Tesla", "TSLA"],
                identifiers={"ticker": "TSLA"},
                source_ku_ids=["ku_10", "ku_11"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_tesla_sub",
                entity_type="Company",
                canonical_name="特斯拉汽车销售服务（雄安）有限公司",
                short_name=None,
                secid=None,
                aliases=["特斯拉汽车销售服务（雄安）有限公司"],
                identifiers={},
                source_ku_ids=["ku_12", "ku_13", "ku_14"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_tencent",
                entity_type="Company",
                canonical_name="腾讯控股",
                short_name="腾讯控股",
                secid="116.00700",
                aliases=["腾讯", "Tencent"],
                identifiers={"secid": "116.00700", "ticker": "00700.HK"},
                source_ku_ids=["ku_15", "ku_16"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_person",
                entity_type="Person",
                canonical_name="王传福",
                short_name=None,
                secid=None,
                aliases=["王传福"],
                identifiers={},
                source_ku_ids=["ku_17"],
                created_at=now,
                updated_at=now,
            ),
        ]
    )


def _build_app(
    db_path: Path,
    *,
    bulkhead: BulkheadPool | None = None,
    api_key: str | None = None,
    rate_limiter: TokenBucketRateLimiter | None = None,
    ensure_schema: bool = True,
) -> Any:
    sync_app = create_sync_app(
        db_path=str(db_path),
        bulkhead=bulkhead,
        epoch_reader=CorpusEpochReader(str(db_path)),
        ensure_schema=ensure_schema,
    )
    if api_key is None and rate_limiter is None:
        return sync_app

    server = create_server()
    app = server.streamable_http_app()
    app.mount("/api/sync/v1", sync_app)
    if rate_limiter is not None:
        app.add_middleware(MCPRateLimitMiddleware, limiter=rate_limiter)
    if api_key is not None:
        auth_cfg = MultiKeyAuthConfig(
            tenants=[TenantKeySpec(caller_id="fin-trace", api_key=api_key)]
        )
        app.add_middleware(MCPApiKeyMiddleware, auth_config=auth_cfg)
    return app


def _get(app: Any, path: str, headers: dict[str, str] | None = None) -> httpx.Response:
    async def _call() -> httpx.Response:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path, headers=headers or {})

    return asyncio.run(_call())


class TestEntitySearchRankingAndFilters:
    def test_boe_subsidiary_ranking(self, tmp_path: Path) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, "/entities/search?q=京东方")
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        data = resp.json()
        assert data["count"] >= 3
        ids = [item["entity_id"] for item in data["items"]]
        assert ids[0] == "ent_boe_a"
        assert ids[1] == "ent_boe_hk"
        assert ids.index("ent_boe_sub") > ids.index("ent_boe_hk")

        top = data["items"][0]
        assert top["short_name"] == "京东方A"
        assert top["display_name"] == "京东方A"
        assert top["secid"] == "0.000725"
        assert top["symbol"] == "000725"
        assert top["market"] == 0
        assert top["is_listed"] is True
        assert top["match_reason"] == "short_name_exact"

    @pytest.mark.parametrize("query", ["特斯拉", "Tesla", "TSLA"])
    def test_tesla_cross_lingual_and_ticker_ranking(self, tmp_path: Path, query: str) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, f"/entities/search?q={query}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] >= 1
        top = data["items"][0]
        assert top["entity_id"] == "ent_tesla"
        assert top["display_name"] == "特斯拉"
        assert top["short_name"] == "特斯拉"
        assert top["secid"] is None
        assert top["is_listed"] is False
        assert top["identifiers"]["ticker"] == "TSLA"

    @pytest.mark.parametrize("code_q", ["000725", "000725.SZ", "0.000725"])
    def test_code_exact_lookup(self, tmp_path: Path, code_q: str) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, f"/entities/search?q={code_q}")
        assert resp.status_code == 200
        top = resp.json()["items"][0]
        assert top["entity_id"] == "ent_boe_a"
        assert top["match_reason"] in ("secid_exact", "identifier_exact")

    @pytest.mark.parametrize("q", ["00700", "腾讯", "Tencent"])
    def test_tencent_hk_lookup(self, tmp_path: Path, q: str) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, f"/entities/search?q={q}")
        assert resp.status_code == 200
        top = resp.json()["items"][0]
        assert top["entity_id"] == "ent_tencent"
        assert top["secid"] == "116.00700"
        assert top["market"] == 116
        assert top["symbol"] == "00700"

    def test_filters_and_pagination(self, tmp_path: Path) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        # listed_only=true excludes non-listed subsidiary
        resp = _get(app, "/entities/search?q=京东方&listed_only=true")
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 2
        assert all(item["is_listed"] and item["secid"] is not None for item in data["items"])

        # entity_type filter
        resp_person = _get(app, "/entities/search?q=王传福&entity_type=Person")
        assert resp_person.status_code == 200
        assert resp_person.json()["count"] == 1
        resp_company = _get(app, "/entities/search?q=王传福&entity_type=Company")
        assert resp_company.status_code == 200
        assert resp_company.json()["count"] == 0

        # Pagination: limit + offset + has_more + total
        p1 = _get(app, "/entities/search?q=京东方&limit=2&offset=0").json()
        assert p1["total"] == 3
        assert p1["count"] == 2
        assert p1["has_more"] is True

        p2 = _get(app, "/entities/search?q=京东方&limit=2&offset=2").json()
        assert p2["total"] == 3
        assert p2["count"] == 1
        assert p2["has_more"] is False
        assert p1["items"][0]["entity_id"] != p2["items"][0]["entity_id"]


class TestEntitySearchErrorsAndResilience:
    @pytest.mark.parametrize("bad_q", ["", "   ", "a" * 101])
    def test_invalid_query_400(self, tmp_path: Path, bad_q: str) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, f"/entities/search?q={bad_q}")
        assert resp.status_code == 400
        assert resp.json()["code"] == "INVALID_QUERY"

    def test_invalid_entity_type_400(self, tmp_path: Path) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, "/entities/search?q=京东方&entity_type=Unknown")
        assert resp.status_code == 400
        assert resp.json()["code"] == "INVALID_ENTITY_TYPE"

    @pytest.mark.parametrize(
        "qs",
        [
            "q=京东方&limit=0",
            "q=京东方&limit=51",
            "q=京东方&offset=501",
            "limit=10",  # missing required q
        ],
    )
    def test_validation_error_422(self, tmp_path: Path, qs: str) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, f"/entities/search?{qs}")
        assert resp.status_code == 422
        assert resp.json()["code"] == "VALIDATION_ERROR"

    def test_auth_401_and_rate_limit_429(self, tmp_path: Path) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        limiter = TokenBucketRateLimiter(default_rps=0.01, default_burst=1)
        app = _build_app(db, api_key="secret-token", rate_limiter=limiter)

        # Missing auth -> 401
        r_unauth = _get(app, "/api/sync/v1/entities/search?q=京东方")
        assert r_unauth.status_code == 401

        # First authed request -> 200
        headers = {"Authorization": "Bearer secret-token"}
        r_ok = _get(app, "/api/sync/v1/entities/search?q=京东方", headers=headers)
        assert r_ok.status_code == 200

        # Second immediate request -> 429
        r_limited = _get(app, "/api/sync/v1/entities/search?q=京东方", headers=headers)
        assert r_limited.status_code == 429

    def test_lane_overloaded_503(self, tmp_path: Path) -> None:
        db = tmp_path / "news.db"
        _seed_entities(db)
        bulkhead = BulkheadPool(
            configs={"sync": LaneConfig(max_concurrency=1, max_queue=0, acquire_timeout=0.05)}
        )
        app = _build_app(db, bulkhead=bulkhead)

        async def _trigger_overload() -> httpx.Response:
            async with bulkhead.acquire("sync"):
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                    return await client.get("/entities/search?q=京东方")

        resp = asyncio.run(_trigger_overload())
        assert resp.status_code == 503
        assert resp.json()["code"] == "LANE_OVERLOADED"
        assert resp.headers.get("retry-after") == "2"


class TestEntitySearchCompatibilityAndPerformance:
    def test_legacy_db_without_master_columns_readonly(self, tmp_path: Path) -> None:
        """Searching an unmigrated legacy DB works and leaves its SHA256 untouched."""
        legacy_db = tmp_path / "legacy.db"
        now_iso = datetime(2026, 6, 1, 0, 0, tzinfo=UTC).isoformat()
        payload = json.dumps(
            {
                "entity_id": "ent_legacy_1",
                "entity_type": "Company",
                "canonical_name": "宁德时代",
                "aliases": ["CATL"],
                "identifiers": {"ticker": "300750"},
                "description": None,
                "tags": [],
                "source_ku_ids": ["ku_1"],
                "created_at": now_iso,
                "updated_at": now_iso,
            },
            ensure_ascii=False,
        )
        with sqlite3.connect(legacy_db) as conn:
            conn.execute(
                """
                CREATE TABLE entities (
                    entity_id TEXT PRIMARY KEY,
                    canonical_name TEXT NOT NULL,
                    entity_type TEXT NOT NULL DEFAULT '',
                    primary_identifier TEXT,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    normalized_name TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE entity_aliases (
                    entity_id TEXT NOT NULL,
                    normalized_alias TEXT NOT NULL,
                    PRIMARY KEY (entity_id, normalized_alias)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE entity_identifiers (
                    entity_id TEXT NOT NULL,
                    identifier_key TEXT NOT NULL,
                    identifier_value TEXT NOT NULL,
                    PRIMARY KEY (entity_id, identifier_key)
                )
                """
            )
            conn.execute(
                "INSERT INTO entities VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    "ent_legacy_1",
                    "宁德时代",
                    "Company",
                    "300750",
                    now_iso,
                    payload,
                    normalize_entity_name("宁德时代"),
                ),
            )
            conn.execute(
                "INSERT INTO entity_aliases VALUES (?, ?)",
                ("ent_legacy_1", "catl"),
            )
            conn.execute(
                "INSERT INTO entity_identifiers VALUES (?, ?, ?)",
                ("ent_legacy_1", "ticker", "300750"),
            )
            conn.commit()

        before_sha = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
        search_repo = SyncEntitySearchRepository(db_path=str(legacy_db))
        items, total, has_more = search_repo.search_entities("宁德时代")
        assert total == 1
        assert has_more is False
        assert items[0].entity_id == "ent_legacy_1"
        assert items[0].display_name == "宁德时代"
        assert items[0].secid is None

        after_sha = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
        assert before_sha == after_sha

    def test_performance_p95_under_100ms_on_5000_entities(self, tmp_path: Path) -> None:
        db = tmp_path / "perf.db"
        repo = EntityRepository(str(db))
        now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        bulk: list[Entity] = []
        for i in range(5000):
            code = f"{i:06d}"
            market = "1" if i % 2 == 0 else "0"
            secid = f"{market}.{code}"
            short = f"测试公司{i}A"
            bulk.append(
                Entity(
                    entity_id=f"ent_perf_{i}",
                    entity_type="Company",
                    canonical_name=f"测试公司{i}股份有限公司",
                    short_name=short,
                    secid=secid,
                    aliases=[short, f"测试公司{i}"],
                    identifiers={"secid": secid, "ticker": f"{code}.{'SH' if market == '1' else 'SZ'}"},
                    source_ku_ids=[f"ku_{i}"],
                    created_at=now,
                    updated_at=now,
                )
            )
        repo.save_batch(bulk)

        search_repo = SyncEntitySearchRepository(db_path=str(db), entity_repo=repo)
        latencies_ms: list[float] = []
        queries = [
            f"测试公司{i * 97}" if i % 3 == 0 else (f"{i * 97:06d}" if i % 3 == 1 else f"测试公司{i * 13}A")
            for i in range(50)
        ]
        for q in queries:
            t0 = time.perf_counter()
            items, total, _ = search_repo.search_entities(q, limit=10)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            assert total >= 1
            assert len(items) >= 1

        latencies_ms.sort()
        p95 = latencies_ms[int(len(latencies_ms) * 0.95)]
        assert p95 < 100.0, f"Expected P95 < 100ms, got {p95:.2f}ms"


class TestStage2ReviewFixes:
    def test_like_wildcards_escaped(self, tmp_path: Path) -> None:
        from src.admin.queries import paginated_entities

        db = tmp_path / "news.db"
        _seed_entities(db)
        now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        repo = EntityRepository(str(db))
        repo.save_batch(
            [
                Entity(
                    entity_id="ent_pct",
                    entity_type="Company",
                    canonical_name="100%新能源科技",
                    aliases=["100%新能源"],
                    identifiers={},
                    source_ku_ids=["ku_pct"],
                    created_at=now,
                    updated_at=now,
                )
            ]
        )
        app = _build_app(db)

        # Bare SQL wildcards must NOT match unrelated entities
        r_pct = _get(app, "/entities/search?q=%25")
        assert r_pct.status_code == 200
        assert [i["entity_id"] for i in r_pct.json()["items"]] == ["ent_pct"]

        r_under = _get(app, "/entities/search?q=_")
        assert r_under.status_code == 200
        assert r_under.json()["count"] == 0

        r_literal = _get(app, "/entities/search?q=100%25")
        assert r_literal.status_code == 200
        assert [i["entity_id"] for i in r_literal.json()["items"]] == ["ent_pct"]

        # Admin paginated_entities also escapes LIKE wildcards
        total_pct, rows_pct = paginated_entities(str(db), page=1, page_size=20, search="%")
        assert total_pct == 1
        assert rows_pct[0]["entity_id"] == "ent_pct"

        total_under, _ = paginated_entities(str(db), page=1, page_size=20, search="_")
        assert total_under == 0

    def test_explicit_subsidiary_query_not_penalized(self, tmp_path: Path) -> None:
        from src.entity_master import has_subsidiary_or_region_signal

        assert has_subsidiary_or_region_signal("合肥京东方光电") is True
        assert has_subsidiary_or_region_signal("特斯拉（上海）有限公司") is True
        assert has_subsidiary_or_region_signal("京东方") is False
        assert has_subsidiary_or_region_signal("特斯拉") is False

        db = tmp_path / "news.db"
        _seed_entities(db)
        app = _build_app(db)

        resp = _get(app, "/entities/search?q=合肥京东方光电")
        assert resp.status_code == 200
        items = resp.json()["items"]
        assert len(items) >= 1
        assert items[0]["entity_id"] == "ent_boe_sub"
        # Without the -20 penalty, prefix/contains score for Company + 5 KUs stays >= 50
        assert items[0]["score"] >= 50.0

    def test_pagination_total_stable_across_offsets_when_pass1_large(
        self, tmp_path: Path
    ) -> None:
        db = tmp_path / "paging.db"
        repo = EntityRepository(str(db))
        now = datetime(2026, 6, 1, 0, 0, tzinfo=UTC)
        entities: list[Entity] = []
        # 85 entities matching Pass 1 via exact alias "测试集" (>= _PASS1_SUFFICIENT_THRESHOLD=80)
        for i in range(85):
            entities.append(
                Entity(
                    entity_id=f"ent_p1_{i:03d}",
                    entity_type="Company",
                    canonical_name=f"测试集成员{i}",
                    aliases=["测试集"],
                    identifiers={},
                    source_ku_ids=[f"ku_{i}"],
                    created_at=now,
                    updated_at=now,
                )
            )
        # 5 extra entities that would ONLY match Pass 2 prefix/contains
        for i in range(5):
            entities.append(
                Entity(
                    entity_id=f"ent_p2_{i:03d}",
                    entity_type="Company",
                    canonical_name=f"测试集外延业务{i}",
                    aliases=[],
                    identifiers={},
                    source_ku_ids=[],
                    created_at=now,
                    updated_at=now,
                )
            )
        repo.save_batch(entities)
        search_repo = SyncEntitySearchRepository(db_path=str(db), entity_repo=repo)

        page0, total0, has_more0 = search_repo.search_entities("测试集", limit=10, offset=0)
        page1, total1, has_more1 = search_repo.search_entities("测试集", limit=10, offset=10)
        assert total0 == total1 == 85
        assert len(page0) == 10
        assert len(page1) == 10
        assert has_more0 is True
        assert has_more1 is True
        assert {i.entity_id for i in page0}.isdisjoint({i.entity_id for i in page1})
