"""Unit tests for EntityRole closed set, normalization, source enforcement, and cluster primary selection."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

from anthropic.types import ToolUseBlock

from src.entities import Entity
from src.entity_context_filter import filter_relevant_entities
from src.entity_master import EntityMasterIndex
from src.event_merging import build_event_cluster_snapshot
from src.knowledge_base import (
    EntityRef,
    EvidenceSpan,
    KnowledgeUnit,
    RawDocument,
    SourceRef,
    TimeRef,
)
from src.knowledge_extractor import KnowledgeExtractor
from src.marketdata.models import Instrument
from src.pipeline.continuous import ContinuousPipeline
from src.schemas.enums import (
    CORE_ENTITY_ROLES,
    ENTITY_ROLES,
    EXTRACTION_ENTITY_ROLES,
    EntityRole,
    normalize_entity_role,
    resolve_extracted_entity_role,
)


def _now() -> datetime:
    return datetime(2026, 12, 29, 10, 0, tzinfo=UTC)


def test_entity_role_closed_set_constants() -> None:
    assert len(ENTITY_ROLES) == 7
    assert len(CORE_ENTITY_ROLES) == 5
    assert len(EXTRACTION_ENTITY_ROLES) == 6
    assert "unknown" not in EXTRACTION_ENTITY_ROLES
    assert "mentioned_only" not in CORE_ENTITY_ROLES
    assert set(CORE_ENTITY_ROLES) | {"mentioned_only", "unknown"} == set(ENTITY_ROLES)


def test_normalize_entity_role_synonyms_and_priority() -> None:
    assert normalize_entity_role("actor") == EntityRole.ACTOR
    assert normalize_entity_role("mentioned-only") == EntityRole.MENTIONED_ONLY
    assert normalize_entity_role("Mentioned Only") == EntityRole.MENTIONED_ONLY
    assert normalize_entity_role("发行人") == EntityRole.ACTOR
    assert normalize_entity_role("披露方") == EntityRole.ACTOR
    assert normalize_entity_role("被收购方") == EntityRole.TARGET
    assert normalize_entity_role("被投资企业") == EntityRole.TARGET  # substring priority over 投资
    assert normalize_entity_role("合作方") == EntityRole.COUNTERPARTY
    assert normalize_entity_role("监管机构") == EntityRole.REGULATOR
    assert normalize_entity_role("控股股东") == EntityRole.INSIDER
    assert normalize_entity_role("顺带提及") == EntityRole.MENTIONED_ONLY
    assert normalize_entity_role("行业对比参照公司") == EntityRole.MENTIONED_ONLY
    assert normalize_entity_role("totally_unrecognized_xyz") == EntityRole.UNKNOWN
    assert normalize_entity_role(None) == EntityRole.UNKNOWN
    assert normalize_entity_role("   ") == EntityRole.UNKNOWN


def test_resolve_extracted_entity_role_context_fallbacks() -> None:
    # Rule 1: Announcement issuer matching doc_tickers (both ticker and secid formats) -> actor
    assert (
        resolve_extracted_entity_role(
            None,
            mention="宁德时代",
            entity_type="Company",
            identifiers={"ticker": "300750.SZ"},
            unit_type="financial_performance",
            source_type="announcement",
            doc_tickers=["300750.SZ"],
            all_entities=[
                {"mention": "宁德时代", "entity_type": "Company"},
                {"mention": "其他公司", "entity_type": "Company"},
            ],
        )
        == EntityRole.ACTOR
    )
    assert (
        resolve_extracted_entity_role(
            None,
            mention="宁德时代",
            entity_type="Company",
            identifiers={"secid": "0.300750"},
            unit_type="disclosure",
            source_type="announcement",
            doc_tickers=["300750.SZ"],
            all_entities=[
                {"mention": "宁德时代", "entity_type": "Company"},
                {"mention": "其他公司", "entity_type": "Company"},
            ],
        )
        == EntityRole.ACTOR
    )
    assert (
        resolve_extracted_entity_role(
            None,
            mention="腾讯控股",
            entity_type="Company",
            identifiers={"secid": "116.00700"},
            unit_type="disclosure",
            source_type="announcement",
            doc_tickers=["00700.HK"],
            all_entities=[
                {"mention": "腾讯控股", "entity_type": "Company"},
                {"mention": "其他公司", "entity_type": "Company"},
            ],
        )
        == EntityRole.ACTOR
    )
    # Rule 2: Organization in regulatory_action -> regulator
    assert (
        resolve_extracted_entity_role(
            None,
            mention="中国证监会",
            entity_type="Organization",
            unit_type="regulatory_action",
            all_entities=[
                {"mention": "中国证监会", "entity_type": "Organization"},
                {"mention": "某公司", "entity_type": "Company"},
            ],
        )
        == EntityRole.REGULATOR
    )
    # Rule 3: Person co-occurring with Company -> insider
    assert (
        resolve_extracted_entity_role(
            None,
            mention="曾毓群",
            entity_type="Person",
            unit_type="business_strategy",
            all_entities=[
                {"mention": "宁德时代", "entity_type": "Company"},
                {"mention": "曾毓群", "entity_type": "Person"},
            ],
        )
        == EntityRole.INSIDER
    )
    # Rule 4: Relation hints endpoints (symmetric -> counterparty, asymmetric -> target)
    assert (
        resolve_extracted_entity_role(
            None,
            mention="特斯拉",
            entity_type="Company",
            unit_type="strategic_cooperation",
            all_entities=[
                {"mention": "宁德时代", "entity_type": "Company"},
                {"mention": "特斯拉", "entity_type": "Company"},
            ],
            relation_hints=[
                {"relation_type": "合作", "subject_mention": "宁德时代", "object_mention": "特斯拉"}
            ],
        )
        == EntityRole.COUNTERPARTY
    )
    assert (
        resolve_extracted_entity_role(
            None,
            mention="快手",
            entity_type="Company",
            unit_type="investment",
            all_entities=[
                {"mention": "腾讯", "entity_type": "Company"},
                {"mention": "快手", "entity_type": "Company"},
            ],
            relation_hints=[
                {"relation_type": "投资", "subject_mention": "腾讯", "object_mention": "快手"}
            ],
        )
        == EntityRole.TARGET
    )
    # Rule 5: Sole entity fallback -> actor
    assert (
        resolve_extracted_entity_role(
            None,
            mention="比亚迪",
            entity_type="Company",
            unit_type="product_launch",
            all_entities=[{"mention": "比亚迪", "entity_type": "Company"}],
        )
        == EntityRole.ACTOR
    )


def test_entity_ref_backward_compatibility() -> None:
    # None stays None for legacy DB snapshots
    ref_none = EntityRef(mention="宁德时代")
    assert ref_none.role is None

    # Legacy free-text normalizes cleanly without raising ValidationError
    ref_cn = EntityRef(mention="宁德时代", role="发行人")  # type: ignore[arg-type]
    assert ref_cn.role == "actor"

    ref_misc = EntityRef(mention="宁德时代", role="legacy_free_text")  # type: ignore[arg-type]
    assert ref_misc.role == "unknown"


def test_extractor_enforces_authoritative_source_url_and_roles() -> None:
    doc = RawDocument(
        doc_id="cninfo_999",
        source_type="announcement",
        title="宁德时代2026年半年度业绩预告",
        content="【A股交易所公告】宁德时代（300750.SZ）披露业绩预告，业内对比比亚迪。",
        source_name="巨潮资讯网",
        published_at=_now(),
        url="https://static.cninfo.com.cn/finalpage/2026-12-29/999.PDF",
        market="CN",
        tickers=["300750.SZ"],
        ingested_at=_now(),
    )
    tool_block = ToolUseBlock(
        id="tool_1",
        type="tool_use",
        name="extract_knowledge_units",
        input={
            "knowledge_units": [
                {
                    "unit_kind": "event",
                    "unit_type": "financial_performance",
                    "summary": "宁德时代披露2026年半年度业绩预告",
                    "entities": [
                        {
                            "mention": "宁德时代",
                            "entity_type": "Company",
                            "role": "披露方",
                            "identifiers": {"ticker": "300750.SZ"},
                        },
                        {
                            "mention": "比亚迪",
                            "entity_type": "Company",
                            "role": "行业对比",
                            "identifiers": {},
                        },
                    ],
                    # LLM hallucinates wrong doc_id and missing/fake url
                    "source": {
                        "doc_id": "hallucinated_doc",
                        "source_name": "假来源",
                        "url": "https://fake.example.com/bad.pdf",
                    },
                    "evidence": [{"text": "宁德时代（300750.SZ）披露业绩预告"}],
                    "time": {
                        "event_time": "2026-12-29T00:00:00Z",
                        "published_at": "2020-01-01T00:00:00Z",
                        "extracted_at": "2020-01-01T00:00:00Z",
                    },
                    "confidence": 0.9,
                }
            ]
        },
    )
    fake_response = SimpleNamespace(content=[tool_block])
    extractor = KnowledgeExtractor(enable_llm=True)
    units = extractor._parse_llm_response(fake_response, doc)  # type: ignore[arg-type]

    assert len(units) == 1
    ku = units[0]
    assert ku.source.doc_id == "cninfo_999"
    assert ku.source.source_name == "巨潮资讯网"
    assert ku.source.url == "https://static.cninfo.com.cn/finalpage/2026-12-29/999.PDF"
    roles = {e.mention: e.role for e in ku.entities}
    assert roles == {"宁德时代": "actor", "比亚迪": "mentioned_only"}


def test_cluster_primary_entity_skips_mentioned_only() -> None:
    unit = KnowledgeUnit(
        unit_kind="event",
        unit_type="product_launch",
        summary="比亚迪发布新一代电池，业内对比宁德时代路线",
        entities=[
            EntityRef(entity_id="ent_catl", mention="宁德时代", entity_type="Company", role="mentioned_only"),
            EntityRef(entity_id="ent_byd", mention="比亚迪", entity_type="Company", role="actor"),
        ],
        source=SourceRef(doc_id="doc_1", source_name="测试源", url=None),
        evidence=[EvidenceSpan(text="比亚迪发布新一代电池，业内对比宁德时代路线")],
        time=TimeRef(event_time=_now(), published_at=_now(), extracted_at=_now()),
    )
    cluster = build_event_cluster_snapshot([unit])
    assert cluster.primary_entity_id == "ent_byd"


def test_filter_relevant_entities_prioritizes_document_tickers() -> None:
    tencent = Entity(
        entity_id="ent_tencent",
        entity_type="Company",
        canonical_name="腾讯控股",
        short_name="腾讯控股",
        secid="116.00700",
        identifiers={"secid": "116.00700", "ticker": "00700.HK"},
        source_ku_ids=["ku_1"],
        created_at=_now(),
        updated_at=_now(),
    )
    other = Entity(
        entity_id="ent_other",
        entity_type="Company",
        canonical_name="其他公司",
        source_ku_ids=["ku_2"],
        created_at=_now(),
        updated_at=_now(),
    )
    # Traditional Chinese title/content won't match simplified "腾讯控股" via Aho-Corasick,
    # but document.tickers=["00700.HK"] resolves to secid="116.00700" and ranks it first!
    doc = RawDocument(
        doc_id="hkex_1",
        source_type="announcement",
        title="騰訊控股年度業績公告",
        content="【港股交易所公告】騰訊控股（00700.HK）發佈公告，其他公司亦被提及。",
        source_name="港交所披露易",
        published_at=_now(),
        url="https://www1.hkexnews.hk/listedco/1.pdf",
        market="HK",
        tickers=["00700.HK"],
        ingested_at=_now(),
    )
    selected = filter_relevant_entities(doc, {"ent_tencent": tencent, "ent_other": other})
    assert selected[0].canonical_name == "腾讯控股"


def test_pipeline_announcement_ticker_backfill_respects_subsidiary_guardrail(tmp_path) -> None:
    master_index = EntityMasterIndex(
        [
            Instrument(
                secid="0.300750",
                symbol="300750",
                market=0,
                name="宁德时代",
                pinyin="NDSD",
                asset_type="stock",
            )
        ]
    )
    pipeline = ContinuousPipeline(
        db_path=str(tmp_path / "pipe.db"),
        graph_enabled=False,
        extractor=MagicMock(),
        master_index=master_index,
        embedding_provider=None,
        description_generator=MagicMock(),
    )

    doc = RawDocument(
        doc_id="cninfo_backfill_1",
        source_type="announcement",
        title="宁德时代与宁德时代新能源销售有限公司公告",
        content="宁德时代披露公告，涉及其子公司宁德时代销售服务有限公司。",
        source_name="巨潮资讯网",
        published_at=_now(),
        url="https://static.cninfo.com.cn/finalpage/1.PDF",
        market="CN",
        tickers=["300750.SZ"],
        ingested_at=_now(),
    )
    ku = KnowledgeUnit(
        unit_kind="event",
        unit_type="disclosure",
        summary="宁德时代披露公告",
        entities=[
            EntityRef(mention="宁德时代", entity_type="Company", role="actor"),
            EntityRef(mention="宁德时代销售服务有限公司", entity_type="Company", role="insider"),
        ],
        source=SourceRef(doc_id=doc.doc_id, source_name=doc.source_name, url=doc.url),
        evidence=[EvidenceSpan(text="宁德时代披露公告")],
        time=TimeRef(event_time=_now(), published_at=_now(), extracted_at=_now()),
    )

    pipeline._backfill_announcement_entity_identifiers(doc, ku)
    by_mention = {e.mention: e for e in ku.entities}
    assert by_mention["宁德时代"].identifiers["ticker"] == "300750.SZ"
    assert by_mention["宁德时代"].identifiers["secid"] == "0.300750"
    # Subsidiary must NOT inherit parent's secid/ticker
    assert "secid" not in by_mention["宁德时代销售服务有限公司"].identifiers
    assert "ticker" not in by_mention["宁德时代销售服务有限公司"].identifiers
