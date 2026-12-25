"""Unit tests for Phase 0 MCP observability baseline and metrics DB decoupling."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

from src.admin.config import AdminSettings
from src.admin.mcp_logger import MCPCallLogger
from src.admin.mcp_middleware import MCPCallTrackingMiddleware
from src.admin.observability import mark_cache_hit, mark_degraded, record_stage_ms
from src.admin.queries import (
    get_mcp_caller_breakdown,
    get_mcp_observability_summary,
    has_mcp_call_log,
)
from src.paths import derive_metrics_db_path


def test_derive_metrics_db_path_uses_sibling_and_env_override(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("METRICS_DB_PATH", raising=False)
    news_db = tmp_path / "news.db"
    assert derive_metrics_db_path(str(news_db)) == str(tmp_path / "metrics.db")

    custom = str(tmp_path / "custom_metrics.db")
    monkeypatch.setenv("METRICS_DB_PATH", custom)
    assert derive_metrics_db_path(str(news_db)) == custom


def test_mcp_logger_migrates_legacy_table_and_persists_phase0_fields(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "legacy_metrics.db"
    # Create legacy table without Phase 0 columns
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE mcp_call_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tool_name TEXT NOT NULL,
                intent TEXT,
                entity_count INTEGER,
                success INTEGER NOT NULL DEFAULT 1,
                duration_ms INTEGER,
                error_message TEXT,
                client_info TEXT,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )

    logger = MCPCallLogger(str(db_path))
    logger.log(
        tool_name="search_knowledge",
        intent="ENTITY_OVERVIEW",
        entity_count=1,
        success=True,
        duration_ms=120,
        caller_id="fin-trace-chat",
        cache_hit=True,
        degraded=False,
        stage_ms={"search_ms": 40, "graph_ms": 75, "total_ms": 120},
    )
    logger.log(
        tool_name="search_knowledge",
        intent="ENTITY_TIMELINE",
        entity_count=1,
        success=True,
        duration_ms=480,
        caller_id="fin-trace-sync",
        cache_hit=False,
        degraded=True,
        stage_ms={"search_ms": 450, "total_ms": 480},
    )
    logger.stop()

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT caller_id, cache_hit, degraded, stage_ms FROM mcp_call_log ORDER BY id ASC"
        ).fetchall()

    assert len(rows) == 2
    assert rows[0][0] == "fin-trace-chat"
    assert rows[0][1] == 1
    assert rows[0][2] == 0
    assert json.loads(rows[0][3]) == {"search_ms": 40, "graph_ms": 75, "total_ms": 120}
    assert rows[1][0] == "fin-trace-sync"
    assert rows[1][1] == 0
    assert rows[1][2] == 1

    callers = {r["caller_id"]: r["cnt"] for r in get_mcp_caller_breakdown(str(db_path))}
    assert callers == {"fin-trace-chat": 1, "fin-trace-sync": 1}

    summary = get_mcp_observability_summary(str(db_path))
    assert summary["p50_duration_ms"] == 120.0 or summary["p50_duration_ms"] == 480.0
    assert summary["p95_duration_ms"] == 480.0
    assert summary["cache_hit_rate"] == 0.5
    assert summary["degraded_calls"] == 1


def test_middleware_captures_caller_id_and_contextvar_observability(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "metrics.db"
    logger = MCPCallLogger(str(db_path))

    async def dummy_app(scope, receive, send):
        record_stage_ms("search_ms", 33)
        mark_cache_hit(True)
        mark_degraded(True)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}", "more_body": False})

    middleware = MCPCallTrackingMiddleware(dummy_app, logger=logger)
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "search_knowledge",
                "arguments": {"entities": ["宁德时代"], "intent": "ENTITY_OVERVIEW"},
            },
        }
    ).encode("utf-8")

    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    sent_messages: list[dict] = []

    async def send(msg):
        sent_messages.append(msg)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(b"x-caller-id", b"fin-trace-chat")],
    }

    asyncio.run(middleware(scope, receive, send))
    logger.stop()

    assert has_mcp_call_log(str(db_path)) is True
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT tool_name, intent, caller_id, cache_hit, degraded, stage_ms FROM mcp_call_log"
        ).fetchone()
    assert row is not None
    assert row[0] == "search_knowledge"
    assert row[1] == "ENTITY_OVERVIEW"
    assert row[2] == "fin-trace-chat"
    assert row[3] == 1
    assert row[4] == 1
    stage = json.loads(row[5])
    assert stage["search_ms"] == 33
    assert "total_ms" in stage


def test_admin_settings_resolves_metrics_db_path(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("METRICS_DB_PATH", raising=False)
    settings = AdminSettings(db_path=str(tmp_path / "news.db"))
    assert settings.resolved_metrics_db_path() == str(tmp_path / "metrics.db")
