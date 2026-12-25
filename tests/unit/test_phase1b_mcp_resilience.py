"""Deterministic concurrency tests for Phase 1B MCP ingress resilience.

Covers Acceptance Cases 5-10 from docs/phase-1-concurrency-design.md:
5. corpus_version automatic cache invalidation.
6. Degraded / warning / error responses never poison the cache.
7. Byte-bounded LRU cache strictly caps memory and isolates returned dicts.
8. AsyncSingleflight cancellation isolation (cancelling A never cancels B).
9. Bulkhead lane isolation + bounded queue load shedding (heavy overload
   rejects excess heavy calls fast without starving fast/market lanes).
10. Multi-key auth binding trusted caller_id + independent per-caller token
    bucket 429 with Retry-After + metrics.db logging.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest import mock

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src.admin.mcp_logger import MCPCallLogger
from src.admin.mcp_middleware import MCPCallTrackingMiddleware
from src.knowledge_base import bump_corpus_version, get_corpus_version
from src.mcp_resilience import (
    AsyncSingleflight,
    BulkheadPool,
    CorpusEpochReader,
    LaneConfig,
    LaneOverloadedError,
    MultiKeyAuthConfig,
    TenantKeySpec,
    TokenBucketRateLimiter,
    VersionedByteLRUCache,
    canonical_cache_key,
    is_cacheable_result,
)
from src.mcp_server import (
    MCPApiKeyMiddleware,
    MCPRateLimitMiddleware,
    create_server,
)


class _FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


# ---------------------------------------------------------------------------
# Case 5: corpus_version auto-invalidation
# ---------------------------------------------------------------------------


def test_corpus_version_bump_invalidates_mcp_cache(tmp_path: Path) -> None:
    db_path = str(tmp_path / "news.db")
    assert get_corpus_version(db_path) == 0

    clock = _FakeClock()
    epoch_reader = CorpusEpochReader(db_path, ttl_seconds=1.0, clock=clock)
    cache = VersionedByteLRUCache(clock=clock)
    server = create_server(db_path=db_path, cache=cache, epoch_reader=epoch_reader)

    calls = {"n": 0}

    def fake_pipeline(**kwargs):
        calls["n"] += 1
        res = mock.MagicMock()
        res.to_dict.return_value = {
            "knowledge_units": [{"ku_id": f"ku_{calls['n']}"}],
            "entities": [],
            "event_clusters": [],
            "total_count": 1,
            "errors": [],
            "warnings": [],
        }
        return res

    tool = server._tool_manager.get_tool("search_knowledge")
    assert tool is not None
    tool_fn = tool.fn

    with mock.patch("src.orchestration.graph.run_pipeline", side_effect=fake_pipeline):
        r1 = asyncio.run(tool_fn(entities=["宁德时代"], intent="ENTITY_OVERVIEW"))
        r2 = asyncio.run(tool_fn(entities=["宁德时代"], intent="ENTITY_OVERVIEW"))
        assert r1["knowledge_units"][0]["ku_id"] == "ku_1"
        assert r2["knowledge_units"][0]["ku_id"] == "ku_1"
        assert calls["n"] == 1

        # Bump corpus_version & advance past 1s epoch reader TTL
        assert bump_corpus_version(db_path) == 1
        clock.advance(2.0)

        r3 = asyncio.run(tool_fn(entities=["宁德时代"], intent="ENTITY_OVERVIEW"))
        assert r3["knowledge_units"][0]["ku_id"] == "ku_2"
        assert calls["n"] == 2


# ---------------------------------------------------------------------------
# Case 6: Degraded / warning / error results NEVER poison cache
# ---------------------------------------------------------------------------


def test_degraded_and_error_results_never_poison_cache(tmp_path: Path) -> None:
    db_path = str(tmp_path / "news.db")
    cache = VersionedByteLRUCache()
    epoch_reader = CorpusEpochReader(db_path, ttl_seconds=60.0)
    server = create_server(db_path=db_path, cache=cache, epoch_reader=epoch_reader)

    responses = [
        # 1st call: degraded warning (reranker failed) -> must NOT be cached
        {
            "knowledge_units": [{"ku_id": "ku_degraded"}],
            "total_count": 1,
            "warnings": [{"code": "RERANKER_DEGRADED", "message": "fallback"}],
            "errors": [],
        },
        # 2nd call: clean healthy response -> MUST be cached
        {
            "knowledge_units": [{"ku_id": "ku_healthy"}],
            "total_count": 1,
            "warnings": [],
            "errors": [],
        },
    ]
    calls = {"n": 0}

    def fake_pipeline(**kwargs):
        idx = calls["n"]
        calls["n"] += 1
        res = mock.MagicMock()
        res.to_dict.return_value = responses[min(idx, len(responses) - 1)]
        return res

    tool = server._tool_manager.get_tool("search_knowledge")
    assert tool is not None
    tool_fn = tool.fn
    with mock.patch("src.orchestration.graph.run_pipeline", side_effect=fake_pipeline):
        r1 = asyncio.run(tool_fn(entities=["比亚迪"], intent="ENTITY_OVERVIEW"))
        assert r1["knowledge_units"][0]["ku_id"] == "ku_degraded"
        assert cache.size == 0

        r2 = asyncio.run(tool_fn(entities=["比亚迪"], intent="ENTITY_OVERVIEW"))
        assert r2["knowledge_units"][0]["ku_id"] == "ku_healthy"
        assert cache.size == 1
        assert calls["n"] == 2

        # 3rd call hits clean cache
        r3 = asyncio.run(tool_fn(entities=["比亚迪"], intent="ENTITY_OVERVIEW"))
        assert r3["knowledge_units"][0]["ku_id"] == "ku_healthy"
        assert calls["n"] == 2

    assert is_cacheable_result({"error": "bad"}) is False
    assert is_cacheable_result({"degraded": True}) is False
    assert is_cacheable_result({"retrieval": {"warnings": [{"code": "X"}]}}) is False


# ---------------------------------------------------------------------------
# Case 7: Byte-bounded LRU cache strictly caps RAM + isolates returned dicts
# ---------------------------------------------------------------------------


def test_byte_bounded_lru_eviction_and_mutation_isolation() -> None:
    cache = VersionedByteLRUCache(max_bytes=2048, max_entry_bytes=1024, max_entries=10)
    big_a = {"data": "a" * 700}
    big_b = {"data": "b" * 700}
    big_c = {"data": "c" * 700}
    too_big = {"data": "x" * 1500}

    assert cache.put("a", big_a, epoch="1:0") is True
    assert cache.put("b", big_b, epoch="1:0") is True
    assert cache.total_bytes <= 2048

    # Touch "a" so "b" becomes LRU
    got_a = cache.get("a", epoch="1:0")
    assert got_a == big_a
    assert got_a is not None
    # Mutating caller's dict must not affect cached value
    got_a["data"] = "MUTATED"
    got_a_again = cache.get("a", epoch="1:0")
    assert got_a_again is not None
    assert got_a_again["data"] == "a" * 700

    # Adding "c" must evict "b" to stay <= 2048 bytes
    assert cache.put("c", big_c, epoch="1:0") is True
    assert cache.total_bytes <= 2048
    assert cache.get("b", epoch="1:0") is None
    assert cache.get("a", epoch="1:0") is not None
    assert cache.get("c", epoch="1:0") is not None

    # Entry exceeding max_entry_bytes is rejected cleanly
    assert cache.put("huge", too_big, epoch="1:0") is False


def test_canonical_cache_key_order_normalization() -> None:
    k1 = canonical_cache_key(
        "search_knowledge",
        {"entities": ["比亚迪", "宁德时代"], "intent": "EVENT_ANALYSIS", "event_types": ["sanction", "ipo"]},
    )
    k2 = canonical_cache_key(
        "search_knowledge",
        {"entities": ["宁德时代", "比亚迪"], "intent": "EVENT_ANALYSIS", "event_types": ["ipo", "sanction"]},
    )
    assert k1 == k2


# ---------------------------------------------------------------------------
# Case 8: AsyncSingleflight cancellation isolation
# ---------------------------------------------------------------------------


def test_async_singleflight_cancellation_does_not_cascade() -> None:
    async def scenario() -> None:
        sf = AsyncSingleflight()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = {"n": 0}

        async def leader_work() -> dict[str, str]:
            calls["n"] += 1
            started.set()
            await release.wait()
            return {"status": "ok"}

        task_a = asyncio.create_task(sf.run("hot_key", leader_work))
        await started.wait()
        task_b = asyncio.create_task(sf.run("hot_key", leader_work))
        await asyncio.sleep(0.01)

        # Cancel caller A mid-flight
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_a

        # Release underlying work: caller B MUST still succeed cleanly
        release.set()
        res_b, coalesced_b = await task_b
        assert res_b == {"status": "ok"}
        assert coalesced_b is True
        assert calls["n"] == 1
        # Wait one event-loop tick for done_callback cleanup
        await asyncio.sleep(0)
        assert sf.inflight_count == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Case 9: Bulkhead lane isolation + bounded queue load shedding
# ---------------------------------------------------------------------------


def test_bulkhead_heavy_overload_sheds_fast_without_starving_fast_lane() -> None:
    async def scenario() -> None:
        pool = BulkheadPool(
            configs={
                "heavy": LaneConfig(max_concurrency=2, max_queue=2, acquire_timeout=1.0),
                "fast": LaneConfig(max_concurrency=4, max_queue=4, acquire_timeout=1.0),
                "market": LaneConfig(max_concurrency=8, max_queue=8, acquire_timeout=1.0),
            }
        )
        gate = asyncio.Event()
        entered = 0
        all_active = asyncio.Event()

        async def hold_heavy() -> str:
            nonlocal entered
            async with pool.acquire("heavy"):
                entered += 1
                if entered == 2:
                    all_active.set()
                await gate.wait()
                return "done"

        # 2 active + 2 queued = full capacity (4 total)
        active_tasks = [asyncio.create_task(hold_heavy()) for _ in range(2)]
        await all_active.wait()
        queued_tasks = [asyncio.create_task(hold_heavy()) for _ in range(2)]
        await asyncio.sleep(0.02)

        # 5th heavy call must fail immediately with queue_full
        with pytest.raises(LaneOverloadedError) as exc_info:
            async with pool.acquire("heavy"):
                pass
        assert exc_info.value.lane == "heavy"
        assert exc_info.value.reason == "queue_full"

        # Meanwhile fast and market lanes proceed immediately with 0 delay
        async with pool.acquire("fast"):
            pass
        async with pool.acquire("market"):
            pass

        gate.set()
        results = await asyncio.gather(*active_tasks, *queued_tasks)
        assert results == ["done"] * 4

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Case 10: Multi-key auth + per-caller token bucket 429 + metrics.db log
# ---------------------------------------------------------------------------


def test_multi_key_auth_rate_limit_and_anti_spoofing(tmp_path: Path) -> None:
    metrics_db = tmp_path / "metrics.db"
    call_logger = MCPCallLogger(str(metrics_db))
    clock = _FakeClock()

    auth_cfg = MultiKeyAuthConfig(
        tenants=[
            TenantKeySpec(caller_id="fin-trace-sync", api_key="key-sync", rps=1.0, burst=1.0),
            TenantKeySpec(caller_id="fin-trace-chat", api_key="key-chat", rps=10.0, burst=10.0),
        ]
    )
    rate_limiter = TokenBucketRateLimiter(clock=clock)

    async def mcp_endpoint(request):
        return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})

    app = Starlette(routes=[Route("/mcp", mcp_endpoint, methods=["POST"])])
    # Exact production LIFO order: Auth (outermost) -> RateLimit -> Tracking -> app
    app.add_middleware(MCPCallTrackingMiddleware, logger=call_logger)
    app.add_middleware(MCPRateLimitMiddleware, limiter=rate_limiter, logger=call_logger)
    app.add_middleware(MCPApiKeyMiddleware, auth_config=auth_cfg)

    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "search_knowledge", "arguments": {"entities": ["宁德时代"]}},
    }

    with TestClient(app) as client:
        # 1. Missing/wrong key -> 401
        r_unauth = client.post("/mcp", json=body)
        assert r_unauth.status_code == 401

        # 2. Sync key with spoofed X-Caller-Id -> trusted caller_id MUST stay "fin-trace-sync"
        r_sync_1 = client.post(
            "/mcp",
            json=body,
            headers={
                "Authorization": "Bearer key-sync",
                "X-Caller-Id": "spoofed-admin",
            },
        )
        assert r_sync_1.status_code == 200

        # 3. Second immediate call from sync exceeds burst=1 -> 429 + Retry-After
        r_sync_2 = client.post(
            "/mcp",
            json=body,
            headers={"Authorization": "Bearer key-sync"},
        )
        assert r_sync_2.status_code == 429
        assert int(r_sync_2.headers["Retry-After"]) >= 1
        assert r_sync_2.json()["caller_id"] == "fin-trace-sync"

        # 4. Independent chat tenant is unaffected -> 200
        r_chat = client.post(
            "/mcp",
            json=body,
            headers={"Authorization": "Bearer key-chat"},
        )
        assert r_chat.status_code == 200

    call_logger.stop()

    with sqlite3.connect(metrics_db) as conn:
        rows = conn.execute(
            "SELECT tool_name, caller_id, success, error_message FROM mcp_call_log ORDER BY id ASC"
        ).fetchall()

    # Should have: sync 200, sync 429, chat 200 — and ZERO "spoofed-admin"
    assert len(rows) == 3
    assert rows[0] == ("search_knowledge", "fin-trace-sync", 1, None)
    assert rows[1] == ("__rate_limit__", "fin-trace-sync", 0, "HTTP 429 rate limited")
    assert rows[2] == ("search_knowledge", "fin-trace-chat", 1, None)
