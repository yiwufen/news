"""MCP ingress concurrency, caching, bulkhead, and rate-limiting primitives.

Implements Phase 1B from ``docs/phase-1-concurrency-design.md`` (hardened for
single-event-loop ASGI serving on Python 3.13+):
- ``CorpusEpochReader``: 1s-TTL cached reader of ``(corpus_version, vector_sig)``
  that preserves the last good epoch on transient DB lock errors.
- ``VersionedByteLRUCache``: byte-bounded UTF-8 JSON cache with epoch + TTL
  invalidation and deep-copy decode isolation (single event-loop thread model).
- ``AsyncSingleflight``: ref-counted, cancellation-safe (``asyncio.shield``)
  concurrent coalescer that cancels orphan tasks when all waiters disconnect.
- ``BulkheadPool`` / ``LaneLimiter``: atomic bounded-queue load shedding +
  zero-leak ``asyncio.timeout`` semaphore acquisition.
- ``MultiKeyAuthConfig`` / ``TokenBucketRateLimiter``: fail-closed multi-tenant
  API key auth & per-caller O(1) token-bucket rate limiting.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import hmac
import json
import logging
import math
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

MAX_CALLER_ID_LEN = 64


# ---------------------------------------------------------------------------
# Safe environment parsers
# ---------------------------------------------------------------------------


def env_int(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
        return val if val >= minimum else default
    except ValueError:
        return default


def env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
        return val if math.isfinite(val) and val > 0 else default
    except ValueError:
        return default


# ---------------------------------------------------------------------------
# Corpus epoch reader (1s TTL cached, fail-preserve on transient lock)
# ---------------------------------------------------------------------------


class CorpusEpochReader:
    """Reads ``(corpus_version, vector_mtime_ns)`` with a short in-memory TTL.

    Watches ``manifest.json`` (Phase 1A atomic layout) falling back to legacy
    ``faiss.index``. Preserves the last known epoch on transient SQLite errors
    instead of downgrading to ``"0:..."`` (prevents cache flush storms).
    """

    def __init__(
        self,
        db_path: str,
        *,
        ttl_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._db_path = db_path
        vec_dir = Path(db_path).parent / "vector_db"
        self._manifest_path = vec_dir / "manifest.json"
        self._faiss_path = vec_dir / "faiss.index"
        self._ttl = max(0.0, ttl_seconds)
        self._clock = clock
        self._cached_epoch: str = "0:0"
        self._last_good_ver: int = 0
        self._expires_at: float = float("-inf")

    def _read_vector_mtime_ns(self) -> int:
        for path in (self._manifest_path, self._faiss_path):
            try:
                return path.stat().st_mtime_ns
            except OSError:
                continue
        return 0

    def current(self) -> str:
        now = self._clock()
        if now < self._expires_at:
            return self._cached_epoch
        ver = get_corpus_version(self._db_path)
        if ver is None:
            # Transient read failure: keep last known version, retry after TTL.
            self._expires_at = now + self._ttl
            return self._cached_epoch
        self._last_good_ver = ver
        mtime_ns = self._read_vector_mtime_ns()
        epoch = f"{ver}:{mtime_ns}"
        self._cached_epoch = epoch
        self._expires_at = now + self._ttl
        return epoch

    def invalidate(self) -> None:
        """Force the next ``current()`` call to re-read from disk."""
        self._expires_at = float("-inf")


# ---------------------------------------------------------------------------
# Cache key canonicalization & cacheability predicate
# ---------------------------------------------------------------------------


def canonical_cache_key(tool_name: str, params: dict[str, Any]) -> str:
    """Build a deterministic cache key for already-normalized MCP tool parameters."""
    norm: dict[str, Any] = {}
    for k, v in sorted(params.items()):
        if v is None:
            continue
        if isinstance(v, list):
            if not v:
                continue
            if k == "entities" and params.get("intent") in (
                "RELATIONSHIP_QUERY",
                "COMPARATIVE_ANALYSIS",
            ):
                norm[k] = [str(x).strip() for x in v]
            elif k in ("entities", "event_types", "edge_role", "edge_scope", "edge_nature", "cluster_ids"):
                norm[k] = sorted({str(x).strip() for x in v})
            else:
                norm[k] = v
        else:
            norm[k] = v
    raw = json.dumps(
        {"tool": tool_name, "params": norm},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_cacheable_result(result: Any, *, degraded: bool = False) -> bool:
    """Return False for errors, warnings, or degraded payloads (never poison cache)."""
    if degraded or not isinstance(result, dict):
        return False
    if "error" in result:
        return False
    if result.get("degraded"):
        return False
    if result.get("errors"):
        return False
    if result.get("warnings"):
        return False
    # Graph-detail responses (to_graph_dict) omit errors but set used=False on failure.
    if result.get("used") is False:
        return False
    retrieval = result.get("retrieval")
    if isinstance(retrieval, dict) and retrieval.get("warnings"):
        return False
    return True


# ---------------------------------------------------------------------------
# Byte-bounded, versioned LRU cache (single event-loop thread model)
# ---------------------------------------------------------------------------


@dataclass
class _CacheEntry:
    payload: bytes
    epoch: str
    expires_at: float


class VersionedByteLRUCache:
    """In-process byte-bounded LRU cache keyed by query hash + corpus epoch.

    Designed for single-event-loop async access. Stores compact UTF-8 JSON
    bytes so memory is strictly bounded by ``max_bytes`` and every ``get()``
    returns a freshly decoded dict (zero mutable aliasing).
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

    def put(
        self,
        key: str,
        value: dict[str, Any],
        *,
        epoch: str,
        degraded: bool = False,
    ) -> bool:
        if not is_cacheable_result(value, degraded=degraded):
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
# AsyncSingleflight (ref-counted + cancellation-safe via asyncio.shield)
# ---------------------------------------------------------------------------


@dataclass
class _AsyncFlight:
    task: asyncio.Task[Any]
    waiters: int = 0
    had_coalesced: bool = False


class AsyncSingleflight:
    """Coalesce concurrent async calls sharing the same key.

    - Waiters await ``asyncio.shield(flight.task)`` so cancelling one caller
      never cancels sibling callers awaiting the same computation.
    - Tracks ``flight.waiters`` reference count: if ALL callers cancel
      (``waiters == 0``), the underlying task is cancelled immediately so no
      orphan zombie tasks remain queued in bulkheads.
    - Guarantees inflight registry cleanup via ``done_callback``.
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

        Returns ``(result, coalesced)``.
        """
        existing = self._inflight.get(key)
        if existing is not None:
            flight = existing
            coalesced = True
            flight.had_coalesced = True
        else:
            task: asyncio.Task[T] = asyncio.create_task(factory())
            flight = _AsyncFlight(task=task)
            self._inflight[key] = flight
            coalesced = False

            def _cleanup(done_task: asyncio.Task[Any]) -> None:
                if self._inflight.get(key) is flight:
                    self._inflight.pop(key, None)
                if not done_task.cancelled():
                    try:
                        done_task.exception()
                    except Exception:
                        pass

            task.add_done_callback(_cleanup)

        flight.waiters += 1
        try:
            result = await asyncio.shield(flight.task)
        except asyncio.CancelledError:
            flight.waiters -= 1
            if flight.waiters <= 0 and not flight.task.done():
                flight.task.cancel()
            raise
        else:
            flight.waiters -= 1
            # Deep-copy mutable dict/list whenever multiple callers share a flight
            if flight.had_coalesced and isinstance(result, (dict, list)):
                result = copy.deepcopy(result)
            return cast(T, result), coalesced


# ---------------------------------------------------------------------------
# Bulkhead lane limiter (atomic bounded queue + zero-leak asyncio.timeout)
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
    """Async bulkhead lane with atomic bounded queue and zero-leak timeout."""

    def __init__(self, name: str, config: LaneConfig) -> None:
        self.name = name
        self.config = config
        self._max_concurrency = max(1, config.max_concurrency)
        self._max_queue = max(0, config.max_queue)
        self._sem = asyncio.Semaphore(self._max_concurrency)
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
        # Atomic total-capacity check before any await eliminates burst bypass.
        if self._active + self._waiting >= self._max_concurrency + self._max_queue:
            raise LaneOverloadedError(self.name, "queue_full")

        self._waiting += 1
        acquired = False
        try:
            # Native Python 3.13 asyncio.timeout runs in the same task (no child
            # task wrapper like wait_for), eliminating semaphore permit leaks.
            async with asyncio.timeout(self.config.acquire_timeout):
                await self._sem.acquire()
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


class BulkheadPool:
    """Manages isolated lanes: market, fast, standard, heavy."""

    def __init__(self, configs: dict[str, LaneConfig] | None = None) -> None:
        default_configs = {
            "market": LaneConfig(
                max_concurrency=env_int("MCP_LANE_MARKET_CONCURRENCY", 32),
                max_queue=env_int("MCP_LANE_MARKET_QUEUE", 64, minimum=0),
                acquire_timeout=env_float("MCP_LANE_MARKET_TIMEOUT", 3.0),
            ),
            "fast": LaneConfig(
                max_concurrency=env_int("MCP_LANE_FAST_CONCURRENCY", 8),
                max_queue=env_int("MCP_LANE_FAST_QUEUE", 16, minimum=0),
                acquire_timeout=env_float("MCP_LANE_FAST_TIMEOUT", 5.0),
            ),
            "standard": LaneConfig(
                max_concurrency=env_int("MCP_LANE_STANDARD_CONCURRENCY", 8),
                max_queue=env_int("MCP_LANE_STANDARD_QUEUE", 24, minimum=0),
                acquire_timeout=env_float("MCP_LANE_STANDARD_TIMEOUT", 10.0),
            ),
            "heavy": LaneConfig(
                max_concurrency=env_int("MCP_LANE_HEAVY_CONCURRENCY", 3),
                max_queue=env_int("MCP_LANE_HEAVY_QUEUE", 6, minimum=0),
                acquire_timeout=env_float("MCP_LANE_HEAVY_TIMEOUT", 8.0),
            ),
            "sync": LaneConfig(
                max_concurrency=env_int("MCP_LANE_SYNC_CONCURRENCY", 8),
                max_queue=env_int("MCP_LANE_SYNC_QUEUE", 32, minimum=0),
                acquire_timeout=env_float("MCP_LANE_SYNC_TIMEOUT", 5.0),
            ),
        }
        effective = configs if configs is not None else default_configs
        self._lanes: dict[str, LaneLimiter] = {
            name: LaneLimiter(name, cfg) for name, cfg in effective.items()
        }

    def lane(self, name: str) -> LaneLimiter:
        return self._lanes[name]

    def sync_lane_capacity_sum(self) -> int:
        """Sum of max_concurrency across blocking sync-thread lanes."""
        return sum(
            self._lanes[n]._max_concurrency
            for n in ("fast", "standard", "heavy", "sync")
            if n in self._lanes
        )

    def acquire(self, name: str) -> AbstractAsyncContextManager[None]:
        return self._lanes[name].acquire()


def select_knowledge_lane(intent: str, hops: int) -> str:
    """Route heavy intents/deep hops to the isolated heavy lane."""
    if intent == "TOPIC_RESEARCH" or hops >= 3:
        return "heavy"
    return "standard"


# ---------------------------------------------------------------------------
# Fail-closed multi-tenant API key config + Token-bucket rate limiter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TenantKeySpec:
    caller_id: str
    api_key: str
    rps: float | None = None
    burst: float | None = None


def _parse_positive_finite(val: Any, field_name: str, caller_id: str) -> float:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise ValueError(
            f"MCP_API_KEYS[{caller_id!r}].{field_name} must be a positive number"
        )
    fval = float(val)
    if not math.isfinite(fval) or fval <= 0:
        raise ValueError(
            f"MCP_API_KEYS[{caller_id!r}].{field_name} must be finite and > 0"
        )
    return fval


class MultiKeyAuthConfig:
    """Fail-closed Bearer auth config for ``MCP_API_KEYS`` + legacy ``MCP_API_KEY``."""

    def __init__(
        self,
        *,
        tenants: list[TenantKeySpec] | None = None,
        legacy_key: str | None = None,
        auth_required: bool = False,
    ) -> None:
        self._tenants: list[TenantKeySpec] = list(tenants) if tenants else []
        self._legacy_key: str = (legacy_key or "").strip()
        self._auth_required = bool(auth_required or self._tenants or self._legacy_key)

    @classmethod
    def from_env(cls) -> MultiKeyAuthConfig:
        raw_multi = os.environ.get("MCP_API_KEYS", "").strip()
        legacy = os.environ.get("MCP_API_KEY", "").strip()
        tenants: list[TenantKeySpec] = []

        if raw_multi:
            try:
                parsed = json.loads(raw_multi)
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid MCP_API_KEYS JSON: {exc}") from exc
            if not isinstance(parsed, dict) or not parsed:
                raise ValueError("MCP_API_KEYS must be a non-empty JSON object")

            for raw_caller_id, entry in parsed.items():
                caller_id = str(raw_caller_id).strip()[:MAX_CALLER_ID_LEN]
                if not caller_id:
                    raise ValueError("MCP_API_KEYS contains empty caller_id")
                if isinstance(entry, str):
                    key = entry.strip()
                    if not key:
                        raise ValueError(f"MCP_API_KEYS[{caller_id!r}] has empty key")
                    tenants.append(TenantKeySpec(caller_id=caller_id, api_key=key))
                elif isinstance(entry, dict):
                    key = str(entry.get("key", "")).strip()
                    if not key:
                        raise ValueError(f"MCP_API_KEYS[{caller_id!r}].key is empty")
                    rps = (
                        _parse_positive_finite(entry["rps"], "rps", caller_id)
                        if entry.get("rps") is not None
                        else None
                    )
                    burst = (
                        _parse_positive_finite(entry["burst"], "burst", caller_id)
                        if entry.get("burst") is not None
                        else None
                    )
                    tenants.append(
                        TenantKeySpec(
                            caller_id=caller_id,
                            api_key=key,
                            rps=rps,
                            burst=burst,
                        )
                    )
                else:
                    raise ValueError(
                        f"MCP_API_KEYS[{caller_id!r}] must be a key string or object"
                    )

            if not tenants:
                raise ValueError("MCP_API_KEYS yielded zero valid tenants")

        return cls(
            tenants=tenants,
            legacy_key=legacy,
            auth_required=bool(raw_multi or legacy),
        )

    @property
    def auth_enabled(self) -> bool:
        return self._auth_required

    def authenticate(self, bearer_token: str) -> tuple[bool, TenantKeySpec | None]:
        """Validate ``bearer_token``.

        - Auth disabled -> ``(True, None)``
        - Named tenant match -> ``(True, tenant)``
        - Legacy ``MCP_API_KEY`` match -> ``(True, TenantKeySpec(caller_id="legacy", ...))``
        - Invalid/missing token -> ``(False, None)``
        """
        if not self.auth_enabled:
            return True, None
        if not bearer_token:
            return False, None
        for tenant in self._tenants:
            if hmac.compare_digest(bearer_token, tenant.api_key):
                return True, tenant
        if self._legacy_key and hmac.compare_digest(bearer_token, self._legacy_key):
            return True, TenantKeySpec(caller_id="legacy", api_key=self._legacy_key)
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
        self._default_rps = (
            float(default_rps)
            if default_rps is not None and math.isfinite(default_rps) and default_rps > 0
            else None
        )
        self._default_burst = (
            max(1.0, float(default_burst))
            if default_burst is not None and math.isfinite(default_burst) and default_burst > 0
            else None
        )
        self._clock = clock
        self._max_callers = max(16, max_callers)
        self._buckets: OrderedDict[str, _Bucket] = OrderedDict()

    @classmethod
    def from_env(cls) -> TokenBucketRateLimiter:
        raw_rps = os.environ.get("MCP_DEFAULT_RPS", "").strip()
        raw_burst = os.environ.get("MCP_DEFAULT_BURST", "").strip()
        rps: float | None = None
        burst: float | None = None
        if raw_rps:
            try:
                parsed_rps = float(raw_rps)
                if math.isfinite(parsed_rps) and parsed_rps > 0:
                    rps = parsed_rps
            except ValueError:
                logger.warning("Ignoring invalid MCP_DEFAULT_RPS=%r", raw_rps)
        if raw_burst:
            try:
                parsed_burst = float(raw_burst)
                if math.isfinite(parsed_burst) and parsed_burst > 0:
                    burst = max(1.0, parsed_burst)
            except ValueError:
                logger.warning("Ignoring invalid MCP_DEFAULT_BURST=%r", raw_burst)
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

        When a tenant specifies a custom ``rps`` without an explicit ``burst``,
        derives ``max(1.0, rps * 2.0)`` rather than inheriting an unrelated
        global ``default_burst``. Always enforces ``eff_burst >= 1.0``.
        """
        safe_caller = (caller_id or "default").strip()[:MAX_CALLER_ID_LEN] or "default"

        if rps is not None and math.isfinite(rps) and rps > 0:
            eff_rps = float(rps)
            if burst is not None and math.isfinite(burst) and burst > 0:
                eff_burst = max(1.0, float(burst))
            else:
                eff_burst = max(1.0, eff_rps * 2.0)
        elif self._default_rps is not None:
            eff_rps = self._default_rps
            if burst is not None and math.isfinite(burst) and burst > 0:
                eff_burst = max(1.0, float(burst))
            elif self._default_burst is not None:
                eff_burst = max(1.0, self._default_burst)
            else:
                eff_burst = max(1.0, eff_rps * 2.0)
        else:
            return True, 0.0

        now = self._clock()
        bucket = self._buckets.get(safe_caller)
        if bucket is None:
            while len(self._buckets) >= self._max_callers:
                self._buckets.popitem(last=False)
            bucket = _Bucket(
                tokens=eff_burst,
                last_refill=now,
                rps=eff_rps,
                burst=eff_burst,
            )
            self._buckets[safe_caller] = bucket
        else:
            self._buckets.move_to_end(safe_caller)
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
