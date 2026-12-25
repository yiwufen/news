"""Deterministic concurrency tests for Phase 1A retrieval resilience.

Covers Acceptance Cases 1-4 from docs/phase-1-concurrency-design.md:
1. VectorIndex concurrent reload under 16 reader threads + background saves:
   zero NoneType crashes and zero torn index/id_map reads.
2. Online 429 instant circuit trip (< 1s, zero 60s sleep) for both Embedding
   and Reranker; subsequent 20 concurrent calls hit 0 upstream requests.
3. Half-Open single-probe anti-thundering-herd: when cooldown expires and 20
   threads arrive together, exactly 1 probe hits upstream while 19 fast-fail.
4. CachedEmbeddingProvider thread-level singleflight (20 threads -> 1 upstream
   call), no caching of errors, and copy isolation.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from src.knowledge_base import EntityRef, EvidenceSpan, KnowledgeUnit, SourceRef, TimeRef
from src.retrieval.embedding import OpenAICompatEmbedding
from src.retrieval.reranker import SiliconFlowReranker
from src.retrieval.resilience import (
    CachedEmbeddingProvider,
    OnlineCircuitBreaker,
    OnlineCircuitOpenError,
)
from src.retrieval.vector_index import VectorIndex


class _FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self._now = start
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._now += seconds


class _DeterministicProvider:
    """Fast deterministic embedding provider mapping text to orthogonal unit vectors."""

    model_name = "fake-bge"
    dim = 4

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.calls = 0
        self._lock = threading.Lock()

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self.delay > 0:
            time.sleep(self.delay)
        with self._lock:
            self.calls += 1
        out: list[list[float]] = []
        for t in texts:
            h = abs(hash(t)) % 4
            vec = [0.0, 0.0, 0.0, 0.0]
            vec[h] = 1.0
            out.append(vec)
        return out


def _make_unit(ku_id: str, summary: str) -> KnowledgeUnit:
    now = datetime.now(UTC)
    return KnowledgeUnit(
        ku_id=ku_id,
        unit_kind="event",
        unit_type="disclosure",
        summary=summary,
        entities=[EntityRef(mention="宁德时代")],
        source=SourceRef(doc_id=f"doc_{ku_id}", source_name="test"),
        evidence=[EvidenceSpan(text=summary)],
        time=TimeRef(event_time=now, published_at=now, extracted_at=now),
        confidence=0.9,
        conflict_status="none",
        status="active",
    )


# ---------------------------------------------------------------------------
# Case 1: VectorIndex concurrent reload (16 readers + background writer)
# ---------------------------------------------------------------------------


def test_vector_index_concurrent_reload_no_torn_reads_or_crashes(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "news.db")
    provider = _DeterministicProvider(delay=0.002)

    writer = VectorIndex(db_path, provider)
    base_units = [_make_unit(f"ku_{i}", f"event {i}") for i in range(10)]
    writer.index_units(base_units)

    reader = VectorIndex(db_path, provider)
    assert reader.indexed_count() == 10

    errors: list[BaseException] = []
    stop = threading.Event()
    valid_ids = {f"ku_{i}" for i in range(25)}

    def reader_worker() -> None:
        try:
            while not stop.is_set():
                hits = reader.search("event 1", top_k=5)
                assert hits, "Expected non-empty search results during reload"
                for ku_id, _score in hits:
                    assert ku_id in valid_ids
                scored = reader.score_ids("event 1", ["ku_0", "ku_1", "ku_2"])
                assert set(scored.keys()) == {"ku_0", "ku_1", "ku_2"}
        except BaseException as exc:  # pragma: no cover - test failure capture
            errors.append(exc)

    threads = [threading.Thread(target=reader_worker) for _ in range(16)]
    for t in threads:
        t.start()

    try:
        for batch_idx in range(3):
            extra = [
                _make_unit(f"ku_{10 + batch_idx * 5 + j}", f"event {10 + batch_idx * 5 + j}")
                for j in range(5)
            ]
            writer.index_units(extra)
            # Nudge mtime to guarantee reload detection on coarse Windows clocks
            idx_path = tmp_path / "vector_db" / "faiss.index"
            st = idx_path.stat()
            os.utime(idx_path, (st.st_atime + batch_idx + 2, st.st_mtime + batch_idx + 2))
            time.sleep(0.02)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=5.0)

    assert not errors, f"Concurrent VectorIndex read errors: {errors}"
    assert reader.indexed_count() == 25


# ---------------------------------------------------------------------------
# Case 2: Online 429 instant circuit trip (< 1s, zero 60s sleep)
# ---------------------------------------------------------------------------


def test_online_embedding_429_trips_circuit_immediately_without_sleep(
    monkeypatch,
) -> None:
    monkeypatch.setenv("OPENAI_EMBEDDING_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("OPENAI_EMBEDDING_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_EMBEDDING_MODEL", "BAAI/bge-m3")

    calls = {"n": 0}
    lock = threading.Lock()

    def handler(request: httpx.Request) -> httpx.Response:
        with lock:
            calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "15"}, text="rate limited")

    clock = _FakeClock()
    breaker = OnlineCircuitBreaker(name="emb-test", clock=clock)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    emb = OpenAICompatEmbedding(online=True, client=client, circuit_breaker=breaker)

    t0 = time.perf_counter()
    with pytest.raises(RuntimeError, match="429"):
        emb.embed(["宁德时代"])
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.0, f"429 should fail fast, took {elapsed:.2f}s"
    assert calls["n"] == 1
    assert breaker.state == "open"

    # Next 20 concurrent calls must fail fast without hitting upstream at all.
    results: list[str] = []

    def worker() -> None:
        try:
            emb.embed(["比亚迪"])
        except OnlineCircuitOpenError:
            results.append("open")

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(results) == 20
    assert calls["n"] == 1
    client.close()


def test_online_reranker_429_trips_circuit_immediately(monkeypatch) -> None:
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sk-test")
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429, headers={"Retry-After": "20"}, text="rate limited")

    clock = _FakeClock()
    breaker = OnlineCircuitBreaker(name="rerank-test", clock=clock)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    reranker = SiliconFlowReranker(online=True, client=client, circuit_breaker=breaker)

    t0 = time.perf_counter()
    with pytest.raises(RuntimeError, match="429"):
        reranker.rerank("宁德时代", ["doc1", "doc2"])
    assert time.perf_counter() - t0 < 1.0
    assert calls["n"] == 1

    with pytest.raises(OnlineCircuitOpenError):
        reranker.rerank("宁德时代", ["doc1"])
    assert calls["n"] == 1
    client.close()


# ---------------------------------------------------------------------------
# Case 3: Half-Open single-probe anti-thundering-herd
# ---------------------------------------------------------------------------


def test_circuit_breaker_half_open_allows_only_single_probe() -> None:
    clock = _FakeClock()
    breaker = OnlineCircuitBreaker(
        name="probe-test",
        failure_threshold=1,
        cooldown_seconds=10.0,
        clock=clock,
    )
    breaker.record_failure()
    assert breaker.state == "open"

    # Advance past cooldown -> HALF_OPEN
    clock.advance(11.0)
    assert breaker.state == "half_open"

    barrier = threading.Barrier(20)
    probe_started = threading.Event()
    release_probe = threading.Event()
    allowed_count = {"n": 0}
    rejected_count = {"n": 0}
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            with breaker.guard():
                with lock:
                    allowed_count["n"] += 1
                probe_started.set()
                release_probe.wait(timeout=2.0)
        except OnlineCircuitOpenError:
            with lock:
                rejected_count["n"] += 1

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()

    assert probe_started.wait(timeout=2.0)
    # Give other 19 threads time to hit guard() while probe is in flight
    time.sleep(0.05)
    release_probe.set()

    for t in threads:
        t.join(timeout=5.0)

    assert allowed_count["n"] == 1, "Half-open must let exactly ONE probe through"
    assert rejected_count["n"] == 19
    assert breaker.state == "closed"


# ---------------------------------------------------------------------------
# Case 4: CachedEmbeddingProvider singleflight + no error caching + isolation
# ---------------------------------------------------------------------------


def test_cached_embedding_singleflight_and_error_recovery() -> None:
    barrier = threading.Barrier(20)
    provider = _DeterministicProvider(delay=0.05)
    cached = CachedEmbeddingProvider(provider, maxsize=64)

    outputs: list[list[float]] = []
    lock = threading.Lock()

    def worker() -> None:
        barrier.wait()
        vec = cached.embed(["宁德时代"])[0]
        with lock:
            outputs.append(vec)

    threads = [threading.Thread(target=worker) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(outputs) == 20
    assert provider.calls == 1, f"Expected 1 upstream call via singleflight, got {provider.calls}"
    # Mutating caller's copy must not corrupt cached vector
    outputs[0][0] = 999.0
    fresh = cached.embed(["宁德时代"])[0]
    assert fresh[0] != 999.0
    assert provider.calls == 1

    # Failures must never be cached
    class _FlakyProvider:
        model_name = "flaky"
        dim = 2

        def __init__(self) -> None:
            self.calls = 0

        def embed(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("transient boom")
            return [[1.0, 0.0] for _ in texts]

    flaky = _FlakyProvider()
    cached_flaky = CachedEmbeddingProvider(flaky, maxsize=16)
    with pytest.raises(RuntimeError, match="transient boom"):
        cached_flaky.embed(["比亚迪"])
    assert cached_flaky.embed(["比亚迪"]) == [[1.0, 0.0]]
    assert flaky.calls == 2
