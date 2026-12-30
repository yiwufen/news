"""Unit tests for entity master data anchoring, normalization, and subsidiary guardrails."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from src.entities import Entity, EntityRepository
from src.entity_master import (
    EntityMasterIndex,
    anchor_entities_with_master,
    clean_stock_short_name,
    extract_stock_core_name,
    format_ticker_from_secid,
    is_subsidiary_or_branch_name,
    parse_security_code,
)
from src.marketdata.models import Instrument
from src.marketdata.store import MarketStore


def _sample_instruments() -> list[Instrument]:
    return [
        Instrument("0.000725", "000725", 0, "京东方Ａ", "jdfa", "stock"),
        Instrument("116.00710", "00710", 116, "京东方精电", None, "stock"),
        Instrument("1.600519", "600519", 1, "贵州茅台", "gzmt", "stock"),
        Instrument("0.300750", "300750", 0, "宁德时代", "ndsd", "stock"),
        Instrument("0.002594", "002594", 0, "比亚迪", "byd", "stock"),
        Instrument("116.01211", "01211", 116, "比亚迪股份", None, "stock"),
        Instrument("116.00700", "00700", 116, "腾讯控股", None, "stock"),
        Instrument("116.01810", "01810", 116, "小米集团-W", None, "stock"),
        Instrument("0.000002", "000002", 0, "万  科Ａ", "wka", "stock"),
        Instrument("0.000001", "000001", 0, "平安银行", "payh", "stock"),
        Instrument("1.601318", "601318", 1, "中国平安", "zgpa", "stock"),
        Instrument("1.000001", "000001", 1, "上证指数", "szzs", "index"),
        Instrument("100.HSI", "HSI", 100, "恒生指数", None, "index"),
    ]


class TestMasterNameAndCodeHelpers:
    def test_clean_stock_short_name(self) -> None:
        assert clean_stock_short_name("京东方Ａ") == "京东方A"
        assert clean_stock_short_name("万  科Ａ") == "万科A"
        assert clean_stock_short_name("腾讯控股") == "腾讯控股"

    def test_extract_stock_core_name(self) -> None:
        assert extract_stock_core_name("*ST康美") == "康美"
        assert extract_stock_core_name("京东方A") == "京东方"
        assert extract_stock_core_name("京东方Ａ") == "京东方"
        assert extract_stock_core_name("小米集团-W") == "小米"
        assert extract_stock_core_name("京东集团-SW") == "京东"
        assert "tcl" in extract_stock_core_name("TCL科技")

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("0.000725", "0.000725"),
            ("1.600519", "1.600519"),
            ("116.00700", "116.00700"),
            ("000725.SZ", "0.000725"),
            ("sz000725", "0.000725"),
            ("600519.SH", "1.600519"),
            ("SH600519", "1.600519"),
            ("00700.HK", "116.00700"),
            ("1211.HK", "116.01211"),
            ("HK00700", "116.00700"),
            ("HK01810", "116.01810"),
            ("300750", "0.300750"),
            ("600519", "1.600519"),
            ("00700", "116.00700"),
            ("宁德时代", None),
            ("em_20260527_1234", None),
            ("TSLA", None),
            ("100.HSI", None),
            ("", None),
        ],
    )
    def test_parse_security_code(self, raw: str, expected: str | None) -> None:
        assert parse_security_code(raw) == expected

    def test_format_ticker_from_secid(self) -> None:
        assert format_ticker_from_secid("0.000725") == "000725.SZ"
        assert format_ticker_from_secid("1.600519") == "600519.SH"
        assert format_ticker_from_secid("116.00700") == "00700.HK"
        assert format_ticker_from_secid("100.HSI") is None

    def test_list_instruments_filters_indices(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        store.replace_instruments([i for i in _sample_instruments() if i.market in (0, 1)])
        for inst in _sample_instruments():
            if inst.market not in (0, 1):
                store.upsert_instrument(inst)

        stocks = store.list_instruments(asset_type="stock")
        secids = {i.secid for i in stocks}
        assert "0.000001" in secids  # 平安银行
        assert "1.000001" not in secids  # 上证指数 excluded
        assert "100.HSI" not in secids  # 恒生指数 excluded

        master = EntityMasterIndex.from_market_store(store)
        assert master.get_by_secid("1.000001") is None
        assert master.get_by_secid("0.000001") is not None


class TestMasterIndexAndGuardrails:
    def test_ah_dual_listing_convergence(self) -> None:
        # Both A-share and HK share the same core name "比亚迪"
        insts = [
            Instrument("0.002594", "002594", 0, "比亚迪", "byd", "stock"),
            Instrument("116.01211", "01211", 116, "比亚迪", None, "stock"),
        ]
        master = EntityMasterIndex(insts)
        assert master.get_hk_pair("0.002594") == "116.01211"

        # Default resolves to A-share
        unique, _ = master.resolve_mention("比亚迪")
        assert unique is not None
        assert unique.secid == "0.002594"

        # Explicit HK code resolves to HK
        hk_inst, _ = master.resolve_mention("01211.HK")
        assert hk_inst is not None
        assert hk_inst.secid == "116.01211"

    def test_subsidiary_guardrails(self) -> None:
        # Listed parent full names MUST pass (False = not subsidiary)
        assert not is_subsidiary_or_branch_name(
            "京东方科技集团股份有限公司", "京东方", master_short_name="京东方A"
        )
        assert not is_subsidiary_or_branch_name(
            "宁德时代新能源科技股份有限公司", "宁德时代", master_short_name="宁德时代"
        )
        assert not is_subsidiary_or_branch_name(
            "贵州茅台酒股份有限公司", "贵州茅台", master_short_name="贵州茅台"
        )

        # Subsidiaries & regional branches MUST be blocked (True = subsidiary)
        assert is_subsidiary_or_branch_name(
            "合肥京东方光电科技有限公司", "京东方", master_short_name="京东方A"
        )
        assert is_subsidiary_or_branch_name(
            "成都京东方显示技术有限公司", "京东方", master_short_name="京东方A"
        )
        assert is_subsidiary_or_branch_name(
            "小米汽车", "小米", master_short_name="小米集团-W"
        )
        assert is_subsidiary_or_branch_name(
            "平安基金", "中国平安", master_short_name="中国平安"
        )
        assert is_subsidiary_or_branch_name(
            "特斯拉（上海）有限公司", "特斯拉", master_short_name="特斯拉"
        )
        assert is_subsidiary_or_branch_name(
            "特斯拉汽车销售服务（雄安）有限公司", "特斯拉", master_short_name="特斯拉"
        )
        assert is_subsidiary_or_branch_name(
            "i茅台", "贵州茅台", entity_type="Product", master_short_name="贵州茅台"
        )


class TestBackfillSeedAndLazyMigration:
    def test_dirty_stock_code_blocked_and_logged(self, tmp_path: Path) -> None:
        repo = EntityRepository(str(tmp_path / "news.db"))
        now = datetime.now(UTC)
        xiaomi_auto = Entity(
            entity_id="ent_33fcf6d20583",
            entity_type="Company",
            canonical_name="小米汽车",
            aliases=["小米汽车", "小米"],
            identifiers={"stock_code": "HK01810"},
            source_ku_ids=["ku_1"],
            created_at=now,
            updated_at=now,
        )
        repo.save_batch([xiaomi_auto])

        master = EntityMasterIndex(_sample_instruments())
        report, updated = anchor_entities_with_master(
            repo, master, mode="backfill", dry_run=False
        )
        assert report.anchored == 0
        assert len(updated) == 0
        assert any(
            c.kind == "subsidiary_code_conflict" and c.entity_id == "ent_33fcf6d20583"
            for c in report.conflicts
        )
        loaded = repo.get_by_ids(["ent_33fcf6d20583"])[0]
        assert loaded.secid is None
        assert loaded.entity_id == "ent_33fcf6d20583"

    def test_backfill_idempotent_and_preserves_entity_ids(self, tmp_path: Path) -> None:
        repo = EntityRepository(str(tmp_path / "news.db"))
        now = datetime.now(UTC)
        entities = [
            Entity(
                entity_id="ent_boe",
                entity_type="Company",
                canonical_name="京东方科技集团股份有限公司",
                aliases=["京东方"],
                identifiers={},
                source_ku_ids=["ku_1", "ku_2"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_catl",
                entity_type="Company",
                canonical_name="宁德时代",
                aliases=["CATL"],
                identifiers={"宁德时代": "宁德时代"},
                source_ku_ids=["ku_3"],
                created_at=now,
                updated_at=now,
            ),
            Entity(
                entity_id="ent_tesla_legacy",
                entity_type="Company",
                canonical_name="特斯拉汽车销售服务（雄安）有限公司",
                aliases=["特斯拉"],
                identifiers={},
                source_ku_ids=["ku_4"],
                created_at=now,
                updated_at=now,
            ),
        ]
        repo.save_batch(entities)
        master = EntityMasterIndex(_sample_instruments())

        report1, _ = anchor_entities_with_master(repo, master, mode="backfill", dry_run=False)
        assert report1.anchored == 2
        assert report1.curated_updated == 1

        # Verify IDs and canonical names are unchanged
        boe = repo.get_by_ids(["ent_boe"])[0]
        assert boe.entity_id == "ent_boe"
        assert boe.canonical_name == "京东方科技集团股份有限公司"
        assert boe.short_name == "京东方A"
        assert boe.secid == "0.000725"
        assert boe.identifiers["secid"] == "0.000725"
        assert boe.identifiers["ticker"] == "000725.SZ"

        tesla = repo.get_by_ids(["ent_tesla_legacy"])[0]
        assert tesla.entity_id == "ent_tesla_legacy"
        assert tesla.short_name == "特斯拉"
        assert tesla.secid is None
        assert tesla.identifiers["ticker"] == "TSLA"

        # Second run MUST be a complete no-op
        report2, updated2 = anchor_entities_with_master(repo, master, mode="backfill", dry_run=False)
        assert report2.total_written == 0
        assert updated2 == []

    def test_secid_competition_picks_winner_and_keeps_loser_id(self, tmp_path: Path) -> None:
        repo = EntityRepository(str(tmp_path / "news.db"))
        now = datetime.now(UTC)
        e_tencent_short = Entity(
            entity_id="ent_tx_1",
            entity_type="Company",
            canonical_name="腾讯",
            aliases=["腾讯"],
            identifiers={},
            source_ku_ids=[f"ku_{i}" for i in range(134)],
            created_at=now - timedelta(days=10),
            updated_at=now,
        )
        e_tencent_full = Entity(
            entity_id="ent_tx_2",
            entity_type="Company",
            canonical_name="腾讯控股",
            aliases=["腾讯控股"],
            identifiers={},
            source_ku_ids=[f"ku_b_{i}" for i in range(5)],
            created_at=now,
            updated_at=now,
        )
        repo.save_batch([e_tencent_short, e_tencent_full])
        master = EntityMasterIndex(_sample_instruments())

        report, _ = anchor_entities_with_master(repo, master, mode="backfill", dry_run=False)
        assert report.anchored == 1
        assert len(report.conflicts) == 1
        conflict = report.conflicts[0]
        assert conflict.kind == "secid_competition"
        assert conflict.target_secid == "116.00700"

        # Exact short_name ("腾讯控股") wins; loser keeps its entity_id & secid=None
        winner = repo.get_by_ids(["ent_tx_2"])[0]
        loser = repo.get_by_ids(["ent_tx_1"])[0]
        assert winner.secid == "116.00700"
        assert loser.secid is None
        assert loser.entity_id == "ent_tx_1"

    def test_seed_mode_idempotent(self, tmp_path: Path) -> None:
        repo = EntityRepository(str(tmp_path / "news.db"))
        master = EntityMasterIndex(_sample_instruments())

        r1, _ = anchor_entities_with_master(repo, master, mode="seed", dry_run=False)
        assert r1.seeded == len(master)
        assert len(repo.get_all()) == len(master)

        r2, updated2 = anchor_entities_with_master(repo, master, mode="seed", dry_run=False)
        assert r2.seeded == 0
        assert r2.total_written == 0
        assert updated2 == []
        assert len(repo.get_all()) == len(master)

    def test_legacy_db_opened_readonly_without_ddl_mutation(self, tmp_path: Path) -> None:
        """Opening a legacy DB (without short_name/secid) must NOT alter its bytes."""
        legacy_db = tmp_path / "legacy.db"
        with sqlite3.connect(legacy_db) as conn:
            conn.execute(
                """
                CREATE TABLE entities (
                    entity_id TEXT PRIMARY KEY,
                    canonical_name TEXT NOT NULL,
                    entity_type TEXT NOT NULL DEFAULT '',
                    primary_identifier TEXT,
                    updated_at TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    normalized_name TEXT
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE entity_aliases (
                    entity_id TEXT NOT NULL,
                    normalized_alias TEXT NOT NULL,
                    PRIMARY KEY (entity_id, normalized_alias)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE entity_identifiers (
                    entity_id TEXT NOT NULL,
                    identifier_key TEXT NOT NULL,
                    identifier_value TEXT NOT NULL,
                    PRIMARY KEY (entity_id, identifier_key)
                )
                """
            )
            conn.commit()

        before_sha = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
        repo = EntityRepository(str(legacy_db))
        assert repo._master_schema_ready is False
        assert repo.get_all() == []
        after_sha = hashlib.sha256(legacy_db.read_bytes()).hexdigest()
        assert before_sha == after_sha

        # Explicit ensure_master_schema migrates idempotently
        stats = repo.ensure_master_schema()
        assert stats["columns_added"] == 2
        assert repo._master_schema_ready is True

    def test_admin_entity_edit_validates_secid_format_and_uniqueness(
        self, tmp_path: Path
    ) -> None:
        from src.admin.auth import TokenPayload
        from src.admin.service import AdminWriteService

        db_path = str(tmp_path / "admin.db")
        repo = EntityRepository(db_path)
        now = datetime.now(UTC)
        e1 = Entity(
            entity_id="ent_admin_1",
            entity_type="Company",
            canonical_name="京东方A",
            short_name="京东方A",
            secid="0.000725",
            aliases=["京东方"],
            identifiers={"secid": "0.000725"},
            source_ku_ids=["ku_1"],
            created_at=now,
            updated_at=now,
        )
        e2 = Entity(
            entity_id="ent_admin_2",
            entity_type="Company",
            canonical_name="宁德时代",
            aliases=["CATL"],
            identifiers={},
            source_ku_ids=["ku_2"],
            created_at=now,
            updated_at=now,
        )
        repo.save_batch([e1, e2])

        user = TokenPayload(user_id=1, username="admin", role="admin")
        service = AdminWriteService(db_path, user)
        service._graph_attempted = True  # skip Neo4j connection in unit test

        # Invalid format rejected with ValueError
        with pytest.raises(ValueError, match="Invalid secid format"):
            service.entity_edit("ent_admin_2", {"secid": "INVALID_CODE"})

        # Duplicate secid owned by another entity rejected with ValueError
        with pytest.raises(ValueError, match="already assigned"):
            service.entity_edit("ent_admin_2", {"secid": "0.000725"})

        # Valid unused secid succeeds
        updated = service.entity_edit(
            "ent_admin_2", {"short_name": "宁德时代", "secid": "0.300750"}
        )
        assert updated.secid == "0.300750"
        assert updated.short_name == "宁德时代"
