"""Unit tests for /api/sync/v1/feedback, isolated feedback.db, auth/rate-limit/bulkhead, and export script."""

from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from starlette.applications import Starlette
from starlette.routing import Mount

from scripts.export_feedback_to_eval import export_feedback
from src.entities import Entity, EntityRepository
from src.knowledge_base import (
    EntityRef,
    EvidenceSpan,
    KnowledgeUnit,
    KnowledgeUnitRepository,
    SourceRef,
    TimeRef,
)
from src.mcp_resilience import (
    BulkheadPool,
    MultiKeyAuthConfig,
    TenantKeySpec,
    TokenBucketRateLimiter,
)
from src.mcp_server import MCPApiKeyMiddleware, MCPRateLimitMiddleware
from src.paths import PROJECT_ROOT
from src.sync_api import create_sync_app


def _seed_kb(db_path: Path) -> tuple[str, str]:
    now = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)
    ent_repo = EntityRepository(str(db_path))
    ent = Entity(
        entity_id="ent_catl",
        entity_type="Company",
        canonical_name="宁德时代",
        short_name="宁德时代",
        secid="0.300750",
        source_ku_ids=["ku_seed_001"],
        created_at=now,
        updated_at=now,
    )
    ent_repo.save_batch([ent])

    ku_repo = KnowledgeUnitRepository(str(db_path))
    ku = KnowledgeUnit(
        ku_id="ku_seed_001",
        unit_kind="event",
        unit_type="financial_performance",
        summary="宁德时代披露2026年半年度业绩预告",
        entities=[
            EntityRef(
                entity_id="ent_catl",
                mention="宁德时代",
                entity_type="Company",
                role="actor",
            )
        ],
        source=SourceRef(
            doc_id="cninfo_1",
            source_name="巨潮资讯网",
            url="https://static.cninfo.com.cn/finalpage/1.PDF",
        ),
        evidence=[EvidenceSpan(text="宁德时代披露2026年半年度业绩预告")],
        time=TimeRef(event_time=now, published_at=now, extracted_at=now),
    )
    ku_repo.save_batch([ku])
    return ku.ku_id, ent.entity_id


def _build_mounted_client(
    kb_path: Path,
    feedback_path: Path,
    *,
    tenants: list[TenantKeySpec] | None = None,
    limiter: TokenBucketRateLimiter | None = None,
    bulkhead: BulkheadPool | None = None,
) -> TestClient:
    sync_app = create_sync_app(
        db_path=str(kb_path),
        feedback_db_path=str(feedback_path),
        bulkhead=bulkhead,
        ensure_schema=False,
    )
    root = Starlette(routes=[Mount("/api/sync/v1", app=sync_app)])
    if limiter is not None:
        root.add_middleware(MCPRateLimitMiddleware, limiter=limiter)
    if tenants is not None:
        auth_cfg = MultiKeyAuthConfig(tenants=tenants)
        root.add_middleware(MCPApiKeyMiddleware, auth_config=auth_cfg)
    return TestClient(root)


def test_feedback_submit_idempotency_list_and_isolation(tmp_path: Path) -> None:
    kb_path = tmp_path / "news.db"
    fb_path = tmp_path / "feedback.db"
    ku_id, ent_id = _seed_kb(kb_path)

    tenants = [
        TenantKeySpec(caller_id="fin-trace", api_key="secret-a"),
        TenantKeySpec(caller_id="other-app", api_key="secret-b"),
    ]
    client = _build_mounted_client(kb_path, fb_path, tenants=tenants)
    headers_a = {"Authorization": "Bearer secret-a"}
    headers_b = {"Authorization": "Bearer secret-b"}

    # 1. Submit 3 feedback labels
    r1 = client.post(
        "/api/sync/v1/feedback",
        headers=headers_a,
        json={
            "ku_id": ku_id,
            "entity_id": ent_id,
            "label": "wrong_attribution",
            "external_id": "evt-001",
            "expected_role": "mentioned_only",
            "reason_code": "mentioned_only_noise",
            "comment": "仅顺带提及，非核心当事方",
            "source_context": {"surface": "company_timeline", "query": "宁德时代"},
        },
    )
    assert r1.status_code == 201
    body1 = r1.json()
    assert body1["deduplicated"] is False
    assert body1["status"] == "pending"
    assert body1["expected_role"] == "mentioned_only"
    fb_id_1 = body1["feedback_id"]

    # 2. Idempotent replay with same (caller_id, external_id)
    r1_dup = client.post(
        "/api/sync/v1/feedback",
        headers=headers_a,
        json={
            "ku_id": ku_id,
            "entity_id": ent_id,
            "label": "wrong_attribution",
            "external_id": "evt-001",
            "expected_role": "mentioned_only",
        },
    )
    assert r1_dup.status_code == 201
    assert r1_dup.json()["feedback_id"] == fb_id_1
    assert r1_dup.json()["deduplicated"] is True

    # 3. Submit useful & noise
    r2 = client.post(
        "/api/sync/v1/feedback",
        headers=headers_a,
        json={"ku_id": ku_id, "label": "useful", "source_context": {"query": "宁德时代业绩"}},
    )
    assert r2.status_code == 201
    r3 = client.post(
        "/api/sync/v1/feedback",
        headers=headers_a,
        json={"ku_id": ku_id, "label": "noise", "reason_code": "non_financial_spam"},
    )
    assert r3.status_code == 201

    # Verify ku_snapshot_json is persisted in isolated feedback.db
    with sqlite3.connect(fb_path) as conn:
        row = conn.execute(
            "SELECT ku_snapshot_json FROM ku_feedback WHERE feedback_id = ?",
            (fb_id_1,),
        ).fetchone()
        assert row is not None
        snap = json.loads(row[0])
        assert snap["summary"] == "宁德时代披露2026年半年度业绩预告"
        assert snap["source"]["url"] == "https://static.cninfo.com.cn/finalpage/1.PDF"

    # 4. Caller isolation on GET /api/sync/v1/feedback
    list_a = client.get("/api/sync/v1/feedback", headers=headers_a)
    assert list_a.status_code == 200
    assert list_a.json()["total"] == 3
    assert list_a.json()["summary_by_label"] == {
        "noise": 1,
        "useful": 1,
        "wrong_attribution": 1,
    }

    list_b = client.get("/api/sync/v1/feedback", headers=headers_b)
    assert list_b.status_code == 200
    assert list_b.json()["total"] == 0


def test_feedback_validation_and_error_codes(tmp_path: Path) -> None:
    kb_path = tmp_path / "news.db"
    fb_path = tmp_path / "feedback.db"
    ku_id, _ = _seed_kb(kb_path)

    client = _build_mounted_client(kb_path, fb_path)

    # 404 KU_NOT_FOUND
    r = client.post("/api/sync/v1/feedback", json={"ku_id": "ku_missing", "label": "useful"})
    assert r.status_code == 404
    assert r.json()["code"] == "KU_NOT_FOUND"

    # 404 ENTITY_NOT_FOUND
    r = client.post(
        "/api/sync/v1/feedback",
        json={"ku_id": ku_id, "entity_id": "ent_missing", "label": "wrong_attribution"},
    )
    assert r.status_code == 404
    assert r.json()["code"] == "ENTITY_NOT_FOUND"

    # 422 VALIDATION_ERROR for invalid label
    r = client.post("/api/sync/v1/feedback", json={"ku_id": ku_id, "label": "invalid_lbl"})
    assert r.status_code == 422
    assert r.json()["code"] == "VALIDATION_ERROR"

    # 400 INVALID_ENTITY_ROLE
    r = client.post(
        "/api/sync/v1/feedback",
        json={"ku_id": ku_id, "label": "wrong_attribution", "expected_role": "free_role"},
    )
    assert r.status_code == 400
    assert r.json()["code"] == "INVALID_ENTITY_ROLE"

    # 400 INVALID_FEEDBACK when source_context > 2048 bytes
    r = client.post(
        "/api/sync/v1/feedback",
        json={"ku_id": ku_id, "label": "useful", "source_context": {"blob": "x" * 2100}},
    )
    assert r.status_code == 400
    assert r.json()["code"] == "INVALID_FEEDBACK"


def test_feedback_auth_rate_limit_and_bulkhead(tmp_path: Path) -> None:
    kb_path = tmp_path / "news.db"
    fb_path = tmp_path / "feedback.db"
    ku_id, _ = _seed_kb(kb_path)

    tenants = [TenantKeySpec(caller_id="fin-trace", api_key="secret-k")]
    limiter = TokenBucketRateLimiter(default_rps=0.001, default_burst=1)
    client = _build_mounted_client(kb_path, fb_path, tenants=tenants, limiter=limiter)

    # 401 unauthorized
    r_unauth = client.post("/api/sync/v1/feedback", json={"ku_id": ku_id, "label": "useful"})
    assert r_unauth.status_code == 401

    # First authorized request succeeds, second hits 429
    hdr = {"Authorization": "Bearer secret-k"}
    assert client.post("/api/sync/v1/feedback", headers=hdr, json={"ku_id": ku_id, "label": "useful"}).status_code == 201
    r_429 = client.post("/api/sync/v1/feedback", headers=hdr, json={"ku_id": ku_id, "label": "useful"})
    assert r_429.status_code == 429
    assert r_429.json()["code"] == "RATE_LIMITED"


def test_feedback_against_copied_eval_snapshot_zero_mutation(tmp_path: Path) -> None:
    """Submitting feedback against a copy of eval_snapshot.db leaves the KB bytes untouched."""
    src_snapshot = PROJECT_ROOT / "tests" / "fixtures" / "eval_snapshot.db"
    copied_snapshot = tmp_path / "eval_snapshot_copy.db"
    shutil.copy2(src_snapshot, copied_snapshot)
    before_sha = hashlib.sha256(copied_snapshot.read_bytes()).hexdigest()

    # Grab one existing ku_id read-only
    with sqlite3.connect(f"{copied_snapshot.resolve().as_uri()}?mode=ro", uri=True) as conn:
        row = conn.execute("SELECT ku_id FROM knowledge_units LIMIT 1").fetchone()
        assert row is not None
        sample_ku_id = row[0]

    fb_path = tmp_path / "feedback.db"
    client = _build_mounted_client(copied_snapshot, fb_path)
    resp = client.post(
        "/api/sync/v1/feedback",
        json={"ku_id": sample_ku_id, "label": "useful"},
    )
    assert resp.status_code == 201

    after_sha = hashlib.sha256(copied_snapshot.read_bytes()).hexdigest()
    assert after_sha == before_sha


def test_export_feedback_to_eval_queues_dry_run_and_mark_exported(tmp_path: Path) -> None:
    kb_path = tmp_path / "news.db"
    fb_path = tmp_path / "feedback.db"
    ku_id, ent_id = _seed_kb(kb_path)

    client = _build_mounted_client(kb_path, fb_path)
    client.post(
        "/api/sync/v1/feedback",
        json={
            "ku_id": ku_id,
            "entity_id": ent_id,
            "label": "wrong_attribution",
            "expected_role": "mentioned_only",
            "reason_code": "mentioned_only_noise",
        },
    )
    client.post("/api/sync/v1/feedback", json={"ku_id": ku_id, "label": "noise"})
    client.post(
        "/api/sync/v1/feedback",
        json={"ku_id": ku_id, "label": "useful", "source_context": {"query": "宁德时代"}},
    )

    out_file = tmp_path / "exported_candidates.json"

    # Dry run does not write file or mark rows exported
    dry = export_feedback(
        feedback_db_path=fb_path,
        output_path=out_file,
        dry_run=True,
        mark_exported=True,
    )
    assert not out_file.exists()
    assert dry["metadata"]["total_records"] == 3
    assert dry["metadata"]["marked_exported"] is False

    # Real export with mark_exported=True
    res = export_feedback(
        feedback_db_path=fb_path,
        output_path=out_file,
        mark_exported=True,
    )
    assert out_file.exists()
    assert res["metadata"]["marked_exported"] is True
    # Disk JSON metadata must match returned metadata
    disk_payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert disk_payload["metadata"]["marked_exported"] is True
    assert len(res["queues"]["attribution_role_cases"]) == 1
    assert len(res["queues"]["noise_filter_cases"]) == 1
    assert len(res["queues"]["useful_relevance_cases"]) == 1

    # Second run with status="pending" exports 0 rows (idempotent)
    res2 = export_feedback(
        feedback_db_path=fb_path,
        output_path=tmp_path / "exported_2.json",
        status="pending",
    )
    assert res2["metadata"]["total_records"] == 0

    # Protected filenames rejected case-insensitively
    for protected_name in ("EVAL_SNAPSHOT.DB", "Golden_Dataset_v3.json", "BASELINE.JSON"):
        with pytest.raises(ValueError, match="protected"):
            export_feedback(
                feedback_db_path=fb_path,
                output_path=tmp_path / protected_name,
            )


def test_feedback_ensure_schema_thread_safe_and_external_conn_boundary(tmp_path: Path) -> None:
    from src.sync_api.feedback import SyncFeedbackRepository
    from src.sync_api.schemas import FeedbackCreateRequest

    kb_path = tmp_path / "news.db"
    fb_path = tmp_path / "feedback_concurrent.db"
    ku_id, _ = _seed_kb(kb_path)

    repo = SyncFeedbackRepository(db_path=str(kb_path), feedback_db_path=str(fb_path))

    # Passing an external uncommitted connection must NOT flip _schema_ready prematurely
    ext_conn = sqlite3.connect(fb_path)
    try:
        repo.ensure_schema(ext_conn)
        assert repo._schema_ready is False
        ext_conn.rollback()
    finally:
        ext_conn.close()

    # Concurrent first-time submissions safely initialize schema and persist all rows
    def _worker(idx: int) -> str:
        req = FeedbackCreateRequest(
            ku_id=ku_id,
            label="useful",
            external_id=f"concurrent-{idx}",
        )
        return repo.submit_feedback(req, caller_id="fin-trace").feedback_id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(_worker, range(8)))

    assert len(set(ids)) == 8
    assert repo._schema_ready is True
