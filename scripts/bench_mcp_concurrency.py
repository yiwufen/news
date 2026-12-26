"""Local deterministic concurrency benchmark for Phase 1 MCP resilience.

Verifies under simulated 50-way concurrency (no external network/LLM required):
1. Hot-entity stampede (50 concurrent identical queries) coalesces into 1
   backend execution via AsyncSingleflight + VersionedByteLRUCache.
2. Heavy-lane flood (20 concurrent TOPIC_RESEARCH calls) triggers bounded load
   shedding without starving parallel fast-lane (expand_graph_detail) calls.

Run:
    uv run python scripts/bench_mcp_concurrency.py
"""

from __future__ import annotations

import asyncio
import statistics
import tempfile
import time
from pathlib import Path
from unittest import mock

from src.mcp_resilience import (
    AsyncSingleflight,
    BulkheadPool,
    CorpusEpochReader,
    LaneConfig,
    VersionedByteLRUCache,
)
from src.mcp_server import create_server


async def _run_benchmark() -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = str(Path(tmpdir) / "bench.db")
        cache = VersionedByteLRUCache()
        epoch_reader = CorpusEpochReader(db_path, ttl_seconds=5.0)
        sf = AsyncSingleflight()
        bulkhead = BulkheadPool(
            configs={
                "market": LaneConfig(max_concurrency=32, max_queue=64, acquire_timeout=3.0),
                "fast": LaneConfig(max_concurrency=8, max_queue=16, acquire_timeout=5.0),
                "standard": LaneConfig(max_concurrency=8, max_queue=24, acquire_timeout=10.0),
                "heavy": LaneConfig(max_concurrency=3, max_queue=6, acquire_timeout=0.5),
            }
        )
        server = create_server(
            db_path=db_path,
            cache=cache,
            epoch_reader=epoch_reader,
            singleflight=sf,
            bulkhead=bulkhead,
        )
        search_tool = server._tool_manager.get_tool("search_knowledge")
        expand_tool = server._tool_manager.get_tool("expand_graph_detail")
        assert search_tool is not None and expand_tool is not None
        search_fn = search_tool.fn
        expand_fn = expand_tool.fn

        backend_calls = {"search": 0, "expand": 0}

        def fake_pipeline(**kwargs):
            backend_calls["search"] += 1
            intent = kwargs["structured_query"].intent.value
            time.sleep(0.15 if intent == "TOPIC_RESEARCH" else 0.08)
            res = mock.MagicMock()
            res.to_dict.return_value = {
                "knowledge_units": [{"ku_id": "ku_hot_1"}],
                "entities": [],
                "event_clusters": [],
                "total_count": 1,
                "errors": [],
                "warnings": [],
            }
            return res

        def fake_expand(**kwargs):
            backend_calls["expand"] += 1
            time.sleep(0.01)
            return {"nodes": [], "edges": [], "paths": [], "clusters_overview": []}

        with (
            mock.patch("src.orchestration.graph.run_pipeline", side_effect=fake_pipeline),
            mock.patch("src.orchestration.graph.expand_graph_detail", side_effect=fake_expand),
        ):
            # --- Scenario 1: 50-way hot-entity stampede ---
            t0 = time.perf_counter()

            async def one_hot() -> float:
                s = time.perf_counter()
                res = await search_fn(entities=["宁德时代"], intent="ENTITY_OVERVIEW")
                assert "error" not in res
                return (time.perf_counter() - s) * 1000

            latencies = await asyncio.gather(*(one_hot() for _ in range(50)))
            wall_ms = (time.perf_counter() - t0) * 1000
            assert backend_calls["search"] == 1, f"Expected 1 backend call, got {backend_calls['search']}"

            # Second wave: pure L1 cache hit
            latencies_cached = await asyncio.gather(*(one_hot() for _ in range(50)))
            assert backend_calls["search"] == 1

            print(
                f"[Scenario 1: 50x Hot Entity] wall={wall_ms:.1f}ms "
                f"backend_calls={backend_calls['search']} "
                f"p50={statistics.median(latencies):.1f}ms "
                f"p95={sorted(latencies)[47]:.1f}ms | "
                f"cached_p95={sorted(latencies_cached)[47]:.2f}ms"
            )

            # --- Scenario 2: Heavy-lane flood (20 distinct TOPIC_RESEARCH) + 10 fast expands ---
            async def one_heavy(i: int) -> dict:
                return await search_fn(entities=[f"主题_{i}"], intent="TOPIC_RESEARCH")

            async def one_fast(i: int) -> float:
                s = time.perf_counter()
                res = await expand_fn(cluster_ids=[f"c_{i}"])
                assert "error" not in res
                return (time.perf_counter() - s) * 1000

            heavy_tasks = [asyncio.create_task(one_heavy(i)) for i in range(20)]
            await asyncio.sleep(0.02)
            fast_latencies = await asyncio.gather(*(one_fast(i) for i in range(10)))
            heavy_results = await asyncio.gather(*heavy_tasks)

            shed_count = sum(1 for r in heavy_results if r.get("retryable") is True)
            ok_count = sum(1 for r in heavy_results if "error" not in r)
            assert shed_count > 0, "Expected bounded queue load shedding under heavy flood"
            assert max(fast_latencies) < 150.0, f"Fast lane starved: max={max(fast_latencies):.1f}ms"

            print(
                f"[Scenario 2: Heavy Flood + Fast Isolation] "
                f"heavy_ok={ok_count} heavy_shed={shed_count} | "
                f"fast_p95={sorted(fast_latencies)[8]:.1f}ms fast_max={max(fast_latencies):.1f}ms"
            )
            print("BENCHMARK PASS")


if __name__ == "__main__":
    asyncio.run(_run_benchmark())
