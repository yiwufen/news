"""Per-request observability context for MCP tool calls.

Uses a ContextVar holding a mutable dict initialized by
``MCPCallTrackingMiddleware``. Because ``anyio.to_thread.run_sync`` copies the
current context into the worker thread, mutations to the shared dict inside
blocking retrieval helpers propagate back to the ASGI middleware with zero
serialization overhead and no interference across concurrent requests.
"""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

_OBS_CTX: ContextVar[dict[str, Any] | None] = ContextVar(
    "mcp_request_observability", default=None
)


def init_request_observability() -> tuple[dict[str, Any], Token[dict[str, Any] | None]]:
    """Initialize a fresh per-request observability bucket."""
    bucket: dict[str, Any] = {
        "cache_hit": False,
        "degraded": False,
        "stage_ms": {},
    }
    token = _OBS_CTX.set(bucket)
    return bucket, token


def reset_request_observability(token: Token[dict[str, Any] | None]) -> None:
    """Restore previous observability context."""
    _OBS_CTX.reset(token)


def record_stage_ms(stage: str, duration_ms: int) -> None:
    """Record timing (in milliseconds) for a named pipeline stage."""
    bucket = _OBS_CTX.get()
    if bucket is None:
        return
    stage_ms: dict[str, int] = bucket["stage_ms"]
    stage_ms[stage] = max(0, int(duration_ms))


def mark_cache_hit(hit: bool = True) -> None:
    """Mark whether the current request was served from cache."""
    bucket = _OBS_CTX.get()
    if bucket is not None:
        bucket["cache_hit"] = bool(hit)


def mark_degraded(degraded: bool = True) -> None:
    """Mark whether the current request returned a degraded result."""
    bucket = _OBS_CTX.get()
    if bucket is not None and degraded:
        bucket["degraded"] = True


def get_request_observability() -> dict[str, Any] | None:
    """Return the current request observability bucket, or None outside serve."""
    return _OBS_CTX.get()
