"""Thread-safe online resilience primitives for retrieval inference clients.

Provides:
- ``parse_retry_after``: safe finite Retry-After parser shared by inference clients.
- ``OnlineCircuitBreaker``: generation-tracked CLOSED / OPEN / HALF_OPEN breaker
  with single-probe half-open recovery (no thundering herd), immunity to stale
  in-flight 200s wiping out a newer 429 trip, and immediate 429 trip support.
- ``CachedEmbeddingProvider``: compact ``array('f')`` thread-safe LRU vector cache
  + per-key threading singleflight wrapper around any ``EmbeddingProvider``.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from array import array
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator

from src.retrieval.embedding import EmbeddingProvider

logger = logging.getLogger(__name__)


def parse_retry_after(value: str | None) -> float | None:
    """Parse positive finite numeric Retry-After seconds, or return None."""
    if not value:
        return None
    try:
        parsed = float(value.strip())
    except ValueError:
        return None
    if not math.isfinite(parsed) or parsed <= 0:
        return None
    return parsed


class OnlineCircuitOpenError(RuntimeError):
    """Raised when an online inference circuit breaker is open."""


class _CircuitGuardContext:
    """Per-call handle yielded by ``OnlineCircuitBreaker.guard()``.

    Binds the caller's ``generation`` and ``is_probe`` ownership so stale
    in-flight responses cannot clear a newer circuit trip or steal another
    generation's HALF_OPEN probe slot.
    """

    def __init__(
        self,
        breaker: OnlineCircuitBreaker,
        generation: int,
        is_probe: bool,
    ) -> None:
        self._breaker = breaker
        self._generation = generation
        self._is_probe = is_probe
        self.handled = False

    def record_rate_limit(self, retry_after_seconds: float | None = None) -> None:
        self.handled = True
        self._breaker._record_rate_limit(
            retry_after_seconds,
            generation=self._generation,
            is_probe=self._is_probe,
        )

    def record_failure(self) -> None:
        self.handled = True
        self._breaker._record_failure(
            generation=self._generation,
            is_probe=self._is_probe,
        )

    def record_client_error(self) -> None:
        """Mark a non-tripping 4xx client error (e.g. 400/422) as handled.

        Releases the HALF_OPEN probe slot (without tripping OPEN) if this call
        happened to be the probe, and avoids incrementing failure counts.
        """
        self.handled = True
        self._breaker._release_probe_without_trip(
            generation=self._generation,
            is_probe=self._is_probe,
        )


class OnlineCircuitBreaker:
    """Thread-safe generation-tracked circuit breaker with single-probe HALF_OPEN.

    State transitions:
    - CLOSED -> OPEN: after ``failure_threshold`` consecutive failures, OR
      immediately on ``record_rate_limit()`` (HTTP 429). Each transition to
      OPEN increments ``_generation``.
    - OPEN -> HALF_OPEN: once ``monotonic() >= open_until``, exactly ONE caller
      acquires the probe slot (``_probe_in_flight = True``); all concurrent
      callers continue failing fast until the probe completes.
    - HALF_OPEN -> CLOSED: probe succeeds (matching ``_generation``).
    - HALF_OPEN -> OPEN: probe fails or raises (increments ``_generation``).
    - Stale in-flight completions (``gen != _generation``) are ignored on
      success so an old 200 never wipes out a newer 429 trip.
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
        self._generation = 0
        self._consecutive_failures = 0
        self._open_until: float | None = None
        self._probe_in_flight = False

    @property
    def state(self) -> str:
        with self._lock:
            if self._open_until is None:
                return "closed"
            now = self._clock()
            if now < self._open_until:
                return "open"
            return "half_open"

    def _acquire_token(self) -> tuple[bool, int, bool]:
        """Return ``(allowed, generation, is_probe)``."""
        with self._lock:
            if self._open_until is not None:
                now = self._clock()
                if now < self._open_until:
                    return False, self._generation, False
                if self._probe_in_flight:
                    return False, self._generation, False
                self._probe_in_flight = True
                return True, self._generation, True
            return True, self._generation, False

    def acquire(self) -> bool:
        """Simple boolean acquire (for callers not using ``guard()``)."""
        allowed, _, _ = self._acquire_token()
        return allowed

    def _record_success(self, *, generation: int, is_probe: bool) -> None:
        with self._lock:
            if generation != self._generation:
                # Stale in-flight request from before a newer trip — ignore.
                return
            if is_probe:
                self._probe_in_flight = False
                self._open_until = None
                self._consecutive_failures = 0
                return
            # CLOSED state normal success
            if self._open_until is None:
                self._consecutive_failures = 0

    def record_success(self) -> None:
        """Reset breaker to CLOSED (direct API for simple callers/tests)."""
        with self._lock:
            self._consecutive_failures = 0
            self._open_until = None
            self._probe_in_flight = False

    def _record_failure(self, *, generation: int, is_probe: bool) -> None:
        with self._lock:
            if generation != self._generation:
                return
            if is_probe:
                self._probe_in_flight = False
                self._generation += 1
                self._open_until = self._clock() + self._cooldown_seconds
                self._consecutive_failures = 0
                logger.warning(
                    "Online circuit '%s' half-open probe failed; reopened for %.1fs",
                    self._name,
                    self._cooldown_seconds,
                )
                return
            self._consecutive_failures += 1
            if self._consecutive_failures >= self._failure_threshold:
                self._generation += 1
                self._open_until = self._clock() + self._cooldown_seconds
                self._consecutive_failures = 0
                self._probe_in_flight = False
                logger.warning(
                    "Online circuit '%s' opened for %.1fs",
                    self._name,
                    self._cooldown_seconds,
                )

    def record_failure(self, *, is_probe: bool = False) -> None:
        """Record a non-429 failure (direct API for simple callers/tests)."""
        with self._lock:
            gen = self._generation
        self._record_failure(generation=gen, is_probe=is_probe)

    def _record_rate_limit(
        self,
        retry_after_seconds: float | None,
        *,
        generation: int,
        is_probe: bool,
    ) -> None:
        cooldown = (
            retry_after_seconds
            if retry_after_seconds is not None
            else self._cooldown_seconds
        )
        cooldown = max(self._rl_min, min(self._rl_max, float(cooldown)))
        with self._lock:
            now = self._clock()
            new_until = now + cooldown
            if generation != self._generation and self._open_until is not None:
                # Never shorten an already-longer newer cooldown window.
                if new_until <= self._open_until:
                    return
            self._generation += 1
            self._probe_in_flight = False
            self._consecutive_failures = 0
            self._open_until = new_until
            logger.warning(
                "Online circuit '%s' opened immediately on 429 for %.1fs",
                self._name,
                cooldown,
            )

    def record_rate_limit(self, retry_after_seconds: float | None = None) -> None:
        """Immediately open the breaker on HTTP 429 (zero sleep)."""
        with self._lock:
            gen = self._generation
        self._record_rate_limit(
            retry_after_seconds, generation=gen, is_probe=False
        )

    def _release_probe_without_trip(self, *, generation: int, is_probe: bool) -> None:
        with self._lock:
            if is_probe and generation == self._generation:
                self._probe_in_flight = False

    @contextmanager
    def guard(self) -> Iterator[_CircuitGuardContext]:
        """Context manager enforcing fail-fast, generation safety, and probe release."""
        allowed, gen, is_probe = self._acquire_token()
        if not allowed:
            raise OnlineCircuitOpenError(
                f"Online circuit '{self._name}' is open; fast-failing to degraded path"
            )
        ctx = _CircuitGuardContext(self, gen, is_probe)
        try:
            yield ctx
            if not ctx.handled:
                self._record_success(generation=gen, is_probe=is_probe)
        except Exception:
            if not ctx.handled:
                self._record_failure(generation=gen, is_probe=is_probe)
            raise
        except BaseException:
            if not ctx.handled and is_probe:
                self._record_failure(generation=gen, is_probe=True)
            raise


@dataclass
class _EmbeddingFlight:
    """In-flight singleflight slot for one embedding text."""

    event: threading.Event
    vector: array | None = None
    error_type: type[BaseException] | None = None
    error_message: str | None = None


def _reconstruct_error(
    error_type: type[BaseException] | None,
    error_message: str | None,
) -> BaseException:
    """Instantiate a fresh exception so threads never share a mutable traceback."""
    msg = error_message or "Embedding singleflight failed"
    if error_type is OnlineCircuitOpenError:
        return OnlineCircuitOpenError(msg)
    if error_type is not None and issubclass(error_type, Exception):
        try:
            return error_type(msg)
        except Exception:
            pass
    return RuntimeError(msg)


class CachedEmbeddingProvider:
    """Compact ``array('f')`` thread-safe LRU vector cache + per-key singleflight.

    - Stores vectors as ``array('f')`` (~4KB/1024-dim vs ~33KB for Python float
      tuples), keeping 4096 entries within ~16MB on 4GB hosts.
    - Only successful vectors are cached; errors are never cached.
    - Concurrent threads embedding the same text coalesce into one upstream call.
    - Multi-text batches deduplicate misses and validate returned vector count.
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
        self._cache: OrderedDict[tuple[str, str], array] = OrderedDict()
        self._inflight: dict[tuple[str, str], _EmbeddingFlight] = {}
        self._hits = 0
        self._misses = 0

    @property
    def dim(self) -> int:
        return self._provider.dim

    def expect_dimension(self, dim: int) -> None:
        expect = getattr(self._provider, "expect_dimension", None)
        if expect is not None:
            expect(dim)

    @property
    def embedding_endpoint(self) -> str:
        return getattr(self._provider, "embedding_endpoint", "")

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

    def close(self) -> None:
        """Close the wrapped provider if it exposes ``close()``."""
        closer = getattr(self._provider, "close", None)
        if callable(closer):
            closer()

    def _put_cached_locked(
        self, key: tuple[str, str], vec: array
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

        model = self._provider.model_name
        results: list[list[float] | None] = [None] * len(texts)
        missing_by_text: dict[str, list[int]] = {}
        unique_missing: list[str] = []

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
                    if text not in missing_by_text:
                        missing_by_text[text] = [i]
                        unique_missing.append(text)
                    else:
                        missing_by_text[text].append(i)

        if unique_missing:
            fetched = self._provider.embed(unique_missing)
            if len(fetched) != len(unique_missing):
                raise RuntimeError(
                    f"Embedding provider returned {len(fetched)} vectors for "
                    f"{len(unique_missing)} unique texts"
                )
            with self._lock:
                for text, vec in zip(unique_missing, fetched):
                    compact = array("f", vec)
                    self._put_cached_locked((model, text), compact)
                    for idx in missing_by_text[text]:
                        results[idx] = list(compact)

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
            if flight.error_type is not None:
                raise _reconstruct_error(flight.error_type, flight.error_message)
            if flight.vector is None:
                raise RuntimeError("Embedding singleflight completed without vector")
            return list(flight.vector)

        try:
            vectors = self._provider.embed([text])
            if not vectors:
                raise RuntimeError("Embedding provider returned empty vector list")
            compact = array("f", vectors[0])
            flight.vector = compact
            with self._lock:
                self._put_cached_locked(key, compact)
                self._inflight.pop(key, None)
            flight.event.set()
            return list(compact)
        except BaseException as exc:
            flight.error_type = type(exc)
            flight.error_message = str(exc)
            with self._lock:
                self._inflight.pop(key, None)
            flight.event.set()
            raise
