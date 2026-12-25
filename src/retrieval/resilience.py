"""Thread-safe online resilience primitives for retrieval inference clients.

Provides:
- ``OnlineCircuitBreaker``: CLOSED / OPEN / HALF_OPEN breaker with single-probe
  half-open recovery (no thundering herd) and immediate 429 trip support.
- ``CachedEmbeddingProvider``: thread-safe LRU vector cache + per-key
  threading singleflight wrapper around any ``EmbeddingProvider``.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator

from src.retrieval.embedding import EmbeddingProvider

logger = logging.getLogger(__name__)


class OnlineCircuitOpenError(RuntimeError):
    """Raised when an online inference circuit breaker is open."""


class OnlineCircuitBreaker:
    """Thread-safe circuit breaker with single-probe HALF_OPEN recovery.

    State transitions:
    - CLOSED -> OPEN: after ``failure_threshold`` consecutive failures, OR
      immediately on ``record_rate_limit()`` (HTTP 429).
    - OPEN -> HALF_OPEN: once ``monotonic() >= open_until``, exactly ONE caller
      acquires the probe slot (``_probe_in_flight = True``); all concurrent
      callers continue failing fast until the probe completes.
    - HALF_OPEN -> CLOSED: probe succeeds.
    - HALF_OPEN -> OPEN: probe fails or raises.
    """

    def __init__(
        self,
        *,
        name: str = "inference",
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        rate_limit_min_cooldown: float = 10.0,
        rate_limit_max_cooldown: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        self._name = name
        self._failure_threshold = failure_threshold
        self._cooldown_seconds = cooldown_seconds
        self._rl_min = rate_limit_min_cooldown
        self._rl_max = rate_limit_max_cooldown
        self._clock = clock

        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._open_until = 0.0
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        with self._lock:
            now = self._clock()
            if now < self._open_until:
                return "open"
            if self._probe_in_flight:
                return "half_open"
            if self._open_until > 0.0 and now >= self._open_until:
                return "half_open"
            return "closed"

    def acquire(self) -> bool:
        """Try to enter the breaker.

        Returns True if the caller may proceed (either CLOSED or the sole
        HALF_OPEN probe); returns False if the breaker is OPEN or a probe is
        already in flight.
        """
        with self._lock:
            now = self._clock()
            if self._open_until > 0.0:
                if now < self._open_until:
                    return False
                # Cooldown expired: allow exactly ONE probe through.
                if self._probe_in_flight:
                    return False
                self._probe_in_flight = True
                return True
            return True

    def record_success(self) -> None:
        """Reset breaker to CLOSED and release any probe slot."""
        with self._lock:
            self._consecutive_failures = 0
            self._open_until = 0.0
            self._probe_in_flight = False

    def record_failure(self, *, is_probe: bool = False) -> None:
        """Record a non-429 failure; open immediately if this was a probe."""
        with self._lock:
            was_probe = self._probe_in_flight or is_probe
            self._probe_in_flight = False
            self._consecutive_failures += 1
            if was_probe or self._consecutive_failures >= self._failure_threshold:
                self._open_until = self._clock() + self._cooldown_seconds
                self._consecutive_failures = 0
                logger.warning(
                    "Online circuit '%s' opened for %.1fs",
                    self._name,
                    self._cooldown_seconds,
                )

    def record_rate_limit(self, retry_after_seconds: float | None = None) -> None:
        """Immediately open the breaker on HTTP 429 (zero sleep)."""
        cooldown = (
            retry_after_seconds
            if retry_after_seconds is not None
            else self._cooldown_seconds
        )
        cooldown = max(self._rl_min, min(self._rl_max, float(cooldown)))
        with self._lock:
            self._probe_in_flight = False
            self._consecutive_failures = 0
            self._open_until = self._clock() + cooldown
            logger.warning(
                "Online circuit '%s' opened immediately on 429 for %.1fs",
                self._name,
                cooldown,
            )

    def release_probe_on_abort(self) -> None:
        """Release probe flag if caller aborted without recording outcome."""
        with self._lock:
            if self._probe_in_flight:
                self._probe_in_flight = False
                self._open_until = self._clock() + self._cooldown_seconds

    @contextmanager
    def guard(self) -> Iterator[None]:
        """Context manager enforcing fail-fast and guaranteeing probe release."""
        if not self.acquire():
            raise OnlineCircuitOpenError(
                f"Online circuit '{self._name}' is open; fast-failing to degraded path"
            )
        recorded = False
        try:
            yield
            self.record_success()
            recorded = True
        except BaseException:
            # Caller may have already invoked record_rate_limit / record_failure.
            if not recorded:
                with self._lock:
                    if self._probe_in_flight:
                        self._probe_in_flight = False
                        self._open_until = self._clock() + self._cooldown_seconds
            raise


@dataclass
class _EmbeddingFlight:
    """In-flight singleflight slot for one embedding text."""

    event: threading.Event
    vector: tuple[float, ...] | None = None
    error: BaseException | None = None


class CachedEmbeddingProvider:
    """Thread-safe LRU vector cache + per-key singleflight around an EmbeddingProvider.

    - Only successful vectors are cached; errors are never cached.
    - Concurrent threads embedding the same text coalesce into a single upstream
      ``embed([text])`` call.
    - Returns fresh ``list[float]`` copies so callers cannot mutate cached state.
    """

    def __init__(
        self,
        provider: EmbeddingProvider,
        *,
        maxsize: int = 4096,
    ) -> None:
        self._provider = provider
        self._maxsize = max(1, maxsize)
        self._lock = threading.Lock()
        self._cache: OrderedDict[tuple[str, str], tuple[float, ...]] = OrderedDict()
        self._inflight: dict[tuple[str, str], _EmbeddingFlight] = {}
        self._hits = 0
        self._misses = 0

    @property
    def dim(self) -> int:
        return self._provider.dim

    @property
    def model_name(self) -> str:
        return self._provider.model_name

    @property
    def stats(self) -> dict[str, int]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "size": len(self._cache),
                "maxsize": self._maxsize,
            }

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()

    def _put_cached_locked(
        self, key: tuple[str, str], vec: tuple[float, ...]
    ) -> None:
        self._cache[key] = vec
        self._cache.move_to_end(key)
        while len(self._cache) > self._maxsize:
            self._cache.popitem(last=False)

    def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if len(texts) == 1:
            return [self._embed_single(texts[0])]

        # Multi-text calls: serve hits from cache, fetch remaining unique misses in one batch.
        model = self._provider.model_name
        results: list[list[float] | None] = [None] * len(texts)
        missing_indices: list[int] = []
        missing_texts: list[str] = []

        with self._lock:
            for i, text in enumerate(texts):
                key = (model, text)
                cached = self._cache.get(key)
                if cached is not None:
                    self._cache.move_to_end(key)
                    self._hits += 1
                    results[i] = list(cached)
                else:
                    self._misses += 1
                    missing_indices.append(i)
                    missing_texts.append(text)

        if missing_texts:
            fetched = self._provider.embed(missing_texts)
            with self._lock:
                for idx, text, vec in zip(missing_indices, missing_texts, fetched):
                    tup = tuple(vec)
                    self._put_cached_locked((model, text), tup)
                    results[idx] = list(tup)

        return [r for r in results if r is not None]

    def _embed_single(self, text: str) -> list[float]:
        key = (self._provider.model_name, text)
        flight: _EmbeddingFlight | None = None
        is_leader = False

        with self._lock:
            cached = self._cache.get(key)
            if cached is not None:
                self._cache.move_to_end(key)
                self._hits += 1
                return list(cached)
            existing = self._inflight.get(key)
            if existing is not None:
                flight = existing
            else:
                flight = _EmbeddingFlight(event=threading.Event())
                self._inflight[key] = flight
                self._misses += 1
                is_leader = True

        if not is_leader:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            if flight.vector is None:
                raise RuntimeError("Embedding singleflight completed without vector")
            return list(flight.vector)

        try:
            vectors = self._provider.embed([text])
            if not vectors:
                raise RuntimeError("Embedding provider returned empty vector list")
            tup = tuple(vectors[0])
            flight.vector = tup
            with self._lock:
                self._put_cached_locked(key, tup)
                self._inflight.pop(key, None)
            flight.event.set()
            return list(tup)
        except BaseException as exc:
            flight.error = exc
            with self._lock:
                self._inflight.pop(key, None)
            flight.event.set()
            raise
