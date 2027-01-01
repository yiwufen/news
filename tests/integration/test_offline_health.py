"""Regression for #39. All providers, containers and articles are synthetic."""
import json
import logging
import sqlite3
import sys
from datetime import UTC, datetime, timedelta, timezone
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from collectors.database import Database
from src import cli
from src.admin import container_status, queries
from src.admin.app import create_app
from src.admin.config import AdminSettings
from src.admin.dependencies import get_settings
from src.entities import Entity
from src.knowledge_base import EntityRef, EvidenceSpan, KnowledgeUnit, SourceRef, TimeRef
from src.pipeline import ContinuousPipeline

SECRET = "synthetic-credential-never-display"
URL = "/api/v1/pipeline/status"


def seed(path, count=7):
    Database(str(path)).insert_articles_batch([
        dict(doc_id=f"d{i}", title="Example", content="Test", source_name="test",
             category="test", raw_tags=[], publish_time="2026-03-01T12:00:00Z")
        for i in range(count)
    ])


def unit(document, **kwargs):
    now = datetime.now(UTC)
    return [KnowledgeUnit(
        unit_kind="event", unit_type="market_analysis", summary="Example",
        entities=[EntityRef(mention="Example Company", entity_type="Company")],
        source=SourceRef(doc_id=document.doc_id, source_name="test"),
        evidence=[EvidenceSpan(text="Example")],
        time=TimeRef(published_at=now, extracted_at=now),
    )]


def failure(code):
    request = httpx.Request("POST", "https://invalid.example/" + SECRET)
    return httpx.HTTPStatusError(SECRET, request=request, response=httpx.Response(code, request=request))


@pytest.fixture
def admin(tmp_path, monkeypatch):
    path = tmp_path / "news.db"
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: AdminSettings(db_path=str(path), admin_token="fake")
    monkeypatch.setattr(container_status, "_docker_available", lambda: True)
    docker = MagicMock()
    docker.__enter__.return_value.get.return_value.json.return_value = [
        dict(State="running", Created=1234567890, Command="python -m src.cli _run_offline"),
    ]
    monkeypatch.setattr(container_status, "_create_docker_client", lambda: docker)
    client = TestClient(app)
    assert client.get(URL).status_code == 401
    client.headers["Authorization"] = "Bearer fake"
    return client, path


def loop(monkeypatch, path, cycles=1):
    monkeypatch.setattr(cli, "_setup_child_logging", lambda *_: None)
    monkeypatch.setattr(sys, "argv", ["knowledge-cli", "_run_offline", "--db", str(path), "--no-graph"])
    pauses = MagicMock(side_effect=[None] * (cycles - 1) + [KeyboardInterrupt()])
    monkeypatch.setattr(cli, "time", MagicMock(sleep=pauses))
    with pytest.raises(KeyboardInterrupt):
        cli.main()


def test_incident_live_container_trips_then_stays_halted(admin, monkeypatch, capsys, caplog):
    client, path = admin
    seed(path)
    pipeline = ContinuousPipeline(db_path=str(path), graph_enabled=False)
    now = datetime.now(UTC)
    pipeline.entity_repo.save_batch([
        Entity(entity_type="Company", canonical_name="Example Company", description=desc,
               source_ku_ids=[], created_at=now, updated_at=now)
        for desc in ("One", "Two")
    ])
    monkeypatch.setenv("EMBEDDING_API_KEY", SECRET)
    monkeypatch.setenv("OPENAI_EMBEDDING_API_KEY", SECRET)
    monkeypatch.setenv("OPENAI_EMBEDDING_BASE_URL", "https://invalid.example")
    post = MagicMock(side_effect=failure(401))
    monkeypatch.setattr(httpx, "post", post)
    monkeypatch.setattr("src.retrieval.embedding.time.sleep", lambda _: None)
    extract = MagicMock(side_effect=unit)
    monkeypatch.setattr("src.knowledge_extractor.KnowledgeExtractor.extract", extract)
    monkeypatch.setattr("src.retrieval.indexing.try_create_vector_index", lambda _: None)
    monkeypatch.setattr(ContinuousPipeline, "_try_create_vector_index", lambda _: None)
    caplog.set_level(logging.WARNING)
    loop(monkeypatch, path, cycles=3)
    output = capsys.readouterr().out
    runs = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    assert extract.call_count == 5
    assert len(runs) == 3
    breaker = dict(tripped=True, consecutive_failures=5, last_reason="embedding:auth_401")
    assert all(run["circuit_breaker"] == breaker for run in runs)
    assert sum("tripped" in r.message.lower() and "5" in r.message and "auth_401" in r.message
               for r in caplog.records if r.levelno == logging.WARNING) == 3
    status = client.get(URL).json()
    offline = status["offline"]
    assert status["mode"] == "docker" and not status["fetch"]["running"]
    assert offline["running"] and offline["command"] == ["_run_offline"]
    assert offline["state"] == "tripped" and offline["severity"] == "error"
    assert offline["backlog"] == 7 and offline["last_success_at"] is None
    assert offline["circuit_breaker"] == breaker
    assert offline["dependencies"]["embedding"]["status"] == "auth_401"
    assert offline["units_per_run"] == 0 and len(offline["recent_runs"]) == 3
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM knowledge_units").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM knowledge_processing_log WHERE status='failed'").fetchone()[0] == 5
    assert SECRET not in output + caplog.text + json.dumps(status)


@pytest.mark.parametrize("generator", ["alias_generator", "description_generator"])
def test_repeated_llm_enhancement_failures_do_not_reuse_dirty_cache(tmp_path, generator):
    path = tmp_path / "news.db"
    seed(path)
    desc, alias = MagicMock(), MagicMock()
    desc.generate.return_value = "Description"
    alias.generate.return_value = []
    failing = alias if generator == "alias_generator" else desc
    failing.generate.side_effect = failure(429)
    pipeline = ContinuousPipeline(db_path=str(path), graph_enabled=False,
                                  description_generator=desc, alias_generator=alias)
    pipeline.extractor.extract = MagicMock(side_effect=unit)
    result = pipeline.run()
    assert failing.generate.call_count == 5
    assert not pipeline.entity_repo.get_all()
    assert result.circuit_breaker.last_reason == "llm:quota_429"
    assert SECRET not in str(result.errors)


def test_retry_eligibility_no_progress_then_zero_unit_success(admin, monkeypatch, caplog):
    client, path = admin
    seed(path, 4)
    pipeline = ContinuousPipeline(db_path=str(path), graph_enabled=False)
    pipeline.log_repo.log_batch([dict(doc_id=doc, status=status) for doc, status in
                                 [("d0", "failed"), ("d1", "partial"), ("d2", "success"), ("gone", "success")]])
    old = datetime.now(UTC) - timedelta(hours=54)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE news_articles SET created_at=?", (old.astimezone(timezone(timedelta(hours=8))).isoformat(),))
        db.execute("UPDATE knowledge_processing_log SET updated_at=?", (old.isoformat(),))
    monkeypatch.setattr("src.knowledge_extractor.KnowledgeExtractor._extract_with_llm",
                        MagicMock(side_effect=failure(429)))
    loop(monkeypatch, path)
    stalled = client.get(URL).json()["offline"]
    assert stalled["backlog"] == 3 and stalled["oldest_pending_age"] >= 54 * 3600 - 1
    assert stalled["dependencies"]["llm"]["status"] == "quota_429"
    assert "stalled" in stalled["alerts"] and SECRET not in str(stalled) + caplog.text
    monkeypatch.setattr("src.knowledge_extractor.KnowledgeExtractor._extract_with_llm",
                        MagicMock(return_value=[]))
    loop(monkeypatch, path, cycles=2)
    idle = client.get(URL).json()["offline"]
    assert idle["state"] == "idle" and idle["backlog"] == 0 and idle["oldest_pending_age"] is None
    assert idle["dependencies"]["llm"]["status"] == "ok"
    assert idle["units_per_run"] == 0 and idle["recent_runs"][0]["documents"] == 3
    assert datetime.fromisoformat(idle["last_success_at"]) > old
    assert queries.get_processing_summary(str(path))["total_processed"] == 4


def test_missing_and_invalid_telemetry_are_unknown(admin, caplog):
    client, path = admin
    info = client.get(URL).json()["offline"]
    assert not path.exists()
    assert info["backlog"] is None and info["state"] == "unknown"
    assert info["circuit_breaker"] is None and info["alerts"]
    path.write_bytes(b"invalid " + SECRET.encode())
    assert client.get(URL).json()["offline"]["backlog"] is None
    assert caplog.records and SECRET not in caplog.text


def test_worker_fence_stale_restart_and_corrupt_snapshot(admin, monkeypatch, caplog):
    from src.offline_health import BreakerState, OfflineMonitor

    client, path = admin
    seed(path, 1)
    ContinuousPipeline(db_path=str(path), graph_enabled=False)
    old = OfflineMonitor(str(path))
    old.complete(BreakerState(True, 5, "embedding:auth_401"), 0, 0)
    fresh = OfflineMonitor(str(path))
    fresh.publish(BreakerState(), force=True)
    old.complete(BreakerState(True, 5, "embedding:auth_401"), 0, 0)
    info = client.get(URL).json()["offline"]
    assert info["state"] == "recovering" and info["recent_runs"] == []
    assert info["dependencies"] == {}
    with sqlite3.connect(path) as db:
        now = datetime.now(UTC)
        db.execute("UPDATE offline_pipeline_health SET snapshot=json_set(snapshot, '$.heartbeat_at', ?, '$.worker_started_at', ?)",
                   ((now - timedelta(hours=54)).isoformat(), (now - timedelta(hours=55)).isoformat()))
    info = client.get(URL).json()["offline"]
    assert info["state"] == "stale" and info["circuit_breaker"] is None
    with sqlite3.connect(path) as db:
        db.execute("UPDATE offline_pipeline_health SET snapshot=json_set(snapshot,'$.circuit_breaker.last_reason', ?)", (SECRET,))
    info = client.get(URL).json()["offline"]
    assert info["state"] == "unknown" and SECRET not in str(info) + caplog.text
    fresh.publish(BreakerState(), force=True)
    assert client.get(URL).json()["offline"]["state"] == "recovering"
    with sqlite3.connect(path) as db:
        db.execute("BEGIN IMMEDIATE")
        fresh.publish(BreakerState(), force=True)
        assert "write unavailable" in caplog.text
        assert client.get(URL).json()["offline"]["state"] == "unknown"
        db.rollback()
    fresh.publish(BreakerState(), force=True)
    assert client.get(URL).json()["offline"]["state"] == "recovering"


def test_history_growth_and_fail_fast_alerts(admin):
    from src.offline_health import BreakerState, OfflineMonitor, HISTORY

    client, path = admin
    seed(path, 1)
    ContinuousPipeline(db_path=str(path), graph_enabled=False)
    worker = OfflineMonitor(str(path))
    for n in range(1, HISTORY + 3):
        seed(path, n)
        worker.complete(BreakerState(False, 3, "llm:quota_429"), 0, 2)
    info = client.get(URL).json()["offline"]
    assert len(info["recent_runs"]) == HISTORY and info["units_per_run"] == 2
    assert {"fail_fast", "backlog_growing"} <= set(info["alerts"])
    assert info["severity"] == "warning"

def test_active_first_run_and_passive_recovery(admin):
    from src.offline_health import BreakerState, OfflineMonitor, active_monitor, observe

    client, path = admin
    seed(path, 1)
    ContinuousPipeline(db_path=str(path), graph_enabled=False)
    worker = OfflineMonitor(str(path))
    worker.publish(BreakerState(), force=True)
    token = active_monitor.set(worker)
    try:
        observe("embedding", "quota_429")
        info = client.get(URL).json()["offline"]
        assert info["state"] == "processing" and "embedding" in info["alerts"]
        observe("embedding", "ok")
        info = client.get(URL).json()["offline"]
        assert info["dependencies"]["embedding"]["status"] == "ok"
        assert "embedding" not in info["alerts"]
    finally:
        active_monitor.reset(token)


def test_newer_container_cannot_inherit_old_trip_and_once_cannot_mask_it(admin, monkeypatch):
    from src.offline_health import BreakerState, OfflineMonitor

    client, path = admin
    seed(path, 1)
    ContinuousPipeline(db_path=str(path), graph_enabled=False)
    worker = OfflineMonitor(str(path))
    worker.complete(BreakerState(True, 5, "embedding:auth_401"), 0, 0)
    docker = MagicMock()
    after = int(worker.state.worker_started_at.timestamp()) + 1
    containers = [
        dict(State="running", Created=after - 5, Command="python -m src.cli _run_offline"),
        dict(State="running", Created=after, Command="python -m src.cli _run_offline --once"),
    ]
    docker.__enter__.return_value.get.return_value.json.return_value = containers
    monkeypatch.setattr(container_status, "_create_docker_client", lambda: docker)
    assert client.get(URL).json()["offline"]["state"] == "tripped"
    containers[0]["Created"] = after
    status = client.get(URL).json()["offline"]
    assert status["state"] == "recovering" and status["circuit_breaker"] is None
    assert status["alerts"] and not status["recent_runs"]
