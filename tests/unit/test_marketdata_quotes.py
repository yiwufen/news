"""QuoteService 稳定性机制测试：failover、熔断、TTL 缓存、stale 降级。

用可切换失败的 fake provider 驱动，不打真实上游。
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import httpx
import pytest

from typing import cast

from src.marketdata.models import Instrument, Quote
from src.marketdata.providers.base import (
    ProviderError,
    QuoteProvider,
    SearchProvider,
)
from src.marketdata.providers.eastmoney import EastMoneyProvider
from src.marketdata.providers.tencent import TencentProvider
from src.marketdata.providers.us_http import USRequestGate
from src.marketdata.quotes import (
    AllSourcesUnavailable,
    CircuitBreaker,
    MarketDataSettings,
    QuoteService,
    USCircuitBreaker,
    cn_market_open,
    hk_market_open,
    pick_suggest_result,
    quote_ttl_seconds,
    suggest_query_for,
    us_market_open,
)
from src.marketdata.store import MarketStore
from src.marketdata.us_instruments import DEFAULT_US_INSTRUMENTS

_CST = timezone(timedelta(hours=8))
_UTC = timezone.utc


def make_quote(secid: str) -> Quote:
    market, symbol = secid.split(".", 1)
    return Quote(
        secid=secid,
        symbol=symbol,
        name=f"test-{symbol}",
        price=100.0,
        change=1.0,
        change_pct=1.0,
        open=99.0,
        high=101.0,
        low=98.0,
        pre_close=99.0,
        volume=1000.0,
        amount=100000.0,
        market_time=datetime(2026, 9, 21, 10, 0, tzinfo=_CST),
        source="fake",
    )


class FlippableProvider(QuoteProvider):
    """可运行时切换成功/失败的 fake 源，统计调用次数。"""

    def __init__(self, name: str, drop: Sequence[str] = ()) -> None:
        self.name = name
        self.calls = 0
        self.fail = False
        self._drop = set(drop)

    async def fetch_quotes(self, secids: list[str]) -> dict[str, Quote]:
        self.calls += 1
        if self.fail:
            raise ProviderError(self.name, "boom")
        return {s: make_quote(s) for s in secids if s not in self._drop}


class FakeSuggest(SearchProvider):
    name = "fake_suggest"

    def __init__(
        self,
        results: list[Instrument] | None = None,
        results_map: dict[str, list[Instrument]] | None = None,
    ) -> None:
        self._results = results or []
        self._map = results_map or {}
        self.calls = 0
        self.queries: list[str] = []

    async def fetch_suggest(self, query: str) -> list[Instrument]:
        self.calls += 1
        self.queries.append(query)
        return self._map.get(query, self._results)

    async def fetch_instruments(self, fs: str) -> list[Instrument]:
        return []


_TX = Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock")
_MO = Instrument("0.000700", "000700", 0, "模塑科技", "MSKJ", "stock")


@pytest.fixture()
def store(tmp_path: Path) -> MarketStore:
    s = MarketStore(tmp_path / "market.db")
    s.replace_instruments(
        [
            Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock"),
            Instrument("0.000001", "000001", 0, "平安银行", "PAYH", "stock"),
            Instrument("1.000001", "000001", 1, "上证指数", "SZZS", "index"),
        ]
    )
    return s


def _service(
    store: MarketStore,
    primary: FlippableProvider,
    backup: FlippableProvider,
    settings: MarketDataSettings | None = None,
    suggest: FakeSuggest | None = None,
) -> QuoteService:
    return QuoteService(
        store,
        [primary, backup],
        settings or MarketDataSettings(
            quote_ttl_open=0.0, quote_ttl_closed=0.0  # 测试默认禁用 TTL
        ),
        suggest_provider=suggest,
    )


class TestCircuitBreaker:
    def test_opens_at_threshold_and_recovers(self) -> None:
        cb = CircuitBreaker(threshold=2, cooldown=0.05)
        assert cb.available()
        cb.record_failure()
        assert cb.available()  # 未达阈值
        cb.record_failure()
        assert not cb.available()  # 进入冷却
        time.sleep(0.06)
        assert cb.available()  # 冷却期满半开

    def test_success_resets_counter(self) -> None:
        cb = CircuitBreaker(threshold=2, cooldown=60.0)
        cb.record_failure()
        cb.record_success()
        cb.record_failure()
        assert cb.available()  # 成功清零，未连续达阈值


class TestMarketHours:
    def test_cn_hours(self) -> None:
        monday = datetime(2026, 9, 21, tzinfo=_CST)  # 周一
        assert cn_market_open(monday.replace(hour=10, minute=0))
        assert not cn_market_open(monday.replace(hour=12, minute=0))  # 午休
        assert cn_market_open(monday.replace(hour=14, minute=0))
        assert not cn_market_open(monday.replace(hour=15, minute=1))
        saturday = datetime(2026, 9, 26, 10, 0, tzinfo=_CST)
        assert not cn_market_open(saturday)

    def test_hk_hours(self) -> None:
        monday = datetime(2026, 9, 21, tzinfo=_CST)
        assert hk_market_open(monday.replace(hour=11, minute=30))  # 上午盘
        assert not hk_market_open(monday.replace(hour=12, minute=30))  # 午休
        assert not cn_market_open(monday.replace(hour=12, minute=30))
        assert hk_market_open(monday.replace(hour=15, minute=30))  # 下午盘
        assert not hk_market_open(monday.replace(hour=16, minute=1))


class TestQuoteServiceFailover:
    def test_primary_success_backup_untouched(self, store: MarketStore) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        svc = _service(store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["600519"]))
        assert outcome.quotes[0]["secid"] == "1.600519"
        assert primary.calls == 1
        assert backup.calls == 0
        # 成功响应落快照
        snaps = store.get_snapshots(["1.600519"])
        assert "1.600519" in snaps

    def test_failover_to_backup(self, store: MarketStore) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        primary.fail = True
        svc = _service(store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["600519"]))
        assert outcome.quotes[0]["source"] == "fake"
        assert primary.calls == 2  # 首次 + 快速重试
        assert backup.calls == 1

    def test_all_fail_no_snapshot_raises(self, store: MarketStore) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        primary.fail = backup.fail = True
        svc = _service(store, primary, backup)
        with pytest.raises(AllSourcesUnavailable):
            asyncio.run(svc.get_quotes(["600519"]))

    def test_all_fail_returns_stale_snapshot(
        self, store: MarketStore
    ) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        svc = _service(store, primary, backup)
        asyncio.run(svc.get_quotes(["600519"]))  # 先成功一次，落快照

        primary.fail = backup.fail = True
        outcome = asyncio.run(svc.get_quotes(["600519"]))
        assert outcome.degraded is True
        assert outcome.quotes[0]["stale"] is True
        assert "as_of" in outcome.quotes[0]

    def test_breaker_skips_source_after_threshold(
        self, store: MarketStore
    ) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        primary.fail = backup.fail = True
        settings = MarketDataSettings(
            quote_ttl_open=0.0,
            quote_ttl_closed=0.0,
            breaker_threshold=2,
            retries_per_source=0,  # 每轮只打一次，简化计数
        )
        svc = _service(store, primary, backup, settings=settings)

        for _ in range(2):
            with pytest.raises(AllSourcesUnavailable):
                asyncio.run(svc.get_quotes(["600519"]))

        assert primary.calls == 2
        assert backup.calls == 2
        # 两源均已熔断：第三次调用不再打上游
        with pytest.raises(AllSourcesUnavailable) as exc_info:
            asyncio.run(svc.get_quotes(["600519"]))
        assert "circuit open" in str(exc_info.value)
        assert primary.calls == 2


class TestQuoteServiceResolution:
    def test_ambiguous_symbol_goes_unresolved(
        self, store: MarketStore
    ) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        svc = _service(store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["000001"]))
        assert outcome.quotes == []
        assert outcome.unresolved[0]["reason"] == "ambiguous"
        candidates = cast(list[dict[str, object]], outcome.unresolved[0]["candidates"])
        assert len(candidates) == 2
        assert primary.calls == 0  # 解析失败不打上游

    def test_suggest_fallback_resolves_and_persists(
        self, store: MarketStore
    ) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        suggest = FakeSuggest(
            [Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock")]
        )
        svc = _service(store, primary, backup, suggest=suggest)

        outcome = asyncio.run(svc.get_quotes(["腾讯控股"]))
        assert outcome.quotes[0]["secid"] == "116.00700"
        assert suggest.calls == 1
        # 兜底结果回写主数据：第二次解析走本地
        outcome2 = asyncio.run(svc.get_quotes(["腾讯控股"]))
        assert suggest.calls == 1

    def test_suggest_prefers_exact_name_match(
        self, store: MarketStore
    ) -> None:
        """多候选中恰有一条名称精确匹配（如港股 vs 其 ADR）时直接解析。"""
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        suggest = FakeSuggest(
            [
                Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock"),
                Instrument("153.TCTZF", "TCTZF", 153, "腾讯控股ADR", None, "stock"),
            ]
        )
        svc = _service(store, primary, backup, suggest=suggest)
        outcome = asyncio.run(svc.get_quotes(["腾讯控股"]))
        assert outcome.quotes[0]["secid"] == "116.00700"
        assert outcome.unresolved == []

    def test_suggest_fallback_disabled_reports_not_found(
        self, store: MarketStore
    ) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        svc = _service(store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["不存在的标的"]))
        assert outcome.unresolved[0]["reason"] == "not_found"

    def test_provider_missing_secid_exposed_as_no_data(
        self, store: MarketStore
    ) -> None:
        # 两源都缺个别 secid（退市/未覆盖）→ 其余正常返回，缺项显式
        # no_data，不静默跳过
        hstech = Instrument("100.HSTECH", "HSTECH", 100, "恒生科技指数", "HSTECH", "index")
        store.upsert_instrument(hstech)
        primary = FlippableProvider("p", drop=["100.HSTECH"])
        backup = FlippableProvider("b", drop=["100.HSTECH"])
        svc = _service(store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["600519", "HSTECH"]))
        assert [q["secid"] for q in outcome.quotes] == ["1.600519"]
        assert outcome.unresolved[0]["reason"] == "no_data"

    def test_partial_coverage_next_source_fills_gap(
        self, store: MarketStore
    ) -> None:
        """主源缺个别 secid（响应正常）不算失败，下一源补缺。"""
        store.upsert_instrument(
            Instrument("100.HSTECH", "HSTECH", 100, "恒生科技指数", "HSTECH", "index")
        )
        primary = FlippableProvider("p", drop=["100.HSTECH"])
        backup = FlippableProvider("b")
        svc = _service(store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["HSTECH"]))
        assert [q["secid"] for q in outcome.quotes] == ["100.HSTECH"]
        assert outcome.quotes[0]["source"] == "fake"
        # 两源都被调用：主源部分成功，备源补缺
        assert primary.calls == 1 and backup.calls == 1

    def test_output_preserves_input_order(self, store: MarketStore) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        svc = _service(store, primary, backup)
        outcome = asyncio.run(
            svc.get_quotes(["600519", "上证指数", "600519"])
        )
        assert [q["secid"] for q in outcome.quotes] == [
            "1.600519",
            "1.000001",
            "1.600519",
        ]


class TestTtlCache:
    def test_cache_hit_within_ttl(self, store: MarketStore) -> None:
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        settings = MarketDataSettings(
            quote_ttl_open=60.0, quote_ttl_closed=60.0
        )
        svc = _service(store, primary, backup, settings=settings)
        asyncio.run(svc.get_quotes(["600519"]))
        outcome = asyncio.run(svc.get_quotes(["600519"]))
        assert outcome.quotes[0]["stale"] is False
        assert primary.calls == 1  # 第二次命中缓存


# ---------------------------------------------------------------------------
# suggest 解析（pick_suggest_result / suggest_query_for）
# ---------------------------------------------------------------------------


class TestSuggestHelpers:
    def test_suggest_query_for(self) -> None:
        assert suggest_query_for("116.00700") == "00700"
        assert suggest_query_for("100.HSI") == "HSI"
        assert suggest_query_for("600519") == "600519"
        assert suggest_query_for("腾讯控股") == "腾讯控股"

    def test_empty_results_returns_none(self) -> None:
        """空候选必须返回 None（上层按 not_found 处理，不是 ambiguous）。"""
        assert pick_suggest_result("冷门标的", []) is None

    def test_secid_form_filters_by_secid(self) -> None:
        """secid 形式输入按 secid 精确过滤，不受同数字串候选干扰。"""
        picked = pick_suggest_result("116.00700", [_TX, _MO])
        assert isinstance(picked, Instrument)
        assert picked.secid == "116.00700"

    def test_secid_form_no_exact_returns_all(self) -> None:
        picked = pick_suggest_result("116.09999", [_TX, _MO])
        assert isinstance(picked, list)

    def test_name_exact_preferred(self) -> None:
        results = [
            _TX,
            Instrument("153.TCTZF", "TCTZF", 153, "腾讯控股ADR", None, "stock"),
        ]
        picked = pick_suggest_result("腾讯控股", results)
        assert isinstance(picked, Instrument)
        assert picked.secid == "116.00700"

    def test_symbol_exact_resolves(self) -> None:
        """纯代码查询（'00700'）在候选中恰有一条代码精确匹配 → 直接解析。"""
        picked = pick_suggest_result("00700", [_TX, _MO])
        assert isinstance(picked, Instrument)
        assert picked.secid == "116.00700"

    def test_no_exact_returns_all_for_ambiguity(self) -> None:
        picked = pick_suggest_result("GZMT", [_TX, _MO])
        assert isinstance(picked, list)
        assert len(picked) == 2


class TestSuggestResolutionViaService:
    def test_suggest_empty_reports_not_found(self, store: MarketStore) -> None:
        """修复点：suggest 返回空列表时 reason 应为 not_found 而非 ambiguous。"""
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        suggest = FakeSuggest([])
        svc = _service(store, primary, backup, suggest=suggest)
        outcome = asyncio.run(svc.get_quotes(["不存在的标的"]))
        assert outcome.unresolved[0]["reason"] == "not_found"

    def test_symbol_exact_via_suggest(self, store: MarketStore) -> None:
        """'00700' 本地 miss → suggest 多候选中代码精确的唯一的可解析。"""
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        suggest = FakeSuggest([_TX, _MO])
        svc = _service(store, primary, backup, suggest=suggest)
        outcome = asyncio.run(svc.get_quotes(["00700"]))
        assert outcome.quotes[0]["secid"] == "116.00700"
        assert outcome.unresolved == []

    def test_secid_form_input_via_suggest(self, store: MarketStore) -> None:
        """secid 形式输入（'116.00700'）：suggest 用代码部分查询、按
        secid 精确过滤，命中后回写主数据。"""
        primary, backup = FlippableProvider("p"), FlippableProvider("b")
        suggest = FakeSuggest(results_map={"00700": [_TX, _MO]})
        svc = _service(store, primary, backup, suggest=suggest)

        outcome = asyncio.run(svc.get_quotes(["116.00700"]))
        assert outcome.quotes[0]["secid"] == "116.00700"
        assert suggest.queries == ["00700"]  # 查询词是代码部分
        assert store.get_instrument("116.00700") is not None  # 已回写


# ---------------------------------------------------------------------------
# news#37：US 域 failover / 熔断 / 批切分 / stale / TTL
# ---------------------------------------------------------------------------


def _us_quote(secid: str, source: str = "fake") -> Quote:
    market, symbol = secid.split(".", 1)
    return Quote(
        secid=secid,
        symbol=symbol.replace("_", "."),
        name=f"t-{symbol}",
        price=100.0,
        change=1.0,
        change_pct=1.0,
        open=99.0,
        high=101.0,
        low=98.0,
        pre_close=99.0,
        volume=1000.0,
        amount=100000.0,
        market_time=datetime(2026, 12, 30, 21, 0, tzinfo=_UTC),
        source=source,
        currency="USD",
    )


class ScriptedUSProvider(QuoteProvider):
    """按调用脚本依次返回/抛错的 fake US 源；记录每次请求的 secids。"""

    def __init__(self, name: str, script: Sequence[object]) -> None:
        self.name = name
        self._script: list[object] = list(script)
        self.calls: list[list[str]] = []

    def feed(self, *steps: object) -> None:
        self._script = list(steps)

    async def fetch_quotes(self, secids: list[str]) -> dict[str, Quote]:
        self.calls.append(list(secids))
        step = self._script.pop(0) if self._script else {}
        if isinstance(step, Exception):
            raise step
        if step == "ALL":
            return {s: _us_quote(s, self.name) for s in secids}
        if isinstance(step, int):  # 只回前 n 个
            return {s: _us_quote(s, self.name) for s in secids[:step]}
        only = cast(set[str], step) if isinstance(step, set) else set()
        return {s: _us_quote(s, self.name) for s in secids if s in only}


class FlakyUSProvider(QuoteProvider):
    """可切换失败的 fake US 源。"""

    def __init__(self, name: str, drop: Sequence[str] = ()) -> None:
        self.name = name
        self.calls = 0
        self.fail: ProviderError | None = None
        self._drop = set(drop)

    async def fetch_quotes(self, secids: list[str]) -> dict[str, Quote]:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return {s: _us_quote(s, self.name) for s in secids if s not in self._drop}


@pytest.fixture()
def us_store(tmp_path: Path) -> MarketStore:
    s = MarketStore(tmp_path / "market.db")
    s.insert_missing_instruments(DEFAULT_US_INSTRUMENTS)
    s.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
    return s


def _us_service(
    store: MarketStore,
    us_primary: QuoteProvider,
    us_backup: QuoteProvider,
    *,
    legacy: tuple[QuoteProvider, QuoteProvider] | None = None,
    settings: MarketDataSettings | None = None,
    suggest: SearchProvider | None = None,
) -> QuoteService:
    legacy = legacy or (FlippableProvider("p"), FlippableProvider("b"))
    return QuoteService(
        store,
        list(legacy),
        settings or MarketDataSettings(quote_ttl_open=0.0, quote_ttl_closed=0.0),
        suggest_provider=suggest,
        us_providers=[us_primary, us_backup],
    )


def _retryable(name: str) -> ProviderError:
    return ProviderError(name, "transport error", retryable=True)


def _rate_limited(name: str, retry_after: float = 90.0) -> ProviderError:
    return ProviderError(
        name, "http 429 rate limited", retryable=False, retry_after=retry_after,
        counts_toward_breaker=False,
    )


class TestUsQuoteFailover:
    def test_fifty_us_symbols_split_into_20_20_10_in_order(self, us_store: MarketStore) -> None:
        symbols = [f"{i.secid}" for i in DEFAULT_US_INSTRUMENTS[:50]]
        primary = ScriptedUSProvider("p", ["ALL", "ALL", "ALL"])
        backup = ScriptedUSProvider("b", [])
        svc = _us_service(us_store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(symbols))
        assert [q["secid"] for q in outcome.quotes] == symbols
        assert [len(c) for c in primary.calls] == [20, 20, 10]
        assert primary.calls[0] == symbols[:20] and primary.calls[2] == symbols[40:]
        assert backup.calls == []
        assert outcome.unresolved == [] and outcome.degraded is False
        assert all(q["currency"] == "USD" for q in outcome.quotes)

    def test_cross_domain_order_and_isolation(self, us_store: MarketStore) -> None:
        # 杂合请求：US 边失败仍交付 A 股结果，输出按输入顺序
        legacy_p, legacy_b = FlippableProvider("p"), FlippableProvider("b")
        us_p = ScriptedUSProvider("up", [_retryable("up"), _retryable("up")])
        us_b = ScriptedUSProvider("ub", [_retryable("ub"), _retryable("ub")])
        svc = _us_service(us_store, us_p, us_b, legacy=(legacy_p, legacy_b))
        outcome = asyncio.run(svc.get_quotes(["NVDA", "600519", "SPY"]))
        assert [q["secid"] for q in outcome.quotes] == ["1.600519"]
        assert [(u["symbol"], u["reason"]) for u in outcome.unresolved] == [
            ("NVDA", "sources_unavailable"), ("SPY", "sources_unavailable"),
        ]
        assert outcome.degraded is False
        assert len(us_p.calls) == 2 and len(us_b.calls) == 2  # 各重试 1 次后切源
        # 反向：A 股域全失败（有旧快照→stale 行）、US 正常：两边都按序交付
        legacy_p.fail = True
        legacy_b.fail = True
        us_p.feed("ALL")
        outcome = asyncio.run(svc.get_quotes(["600519", "NVDA"]))
        assert [(q["secid"], q["stale"]) for q in outcome.quotes] == [("1.600519", True), ("105.NVDA", False)]
        assert outcome.degraded is True and outcome.unresolved == []

    def test_retry_once_then_switch_on_transport_error(self, us_store: MarketStore) -> None:
        primary = ScriptedUSProvider("p", [_retryable("p")])
        backup = ScriptedUSProvider("b", ["ALL"])
        svc = _us_service(us_store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["NVDA"]))
        assert outcome.quotes[0]["source"] == "b" and len(primary.calls) == 2
        assert svc._us_breakers["p"].is_open() is False  # 单次失败不触发熔断

    def test_429_switches_immediately_without_retry_or_breaker_count(self, us_store: MarketStore) -> None:
        primary = ScriptedUSProvider("p", [_rate_limited("p", 90.0)])
        backup = ScriptedUSProvider("b", ["ALL"])
        svc = _us_service(us_store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["NVDA"]))
        assert outcome.quotes[0]["source"] == "b" and len(primary.calls) == 1  # 不重试
        assert svc._us_breakers["p"].is_open() is False  # 不计入熔断

    def test_schema_error_switches_without_retry(self, us_store: MarketStore) -> None:
        primary = ScriptedUSProvider("p", [ProviderError("p", "schema", retryable=False)])
        backup = ScriptedUSProvider("b", ["ALL"])
        svc = _us_service(us_store, primary, backup)
        assert asyncio.run(svc.get_quotes(["NVDA"])).quotes[0]["source"] == "b"
        assert len(primary.calls) == 1

    def test_partial_only_missing_go_to_backup(self, us_store: MarketStore) -> None:
        primary = ScriptedUSProvider("p", [{"105.NVDA"}])
        backup = ScriptedUSProvider("b", [{"107.SPY"}])
        svc = _us_service(us_store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["NVDA", "SPY"]))
        assert [(q["secid"], q["source"]) for q in outcome.quotes] == [("105.NVDA", "p"), ("107.SPY", "b")]
        assert backup.calls == [["107.SPY"]]  # 备源只收缺项
        assert svc._us_breakers["p"].is_open() is False  # 部分覆盖不触发熔断

    def test_valid_empty_response_is_no_data_not_all_unavailable(self, us_store: MarketStore) -> None:
        primary = ScriptedUSProvider("p", [{}])
        backup = ScriptedUSProvider("b", [{}])
        svc = _us_service(us_store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["NVDA"]))
        assert outcome.quotes == [] and outcome.unresolved[0]["reason"] == "no_data"
        assert svc._us_breakers["p"].is_open() is False and svc._us_breakers["b"].is_open() is False

    def test_all_fail_no_cache_raises_all_sources_unavailable(self, us_store: MarketStore) -> None:
        primary = ScriptedUSProvider("p", [_retryable("p"), _retryable("p")])
        backup = ScriptedUSProvider("b", [_retryable("b"), _retryable("b")])
        svc = _us_service(us_store, primary, backup)
        with pytest.raises(AllSourcesUnavailable) as exc:
            asyncio.run(svc.get_quotes(["NVDA"]))
        assert len(exc.value.errors) == 4

    def test_all_fail_with_snapshot_returns_stale_usd(self, us_store: MarketStore) -> None:
        us_store.upsert_snapshots([_us_quote("105.NVDA", "eastmoney")])
        primary = ScriptedUSProvider("p", [_retryable("p"), _retryable("p")])
        backup = ScriptedUSProvider("b", [_retryable("b"), _retryable("b")])
        svc = _us_service(us_store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["NVDA"]))
        q = outcome.quotes[0]
        assert q["stale"] is True and q["as_of"] == q["market_time"] == "2026-12-30T21:00:00+00:00"
        assert q["currency"] == "USD" and q["source"] == "eastmoney" and outcome.degraded is True
        # stale 快照不进入新鲜内存缓存
        assert "105.NVDA" not in svc._cache
        # 恢复后下一次请求真替换快照
        primary2 = ScriptedUSProvider("p", ["ALL"])
        svc2 = _us_service(us_store, primary2, backup)
        q2 = asyncio.run(svc2.get_quotes(["NVDA"])).quotes[0]
        assert q2["stale"] is False and q2["source"] == "p"
        assert us_store.get_snapshots(["105.NVDA"])["105.NVDA"]["source"] == "p"  # 快照已被新回包覆盖

    def test_mixed_fresh_and_stale_sets_global_degraded(self, us_store: MarketStore) -> None:
        us_store.upsert_snapshots([_us_quote("107.SPY", "eastmoney")])
        primary = ScriptedUSProvider("p", [{"105.NVDA"}])
        backup = ScriptedUSProvider("b", [{}])
        svc = _us_service(us_store, primary, backup)
        outcome = asyncio.run(svc.get_quotes(["NVDA", "SPY"]))
        assert [(q["secid"], q["stale"]) for q in outcome.quotes] == [("105.NVDA", False), ("107.SPY", True)]
        assert outcome.quotes[1]["as_of"] == outcome.quotes[1]["market_time"]
        assert outcome.degraded is True
        assert "107.SPY" not in svc._cache

    def test_aliases_dedup_to_one_fetch(self, us_store: MarketStore) -> None:
        primary = ScriptedUSProvider("p", ["ALL"])
        svc = _us_service(us_store, primary, ScriptedUSProvider("b", []))
        outcome = asyncio.run(svc.get_quotes(["NVDA", "105.NVDA", "nvda.us", "USNVDA"]))
        assert [q["secid"] for q in outcome.quotes] == ["105.NVDA"] * 4
        assert primary.calls == [["105.NVDA"]]


class TestUsBreaker:
    def test_opens_after_threshold_and_skips_until_cooldown(self, us_store: MarketStore) -> None:
        clock = [0.0]
        primary = ScriptedUSProvider("p", [_retryable("p")] * 8)
        backup = ScriptedUSProvider("b", ["ALL"] * 8)
        svc = _us_service(us_store, primary, backup)
        svc._us_breakers["p"] = USCircuitBreaker(3, 60.0, clock=lambda: clock[0])
        for _ in range(3):
            asyncio.run(svc.get_quotes(["NVDA"]))
        assert svc._us_breakers["p"].is_open() is True
        assert len(primary.calls) == 6  # 3 次调用 × (首试+重试)
        asyncio.run(svc.get_quotes(["NVDA"]))
        assert len(primary.calls) == 6  # 冷却内跳过，直接走备源
        clock[0] += 61
        asyncio.run(svc.get_quotes(["NVDA"]))
        assert len(primary.calls) == 8  # 半开：放一个探针（失败→重开）
        assert svc._us_breakers["p"].is_open() is True
        clock[0] += 61
        primary.feed("ALL")
        asyncio.run(svc.get_quotes(["NVDA"]))
        assert svc._us_breakers["p"].is_open() is False  # 探针成功关闭

    def test_us_and_legacy_breakers_are_independent(self, us_store: MarketStore) -> None:
        legacy_p, legacy_b = FlippableProvider("p"), FlippableProvider("b")
        us_p = ScriptedUSProvider("up", [_retryable("up")] * 8)
        us_b = ScriptedUSProvider("ub", ["ALL"] * 8)
        svc = _us_service(us_store, us_p, us_b, legacy=(legacy_p, legacy_b))
        for _ in range(3):
            asyncio.run(svc.get_quotes(["NVDA"]))
        assert svc._us_breakers["up"].is_open() is True
        assert set(svc._breakers) == {"p", "b"} and set(svc._us_breakers) == {"up", "ub"}
        assert all(b.available() for b in svc._breakers.values())  # 旧域熔断器未受影响
        outcome = asyncio.run(svc.get_quotes(["600519"]))
        assert outcome.quotes[0]["secid"] == "1.600519" and legacy_p.calls == 1

    def test_half_open_allows_single_probe_only(self) -> None:
        clock = [0.0]
        cb = USCircuitBreaker(1, 60.0, clock=lambda: clock[0])
        p0 = cb.acquire()
        assert p0 is not None and p0.probe is False
        cb.record_failure(p0)
        assert cb.acquire() is None  # open
        clock[0] += 61
        probe = cb.acquire()
        assert probe is not None and probe.probe is True
        assert cb.acquire() is None  # 只允许一个探针
        cb.record_success(probe)
        normal = cb.acquire()
        assert normal is not None and normal.probe is False

    def test_late_non_probe_result_cannot_close_open_breaker(self) -> None:
        cb = USCircuitBreaker(1, 60.0)
        early = cb.acquire()  # 在途调用（闭态取得）
        other = cb.acquire()
        assert early is not None and other is not None
        cb.record_failure(other)  # 其他调用触发熔断
        assert cb.is_open() is True
        cb.record_success(early)  # 迟到的非探针成功不得关闭
        assert cb.is_open() is True

    def test_probe_failure_reopens(self) -> None:
        clock = [0.0]
        cb = USCircuitBreaker(1, 60.0, clock=lambda: clock[0])
        first = cb.acquire()
        assert first is not None
        cb.record_failure(first)
        clock[0] += 61
        probe = cb.acquire()
        assert probe is not None and probe.probe
        cb.record_failure(probe)
        assert cb.is_open() is True and cb.acquire() is None


class TestUsTtlAndHelpers:
    def test_quote_ttl_us_by_et_session(self) -> None:
        s = MarketDataSettings(quote_ttl_open=10.0, quote_ttl_closed=600.0)
        winter_open = datetime(2026, 12, 15, 15, 0, tzinfo=_UTC)  # 10:00 EST
        summer_open = datetime(2026, 7, 15, 15, 0, tzinfo=_UTC)  # 11:00 EDT
        weekend = datetime(2026, 12, 26, 15, 0, tzinfo=_UTC)
        pre_open = datetime(2026, 12, 15, 13, 0, tzinfo=_UTC)  # 08:00 EST
        assert quote_ttl_seconds("105.NVDA", s, now=winter_open) == 10.0
        assert quote_ttl_seconds("107.SPY", s, now=summer_open) == 10.0
        assert quote_ttl_seconds("106.BRK_B", s, now=weekend) == 600.0
        assert quote_ttl_seconds("105.NVDA", s, now=pre_open) == 600.0
        # A/H 不受影响：仍按北京时间判断
        cn_open = datetime(2026, 12, 15, 2, 0, tzinfo=_UTC)  # 10:00 CST
        assert quote_ttl_seconds("1.600519", s, now=cn_open) == 10.0
        assert quote_ttl_seconds("105.NVDA", s, now=cn_open) == 600.0
        assert us_market_open(winter_open) is True and us_market_open(weekend) is False

    def test_suggest_query_for_us_secid(self) -> None:
        assert suggest_query_for("106.BRK_B") == "BRK_B"
        assert suggest_query_for("106.BRK.B") == "BRK_B"
        assert suggest_query_for("105.nvda") == "NVDA"
        assert suggest_query_for("116.00700") == "00700"
        assert suggest_query_for("NVDA.US") == "NVDA.US"
        assert suggest_query_for("NVDA") == "NVDA"

    def test_pick_suggest_result_us_secid_exact(self) -> None:
        r = pick_suggest_result("106.BRK.B", [Instrument("106.BRK_B", "BRK.B", 106, "伯克希尔", None, "stock")])
        assert isinstance(r, Instrument) and r.secid == "106.BRK_B"
        assert pick_suggest_result("106.BRK.B", [Instrument("106.BRK_A", "BRK.A", 106, "伯克希尔A", None, "stock")]) is None

    def test_snapshot_read_adds_usd_for_us_rows_only(self, us_store: MarketStore) -> None:
        us_store.upsert_snapshots([_us_quote("105.NVDA"), make_quote("1.600519")])
        snaps = us_store.get_snapshots(["105.NVDA", "1.600519"])
        assert snaps["105.NVDA"]["currency"] == "USD"
        assert "currency" not in snaps["1.600519"]
        assert snaps["105.NVDA"]["stale"] is True and snaps["105.NVDA"]["as_of"] == "2026-12-30T21:00:00+00:00"


# ---------------------------------------------------------------------------
# news#37 阶段 2（盲审 P1-1 回归）：主源坏包切备，整批与另一域不丢
# ---------------------------------------------------------------------------

_FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "marketdata"


def _real_us_providers(
    primary_responses: list[httpx.Response | Exception], backup_body: bytes | None = None
) -> tuple[EastMoneyProvider, TencentProvider, list[httpx.Request], list[httpx.Request]]:
    import copy

    seen_p: list[httpx.Request] = []
    seen_b: list[httpx.Request] = []
    queue = list(primary_responses)
    body = backup_body if backup_body is not None else (_FIXTURES / "tencent_us_quote_closed.txt").read_bytes()

    def handler_p(request: httpx.Request) -> httpx.Response:
        seen_p.append(request)
        step = queue.pop(0) if queue else httpx.Response(200, json={})
        if isinstance(step, Exception):
            raise step
        return step

    def handler_b(request: httpx.Request) -> httpx.Response:
        seen_b.append(request)
        return httpx.Response(200, content=body, headers={"content-type": "text/html; charset=GBK"})

    eastmoney = EastMoneyProvider(transport=httpx.MockTransport(handler_p), gate=USRequestGate(min_interval=0.0))
    tencent = TencentProvider(transport=httpx.MockTransport(handler_b), gate=USRequestGate(min_interval=0.0))
    return eastmoney, tencent, seen_p, seen_b


def _ulist_with(**changes: object) -> dict[str, Any]:
    import copy

    payload = copy.deepcopy(json.loads((_FIXTURES / "eastmoney_us_ulist_closed.json").read_text(encoding="utf-8")))
    row = next(r for r in payload["data"]["diff"] if r["f12"] == "NVDA")
    row.update(changes)
    return payload


class TestPrimaryBadPacketSwitchesToBackup:
    def _service(self, store: MarketStore, eastmoney: EastMoneyProvider, tencent: TencentProvider) -> QuoteService:
        return QuoteService(
            store, [FlippableProvider("fake")], MarketDataSettings(quote_ttl_open=0.0, quote_ttl_closed=0.0, retries_per_source=0),
            us_providers=[eastmoney, tencent],
        )

    def test_bad_timestamp_row_isolated_and_backup_fills_only_the_gap(self, us_store: MarketStore) -> None:
        eastmoney, tencent, seen_p, seen_b = _real_us_providers([httpx.Response(200, json=_ulist_with(f124=10 ** 30))])
        outcome = asyncio.run(self._service(us_store, eastmoney, tencent).get_quotes(["NVDA", "SPY", "600519"]))
        # 同批正常行（SPY）保留，坏行（NVDA）由腾讯补缺；A 股域不受影响
        assert [(q["secid"], q["source"]) for q in outcome.quotes] == [("105.NVDA", "tencent"), ("107.SPY", "eastmoney"), ("1.600519", "fake")]
        assert outcome.unresolved == [] and outcome.degraded is False
        assert str(seen_b[0].url).rsplit("/q=", 1)[1] == "usNVDA"  # 备源只收缺项
        assert outcome.quotes[0]["currency"] == "USD" and outcome.quotes[0]["price"] == pytest.approx(136.67)

    def test_json_array_body_switches_whole_batch_to_backup(self, us_store: MarketStore) -> None:
        eastmoney, tencent, seen_p, seen_b = _real_us_providers([httpx.Response(200, json=[])])
        outcome = asyncio.run(self._service(us_store, eastmoney, tencent).get_quotes(["NVDA", "SPY"]))
        assert [(q["secid"], q["source"]) for q in outcome.quotes] == [("105.NVDA", "tencent"), ("107.SPY", "tencent")]
        assert str(seen_b[0].url).rsplit("/q=", 1)[1] == "usNVDA,usSPY"
        assert outcome.degraded is False

    def test_malformed_primary_and_html_backup_is_all_sources_unavailable(self, us_store: MarketStore) -> None:
        # 主源坏包 + 备源 HTML（旧实现把 HTML 当合法空 → no_data 且记源成功）
        eastmoney, tencent, _, _ = _real_us_providers([httpx.Response(200, json=[])], backup_body=b"<html>down</html>")
        with pytest.raises(AllSourcesUnavailable) as exc:
            asyncio.run(self._service(us_store, eastmoney, tencent).get_quotes(["NVDA"]))
        assert len(exc.value.errors) == 2 and "not protocol" in exc.value.errors[1]

    def test_unexpected_provider_exception_is_contained(self, us_store: MarketStore) -> None:
        class BuggyUS(QuoteProvider):
            name = "buggy"

            async def fetch_quotes(self, secids: list[str]) -> dict[str, Quote]:
                raise OverflowError("timestamp out of range")

        eastmoney, tencent, _, _ = _real_us_providers([])
        svc = QuoteService(
            us_store, [], MarketDataSettings(quote_ttl_open=0.0, quote_ttl_closed=0.0, retries_per_source=1),
            us_providers=[BuggyUS(), tencent],
        )
        outcome = asyncio.run(svc.get_quotes(["NVDA"]))
        assert outcome.quotes[0]["source"] == "tencent"
        assert svc._us_breakers["buggy"].is_open() is False  # 单次失败不熔断，但已计入

    def test_numeric_overflow_row_backup_fills_only_gap_and_spy_survives_backup_outage(
        self, us_store: MarketStore, tmp_path: Path
    ) -> None:
        """盲审复核 P1-2：东财单行数值溢出只影响该标的；同批正常标的保留主源，备源只收缺项。"""
        open_ulist = json.loads((_FIXTURES / "eastmoney_us_ulist_open.json").read_text(encoding="utf-8"))
        row = next(r for r in open_ulist["data"]["diff"] if r["f12"] == "NVDA")
        row["f2"] = 10 ** 400
        eastmoney, tencent, _, seen_b = _real_us_providers([httpx.Response(200, json=open_ulist)])
        outcome = asyncio.run(self._service(us_store, eastmoney, tencent).get_quotes(["NVDA", "SPY"]))
        assert [(q["secid"], q["source"]) for q in outcome.quotes] == [("105.NVDA", "tencent"), ("107.SPY", "eastmoney")]
        assert [str(r.url).rsplit("/q=", 1)[1] for r in seen_b] == ["usNVDA"]  # 备源只收缺项
        assert outcome.quotes[1]["price"] == pytest.approx(721.92)
        # 备源也挂（503）：东财已返回的合法 SPY 不能丢，NVDA 单独标记不可用
        offline_store = MarketStore(tmp_path / "offline.db")
        offline_store.insert_missing_instruments(DEFAULT_US_INSTRUMENTS)
        online = [False]

        seen_b2: list[httpx.Request] = []

        def backup_503(request: httpx.Request) -> httpx.Response:
            seen_b2.append(request)
            return httpx.Response(200, content=body, headers={"content-type": "text/html; charset=GBK"}) if online[0] else httpx.Response(503)

        body = (_FIXTURES / "tencent_us_quote_open.txt").read_bytes()
        eastmoney2 = EastMoneyProvider(
            transport=httpx.MockTransport(lambda request: httpx.Response(200, json=open_ulist)),
            gate=USRequestGate(min_interval=0.0),
        )
        tencent2 = TencentProvider(transport=httpx.MockTransport(backup_503), gate=USRequestGate(min_interval=0.0))
        svc2 = QuoteService(
            offline_store, [], MarketDataSettings(quote_ttl_open=0.0, quote_ttl_closed=0.0, retries_per_source=0),
            us_providers=[eastmoney2, tencent2],
        )
        outcome2 = asyncio.run(svc2.get_quotes(["NVDA", "SPY"]))
        assert [(q["secid"], q["source"]) for q in outcome2.quotes] == [("107.SPY", "eastmoney")]
        assert [u["symbol"] for u in outcome2.unresolved] == ["NVDA"]
        assert [str(r.url).rsplit("/q=", 1)[1] for r in seen_b2] == ["usNVDA"]  # 即使备源挂了也只请求缺项
        assert svc2._us_breakers["tencent"].is_open() is False  # 单次 503 不熔断
        # 备源恢复：同一服务再查，NVDA 由腾讯补齐（东财仍只给 SPY）
        online[0] = True
        outcome3 = asyncio.run(svc2.get_quotes(["NVDA", "SPY"]))
        assert sorted((q["secid"], q["source"]) for q in outcome3.quotes) == [("105.NVDA", "tencent"), ("107.SPY", "eastmoney")]
