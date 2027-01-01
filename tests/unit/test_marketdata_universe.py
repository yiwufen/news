"""universe 本地符号解析测试（含 news#37 美股标识、别名归一与共享 resolver）。"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any, cast

import pytest

from src.marketdata.models import Instrument
from src.marketdata.providers.base import ProviderError, SearchProvider
from src.marketdata.service import MarketDataService
from src.marketdata.providers.eastmoney import EastMoneyProvider
from src.marketdata.providers.tencent import TencentProvider
from src.marketdata.store import MarketStore
from src.marketdata.symbols import (
    US_MARKETS,
    US_SECID_PATTERN,
    canonical_us_secid,
    is_us_secid,
    normalize_us_symbol,
    parse_us_secid_input,
    strip_us_suffix,
    us_compact_candidate,
    us_display_symbol,
)
from src.marketdata.universe import (
    DEFAULT_INDICES,
    InstrumentLookup,
    InstrumentResolver,
    QueryKind,
    _suffixed_to_secid,
    lookup_instruments,
    parse_query,
    universe_is_stale,
)
from src.marketdata.us_instruments import DEFAULT_US_INSTRUMENTS, US_COMPACT_SHORTCUTS

import re


@pytest.fixture()
def store(tmp_path: Path) -> MarketStore:
    s = MarketStore(tmp_path / "market.db")
    s.replace_instruments(
        [
            Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock"),
            Instrument("0.000001", "000001", 0, "平安银行", "PAYH", "stock"),
            Instrument("1.000001", "000001", 1, "上证指数", "SZZS", "index"),
            Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock"),
            Instrument("0.300750", "300750", 0, "宁德时代", "NDSD", "stock"),
        ]
    )
    return s


class TestLookupInstruments:
    def test_secid_exact(self, store: MarketStore) -> None:
        result = lookup_instruments(store, "1.600519")
        assert [i.secid for i in result] == ["1.600519"]

    def test_suffixed_forms(self, store: MarketStore) -> None:
        assert [i.secid for i in lookup_instruments(store, "600519.SH")] == [
            "1.600519"
        ]
        assert [i.secid for i in lookup_instruments(store, "sh600519")] == [
            "1.600519"
        ]
        assert [i.secid for i in lookup_instruments(store, "00700.HK")] == [
            "116.00700"
        ]
        assert [i.secid for i in lookup_instruments(store, "HK00700")] == [
            "116.00700"
        ]

    def test_pure_symbol_multiple_candidates(self, store: MarketStore) -> None:
        # 000001 = 平安银行 + 上证指数：全部返回，不自动选择
        result = lookup_instruments(store, "000001")
        assert {i.secid for i in result} == {"0.000001", "1.000001"}

    def test_pure_symbol_unique(self, store: MarketStore) -> None:
        assert [i.secid for i in lookup_instruments(store, "600519")] == [
            "1.600519"
        ]

    def test_pinyin_prefix(self, store: MarketStore) -> None:
        assert [i.secid for i in lookup_instruments(store, "GZMT")] == [
            "1.600519"
        ]
        assert [i.secid for i in lookup_instruments(store, "gzmt")] == [
            "1.600519"
        ]

    def test_name_exact(self, store: MarketStore) -> None:
        assert [i.secid for i in lookup_instruments(store, "贵州茅台")] == [
            "1.600519"
        ]

    def test_name_contains(self, store: MarketStore) -> None:
        assert [i.secid for i in lookup_instruments(store, "茅台")] == [
            "1.600519"
        ]

    def test_miss_returns_empty(self, store: MarketStore) -> None:
        assert lookup_instruments(store, "不存在的公司") == []
        assert lookup_instruments(store, "") == []

    def test_index_by_pinyin(self, store: MarketStore) -> None:
        # 硬编码指数表里恒生科技的 pinyin 即其通用英文代码
        assert lookup_instruments(store, "HSTECH") == []


class TestSuffixedToSecid:
    def test_forms(self) -> None:
        assert _suffixed_to_secid("600519.SH") == "1.600519"
        assert _suffixed_to_secid("sz000001") == "0.000001"
        assert _suffixed_to_secid("00700.hk") == "116.00700"
        assert _suffixed_to_secid("茅台.SH") is None
        assert _suffixed_to_secid("600519") is None


class TestUniverseStaleness:
    def test_fresh_after_sync(self, store: MarketStore) -> None:
        assert universe_is_stale(store) is False

    def test_stale_when_never_synced(self, tmp_path: Path) -> None:
        assert universe_is_stale(MarketStore(tmp_path / "m.db")) is True


class TestReplacePreservesNonCn:
    def test_replace_keeps_hk_accumulated_rows(
        self, store: MarketStore
    ) -> None:
        """A股域全量替换不得清除港股 suggest 回写累积的行。"""
        store.replace_instruments(
            [Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")]
        )
        # 港股行保留；A股域整体替换（平安银行/上证指数被清掉）
        assert store.get_instrument("116.00700") is not None
        assert store.get_instrument("0.000001") is None
        assert store.get_instrument("1.600519") is not None

    def test_replace_overwrites_existing_non_deleted_rows(
        self, store: MarketStore
    ) -> None:
        """未删除域的同 secid 行（如硬编码港股指数）按 REPLACE 覆盖。"""
        new_hsi = Instrument("100.HSI", "HSI", 100, "恒生指数", "HSZS", "index")
        store.upsert_instrument(new_hsi)
        store.replace_instruments([new_hsi])
        assert store.get_instrument("100.HSI") is not None


def test_default_indices_shape() -> None:
    secids = {i.secid for i in DEFAULT_INDICES}
    assert secids == {
        "1.000001",
        "0.399001",
        "0.399006",
        "100.HSI",
        "100.HSTECH",
    }
    assert all(i.asset_type == "index" for i in DEFAULT_INDICES)


# ---------------------------------------------------------------------------
# news#37：标识语法（symbols.py）
# ---------------------------------------------------------------------------


class TestSymbols:
    def test_normalize_us_symbol(self) -> None:
        assert normalize_us_symbol(" brk_b ") == "BRK.B"
        assert normalize_us_symbol("BRK-B") == "BRK.B"
        assert normalize_us_symbol("brk.b") == "BRK.B"
        assert normalize_us_symbol("nvda") == "NVDA"
        assert normalize_us_symbol("USO") == "USO"
        assert normalize_us_symbol("BRK.AB") is None
        assert normalize_us_symbol("A.B.C") is None
        assert normalize_us_symbol("123") is None
        assert normalize_us_symbol("") is None
        assert normalize_us_symbol("ABCDEFGHIJK") is None  # 11 位超出

    def test_canonical_us_secid_aliases(self) -> None:
        for raw in ("106.BRK_B", "106.BRK.B", "106.brk-b", "106.BRK_b", " 106.brk.B "):
            assert canonical_us_secid(raw) == "106.BRK_B", raw
        assert canonical_us_secid("105.nvda") == "105.NVDA"
        assert canonical_us_secid("107.SPY") == "107.SPY"
        # 错误市场不退回；非 US 数字前缀与垃圾输入为 None
        assert canonical_us_secid("106.TLT") == "106.TLT"
        assert canonical_us_secid("153.TCTZF") is None
        assert canonical_us_secid("garbage") is None
        assert canonical_us_secid("105.") is None
        assert canonical_us_secid("105.BRK.AB") is None

    def test_is_us_secid_pattern(self) -> None:
        assert is_us_secid("105.NVDA") and is_us_secid("106.BRK_B") and is_us_secid("107.SPY")
        assert not is_us_secid("106.BRK.B")  # 规范形态一律下划线
        assert not is_us_secid("1.600519") and not is_us_secid("116.00700")
        assert not is_us_secid("105.BRK.AB")
        pattern = re.compile(US_SECID_PATTERN)
        for inst in DEFAULT_US_INSTRUMENTS:
            assert pattern.match(inst.secid), inst.secid

    def test_input_helpers(self) -> None:
        assert parse_us_secid_input("105.NVDA") == "105.NVDA"
        assert parse_us_secid_input("106.BRK.B") == "106.BRK_B"
        assert parse_us_secid_input("116.00700") is None
        assert parse_us_secid_input("153.TCTZF") is None  # 未知数字前缀不是 US 请求
        assert strip_us_suffix("NVDA.US") == "NVDA"
        assert strip_us_suffix("BRK.B.US") == "BRK.B"  # 只剥最后的 .US
        assert strip_us_suffix("nvda.us") == "NVDA"
        assert strip_us_suffix("BRK.US.US") is None  # 剥最后 .US 后 BRK.US 不是合法代码
        assert strip_us_suffix("NVDA") is None
        assert us_compact_candidate("USNVDA") == ("USNVDA", "NVDA")
        assert us_compact_candidate("usbrk_b") == ("USBRK.B", "BRK.B")
        assert us_compact_candidate("USO") == ("USO", "O")  # 完整代码优先由 resolver 处理
        assert us_compact_candidate("US1") == ("US1", None)
        assert us_compact_candidate("US") is None
        assert us_compact_candidate("NVDA") is None
        assert us_display_symbol("106.BRK_B") == "BRK.B"
        assert US_MARKETS == frozenset({105, 106, 107})


# ---------------------------------------------------------------------------
# news#37：输入分类
# ---------------------------------------------------------------------------


class TestParseQuery:
    @pytest.mark.parametrize(
        ("query", "kind"),
        [
            ("105.NVDA", QueryKind.US_SECID),
            ("106.BRK.B", QueryKind.US_SECID),
            ("106.brk-b", QueryKind.US_SECID),
            ("NVDA.US", QueryKind.US_SUFFIX),
            ("nvda.us", QueryKind.US_SUFFIX),
            ("BRK.B.US", QueryKind.US_SUFFIX),
            ("USNVDA", QueryKind.US_COMPACT),
            ("USBRK.B", QueryKind.US_COMPACT),
            ("USO", QueryKind.US_COMPACT),
            ("NVDA", QueryKind.BARE_CODE),
            ("nvda", QueryKind.BARE_CODE),
            ("BRK.B", QueryKind.BARE_CODE),
            ("BRK-B", QueryKind.BARE_CODE),
            ("brk_b", QueryKind.BARE_CODE),
            ("JD", QueryKind.BARE_CODE),
            ("GZMT", QueryKind.BARE_CODE),
            ("HSTECH", QueryKind.BARE_CODE),
            ("116.00700", QueryKind.LEGACY_SECID),
            ("100.HSI", QueryKind.LEGACY_SECID),
            ("153.TCTZF", QueryKind.LEGACY_SECID),
            ("600519.SH", QueryKind.LEGACY_SUFFIX),
            ("sh600519", QueryKind.LEGACY_SUFFIX),
            ("00700.HK", QueryKind.LEGACY_SUFFIX),
            ("HK00700", QueryKind.LEGACY_SUFFIX),
            ("600519", QueryKind.DIGITS),
            ("00700", QueryKind.DIGITS),
            ("000001", QueryKind.DIGITS),
            ("贵州茅台", QueryKind.NAME),
            ("茅台", QueryKind.NAME),
            ("", QueryKind.NAME),
            ("US1", QueryKind.US_COMPACT),
            ("US", QueryKind.BARE_CODE),
        ],
    )
    def test_kinds(self, query: str, kind: QueryKind) -> None:
        assert parse_query(query).kind is kind

    def test_parsed_fields(self) -> None:
        pq = parse_query("106.BRK.B")
        assert pq.us_secid == "106.BRK_B"
        pq = parse_query("BRK.B.US")
        assert pq.symbol == "BRK.B"
        pq = parse_query("usbrk_b")
        assert pq.symbol == "USBRK.B" and pq.stripped == "BRK.B"
        pq = parse_query("brk-b")
        assert pq.symbol == "BRK.B"


# ---------------------------------------------------------------------------
# news#37：本地查找（别名归同 secid、错误市场不回退、USO、JD 歧义）
# ---------------------------------------------------------------------------

def _secid(lk: InstrumentLookup) -> str:
    assert lk.resolved is not None, lk
    return lk.resolved.secid



@pytest.fixture()
def us_store(tmp_path: Path) -> MarketStore:
    s = MarketStore(tmp_path / "market.db")
    s.insert_missing_instruments(DEFAULT_US_INSTRUMENTS)
    s.replace_instruments(
        [
            Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock"),
            Instrument("0.000001", "000001", 0, "平安银行", "PAYH", "stock"),
            Instrument("1.000001", "000001", 1, "上证指数", "SZZS", "index"),
            Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock"),
        ]
    )
    return s


class TestLocalLookupUS:
    def test_all_aliases_resolve_to_single_secid(self, us_store: MarketStore) -> None:
        for q in ("BRK.B", "BRK-B", "brk_b", "BRK_B", "106.BRK_B", "106.BRK.B", "106.brk-b", "USBRK.B", "usbrk_b", "BRK.B.US"):
            assert [i.secid for i in lookup_instruments(us_store, q)] == ["106.BRK_B"], q
        for q in ("NVDA", "nvda", "nvda.us", "USNVDA", "105.NVDA", "105.nvda", "NVDA.US"):
            assert [i.secid for i in lookup_instruments(us_store, q)] == ["105.NVDA"], q
        assert [i.secid for i in lookup_instruments(us_store, "USSPY")] == ["107.SPY"]
        assert [i.secid for i in lookup_instruments(us_store, "USQQQ")] == ["105.QQQ"]
        assert [i.secid for i in lookup_instruments(us_store, "USTLT")] == ["105.TLT"]

    def test_display_symbol_is_dot_form(self, us_store: MarketStore) -> None:
        inst = lookup_instruments(us_store, "106.BRK_B")[0]
        assert inst.secid == "106.BRK_B" and inst.symbol == "BRK.B"

    def test_wrong_market_never_falls_back(self, us_store: MarketStore) -> None:
        assert lookup_instruments(us_store, "106.TLT") == []  # TLT 实际在 105
        assert lookup_instruments(us_store, "105.BRK_B") == []  # BRK_B 实际在 106
        # 未知数字前缀保持原本地精确查找语义
        assert lookup_instruments(us_store, "153.TCTZF") == []

    def test_real_us_prefixed_ticker_beats_stripping(self, us_store: MarketStore) -> None:
        # USO 是真实 ticker（107.USO），不得被当成 US + O
        assert [i.secid for i in lookup_instruments(us_store, "USO")] == ["107.USO"]
        assert [i.asset_type for i in lookup_instruments(us_store, "USO")] == ["etf"]

    def test_compact_unknown_not_guessed_locally(self, us_store: MarketStore) -> None:
        # 非快捷拼写、未种下的 compact 写法本地不猜剥前缀
        assert lookup_instruments(us_store, "USGME") == []

    def test_jd_collides_with_a_share_pinyin(self, us_store: MarketStore) -> None:
        us_store.upsert_instrument(
            Instrument("0.300999", "300999", 0, "金种子酒", "JDZ", "stock")  # pinyin 前缀 JD
        )
        result = lookup_instruments(us_store, "JD")
        assert [i.secid for i in result] == ["105.JD", "0.300999"]  # exact symbol 在前
        # 无拼音碰撞时唯一解析
        clean = MarketStore(tmp_path_from(us_store) / "other.db")
        clean.insert_missing_instruments(DEFAULT_US_INSTRUMENTS)
        assert [i.secid for i in lookup_instruments(clean, "JD")] == ["105.JD"]

    def test_seeded_exact_not_stolen_by_pinyin(self, us_store: MarketStore) -> None:
        us_store.upsert_instrument(
            Instrument("0.300998", "300998", 0, "合成行", "NVDAQ", "stock")
        )
        result = lookup_instruments(us_store, "NVDA")
        assert result[0].secid == "105.NVDA"  # 精确候选在前，拼音路径抢不走
        assert [i.secid for i in result] == ["105.NVDA", "0.300998"]

    def test_class_suffix_skips_pinyin(self, us_store: MarketStore) -> None:
        us_store.upsert_instrument(
            Instrument("0.300997", "300997", 0, "合成行", "BRK", "stock")
        )
        assert lookup_instruments(us_store, "BRK.Z") == []  # 带股类只精确，不走拼音前缀 BRK

    def test_index_codes_remain_exact(self, us_store: MarketStore) -> None:
        for idx in DEFAULT_INDICES:
            us_store.upsert_instrument(idx)
        assert [i.secid for i in lookup_instruments(us_store, "HSTECH")] == ["100.HSTECH"]
        assert [i.secid for i in lookup_instruments(us_store, "HSI")] == ["100.HSI"]
        assert [i.secid for i in lookup_instruments(us_store, "100.HSI")] == ["100.HSI"]

    def test_legacy_forms_unchanged(self, us_store: MarketStore) -> None:
        assert [i.secid for i in lookup_instruments(us_store, "600519")] == ["1.600519"]
        assert [i.secid for i in lookup_instruments(us_store, "600519.SH")] == ["1.600519"]
        assert [i.secid for i in lookup_instruments(us_store, "116.00700")] == ["116.00700"]
        assert {i.secid for i in lookup_instruments(us_store, "000001")} == {"0.000001", "1.000001"}
        assert [i.secid for i in lookup_instruments(us_store, "GZMT")] == ["1.600519"]
        assert [i.secid for i in lookup_instruments(us_store, "茅台")] == ["1.600519"]
        # 旧域在线 pinyin（如 suggest 回写的美股 pinyin）不参与旧拼音查找
        us_store.upsert_instrument(
            Instrument("105.NVDA", "NVDA", 105, "英伟达", "YWD", "stock")
        )
        assert [i.secid for i in lookup_instruments(us_store, "YWD")] == []

    def test_name_lookup_prefers_non_us_domain_then_us(self, us_store: MarketStore) -> None:
        assert [i.secid for i in lookup_instruments(us_store, "英伟达")] == ["105.NVDA"]
        assert [i.secid for i in lookup_instruments(us_store, "贵州茅台")] == ["1.600519"]
        assert [i.secid for i in lookup_instruments(us_store, "茅台")] == ["1.600519"]
        assert [i.secid for i in lookup_instruments(us_store, "苹果")] == ["105.AAPL"]
        assert [i.asset_type for i in lookup_instruments(us_store, "标普500ETF-SPDR")] == ["etf"]
        # US 种子名不截获非 US 域：先查非 US 域 exact→包含
        us_store.upsert_instrument(Instrument("116.80000", "80000", 116, "苹果概念", "PGGN", "stock"))
        assert [i.secid for i in lookup_instruments(us_store, "苹果")] == ["116.80000"]


def tmp_path_from(store: MarketStore) -> Path:
    return Path(store.db_path).parent


def _delete_us(store: MarketStore, *secids: str) -> None:
    """测试辅助：移除种子行以构造本地 miss。"""
    with store._conn() as conn:
        conn.executemany("DELETE FROM instruments WHERE secid = ?", [(s,) for s in secids])


def _clear_us(store: MarketStore) -> None:
    with store._conn() as conn:
        conn.execute("DELETE FROM instruments WHERE market IN (105, 106, 107)")


# ---------------------------------------------------------------------------
# news#37：种子
# ---------------------------------------------------------------------------


class TestSeeds:
    def test_exact_count_and_legality(self) -> None:
        assert len(DEFAULT_US_INSTRUMENTS) == 70
        stocks = [i for i in DEFAULT_US_INSTRUMENTS if i.asset_type == "stock"]
        etfs = [i for i in DEFAULT_US_INSTRUMENTS if i.asset_type == "etf"]
        assert len(stocks) == 50 and len(etfs) == 20
        assert len({i.secid for i in DEFAULT_US_INSTRUMENTS}) == 70
        assert all(i.market in US_MARKETS for i in DEFAULT_US_INSTRUMENTS)
        assert all(i.pinyin is None for i in DEFAULT_US_INSTRUMENTS)
        assert all(re.match(US_SECID_PATTERN, i.secid) for i in DEFAULT_US_INSTRUMENTS)
        by_secid = {i.secid: i for i in DEFAULT_US_INSTRUMENTS}
        assert by_secid["106.BRK_B"].symbol == "BRK.B"
        assert by_secid["107.USO"].asset_type == "etf"
        assert by_secid["105.JD"].name == "京东"
        assert by_secid["106.TSM"].name == "台积电"
        assert set(US_COMPACT_SHORTCUTS) == {"USNVDA", "USTSLA", "USSPY", "USQQQ", "USTLT", "USBRK.B"}
        assert all(v in by_secid for v in US_COMPACT_SHORTCUTS.values())

    def test_insert_missing_is_idempotent_and_never_overwrites(self, tmp_path: Path) -> None:
        s = MarketStore(tmp_path / "market.db")
        assert s.insert_missing_instruments(DEFAULT_US_INSTRUMENTS) == 70
        assert s.insert_missing_instruments(DEFAULT_US_INSTRUMENTS) == 0
        # suggest 回写覆盖种子后，重启再 insert_missing 不得覆盖回去
        s.upsert_instrument(
            Instrument("105.NVDA", "NVDA", 105, "英伟达NVDA(在线)", "YWD", "stock")
        )
        s.insert_missing_instruments(DEFAULT_US_INSTRUMENTS)
        nv = cast(Instrument, s.get_instrument("105.NVDA"))
        assert nv.name == "英伟达NVDA(在线)" and nv.pinyin == "YWD"

    def test_a_share_replace_preserves_us_rows(self, tmp_path: Path) -> None:
        s = MarketStore(tmp_path / "market.db")
        s.insert_missing_instruments(DEFAULT_US_INSTRUMENTS)
        s.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        assert s.get_instrument("105.NVDA") is not None
        assert s.get_instrument("106.BRK_B") is not None
        assert s.get_instrument("107.SPY") is not None

    def test_store_filters(self, us_store: MarketStore) -> None:
        us_store.upsert_instrument(Instrument("105.NVDA", "NVDA", 105, "英伟达", "YWD", "stock"))
        assert [i.secid for i in us_store.find_by_pinyin_prefix("YWD")] == ["105.NVDA"]
        assert us_store.find_by_pinyin_prefix("YWD", exclude_us=True) == []
        assert [i.secid for i in us_store.find_by_name("英伟达")] == ["105.NVDA"]
        assert us_store.find_by_name("英伟达", us_only=False) == []
        assert [i.secid for i in us_store.find_by_name("英伟达", us_only=True)] == ["105.NVDA"]
        assert [i.secid for i in us_store.find_by_name("贵州茅台", us_only=False)] == ["1.600519"]
        assert us_store.find_by_name("贵州茅台", us_only=True) == []
        # 包含分支同样受市场过滤
        assert all(i.market in US_MARKETS for i in us_store.find_by_name("ETF", us_only=True))
        assert all(i.market not in US_MARKETS for i in us_store.find_by_name("ETF", us_only=False))

    def test_service_init_seeds_once_even_if_sina_fails(self, tmp_path: Path) -> None:
        from tests.unit.test_marketdata_service import StubEastMoney, StubTencent, FailingList

        s = MarketStore(tmp_path / "market.db")
        stub = StubEastMoney()
        svc = MarketDataService(
            s, eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent()),
            list_provider=FailingList(),
        )
        asyncio.run(svc._sync_universe_locked())  # Sina 失败只记日志
        assert s.get_instrument("105.NVDA") is not None
        result = cast(dict[str, Any], asyncio.run(svc.search_stocks("NVDA")))
        assert result["candidates"][0]["secid"] == "105.NVDA"
        assert "note" not in result
        assert stub.suggest_calls == 0  # 完全离线
        # 重启：种子已在，不覆盖在线回写
        s.upsert_instrument(Instrument("105.NVDA", "NVDA", 105, "英伟达(在线)", "YWD", "stock"))
        MarketDataService(s, eastmoney=cast(EastMoneyProvider, StubEastMoney()), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList())
        assert cast(Instrument, s.get_instrument("105.NVDA")).name == "英伟达(在线)"


# ---------------------------------------------------------------------------
# news#37：共享 resolver（在线决策）
# ---------------------------------------------------------------------------


class MapSuggest(SearchProvider):
    """按查询词返回预设候选的 fake suggest；``fail`` 时抛 ProviderError；``hang`` 时睡眠。"""

    name = "fake_suggest"

    def __init__(
        self,
        results_map: dict[str, list[Instrument]] | None = None,
        *,
        fail: bool = False,
        hang: float = 0.0,
    ) -> None:
        self._map = results_map or {}
        self.fail = fail
        self.hang = hang
        self.calls: list[str] = []

    async def fetch_suggest(self, query: str) -> list[Instrument]:
        self.calls.append(query)
        if self.hang:
            await asyncio.sleep(self.hang)
        if self.fail:
            raise ProviderError(self.name, "boom")
        return self._map.get(query, [])


def _resolver(store: MarketStore, suggest: MapSuggest | None, **kw) -> InstrumentResolver:
    return InstrumentResolver(store, suggest, **kw)


_GME = Instrument("106.GME", "GME", 106, "游戏驿站", "YXYZ", "stock")
_GME_WRONG_MARKET = Instrument("105.GME", "GME", 105, "游戏驿站", "YXYZ", "stock")


class TestResolverExplicitForms:
    def test_us_secid_local_hit_is_offline(self, us_store: MarketStore) -> None:
        suggest = MapSuggest({"NVDA": [_GME]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("105.NVDA"))
        assert _secid(lk) == "105.NVDA" and suggest.calls == [] and not lk.used_online

    def test_us_secid_online_exact_filter_by_full_secid(self, us_store: MarketStore) -> None:
        us_store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        suggest = MapSuggest({"GME": [_GME_WRONG_MARKET, _GME]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("106.GME"))
        assert _secid(lk) == "106.GME" and lk.used_online
        assert us_store.get_instrument("106.GME") is not None  # 已回写

    def test_us_secid_wrong_market_no_fallback(self, us_store: MarketStore) -> None:
        us_store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        suggest = MapSuggest({"TLT": [Instrument("105.TLT", "TLT", 105, "美国国债20年+ETF-iShares", None, "etf")]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("106.TLT"))
        assert lk.candidates == [] and lk.used_online
        assert suggest.calls == ["TLT"]  # suggest 用东财代码
        assert lk.online_failed is False

    def test_us_secid_suggest_uses_underscore_code(self, us_store: MarketStore) -> None:
        _delete_us(us_store, "106.BRK_B")
        suggest = MapSuggest({"BRK_B": [Instrument("106.BRK_B", "BRK.B", 106, "伯克希尔哈撒韦-B", None, "stock")]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("106.BRK.B"))
        assert _secid(lk) == "106.BRK_B"
        assert suggest.calls == ["BRK_B"]  # 东财 suggest 只认 BRK_B，不认 BRK.B
        assert us_store.get_instrument("106.BRK_B") is not None

    def test_dot_us_suffix_filters_us_market_and_symbol(self, us_store: MarketStore) -> None:
        # .US 形式不带市场约束：按 US 市场及展示 symbol 全等筛（错误市场只对显式 secid 有意义）
        suggest = MapSuggest({"GME": [Instrument("116.09618", "09618", 116, "京东集团-SW", "JDJTW", "stock"),
                                      Instrument("106.GMED", "GMED", 106, "Globus Medical", None, "stock"),
                                      _GME]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("gme.us"))
        assert _secid(lk) == "106.GME" and lk.used_online
        assert us_store.get_instrument("116.09618") is None and us_store.get_instrument("106.GMED") is None
        suggest2 = MapSuggest({"FOO": [_GME_WRONG_MARKET]})
        lk = asyncio.run(_resolver(us_store, suggest2).lookup("FOO.US"))
        assert lk.candidates == []  # symbol 不精确 → 空

    def test_compact_shortcuts_offline(self, us_store: MarketStore) -> None:
        suggest = MapSuggest()
        for q, secid in (("USNVDA", "105.NVDA"), ("USTSLA", "105.TSLA"), ("USSPY", "107.SPY"),
                         ("USQQQ", "105.QQQ"), ("USTLT", "105.TLT"), ("USBRK.B", "106.BRK_B"), ("usbrk_b", "106.BRK_B")):
            lk = asyncio.run(_resolver(us_store, suggest).lookup(q))
            assert _secid(lk) == secid, q
        assert suggest.calls == []

    def test_compact_real_ticker_exact_first(self, us_store: MarketStore) -> None:
        # USO 在种子里：完整代码精确命中，绝不剥成 O
        suggest = MapSuggest({"O": [_GME]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("USO"))
        assert _secid(lk) == "107.USO" and suggest.calls == []

    def test_compact_other_probes_full_then_stripped(self, us_store: MarketStore) -> None:
        us_store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        # 删掉 GME 行不存在（GME 不在种子）：USGME → 在线精确 USGME 无 → 剥 GME 在线精确
        suggest = MapSuggest({"USGME": [], "GME": [_GME, Instrument("106.GMED", "GMED", 106, "Globus Medical", None, "stock")]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("USGME"))
        assert _secid(lk) == "106.GME"
        assert suggest.calls == ["USGME", "GME"]
        assert us_store.get_instrument("106.GME") is not None  # 写回
        # 第二次：剥前缀后的本地精确项直接命中（仍算在线探测完整代码）
        suggest2 = MapSuggest({"USGME": []})
        lk = asyncio.run(_resolver(us_store, suggest2).lookup("USGME"))
        assert _secid(lk) == "106.GME" and suggest2.calls == ["USGME"]

    def test_compact_full_ticker_exists_online_wins_over_stripped(self, us_store: MarketStore) -> None:
        real = Instrument("106.USFD", "USFD", 106, "US Foods Holding", None, "stock")
        suggest = MapSuggest({"USFD": [real], "FD": [_GME]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("USFD"))
        assert _secid(lk) == "106.USFD" and suggest.calls == ["USFD"]

    def test_compact_online_error_keeps_legacy_pinyin_else_not_found(self, us_store: MarketStore) -> None:
        us_store.upsert_instrument(Instrument("0.300996", "300996", 0, "合成USGME", "USGMEX", "stock"))
        suggest = MapSuggest(fail=True)
        lk = asyncio.run(_resolver(us_store, suggest).lookup("USGME", for_search=True))
        assert [i.secid for i in lk.candidates] == ["0.300996"]  # 保留旧非 US 拼音候选
        assert lk.note is not None and ".US" in lk.note
        assert suggest.calls == ["USGME"]  # 不猜剥前缀：没有第二次 GME 查询
        lk = asyncio.run(_resolver(us_store, MapSuggest(fail=True)).lookup("USZZZ", for_search=True))
        assert lk.candidates == [] and lk.note is not None and ".US" in lk.note

    def test_compact_no_exact_online_suggests_dot_us(self, us_store: MarketStore) -> None:
        us_store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        suggest = MapSuggest({"USZZZ": [], "ZZZ": []})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("USZZZ", for_search=True))
        assert lk.candidates == [] and lk.used_online and ".US" in (lk.note or "")


class TestResolverBareCodes:
    def test_seeded_exact_fully_offline(self, us_store: MarketStore) -> None:
        suggest = MapSuggest({"NVDA": [_GME]})
        assert _secid(asyncio.run(_resolver(us_store, suggest).lookup("NVDA"))) == "105.NVDA"
        assert _secid(asyncio.run(_resolver(us_store, suggest).lookup("BRK.B"))) == "106.BRK_B"
        assert _secid(asyncio.run(_resolver(us_store, suggest).lookup("brk-b"))) == "106.BRK_B"
        assert suggest.calls == []

    def test_jd_ambiguous_with_exact_first(self, us_store: MarketStore) -> None:
        us_store.upsert_instrument(Instrument("0.300999", "300999", 0, "金种子酒", "JDZ", "stock"))
        suggest = MapSuggest()
        lk = asyncio.run(_resolver(us_store, suggest).lookup("JD"))
        assert [i.secid for i in lk.candidates] == ["105.JD", "0.300999"]
        assert lk.resolved is None and suggest.calls == []

    def test_pinyin_only_probes_exact_us_ticker_and_returns_ambiguous(self, us_store: MarketStore) -> None:
        # 本地只有 A 股拼音 JDQ；在线精确 US JD → 缓存并返回歧义
        store = MarketStore(tmp_path_from(us_store) / "pinyin.db")
        store.replace_instruments([Instrument("0.300999", "300999", 0, "金种子酒", "JDQ", "stock")])
        suggest = MapSuggest({"JD": [_GME, Instrument("105.JD", "JD", 105, "京东", "YWD", "stock")]})
        lk = asyncio.run(_resolver(store, suggest).lookup("JD"))
        assert [i.secid for i in lk.candidates] == ["105.JD", "0.300999"]
        assert lk.resolved is None and lk.used_online
        assert store.get_instrument("105.JD") is not None  # 精确项已缓存
        # 假阳性模糊结果不合并：在线只有模糊 US 时保留原本地拼音候选
        store2 = MarketStore(tmp_path_from(us_store) / "pinyin2.db")
        store2.replace_instruments([Instrument("0.300999", "300999", 0, "金种子酒", "JDQ", "stock")])
        suggest2 = MapSuggest({"JD": [_GME]})  # GME 与 JD 不精确同名
        lk = asyncio.run(_resolver(store2, suggest2).lookup("JD"))
        assert [i.secid for i in lk.candidates] == ["0.300999"] and lk.resolved is not None
        assert store2.get_instrument("106.GME") is None  # 模糊候选不缓存

    def test_pinyin_only_online_failure_keeps_local(self, us_store: MarketStore) -> None:
        store = MarketStore(tmp_path_from(us_store) / "pinyin3.db")
        store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        suggest = MapSuggest(fail=True)
        lk = asyncio.run(_resolver(store, suggest).lookup("GZMT", for_search=True))
        assert _secid(lk) == "1.600519" and lk.note is not None and ".US" in lk.note
        lk = asyncio.run(_resolver(store, MapSuggest(fail=True)).lookup("GZMT"))
        assert _secid(lk) == "1.600519" and lk.note is None  # quote/history 只记日志

    def test_negative_cache_only_for_trusted_empty(self, us_store: MarketStore) -> None:
        store = MarketStore(tmp_path_from(us_store) / "neg.db")
        store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        clock = [100.0]
        suggest = MapSuggest({"GZMT": []})
        r = _resolver(store, suggest, clock=lambda: clock[0])
        asyncio.run(r.lookup("GZMT"))
        asyncio.run(r.lookup("GZMT"))
        assert suggest.calls == ["GZMT"]  # 成功空响应 → 600s 内不再探测
        clock[0] += 601
        asyncio.run(r.lookup("GZMT"))
        assert suggest.calls == ["GZMT", "GZMT"]  # 过期后重新探测
        # 失败的探测不进负缓存
        suggest_fail = MapSuggest(fail=True)
        r2 = _resolver(store, suggest_fail, clock=lambda: clock[0])
        asyncio.run(r2.lookup("GZMT"))
        asyncio.run(r2.lookup("GZMT"))
        assert suggest_fail.calls == ["GZMT", "GZMT"]
        # 负缓存容量上限 512，最旧淘汰
        r3 = _resolver(store, MapSuggest(), negative_max_keys=2)
        r3._negative.set("A"); r3._negative.set("B"); r3._negative.set("C")
        assert len(r3._negative) == 2 and not r3._negative.hit("A") and r3._negative.hit("C")

    def test_local_empty_online_exact_us_first(self, us_store: MarketStore) -> None:
        _delete_us(us_store, "105.JD")
        suggest = MapSuggest({"JD": [Instrument("116.09618", "09618", 116, "京东集团-SW", "JDJTW", "stock"),
                                     Instrument("105.JD", "JD", 105, "京东", "YWD", "stock")]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("JD"))
        assert _secid(lk) == "105.JD"  # 在线精确 US 优先

    def test_local_empty_fuzzy_single_not_picked_for_quote(self, us_store: MarketStore) -> None:
        fuzzy = Instrument("107.NVDXY", "NVDXY", 107, "合成模糊ETF", None, "etf")  # 同前缀、非精确
        suggest = MapSuggest({"NVDX": [fuzzy]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("NVDX"))
        assert lk.candidates == [fuzzy] and lk.resolved is None and lk.force_ambiguous
        assert us_store.get_instrument("107.NVDXY") is None  # 模糊候选不缓存
        lk_search = asyncio.run(_resolver(us_store, suggest).lookup("NVDX", for_search=True))
        assert lk_search.candidates == [fuzzy] and lk_search.note is not None  # 搜索展示但标明模糊

    def test_local_empty_class_suffix_only_exact_us(self, us_store: MarketStore) -> None:
        us_store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        suggest = MapSuggest({"BRK_Z": [Instrument("106.BRK_B", "BRK.B", 106, "伯克希尔哈撒韦-B", None, "stock")]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("BRK.Z"))
        assert lk.candidates == []  # 模糊/非精确 US 不接纳

    def test_local_empty_alpha_keeps_legacy_non_us_rule(self, us_store: MarketStore) -> None:
        us_store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        # 本地空的裸字母：非 US 精确代码可按旧规则解析
        suggest = MapSuggest({"TCTZF": [Instrument("153.TCTZF", "TCTZF", 153, "腾讯控股ADR", None, "stock")]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("TCTZF"))
        assert _secid(lk) == "153.TCTZF" and us_store.get_instrument("153.TCTZF") is not None


class TestResolverLegacyAndNames:
    def test_digits_never_pick_us_online(self, us_store: MarketStore) -> None:
        us_digit = Instrument("105.000001", "000001", 105, "合成美股数字", None, "stock")
        suggest = MapSuggest({"09618": [us_digit, Instrument("116.09618", "09618", 116, "京东集团-SW", "JDJTW", "stock"),
                                        Instrument("116.89618", "89618", 116, "京东集团-SWR", "JDJTW", "stock")]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("09618"))
        assert _secid(lk) == "116.09618"  # 旧规则：代码精确唯一即可解析
        assert us_store.get_instrument("105.000001") is None  # 数字查询绝不拾取/缓存美股
        assert suggest.calls == ["09618"]

    def test_legacy_secid_filters_by_full_secid(self, us_store: MarketStore) -> None:
        suggest = MapSuggest({"00700": [Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock"), _GME]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("116.00700"))
        assert _secid(lk) == "116.00700"
        lk = asyncio.run(_resolver(us_store, MapSuggest({"09999": [_GME]})).lookup("116.09999"))
        assert lk.candidates == []

    def test_name_local_non_us_first_then_us(self, us_store: MarketStore) -> None:
        suggest = MapSuggest()
        assert _secid(asyncio.run(_resolver(us_store, suggest).lookup("英伟达"))) == "105.NVDA"
        assert _secid(asyncio.run(_resolver(us_store, suggest).lookup("贵州茅台"))) == "1.600519"
        assert suggest.calls == []  # 名称本地命中不打上游
        # 本地未命中（GME 不在种子）→ 在线 → 空 → not_found
        lk = asyncio.run(_resolver(us_store, suggest).lookup("游戏驿站"))
        assert lk.candidates == [] and lk.used_online and suggest.calls == ["游戏驿站"]

    def test_name_online_exact_us_name_allowed(self, us_store: MarketStore) -> None:
        suggest = MapSuggest({"游戏驿站": [_GME]})
        lk = asyncio.run(_resolver(us_store, suggest).lookup("游戏驿站"))
        assert _secid(lk) == "106.GME" and us_store.get_instrument("106.GME") is not None

    def test_online_failure_flags(self, us_store: MarketStore) -> None:
        lk = asyncio.run(_resolver(us_store, MapSuggest(fail=True)).lookup("不存在的公司"))
        assert lk.candidates == [] and lk.online_failed
        lk = asyncio.run(_resolver(us_store, MapSuggest({"不存在": []})).lookup("不存在的公司"))
        assert lk.candidates == [] and not lk.online_failed and lk.used_online


class TestResolverBatchBudget:
    def test_batch_reuses_same_normalized_suggest(self, us_store: MarketStore) -> None:
        _clear_us(us_store)
        suggest = MapSuggest({"NVDA": [Instrument("105.NVDA", "NVDA", 105, "英伟达", "YWD", "stock")]})
        r = _resolver(us_store, suggest)
        lookups = asyncio.run(r.lookup_batch(["NVDA", "nvda.us", "105.NVDA", "105.NVDA", "NVDA"]))
        assert all(_secid(lk) == "105.NVDA" for lk in lookups)
        assert suggest.calls == ["NVDA"]  # 归一后同一请求在调用内只发一次

    def test_batch_limits_cold_miss_concurrency(self, us_store: MarketStore) -> None:
        _clear_us(us_store)
        active = [0]
        peak = [0]

        class SlowSuggest(MapSuggest):
            async def fetch_suggest(self, query: str) -> list[Instrument]:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
                try:
                    await asyncio.sleep(0.02)
                finally:
                    active[0] -= 1
                return await super().fetch_suggest(query)

        suggest = SlowSuggest({})
        r = _resolver(us_store, suggest, suggest_max_concurrency=2)
        queries = ["AAAA", "BBBB", "CCCC", "DDDD", "EEEE", "FFFF"]
        lookups = asyncio.run(r.lookup_batch(queries))
        assert all(lk.candidates == [] for lk in lookups)
        assert len(suggest.calls) == 6 and peak[0] <= 2

    def test_budget_exhaustion_cancels_and_reports(self, us_store: MarketStore) -> None:
        suggest = MapSuggest({"AAAA": []}, hang=1.0)
        r = _resolver(us_store, suggest, suggest_budget=0.05)
        t0 = time.monotonic()
        lookups = asyncio.run(r.lookup_batch(["ZZZZZ", "YYYYY"]))
        assert time.monotonic() - t0 < 0.8  # 超预算即取消，不等满 hang
        assert all(lk.candidates == [] for lk in lookups)
        assert all(lk.online_failed for lk in lookups)  # not_found / 搜索 note 可关联

