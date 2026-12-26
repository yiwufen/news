"""ASGI middleware that intercepts MCP tool calls for usage tracking."""

from __future__ import annotations

import json
import time

from src.admin.mcp_logger import MCPCallLogger
from src.admin.observability import (
    init_request_observability,
    reset_request_observability,
)

_MAX_CALLER_ID_LEN = 64
_MAX_BODY_BYTES = 2 * 1024 * 1024  # 2 MiB guard against oversized POST DoS


def _extract_caller_id(scope: dict) -> str:
    """Resolve caller_id: prefer trusted auth-bound state over X-Caller-Id header."""
    state = scope.get("state")
    if isinstance(state, dict):
        trusted = state.get("caller_id")
        if isinstance(trusted, str) and trusted.strip():
            return trusted.strip()[:_MAX_CALLER_ID_LEN]
    headers = scope.get("headers") or []
    for raw_key, raw_val in headers:
        if raw_key.lower() == b"x-caller-id":
            try:
                val = raw_val.decode("utf-8", errors="ignore").strip()
            except Exception:
                return "default"
            if val:
                return val[:_MAX_CALLER_ID_LEN]
    return "default"


class MCPCallTrackingMiddleware:
    """Raw ASGI middleware that parses JSON-RPC bodies to detect tools/call.

    Reads the request body once, inspects it for MCP tool invocations,
    replays the body for downstream consumers, and logs after the response.
    """

    def __init__(self, app, logger: MCPCallLogger):
        self.app = app
        self.logger = logger

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "POST":
            await self.app(scope, receive, send)
            return

        # Read full request body (bounded, aborting cleanly on client disconnect)
        body_chunks: list[bytes] = []
        total_bytes = 0
        more_body = True
        while more_body:
            message = await receive()
            msg_type = message.get("type")
            if msg_type == "http.disconnect":
                return
            if msg_type == "http.request":
                chunk = message.get("body", b"")
                total_bytes += len(chunk)
                if total_bytes > _MAX_BODY_BYTES:
                    payload = json.dumps({"detail": "Payload too large"}).encode("utf-8")
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 413,
                            "headers": [
                                (b"content-type", b"application/json"),
                                (b"content-length", str(len(payload)).encode("ascii")),
                            ],
                        }
                    )
                    await send(
                        {
                            "type": "http.response.body",
                            "body": payload,
                            "more_body": False,
                        }
                    )
                    return
                body_chunks.append(chunk)
                more_body = message.get("more_body", False)

        full_body = b"".join(body_chunks)

        # Parse JSON-RPC to detect tool calls
        call_meta = _extract_call_meta(full_body)

        # Replay body for downstream
        body_replayed = False

        async def replay_receive():
            nonlocal body_replayed
            if not body_replayed:
                body_replayed = True
                return {
                    "type": "http.request",
                    "body": full_body,
                    "more_body": False,
                }
            return await receive()

        if call_meta is None:
            await self.app(scope, replay_receive, send)
            return

        # Track this tool call
        start_ts = time.perf_counter()
        response_status: int = 200
        caller_id = _extract_caller_id(scope)
        obs_bucket, obs_token = init_request_observability()

        async def tracking_send(message):
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message.get("status", 200)
            await send(message)

        try:
            await self.app(scope, replay_receive, tracking_send)
        except Exception:
            duration_ms = int((time.perf_counter() - start_ts) * 1000)
            stage_ms = dict(obs_bucket["stage_ms"])
            stage_ms["total_ms"] = duration_ms
            self.logger.log(
                tool_name=call_meta["tool_name"],
                intent=call_meta.get("intent"),
                entity_count=call_meta.get("entity_count", 0),
                success=False,
                duration_ms=duration_ms,
                error_message="Internal server error",
                client_info=None,
                caller_id=caller_id,
                cache_hit=bool(obs_bucket["cache_hit"]),
                degraded=bool(obs_bucket["degraded"]),
                stage_ms=stage_ms,
            )
            raise
        else:
            duration_ms = int((time.perf_counter() - start_ts) * 1000)
            is_success = 200 <= response_status < 300
            stage_ms = dict(obs_bucket["stage_ms"])
            stage_ms["total_ms"] = duration_ms
            self.logger.log(
                tool_name=call_meta["tool_name"],
                intent=call_meta.get("intent"),
                entity_count=call_meta.get("entity_count", 0),
                success=is_success,
                duration_ms=duration_ms,
                error_message=None if is_success else f"HTTP {response_status}",
                client_info=None,
                caller_id=caller_id,
                cache_hit=bool(obs_bucket["cache_hit"]),
                degraded=bool(obs_bucket["degraded"]),
                stage_ms=stage_ms,
            )
        finally:
            reset_request_observability(obs_token)


def _extract_call_meta(body: bytes) -> dict | None:
    """Parse JSON-RPC body and extract tool call metadata. Returns None if not a tool call."""
    try:
        data = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None

    # JSON-RPC may be a single request or a batch (list)
    if isinstance(data, list):
        # Look at the first tools/call in a batch
        for item in data:
            result = _parse_single(item)
            if result:
                return result
        return None

    return _parse_single(data)


def _parse_single(data: object) -> dict | None:
    if not isinstance(data, dict) or data.get("method") != "tools/call":
        return None

    params = data.get("params")
    if not isinstance(params, dict):
        return None
    raw_tool_name = params.get("name", "unknown")
    tool_name = raw_tool_name if isinstance(raw_tool_name, str) and raw_tool_name else "unknown"
    raw_arguments = params.get("arguments")
    arguments = raw_arguments if isinstance(raw_arguments, dict) else {}

    meta: dict = {"tool_name": tool_name}

    if tool_name == "search_knowledge":
        meta["intent"] = arguments.get("intent")
        entities = arguments.get("entities", [])
        meta["entity_count"] = len(entities) if isinstance(entities, list) else 0
    elif tool_name == "expand_graph_detail":
        cluster_ids = arguments.get("cluster_ids", [])
        meta["entity_count"] = len(cluster_ids) if isinstance(cluster_ids, list) else 0

    return meta
