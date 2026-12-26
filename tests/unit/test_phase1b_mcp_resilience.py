"""Deterministic concurrency & security tests for Phase 1B MCP ingress resilience.

Covers Acceptance Cases 5-10 from docs/phase-1-concurrency-design.md plus all
adversarial review regressions (P0-4 through P0-7, P1-1 through P1-10):
5. corpus_version automatic cache invalidation + transient-lock epoch preservation.
6. Degraded / warning / error / graph-used=False results never poison cache.
7. Byte-bounded LRU cache strictly caps memory + isolates returned dicts +
   whitespace-normalized parameters never poison cache.
8. AsyncSingleflight cancellation isolation (cancelling A never cancels B) +
   all-waiters-cancel orphan task cancellation + degraded waiter observability.
9. Bulkhead lane isolation + atomic burst queue_full + zero semaphore leak
   across repeated timeouts and cancellations.
10. Fail-closed MCP_API_KEYS parsing, pure ASGI middleware stack (including
    real FastMCP streamable_http_app), legacy key anti-spoofing, per-caller
    token bucket 429 + Retry-After + burst derivation, http.disconnect abort,
    413 oversized body guard, and non-dict JSON safety.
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
from src.admin.observability import (
    init_request_observability,
    reset_request_observability,
)
from src.knowledge_base import bump_corpus_version, get_corpus_version
from src.mcp_resilience import (
    AsyncSingleflight,
    BulkheadPool,
    CorpusEpochReader,
    LaneConfig,
    LaneLimiter,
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
# Case 5 + P1-6: corpus_version invalidation & transient read failure preservation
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

        assert bump_corpus_version(db_path) == 1
        clock.advance(2.0)

        r3 = asyncio.run(tool_fn(entities=["宁德时代"], intent="ENTITY_OVERVIEW"))
        assert r3["knowledge_units"][0]["ku_id"] == "ku_2"
        assert calls["n"] == 2

        # Transient read failure (None) must preserve last known epoch, not flush to "0:..."
        clock.advance(2.0)
        with mock.patch("src.mcp_resilience.get_corpus_version", return_value=None):
            r4 = asyncio.run(tool_fn(entities=["宁德时代"], intent="ENTITY_OVERVIEW"))
            assert r4["knowledge_units"][0]["ku_id"] == "ku_2"
            assert calls["n"] == 2


# ---------------------------------------------------------------------------
# Case 6 + P1-8: Degraded / warning / error / used=False NEVER poison cache
# ---------------------------------------------------------------------------


def test_degraded_and_error_results_never_poison_cache(tmp_path: Path) -> None:
    db_path = str(tmp_path / "news.db")
    cache = VersionedByteLRUCache()
    epoch_reader = CorpusEpochReader(db_path, ttl_seconds=60.0)
    server = create_server(db_path=db_path, cache=cache, epoch_reader=epoch_reader)

    responses = [
        {
            "knowledge_units": [{"ku_id": "ku_degraded"}],
            "total_count": 1,
            "warnings": [{"code": "RERANKER_DEGRADED", "message": "fallback"}],
            "errors": [],
        },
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

        r3 = asyncio.run(tool_fn(entities=["比亚迪"], intent="ENTITY_OVERVIEW"))
        assert r3["knowledge_units"][0]["ku_id"] == "ku_healthy"
        assert calls["n"] == 2

    assert is_cacheable_result({"error": "bad"}) is False
    assert is_cacheable_result({"degraded": True}) is False
    assert is_cacheable_result({"used": False, "enabled": True}) is False
    assert is_cacheable_result({"retrieval": {"warnings": [{"code": "X"}]}}) is False


# ---------------------------------------------------------------------------
# Case 7 + P0-7: Byte-bounded LRU + normalize-once anti-poisoning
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

    got_a = cache.get("a", epoch="1:0")
    assert got_a == big_a
    assert got_a is not None
    got_a["data"] = "MUTATED"
    got_a_again = cache.get("a", epoch="1:0")
    assert got_a_again is not None
    assert got_a_again["data"] == "a" * 700

    assert cache.put("c", big_c, epoch="1:0") is True
    assert cache.total_bytes <= 2048
    assert cache.get("b", epoch="1:0") is None
    assert cache.get("a", epoch="1:0") is not None
    assert cache.get("c", epoch="1:0") is not None
    assert cache.put("huge", too_big, epoch="1:0") is False


def test_normalize_once_prevents_whitespace_cache_poisoning(tmp_path: Path) -> None:
    """P0-7: expand_graph_detail with [' c1 '] passes normalized ['c1'] to backend."""
    db_path = str(tmp_path / "news.db")
    cache = VersionedByteLRUCache()
    epoch_reader = CorpusEpochReader(db_path, ttl_seconds=60.0)
    server = create_server(db_path=db_path, cache=cache, epoch_reader=epoch_reader)

    seen_args: list[list[str]] = []

    def fake_expand(*, cluster_ids: list[str], db_path: str):
        seen_args.append(list(cluster_ids))
        return {
            "enabled": True,
            "used": True,
            "nodes": [{"id": c} for c in cluster_ids],
            "edges": [],
            "paths": [],
        }

    tool = server._tool_manager.get_tool("expand_graph_detail")
    assert tool is not None
    expand_fn = tool.fn

    with mock.patch("src.orchestration.graph.expand_graph_detail", side_effect=fake_expand):
        r1 = asyncio.run(expand_fn(cluster_ids=[" c1 "]))
        r2 = asyncio.run(expand_fn(cluster_ids=["c1"]))
        assert seen_args == [["c1"]], f"Backend must receive stripped IDs, got {seen_args}"
        assert r1["nodes"] == [{"id": "c1"}]
        assert r2["nodes"] == [{"id": "c1"}]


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

    # RELATIONSHIP_QUERY preserves entity order
    r1 = canonical_cache_key(
        "search_knowledge",
        {"entities": ["比亚迪"], "target_entity": "宁德时代", "intent": "RELATIONSHIP_QUERY"},
    )
    r2 = canonical_cache_key(
        "search_knowledge",
        {"entities": ["宁德时代"], "target_entity": "比亚迪", "intent": "RELATIONSHIP_QUERY"},
    )
    assert r1 != r2


# ---------------------------------------------------------------------------
# Case 8 + P1-5: AsyncSingleflight shield, all-cancel cleanup, waiter metrics
# ---------------------------------------------------------------------------


def test_async_singleflight_cancellation_and_orphan_cleanup() -> None:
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

        # Cancel caller A: caller B MUST still succeed cleanly
        task_a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task_a

        release.set()
        res_b, coalesced_b = await task_b
        assert res_b == {"status": "ok"}
        assert coalesced_b is True
        assert calls["n"] == 1
        await asyncio.sleep(0)
        assert sf.inflight_count == 0

        # Cancel ALL callers: underlying task MUST be cancelled (no orphan zombie)
        orphan_started = asyncio.Event()
        orphan_cancelled = asyncio.Event()

        async def slow_orphan() -> dict[str, str]:
            orphan_started.set()
            try:
                await asyncio.sleep(10.0)
                return {"status": "late"}
            except asyncio.CancelledError:
                orphan_cancelled.set()
                raise

        t1 = asyncio.create_task(sf.run("orphan_key", slow_orphan))
        await orphan_started.wait()
        t2 = asyncio.create_task(sf.run("orphan_key", slow_orphan))
        await asyncio.sleep(0.01)

        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        assert not orphan_cancelled.is_set()

        t2.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t2
        await asyncio.wait_for(orphan_cancelled.wait(), timeout=1.0)
        await asyncio.sleep(0)
        assert sf.inflight_count == 0

    asyncio.run(scenario())


def test_coalesced_waiter_propagates_degraded_without_fake_cache_hit(
    tmp_path: Path,
) -> None:
    """P1-5: Waiter sharing a degraded flight records degraded=True, cache_hit=False."""
    db_path = str(tmp_path / "news.db")
    server = create_server(db_path=db_path)
    tool = server._tool_manager.get_tool("search_knowledge")
    assert tool is not None
    tool_fn = tool.fn

    async def scenario() -> None:
        def slow_degraded(**kwargs):
            import time as _t

            _t.sleep(0.05)
            res = mock.MagicMock()
            res.to_dict.return_value = {
                "knowledge_units": [],
                "total_count": 0,
                "warnings": [{"code": "RERANKER_DEGRADED", "message": "fallback"}],
                "errors": [],
            }
            return res

        async def call_with_obs() -> dict:
            bucket, tok = init_request_observability()
            try:
                await tool_fn(entities=["宁德时代"], intent="ENTITY_OVERVIEW")
                return dict(bucket)
            finally:
                reset_request_observability(tok)

        with mock.patch("src.orchestration.graph.run_pipeline", side_effect=slow_degraded):
            obs_a, obs_b = await asyncio.gather(call_with_obs(), call_with_obs())

        assert obs_a["degraded"] is True
        assert obs_b["degraded"] is True
        assert obs_b["cache_hit"] is False

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Case 9 + P0-5 + P1-1: Bulkhead burst queue_full + zero semaphore leak
# ---------------------------------------------------------------------------


def test_bulkhead_burst_queue_full_and_zero_semaphore_leak() -> None:
    async def scenario() -> None:
        pool = BulkheadPool(
            configs={
                "heavy": LaneConfig(max_concurrency=2, max_queue=2, acquire_timeout=0.05),
                "fast": LaneConfig(max_concurrency=4, max_queue=4, acquire_timeout=1.0),
                "market": LaneConfig(max_concurrency=8, max_queue=8, acquire_timeout=1.0),
            }
        )
        gate = asyncio.Event()

        async def burst_heavy() -> str:
            async with pool.acquire("heavy"):
                await gate.wait()
                return "done"

        # Simultaneous 10-way burst on an idle lane (capacity 2 + queue 2 = 4):
        # 6 must immediately fail with queue_full (P1-1 fix).
        tasks = [asyncio.create_task(burst_heavy()) for _ in range(10)]
        await asyncio.sleep(0.01)
        gate.set()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)

        queue_full = [
            e
            for e in outcomes
            if isinstance(e, LaneOverloadedError) and e.reason == "queue_full"
        ]
        assert len(queue_full) == 6

        # Zero semaphore permit leak after 30 timeouts & cancellations (P0-5 fix)
        limiter = LaneLimiter(
            "leak-test",
            LaneConfig(max_concurrency=2, max_queue=50, acquire_timeout=0.01),
        )
        hold = asyncio.Event()

        async def holder() -> None:
            async with limiter.acquire():
                await hold.wait()

        h1 = asyncio.create_task(holder())
        h2 = asyncio.create_task(holder())
        await asyncio.sleep(0.005)

        async def timeout_caller() -> None:
            async with limiter.acquire():
                pass

        timeout_tasks = [asyncio.create_task(timeout_caller()) for _ in range(20)]
        for t in timeout_tasks[:5]:
            t.cancel()
        await asyncio.gather(*timeout_tasks, return_exceptions=True)

        hold.set()
        await asyncio.gather(h1, h2)

        # Both permits MUST still be available (no leak)
        async with limiter.acquire():
            async with limiter.acquire():
                assert limiter.active == 2
        assert limiter.active == 0
        assert limiter.waiting == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Case 10 + P0-4 + P0-6 + P1-2/3/4/9: Fail-closed auth, pure ASGI, disconnect, 413
# ---------------------------------------------------------------------------


def test_mcp_api_keys_invalid_json_fails_closed(monkeypatch) -> None:
    """P0-4: Malformed or empty MCP_API_KEYS MUST fail-closed (raise ValueError)."""
    monkeypatch.delenv("MCP_API_KEY", raising=False)
    for bad in ("{bad json", "{}", "[]", '{"a": {"key": "k", "rps": "fast"}}', '{"a": {"key": ""}}'):
        monkeypatch.setenv("MCP_API_KEYS", bad)
        with pytest.raises(ValueError):
            MultiKeyAuthConfig.from_env()


def test_token_bucket_burst_derivation_and_clamping() -> None:
    """P1-4: Custom tenant rps derives its own burst; burst < 1 never deadlocks."""
    clock = _FakeClock()
    limiter = TokenBucketRateLimiter(default_rps=2.0, default_burst=4.0, clock=clock)
    # VIP tenant with rps=50 (no explicit burst) must get burst=100, NOT global 4
    for _ in range(20):
        ok, _ = limiter.allow("vip", rps=50.0, burst=None)
        assert ok is True
    # Tenant with burst=0.5 is clamped to >= 1.0 so first request succeeds
    ok, _ = limiter.allow("tiny", rps=1.0, burst=0.5)
    assert ok is True


def test_multi_key_auth_legacy_anti_spoofing_and_pure_asgi_stack(tmp_path: Path) -> None:
    metrics_db = tmp_path / "metrics.db"
    call_logger = MCPCallLogger(str(metrics_db))
    clock = _FakeClock()

    auth_cfg = MultiKeyAuthConfig(
        tenants=[
            TenantKeySpec(caller_id="fin-trace-sync", api_key="key-sync", rps=1.0, burst=1.0),
            TenantKeySpec(caller_id="fin-trace-chat", api_key="key-chat", rps=10.0, burst=10.0),
        ],
        legacy_key="legacy-secret",
    )
    rate_limiter = TokenBucketRateLimiter(default_rps=1.0, default_burst=1.0, clock=clock)

    async def mcp_endpoint(request):
        return JSONResponse({"jsonrpc": "2.0", "id": 1, "result": {"ok": True}})

    app = Starlette(routes=[Route("/mcp", mcp_endpoint, methods=["POST"])])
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
        assert client.post("/mcp", json=body).status_code == 401

        # Case-insensitive Bearer (RFC 6750) + spoofed X-Caller-Id ignored
        r_sync_1 = client.post(
            "/mcp",
            json=body,
            headers={
                "Authorization": "bearer key-sync",
                "X-Caller-Id": "spoofed-admin",
            },
        )
        assert r_sync_1.status_code == 200

        r_sync_2 = client.post(
            "/mcp", json=body, headers={"Authorization": "Bearer key-sync"}
        )
        assert r_sync_2.status_code == 429
        assert int(r_sync_2.headers["Retry-After"]) >= 1
        assert r_sync_2.json()["caller_id"] == "fin-trace-sync"

        # Legacy key binds trusted "legacy" (cannot bypass rate limit by rotating X-Caller-Id)
        r_leg_1 = client.post(
            "/mcp",
            json=body,
            headers={"Authorization": "Bearer legacy-secret", "X-Caller-Id": "fake-1"},
        )
        assert r_leg_1.status_code == 200
        r_leg_2 = client.post(
            "/mcp",
            json=body,
            headers={"Authorization": "Bearer legacy-secret", "X-Caller-Id": "fake-2"},
        )
        assert r_leg_2.status_code == 429
        assert r_leg_2.json()["caller_id"] == "legacy"

        # Independent chat tenant unaffected
        r_chat = client.post(
            "/mcp", json=body, headers={"Authorization": "Bearer key-chat"}
        )
        assert r_chat.status_code == 200

        # Non-dict JSON body ("null") must not crash middleware with 500 (P1-9)
        r_null = client.post(
            "/mcp",
            content=b"null",
            headers={
                "Authorization": "Bearer key-chat",
                "Content-Type": "application/json",
            },
        )
        assert r_null.status_code == 200

        # Oversized POST body (> 2 MiB) returns 413 (P0-6)
        r_big = client.post(
            "/mcp",
            content=b"x" * (2 * 1024 * 1024 + 10),
            headers={"Authorization": "Bearer key-chat"},
        )
        assert r_big.status_code == 413

    call_logger.stop()

    with sqlite3.connect(metrics_db) as conn:
        rows = conn.execute(
            "SELECT tool_name, caller_id, success, error_message FROM mcp_call_log ORDER BY id ASC"
        ).fetchall()

    assert ("search_knowledge", "fin-trace-sync", 1, None) in rows
    assert ("__rate_limit__", "fin-trace-sync", 0, "HTTP 429 rate limited") in rows
    assert ("search_knowledge", "legacy", 1, None) in rows
    assert ("__rate_limit__", "legacy", 0, "HTTP 429 rate limited") in rows
    assert ("search_knowledge", "fin-trace-chat", 1, None) in rows
    assert all(r[1] not in ("spoofed-admin", "fake-1", "fake-2") for r in rows)


def test_tracking_middleware_aborts_cleanly_on_client_disconnect(tmp_path: Path) -> None:
    """P0-6: http.disconnect mid-body MUST exit immediately instead of 100% CPU loop."""
    logger = MCPCallLogger(str(tmp_path / "metrics.db"))

    async def dummy_app(scope, receive, send):  # pragma: no cover
        raise AssertionError("App should not be called after client disconnect")

    mw = MCPCallTrackingMiddleware(dummy_app, logger=logger)
    calls = {"n": 0}

    async def receive():
        calls["n"] += 1
        if calls["n"] == 1:
            return {"type": "http.request", "body": b'{"jsonrpc":', "more_body": True}
        return {"type": "http.disconnect"}

    async def send(msg):
        pass

    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}
    asyncio.run(asyncio.wait_for(mw(scope, receive, send), timeout=1.0))
    assert calls["n"] == 2
    logger.stop()


def test_real_fastmcp_streamable_http_through_pure_asgi_stack(tmp_path: Path) -> None:
    """P1-2/P1-10: End-to-end smoke test of real FastMCP app under all 3 pure ASGI middlewares."""
    db_path = str(tmp_path / "news.db")
    metrics_db = tmp_path / "metrics.db"
    call_logger = MCPCallLogger(str(metrics_db))
    auth_cfg = MultiKeyAuthConfig(
        tenants=[TenantKeySpec(caller_id="e2e-client", api_key="e2e-secret", rps=20.0, burst=20.0)]
    )
    server = create_server(db_path=db_path)
    app = server.streamable_http_app()
    app.add_middleware(MCPCallTrackingMiddleware, logger=call_logger)
    app.add_middleware(MCPRateLimitMiddleware, limiter=TokenBucketRateLimiter(), logger=call_logger)
    app.add_middleware(MCPApiKeyMiddleware, auth_config=auth_cfg)

    init_payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2024-11-05",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1.0"},
        },
    }
    headers = {
        "Authorization": "Bearer e2e-secret",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(app) as client:
        assert client.post("/mcp", json=init_payload).status_code == 401
        resp = client.post("/mcp", json=init_payload, headers=headers)
        assert resp.status_code == 200
        assert "knowledge-cli" in resp.text

    call_logger.stop()
