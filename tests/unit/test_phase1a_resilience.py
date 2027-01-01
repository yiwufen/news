"""Deterministic concurrency tests for Phase 1A retrieval resilience.

Covers Acceptance Cases 1-4 from docs/phase-1-concurrency-design.md plus
adversarial review regressions (P0-1 through P0-3, P1-1 through P1-5):
1. VectorIndex concurrent reload under 16 reader threads + versioned manifest
   atomic swap + safe rebuild + mid-batch embedding failure isolation.
2. Online 429 instant circuit trip (< 1s, zero 60s sleep), generation-tracked
   immunity against stale in-flight 200 wiping out a newer 429 trip, 400/422
   non-tripping client errors, and unhandled CLOSED exceptions tripping breaker.
3. Half-Open single-probe anti-thundering-herd + failed probe reopening.
4. CachedEmbeddingProvider compact array('f') storage, 20-thread singleflight,
   multi-text dedup + length check, no error caching, and fresh exception copies.
5. KnowledgeSearcher text-route explicit DENSE_RETRIEVAL_DEGRADED warning on
   OnlineCircuitOpenError (preventing Phase 1B cache poisoning).
6. ContinuousPipeline custom db_path vector index directory propagation.
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from src.knowledge_base import EntityRef, EvidenceSpan, KnowledgeUnit, SourceRef, TimeRef
from src.pipeline.continuous import ContinuousPipeline
from src.retrieval.embedding import OpenAICompatEmbedding
from src.retrieval.knowledge_search import KnowledgeSearcher, KnowledgeSearchRequest
from src.retrieval.reranker import SiliconFlowReranker
from src.retrieval.resilience import (
    CachedEmbeddingProvider,
    OnlineCircuitBreaker,
    OnlineCircuitOpenError,
)
from src.retrieval.vector_index import VectorIndex
from src.schemas.query import IntentType, make_query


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
        self.last_batch_len = 0
        self._lock = threading.Lock()

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self.delay > 0:
            time.sleep(self.delay)
        with self._lock:
            self.calls += 1
            self.last_batch_len = len(texts)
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
# Case 1 + P0-3: VectorIndex atomic manifest reload, safe rebuild, batch isolation
# ---------------------------------------------------------------------------


def test_vector_index_concurrent_reload_no_torn_reads_or_crashes(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "news.db")
    provider = _DeterministicProvider(delay=0.002)

    writer = VectorIndex(db_path, provider)
    base_units = [_make_unit(f"ku_{i}", f"event {i}") for i in range(10)]
    writer.index_units(base_units)
    assert (tmp_path / "vector_db" / "manifest.json").exists()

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
            time.sleep(0.02)
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=5.0)

    assert not errors, f"Concurrent VectorIndex read errors: {errors}"
    assert reader.indexed_count() == 25


def test_vector_index_rebuild_and_mid_batch_failure_preserve_live_snapshot(
    tmp_path: Path,
) -> None:
    db_path = str(tmp_path / "news.db")
    good_provider = _DeterministicProvider()
    idx = VectorIndex(db_path, good_provider)
    base = [_make_unit(f"ku_{i}", f"event {i}") for i in range(4)]
    idx.index_units(base)
    assert idx.indexed_count() == 4

    # Mid-batch failure in index_units must not pollute live snapshot
    class _FailOnSecondBatch:
        model_name = "fake-bge"  # Same space, isolate the mid-batch failure.
        dim = 4

        def __init__(self) -> None:
            self.n = 0

        def embed(self, texts: list[str]) -> list[list[float]]:
            self.n += 1
            if self.n >= 2:
                raise RuntimeError("batch 2 boom")
            return [[1.0, 0.0, 0.0, 0.0] for _ in texts]

    idx._provider = _FailOnSecondBatch()
    extra = [_make_unit(f"ku_new_{i}", f"new {i}") for i in range(4)]
    with pytest.raises(RuntimeError, match="batch 2 boom"):
        idx.index_units(extra, batch_size=2)
    assert idx.indexed_count() == 4
    assert len(idx._id_map) == 4

    # Failed rebuild must keep live on-disk manifest and reader intact
    reader = VectorIndex(db_path, good_provider)
    assert reader.indexed_count() == 4
    with pytest.raises(RuntimeError, match="batch 2 boom"):
        idx.rebuild(base + extra, batch_size=2)
    assert reader.indexed_count() == 4

    # Successful atomic rebuild swaps to new generation cleanly
    idx._provider = good_provider
    assert idx.rebuild(base + extra, batch_size=4) == 8
    assert reader.indexed_count() == 8


# ---------------------------------------------------------------------------
# Case 2 + P0-2 + P1-1: Online 429 trip, generation immunity, 400 non-tripping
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


def test_stale_inflight_200_cannot_wipe_out_newer_429_trip() -> None:
    """P0-2: Two concurrent calls enter CLOSED; #1 hits 429, then #2 finishes 200 -> MUST stay OPEN."""
    clock = _FakeClock()
    breaker = OnlineCircuitBreaker(name="gen-test", cooldown_seconds=30.0, clock=clock)

    t2_entered = threading.Event()
    t1_tripped = threading.Event()
    errors: list[BaseException] = []

    def slow_success_worker() -> None:
        try:
            with breaker.guard():
                t2_entered.set()
                assert t1_tripped.wait(timeout=2.0)
                # Returns normally (200) AFTER breaker was opened by thread 1
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    t2 = threading.Thread(target=slow_success_worker)
    t2.start()
    assert t2_entered.wait(timeout=2.0)

    # Thread 1 trips circuit on 429
    with pytest.raises(RuntimeError):
        with breaker.guard() as g:
            g.record_rate_limit(20.0)
            raise RuntimeError("429")
    assert breaker.state == "open"
    t1_tripped.set()
    t2.join(timeout=2.0)

    assert not errors
    # Breaker MUST STILL BE OPEN — stale 200 must NOT reset it!
    assert breaker.state == "open"
    with pytest.raises(OnlineCircuitOpenError):
        with breaker.guard():
            pass


def test_unhandled_closed_exceptions_trip_breaker_and_400_does_not(monkeypatch) -> None:
    clock = _FakeClock()
    breaker = OnlineCircuitBreaker(name="closed-exc", failure_threshold=2, clock=clock)

    for _ in range(2):
        with pytest.raises(ValueError):
            with breaker.guard():
                raise ValueError("unexpected parse error")
    assert breaker.state == "open"

    # HTTP 400 client error must fail fast WITHOUT opening the global breaker
    monkeypatch.setenv("OPENAI_EMBEDDING_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("OPENAI_EMBEDDING_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_EMBEDDING_MODEL", "BAAI/bge-m3")

    breaker2 = OnlineCircuitBreaker(name="emb-400", failure_threshold=2, clock=clock)
    client = httpx.Client(
        transport=httpx.MockTransport(lambda req: httpx.Response(400, text="bad input"))
    )
    emb = OpenAICompatEmbedding(online=True, client=client, circuit_breaker=breaker2)
    for _ in range(5):
        with pytest.raises(RuntimeError, match="client error \\(400\\)"):
            emb.embed(["bad"])
    assert breaker2.state == "closed"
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
# Case 3: Half-Open single-probe anti-thundering-herd + failed probe reopen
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
    time.sleep(0.05)
    release_probe.set()

    for t in threads:
        t.join(timeout=5.0)

    assert allowed_count["n"] == 1, "Half-open must let exactly ONE probe through"
    assert rejected_count["n"] == 19
    assert breaker.state == "closed"

    # Failed probe must reopen breaker
    breaker.record_failure()
    clock.advance(11.0)
    with pytest.raises(RuntimeError):
        with breaker.guard():
            raise RuntimeError("probe boom")
    assert breaker.state == "open"


# ---------------------------------------------------------------------------
# Case 4 + P1-2: CachedEmbeddingProvider singleflight, dedup, compact storage
# ---------------------------------------------------------------------------


def test_cached_embedding_singleflight_dedup_and_error_recovery() -> None:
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
    assert provider.calls == 1
    outputs[0][0] = 999.0
    fresh = cached.embed(["宁德时代"])[0]
    assert fresh[0] != 999.0
    assert provider.calls == 1

    # Multi-text batch deduplicates repeated misses
    batch_res = cached.embed(["宁德时代", "比亚迪", "比亚迪", "特斯拉"])
    assert len(batch_res) == 4
    assert batch_res[1] == batch_res[2]
    assert provider.last_batch_len == 2  # only "比亚迪" and "特斯拉" sent upstream

    # Failures must never be cached and concurrent followers get independent exception objects
    class _FlakyProvider:
        model_name = "flaky"
        dim = 2

        def __init__(self) -> None:
            self.calls = 0

        def embed(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            if self.calls == 1:
                time.sleep(0.03)
                raise OnlineCircuitOpenError("circuit open")
            return [[1.0, 0.0] for _ in texts]

    flaky = _FlakyProvider()
    cached_flaky = CachedEmbeddingProvider(flaky, maxsize=16)
    caught: list[BaseException] = []
    b2 = threading.Barrier(4)

    def err_worker() -> None:
        b2.wait()
        try:
            cached_flaky.embed(["比亚迪"])
        except OnlineCircuitOpenError as exc:
            with lock:
                caught.append(exc)

    err_threads = [threading.Thread(target=err_worker) for _ in range(4)]
    for t in err_threads:
        t.start()
    for t in err_threads:
        t.join(timeout=5.0)

    assert len(caught) == 4
    assert len({id(e) for e in caught}) == 4  # distinct exception instances per thread
    assert cached_flaky.embed(["比亚迪"]) == [[1.0, 0.0]]
    assert flaky.calls == 2


# ---------------------------------------------------------------------------
# P0-1: Text-route _dense_search surfaces DENSE_RETRIEVAL_DEGRADED warning
# ---------------------------------------------------------------------------


def test_text_route_dense_circuit_open_emits_degraded_warning(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("KNOWLEDGE_RERANK_DISABLED", "1")
    monkeypatch.delenv("OPENAI_EMBEDDING_API_KEY", raising=False)
    db_path = str(tmp_path / "news.db")
    searcher = KnowledgeSearcher(db_path, online=True)

    class _OpenVectorIndex:
        def search(self, query_text: str, *, top_k: int = 20):
            raise OnlineCircuitOpenError("embedding circuit open")

    searcher._vector_index = _OpenVectorIndex()  # type: ignore[assignment]
    q = make_query(entities=["未知主题"], intent=IntentType.TOPIC_RESEARCH)
    res = searcher.search(KnowledgeSearchRequest(structured_query=q, top_k=10))

    assert any(w.get("code") == "DENSE_RETRIEVAL_DEGRADED" for w in res.warnings)
    assert res.applied_filters.get("dense_retrieval") == "degraded"
    searcher.close()


# ---------------------------------------------------------------------------
# ContinuousPipeline custom db_path vector index propagation
# ---------------------------------------------------------------------------


def test_continuous_pipeline_uses_custom_db_path_for_vector_index(
    tmp_path: Path,
) -> None:
    custom_db = str(tmp_path / "custom" / "news.db")
    pipeline = ContinuousPipeline(
        db_path=custom_db,
        graph_enabled=False,
        embedding_provider=_DeterministicProvider(),
        description_generator=False,
    )
    assert pipeline._vector_index is not None
    assert pipeline._vector_index._vec_dir == tmp_path / "custom" / "vector_db"


def test_vector_space_identity_and_legacy_guard(tmp_path, caplog):
    import json

    path = str(tmp_path / "news.db")
    unit_a, unit_b = _make_unit("a", "alpha"), _make_unit("b", "beta")
    model_a = _DeterministicProvider()
    model_b = _DeterministicProvider()
    model_b.model_name = "model-B"
    model_c = _DeterministicProvider()
    model_c.model_name = "model-C"
    model_c.dim = 2
    model_c.embed = lambda texts: [[1., 2.] for _ in texts]
    reader = VectorIndex(path, model_a)
    reader.index_units([unit_a])
    manifest = tmp_path / "vector_db" / "manifest.json"
    before = manifest.read_bytes()
    for provider in [model_b, model_c]:
        index = VectorIndex(path, provider)
        with pytest.raises(RuntimeError, match="rebuild"):
            index.index_units([unit_b])
        with pytest.raises(RuntimeError, match="rebuild"):
            index.search("beta")
        with pytest.raises(RuntimeError, match="rebuild"):
            index.score_ids("beta", ["a"])
        assert manifest.read_bytes() == before
    model_a.embed = lambda texts: [[1., 2.] for _ in texts]
    with pytest.raises(RuntimeError, match="rebuild"):
        reader.index_units([unit_b])
    assert manifest.read_bytes() == before
    legacy = json.loads(before)
    del legacy["embedding_space"]
    manifest.write_text(json.dumps(legacy))
    old = VectorIndex(path, _DeterministicProvider())
    assert old.search("alpha") and "unverified" in caplog.text
    with pytest.raises(RuntimeError, match="rebuild"):
        old.index_units([unit_b])
    assert VectorIndex(path, model_b).rebuild([unit_a, unit_b]) == 2
    with pytest.raises(RuntimeError, match="rebuild"):
        old.index_units([unit_a])


class _Axes:
    dim = 2

    def __init__(self, model="A"):
        self.model_name = model

    def embed(self, texts):
        return [[1., 0.] if text.startswith("a") else [0., 1.] for text in texts]


def _publish(path, name, model, rebuild, paused, resume, results):
    import src.retrieval.vector_index as module

    replace = module._atomic_replace

    def pause(src, dst):
        replace(src, dst)
        if name == "a" and Path(dst).name.startswith("id_map."):
            paused.set()
            assert resume.wait(30)

    module._atomic_replace = pause
    writer = VectorIndex(path, _Axes(model))
    try:
        (writer.rebuild if rebuild else writer.index_units)([_make_unit(name, name)])
        results.put("ok")
    except RuntimeError as error:
        results.put(str(error))


@pytest.mark.parametrize("model,rebuild", [("A", False), ("B", False), ("B", True)])
def test_multiprocess_publication(tmp_path, model, rebuild):
    import multiprocessing

    ctx = multiprocessing.get_context("spawn")
    path = str(tmp_path / "news.db")
    paused, resume, results = ctx.Event(), ctx.Event(), ctx.Queue()
    first, second = [
        ctx.Process(target=_publish, args=(path, name, role, full, paused, resume, results))
        for name, role, full in [("a", "A", False), ("b", model, rebuild)]
    ]
    first.start()
    try:
        assert paused.wait(20)
        second.start()
        second.join(15)
        assert second.exitcode == 0
        outcome = results.get(timeout=3)
    finally:
        resume.set()
        first.join(10)
    assert first.exitcode == 0 and results.get(timeout=3) == "ok"
    reader = VectorIndex(path, _Axes())
    assert reader.search("a")[0] == ("a", 1.0)
    assert "busy" in outcome
    if model == "A":
        retry = VectorIndex(path, _Axes())
        assert retry.index_units([_make_unit("b", "b")]) == 1
        assert reader.search("b")[0] == ("b", 1.0)
        assert reader.search("a")[0] == ("a", 1.0)
    else:
        with pytest.raises(RuntimeError, match="rebuild"):
            VectorIndex(path, _Axes(model)).index_units([_make_unit("b", "b")])


def test_publication_interrupted_rollback_and_alignment(tmp_path, monkeypatch):
    import json
    import src.retrieval.vector_index as module

    path = str(tmp_path / "news.db")
    directory = tmp_path / "vector_db"
    manifest = directory / "manifest.json"
    writer = VectorIndex(path, _Axes())
    a, b = _make_unit("a", "a"), _make_unit("b", "b")
    writer.index_units([a])
    original = manifest.read_bytes()
    reader = VectorIndex(path, _Axes())
    assert reader.search("a")[0] == ("a", 1.)
    other = directory / "faiss.0.index"
    other.write_bytes(b"unknown")
    replace = module._atomic_replace

    def fail(src, dst):
        if Path(dst) == manifest:
            raise OSError()
        replace(src, dst)

    with monkeypatch.context() as patch:
        patch.setattr(module, "_atomic_replace", fail)
        with pytest.raises(OSError):
            writer.index_units([b])
    assert manifest.read_bytes() == original and reader.indexed_count() == 1
    orphans = {p: p.read_bytes() for p in directory.glob("*.index")}
    assert writer.index_units([b]) == 1 and reader.indexed_count() == 2
    assert all(p.read_bytes() == data for p, data in orphans.items())
    manifest.write_bytes(original)
    assert reader.indexed_count() == 1
    data = json.loads(original)
    (directory / data["id_map_file"]).write_text('{"99":"a"}')
    with pytest.raises(RuntimeError):
        VectorIndex(path, _Axes()).index_units([b])
    assert manifest.read_bytes() == original


@pytest.mark.parametrize("action", ["search", "index_units", "rebuild"])
def test_wrong_dimension_does_not_poison_instance(tmp_path, monkeypatch, action):
    from src.offline_health import InvalidEmbedding

    monkeypatch.setenv("EMBEDDING_BASE_URL", "https://synthetic.invalid")
    monkeypatch.setenv("EMBEDDING_API_KEY", "fake")
    monkeypatch.setenv("EMBEDDING_MODEL", "A")
    values = iter([("A", 2), ("A", 3), ("wrong-model", 2), ("A", 2)])

    def respond(request):
        model, size = next(values)
        return httpx.Response(200, json={"model": model, "data": [{"index": 0, "embedding": [1.] * size}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(httpx, "post", client.post)
        path = str(tmp_path / "news.db")
        VectorIndex(path, OpenAICompatEmbedding()).index_units([_make_unit("a", "a")])
        provider = OpenAICompatEmbedding()
        index = VectorIndex(path, provider)
        arg = "a" if action == "search" else [_make_unit("b", "b")]
        for _ in range(2):
            with pytest.raises(InvalidEmbedding):
                getattr(index, action)(arg)
        assert getattr(index, action)(arg)
        assert provider.dim == 2
