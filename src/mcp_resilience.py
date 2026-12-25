"""MCP ingress concurrency, caching, bulkhead, and rate-limiting primitives.

Implements Phase 1B from ``docs/phase-1-concurrency-design.md``:
- ``CorpusEpochReader``: 1s-TTL cached reader of ``(corpus_version, faiss_mtime)``
- ``VersionedByteLRUCache``: byte-bounded UTF-8 JSON cache with epoch + TTL invalidation
- ``AsyncSingleflight``: cancellation-safe (``asyncio.shield``) concurrent request coalescer
- ``BulkheadPool`` / ``LaneLimiter``: per-lane concurrency + bounded queue load shedding
- ``MultiKeyAuthConfig`` / ``TokenBucketRateLimiter``: multi-tenant API key auth & rate limiting
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import os
import time
from collections import OrderedDict
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Coroutine, TypeVar, cast

from src.knowledge_base import get_corpus_version

logger = logging.getLogger(__name__)

T = TypeVar("T")


# ---------------------------------------------------------------------------
# Corpus epoch reader (1s TTL cached)
# ---------------------------------------------------------------------------


class CorpusEpochReader:
    """Reads ``(corpus_version, faiss_mtime_ns)`` with a short in-memory TTL."""

    def __init__(
        self,
        db_path: str,
        *,
        ttl_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db_path = db_path
        self._faiss_path = Path(db_path).parent / "vector_db" / "faiss.index"
        self._ttl = max(0.0, ttl_seconds)
        self._clock = clock
        self._cached_epoch: str = "0:0"
        self._expires_at: float = 0.0

    def _read_faiss_mtime_ns(self) -> int:
        try:
            return self._faiss_path.stat().st_mtime_ns
        except OSError:
            return 0

    def current(self) -> str:
        now = self._clock()
        if now < self._expires_at:
            return self._cached_epoch
        ver = get_corpus_version(self._db_path)
        mtime_ns = self._read_faiss_mtime_ns()
        epoch = f"{ver}:{mtime_ns}"
        self._cached_epoch = epoch
        self._expires_at = now + self._ttl
        return epoch

    def invalidate(self) -> None:
        """Force the next ``current()`` call to re-read from disk."""
        self._expires_at = 0.0


# ---------------------------------------------------------------------------
# Cache key canonicalization & cacheability predicate
# ---------------------------------------------------------------------------


def canonical_cache_key(tool_name: str, params: dict[str, Any]) -> str:
    """Build a deterministic cache key for normalized MCP tool parameters."""
    norm: dict[str, Any] = {}
    for k, v in sorted(params.items()):
        if v is None:
            continue
        if k in ("entities", "event_types", "edge_role", "edge_scope", "cluster_ids") and isinstance(v, list):
            # Deduplicate + sort for order-insensitive set-like filters
            # Keep entities order for RELATIONSHIP_QUERY/COMPARATIVE_ANALYSIS via tool-level param
            if k == "entities" and params.get("intent") in (
                "RELATIONSHIP_QUERY",
                "COMPARATIVE_ANALYSIS",
            ):
                norm[k] = [str(x).strip() for x in v]
            else:
                norm[k] = sorted({str(x).strip() for x in v})
        else:
            norm[k] = v
    raw = json.dumps({"tool": tool_name, "params": norm}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_cacheable_result(result: Any) -> bool:
    """Return False for errors, warnings, or degraded payloads (never poison cache)."""
    if not isinstance(result, dict):
        return False
    if "error" in result:
        return False
    if result.get("degraded"):
        return False
    if result.get("errors"):
        return False
    if result.get("warnings"):
        return False
    retrieval = result.get("retrieval")
    if isinstance(retrieval, dict) and retrieval.get("warnings"):
        return False
    return True


# ---------------------------------------------------------------------------
# Byte-bounded, versioned LRU cache
# ---------------------------------------------------------------------------


@dataclass
class _CacheEntry:
    payload: bytes
    epoch: str
    expires_at: float


class VersionedByteLRUCache:
    """In-process byte-bounded LRU cache keyed by query hash + corpus epoch.

    Stores compact UTF-8 JSON bytes so:
    1. Memory usage is strictly bounded by ``max_bytes`` (protects small hosts).
    2. ``get()`` decodes a fresh dict on every hit (zero mutable aliasing).
    3. Entries invalidate automatically when ``epoch`` changes or ``max_ttl`` expires.
    """

    def __init__(
        self,
        *,
        max_bytes: int = 32 * 1024 * 1024,
        max_entry_bytes: int = 2 * 1024 * 1024,
        max_entries: int = 1024,
        max_ttl_seconds: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_bytes = max(1024, max_bytes)
        self._max_entry_bytes = max(256, min(max_entry_bytes, self._max_bytes))
        self._max_entries = max(1, max_entries)
        self._max_ttl = max(1.0, max_ttl_seconds)
        self._clock = clock
        self._entries: OrderedDict[str, _CacheEntry] = OrderedDict()
        self._total_bytes = 0
        self._hits = 0
        self._misses = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    @property
    def size(self) -> int:
        return len(self._entries)

    @property
    def stats(self) -> dict[str, int]:
        return {
            "entries": len(self._entries),
            "total_bytes": self._total_bytes,
            "max_bytes": self._max_bytes,
            "hits": self._hits,
            "misses": self._misses,
        }

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0

    def _evict_key(self, key: str) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._total_bytes -= len(entry.payload)

    def get(self, key: str, *, epoch: str) -> dict[str, Any] | None:
        entry = self._entries.get(key)
        if entry is None:
            self._misses += 1
            return None
        now = self._clock()
        if entry.epoch != epoch or now >= entry.expires_at:
            self._evict_key(key)
            self._misses += 1
            return None
        self._entries.move_to_end(key)
        self._hits += 1
        return json.loads(entry.payload.decode("utf-8"))

    def put(self, key: str, value: dict[str, Any], *, epoch: str) -> bool:
        if not is_cacheable_result(value):
            return False
        raw = json.dumps(
            value, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        size = len(raw)
        if size > self._max_entry_bytes:
            return False

        if key in self._entries:
            self._evict_key(key)

        while self._entries and (
            self._total_bytes + size > self._max_bytes
            or len(self._entries) >= self._max_entries
        ):
            _, oldest = self._entries.popitem(last=False)
            self._total_bytes -= len(oldest.payload)

        self._entries[key] = _CacheEntry(
            payload=raw,
            epoch=epoch,
            expires_at=self._clock() + self._max_ttl,
        )
        self._total_bytes += size
        return True


# ---------------------------------------------------------------------------
# AsyncSingleflight (cancellation-safe via asyncio.shield)
# ---------------------------------------------------------------------------


@dataclass
class _AsyncFlight:
    task: asyncio.Task[Any]


class AsyncSingleflight:
    """Coalesce concurrent async calls sharing the same key.

    Waiters await ``asyncio.shield(flight.task)`` so cancelling one caller
    never cancels sibling callers awaiting the same in-flight computation.
    The inflight registry entry is guaranteed to be cleaned up via
    ``done_callback`` on completion, error, or cancellation.
    """

    def __init__(self) -> None:
        self._inflight: dict[str, _AsyncFlight] = {}

    @property
    def inflight_count(self) -> int:
        return len(self._inflight)

    async def run(
        self,
        key: str,
        factory: Callable[[], Coroutine[Any, Any, T]],
    ) -> tuple[T, bool]:
        """Run ``factory`` or join an existing flight for ``key``.

        Returns ``(result, coalesced)`` where ``coalesced=True`` indicates
        this caller joined an already-running leader task.
        """
        existing = self._inflight.get(key)
        if existing is not None:
            result = await asyncio.shield(existing.task)
            # Defensive copy for coalesced dict/list responses to prevent aliasing
            if isinstance(result, (dict, list)):
                result = copy.deepcopy(result)
            return cast(T, result), True

        task: asyncio.Task[T] = asyncio.create_task(factory())
        flight = _AsyncFlight(task=task)
        self._inflight[key] = flight

        def _cleanup(done_task: asyncio.Task[Any]) -> None:
            if self._inflight.get(key) is flight:
                self._inflight.pop(key, None)
            # Retrieve exception so unawaited detached tasks don't emit warnings
            if not done_task.cancelled():
                try:
                    done_task.exception()
                except Exception:
                    pass

        task.add_done_callback(_cleanup)
        result = await asyncio.shield(task)
        return result, False


# ---------------------------------------------------------------------------
# Bulkhead lane limiter (bounded concurrency + bounded queue + acquire timeout)
# ---------------------------------------------------------------------------


class LaneOverloadedError(RuntimeError):
    """Raised when a bulkhead lane queue is full or acquire times out."""

    def __init__(self, lane: str, reason: str) -> None:
        self.lane = lane
        self.reason = reason
        super().__init__(f"Lane '{lane}' overloaded ({reason})")


@dataclass(frozen=True)
class LaneConfig:
    max_concurrency: int
    max_queue: int
    acquire_timeout: float


class LaneLimiter:
    """Async bulkhead lane with bounded concurrency, bounded wait queue, and timeout."""

    def __init__(self, name: str, config: LaneConfig) -> None:
        self.name = name
        self.config = config
        self._sem = asyncio.Semaphore(max(1, config.max_concurrency))
        self._active = 0
        self._waiting = 0

    @property
    def active(self) -> int:
        return self._active

    @property
    def waiting(self) -> int:
        return self._waiting

    @asynccontextmanager
    async def acquire(self) -> AsyncIterator[None]:
        if (
            self._active >= self.config.max_concurrency
            and self._waiting >= self.config.max_queue
        ):
            raise LaneOverloadedError(self.name, "queue_full")

        self._waiting += 1
        acquired = False
        try:
            try:
                await asyncio.wait_for(
                    self._sem.acquire(), timeout=self.config.acquire_timeout
                )
                acquired = True
            except TimeoutError as exc:
                raise LaneOverloadedError(self.name, "acquire_timeout") from exc
        finally:
            self._waiting -= 1

        self._active += 1
        try:
            yield
        finally:
            self._active -= 1
            if acquired:
                self._sem.release()


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= 1 else default
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if val > 0 else default
    except ValueError:
        return default


class BulkheadPool:
    """Manages isolated lanes: market, fast, standard, heavy."""

    def __init__(self, configs: dict[str, LaneConfig] | None = None) -> None:
        default_configs = {
            "market": LaneConfig(
                max_concurrency=_env_int("MCP_LANE_MARKET_CONCURRENCY", 32),
                max_queue=_env_int("MCP_LANE_MARKET_QUEUE", 64),
                acquire_timeout=_env_float("MCP_LANE_MARKET_TIMEOUT", 3.0),
            ),
            "fast": LaneConfig(
                max_concurrency=_env_int("MCP_LANE_FAST_CONCURRENCY", 8),
                max_queue=_env_int("MCP_LANE_FAST_QUEUE", 16),
                acquire_timeout=_env_float("MCP_LANE_FAST_TIMEOUT", 5.0),
            ),
            "standard": LaneConfig(
                max_concurrency=_env_int("MCP_LANE_STANDARD_CONCURRENCY", 8),
                max_queue=_env_int("MCP_LANE_STANDARD_QUEUE", 24),
                acquire_timeout=_env_float("MCP_LANE_STANDARD_TIMEOUT", 10.0),
            ),
            "heavy": LaneConfig(
                max_concurrency=_env_int("MCP_LANE_HEAVY_CONCURRENCY", 3),
                max_queue=_env_int("MCP_LANE_HEAVY_QUEUE", 6),
                acquire_timeout=_env_float("MCP_LANE_HEAVY_TIMEOUT", 8.0),
            ),
        }
        effective = configs if configs is not None else default_configs
        self._lanes: dict[str, LaneLimiter] = {
            name: LaneLimiter(name, cfg) for name, cfg in effective.items()
        }

    def lane(self, name: str) -> LaneLimiter:
        return self._lanes[name]

    def acquire(self, name: str) -> AbstractAsyncContextManager[None]:
        return self._lanes[name].acquire()


def select_knowledge_lane(intent: str, hops: int) -> str:
    """Route heavy intents/deep hops to the isolated heavy lane."""
    if intent == "TOPIC_RESEARCH" or hops >= 3:
        return "heavy"
    return "standard"


# ---------------------------------------------------------------------------
# Multi-tenant API key config + Token-bucket rate limiter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TenantKeySpec:
    caller_id: str
    api_key: str
    rps: float | None = None
    burst: float | None = None


class MultiKeyAuthConfig:
    """Resolves Bearer tokens against ``MCP_API_KEYS`` (JSON) or legacy ``MCP_API_KEY``."""

    def __init__(
        self,
        *,
        tenants: list[TenantKeySpec] | None = None,
        legacy_key: str | None = None,
    ) -> None:
        self._tenants: list[TenantKeySpec] = list(tenants) if tenants else []
        self._legacy_key: str = (legacy_key or "").strip()

    @classmethod
    def from_env(cls) -> MultiKeyAuthConfig:
        raw_multi = os.environ.get("MCP_API_KEYS", "").strip()
        tenants: list[TenantKeySpec] = []
        if raw_multi:
            try:
                parsed = json.loads(raw_multi)
                if isinstance(parsed, dict):
                    for caller_id, entry in parsed.items():
                        if isinstance(entry, str) and entry.strip():
                            tenants.append(
                                TenantKeySpec(caller_id=str(caller_id), api_key=entry.strip())
                            )
                        elif isinstance(entry, dict) and str(entry.get("key", "")).strip():
                            rps = entry.get("rps")
                            burst = entry.get("burst")
                            tenants.append(
                                TenantKeySpec(
                                    caller_id=str(caller_id),
                                    api_key=str(entry["key"]).strip(),
                                    rps=float(rps) if rps is not None else None,
                                    burst=float(burst) if burst is not None else None,
                                )
                            )
            except Exception:
                logger.warning("Invalid MCP_API_KEYS JSON; ignoring multi-key config")
        legacy = os.environ.get("MCP_API_KEY", "").strip()
        return cls(tenants=tenants, legacy_key=legacy)

    @property
    def auth_enabled(self) -> bool:
        return bool(self._tenants or self._legacy_key)

    def authenticate(self, bearer_token: str) -> tuple[bool, TenantKeySpec | None]:
        """Validate ``bearer_token``.

        Returns ``(ok, matched_tenant)``:
        - If auth is disabled -> ``(True, None)``
        - If matched a named tenant in ``MCP_API_KEYS`` -> ``(True, tenant)``
        - If matched legacy ``MCP_API_KEY`` -> ``(True, None)``
        - Otherwise -> ``(False, None)``
        """
        if not self.auth_enabled:
            return True, None
        if not bearer_token:
            return False, None
        for tenant in self._tenants:
            if hmac.compare_digest(bearer_token, tenant.api_key):
                return True, tenant
        if self._legacy_key and hmac.compare_digest(bearer_token, self._legacy_key):
            return True, None
        return False, None


@dataclass
class _Bucket:
    tokens: float
    last_refill: float
    rps: float
    burst: float


class TokenBucketRateLimiter:
    """In-memory per-caller token bucket rate limiter (O(1) per check)."""

    def __init__(
        self,
        *,
        default_rps: float | None = None,
        default_burst: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        max_callers: int = 1024,
    ) -> None:
        self._default_rps = default_rps
        self._default_burst = default_burst
        self._clock = clock
        self._max_callers = max(16, max_callers)
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()

    @classmethod
    def from_env(cls) -> TokenBucketRateLimiter:
        raw_rps = os.environ.get("MCP_DEFAULT_RPS", "").strip()
        raw_burst = os.environ.get("MCP_DEFAULT_BURST", "").strip()
        rps = float(raw_rps) if raw_rps and float(raw_rps) > 0 else None
        burst = float(raw_burst) if raw_burst and float(raw_burst) > 0 else None
        if rps is not None and burst is None:
            burst = max(1.0, rps * 2.0)
        return cls(default_rps=rps, default_burst=burst)

    def allow(
        self,
        caller_id: str,
        *,
        rps: float | None = None,
        burst: float | None = None,
    ) -> tuple[bool, float]:
        """Consume 1 token for ``caller_id``.

        Returns ``(allowed, retry_after_seconds)``. If neither caller nor
        default limits are configured, always allows.
        """
        eff_rps = rps if rps is not None else self._default_rps
        if eff_rps is None or eff_rps <= 0:
            return True, 0.0
        eff_burst = (
            burst
            if burst is not None and burst > 0
            else (
                self._default_burst
                if self._default_burst is not None and self._default_burst > 0
                else max(1.0, eff_rps * 2.0)
            )
        )

        now = self._clock()
        bucket = self._buckets.get(caller_id)
        if bucket is None:
            while len(self._buckets) >= self._max_callers:
                self._buckets.popitem(last=False)
            bucket = _Bucket(
                tokens=eff_burst,
                last_refill=now,
                rps=eff_rps,
                burst=eff_burst,
            )
            self._buckets[caller_id] = bucket
        else:
            self._buckets.move_to_end(caller_id)
            elapsed = max(0.0, now - bucket.last_refill)
            bucket.rps = eff_rps
            bucket.burst = eff_burst
            bucket.tokens = min(eff_burst, bucket.tokens + elapsed * eff_rps)
            bucket.last_refill = now

        if bucket.tokens >= 1.0:
            bucket.tokens -= 1.0
            return True, 0.0

        deficit = 1.0 - bucket.tokens
        retry_after = max(0.1, deficit / eff_rps)
        return False, retry_after
