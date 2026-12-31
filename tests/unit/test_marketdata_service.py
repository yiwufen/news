"""MarketDataService 门面与 MCP 行情工具校验测试。

MCP 工具校验沿用 test_mcp_server_validation.py 的模式：直接调用注册
工具的 fn，校验失败的分支不得触达真实数据源（get_service 打桩）。

news#37 新增：美股种子冷启动、三入口共享 exact 过滤与回写、本地拼音碰撞在线补、
suggest 超时/负缓存、EntityMasterIndex 不锚定 US，以及经 FastMCP 工具验证
美股出参（currency=USD）。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from src.marketdata.models import Instrument, Quote
from src.marketdata.providers.base import (
    HistoryProvider,
    ListProvider,
    ProviderError,
    QuoteProvider,
    SearchProvider,
)
from src.marketdata.providers.eastmoney import EastMoneyProvider, parse_suggest_payload
from src.marketdata.providers.tencent import TencentProvider
from src.marketdata.quotes import QuoteOutcome
from src.marketdata.universe import DEFAULT_INDICES, InstrumentResolver
from src.marketdata.service import (
    MarketDataService,
    reset_service_singleton,
    _us_provider_chain,
)
from src.marketdata.store import MarketStore
from src.marketdata.us_instruments import DEFAULT_US_INSTRUMENTS

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "marketdata"


class StubEastMoney:
    """打桩的东财源：suggest/klines 可控。"""

    name = "eastmoney"

    def __init__(self, suggest: list[Instrument] | None = None, suggest_map: dict[str, list[Instrument]] | None = None, hang: float = 0.0, fail: bool = False, quotes: dict[str, Quote] | None = None) -> None:
        self._suggest = suggest or []
        self._map = suggest_map or {}
        self.hang = hang
        self.fail = fail
        self.suggest_calls = 0
        self.suggest_queries: list[str] = []
        self.kline_calls = 0
        self.quotes: dict[str, Quote] = quotes or {}
        self.quote_calls: list[list[str]] = []

    async def fetch_suggest(self, query: str) -> list[Instrument]:
        self.suggest_calls += 1
        self.suggest_queries.append(query)
        if self.hang:
            await asyncio.sleep(self.hang)
        if self.fail:
            raise ProviderError(self.name, "boom")
        return self._map.get(query, self._suggest)

    async def fetch_klines(
        self, secid: str, lmt: int, end: str = "20500101"
    ) -> list[Any]:
        self.kline_calls += 1
        return []

    async def fetch_quotes(self, secids: list[str]) -> dict[str, Any]:
        self.quote_calls.append(list(secids))
        return {s: self.quotes[s] for s in secids if s in self.quotes}


class StubTencent:
    name = "tencent"

    def __init__(self, quotes: dict[str, Quote] | None = None) -> None:
        self.quotes = quotes or {}
        self.quote_calls: list[list[str]] = []

    async def fetch_quotes(self, secids: list[str]) -> dict[str, Any]:
        self.quote_calls.append(list(secids))
        return {s: self.quotes[s] for s in secids if s in self.quotes}

    async def fetch_klines(
        self, secid: str, lmt: int, end: str = "20500101"
    ) -> list[Any]:
        return []


class FailingList(ListProvider):
    name = "failing_list"

    async def fetch_instruments(self, node: str) -> list[Instrument]:
        raise ProviderError(self.name, "sina down")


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


@pytest.fixture(autouse=True)
def _reset_singleton():
    reset_service_singleton()
    yield
    reset_service_singleton()


class TestMarketDataService:
    def _service(
        self, store: MarketStore, stub: StubEastMoney | None = None
    ) -> MarketDataService:
        return MarketDataService(
            store,
            eastmoney=cast(EastMoneyProvider, stub or StubEastMoney()),
            tencent=cast(TencentProvider, StubTencent()),
        )

    def test_search_stocks_local_hit(self, store: MarketStore) -> None:
        stub = StubEastMoney()
        svc = self._service(store, stub)
        result = asyncio.run(svc.search_stocks("茅台"))
        candidates = cast(list[dict[str, object]], result["candidates"])
        assert candidates[0]["secid"] == "1.600519"
        assert "note" not in result
        assert stub.suggest_calls == 0

    def test_search_stocks_online_fallback(self, store: MarketStore) -> None:
        stub = StubEastMoney(
            suggest=[
                Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock")
            ]
        )
        svc = self._service(store, stub)
        result = asyncio.run(svc.search_stocks("腾讯控股"))
        candidates = cast(list[dict[str, object]], result["candidates"])
        assert candidates[0]["secid"] == "116.00700"
        note = cast(str, result["note"])
        assert "online" in note
        assert stub.suggest_calls == 1

    def test_resolve_one_ambiguous(self, store: MarketStore) -> None:
        svc = self._service(store)
        result = asyncio.run(svc.resolve_one("000001"))
        assert isinstance(result, dict)
        assert "error" in result and "candidates" in result
        candidates = cast(list[dict[str, object]], result["candidates"])
        assert len(candidates) == 2

    def test_resolve_one_suggest_single_hit_persists(
        self, store: MarketStore
    ) -> None:
        stub = StubEastMoney(
            suggest=[
                Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock")
            ]
        )
        svc = self._service(store, stub)
        result = asyncio.run(svc.resolve_one("腾讯控股"))
        assert isinstance(result, Instrument)
        # 回写主数据：第二次本地命中，suggest 不再被打
        asyncio.run(svc.resolve_one("腾讯控股"))
        assert stub.suggest_calls == 1
        assert store.get_instrument("116.00700") is not None


# ---------------------------------------------------------------------------
# MCP 工具校验（不触达真实数据源）
# ---------------------------------------------------------------------------


@pytest.fixture()
def tools():
    from src.mcp_server import create_server

    server = create_server()
    manager = server._tool_manager
    return {
        name: manager.get_tool(name)
        for name in ("search_stocks", "get_stock_quotes", "get_stock_history")
    }


def _call(tool, **kwargs):
    return asyncio.run(tool.fn(**kwargs))


class TestSearchStocksValidation:
    def test_empty_query(self, tools) -> None:
        assert "error" in _call(tools["search_stocks"], query="  ")

    def test_limit_out_of_range(self, tools) -> None:
        assert "error" in _call(tools["search_stocks"], query="茅台", limit=0)
        assert "error" in _call(tools["search_stocks"], query="茅台", limit=51)


class TestGetStockQuotesValidation:
    def test_empty_symbols(self, tools) -> None:
        assert "error" in _call(tools["get_stock_quotes"], symbols=[])

    def test_too_many_symbols(self, tools) -> None:
        symbols = [str(600000 + i) for i in range(51)]
        assert "error" in _call(tools["get_stock_quotes"], symbols=symbols)


class TestGetStockHistoryValidation:
    def test_unsupported_adjust(self, tools) -> None:
        assert "error" in _call(
            tools["get_stock_history"], symbol="600519", adjust="hfq"
        )

    def test_limit_out_of_range(self, tools) -> None:
        assert "error" in _call(
            tools["get_stock_history"], symbol="600519", limit=501
        )

    def test_bad_date_format(self, tools) -> None:
        assert "error" in _call(
            tools["get_stock_history"], symbol="600519", start_date="2026/01/01"
        )
        assert "error" in _call(
            tools["get_stock_history"], symbol="600519", end_date="not-a-date"
        )

    def test_start_after_end(self, tools) -> None:
        assert "error" in _call(
            tools["get_stock_history"],
            symbol="600519",
            start_date="2026-09-18",
            end_date="2026-09-01",
        )


# ---------------------------------------------------------------------------
# news#37：美股门面行为
# ---------------------------------------------------------------------------


_GME = Instrument("106.GME", "GME", 106, "游戏驿站", "YXYZ", "stock")
_GME_WRONG = Instrument("105.GME", "GME", 105, "游戏驿站", "YXYZ", "stock")
_NVDA_Q = Quote(
    secid="105.NVDA", symbol="NVDA", name="英伟达", price=136.67, change=-3.44,
    change_pct=-2.46, open=140.38, high=140.48, low=135.24, pre_close=140.11,
    volume=158078705.0, amount=21680227584.0,
    market_time=datetime(2026, 12, 30, 16, 0, tzinfo=timezone.utc), source="eastmoney",
    currency="USD",
)
_MO_Q = Quote(
    secid="1.600519", symbol="600519", name="贵州茅台", price=1251.81, change=-5.31,
    change_pct=-0.42, open=1259.0, high=1259.95, low=1250.8, pre_close=1257.12,
    volume=14752.0, amount=1849347311.0,
    market_time=datetime(2026, 9, 21, 3, 24, tzinfo=timezone.utc), source="eastmoney",
)


def _quote(secid: str, **overrides: Any) -> Quote:
    market, symbol = secid.split(".", 1)
    kwargs: dict[str, Any] = dict(
        secid=secid, symbol=symbol.replace("_", "."), name=f"n-{symbol}", price=1.0,
        change=0.0, change_pct=0.0, open=1.0, high=1.0, low=1.0, pre_close=1.0,
        volume=1.0, amount=1.0, market_time=datetime(2026, 12, 30, 21, 0, tzinfo=timezone.utc),
        source="stub", currency="USD" if market in ("105", "106", "107") else None,
    )
    kwargs.update(overrides)
    return Quote(**kwargs)


def _search(svc: MarketDataService, query: str) -> dict[str, Any]:
    return cast(dict[str, Any], asyncio.run(svc.search_stocks(query)))


def _hist(svc: MarketDataService, symbol: str, **kw: Any) -> dict[str, Any]:
    return cast(dict[str, Any], asyncio.run(svc.get_history(symbol, **kw)))


class _StepClock:
    """每次读取前进 ``step`` 秒的可控单调时钟（模拟本地查找/线程调度耗掉预算）。"""

    def __init__(self) -> None:
        self.t = 0.0
        self.step = 0.0

    def __call__(self) -> float:
        self.t += self.step
        return self.t


class TestUsFacade:
    def _service(self, store: MarketStore, stub: StubEastMoney | None = None, tx: StubTencent | None = None) -> MarketDataService:
        return MarketDataService(
            store,
            eastmoney=cast(EastMoneyProvider, stub or StubEastMoney()),
            tencent=cast(TencentProvider, tx or StubTencent()),
            list_provider=FailingList(),
            settings=None,
        )

    def test_seeds_inserted_on_init_and_search_offline(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        stub = StubEastMoney(suggest=[_GME])
        svc = self._service(store, stub)
        assert store.count_instruments() >= 70
        for q, secid in (("NVDA", "105.NVDA"), ("nvda.us", "105.NVDA"), ("USNVDA", "105.NVDA"),
                         ("SPY", "107.SPY"), ("qqq.us", "105.QQQ"), ("BRK.B", "106.BRK_B"),
                         ("106.BRK_B", "106.BRK_B")):
            result = _search(svc,q)
            assert result["candidates"][0]["secid"] == secid, q
        assert stub.suggest_calls == 0
        assert "note" not in _search(svc,"NVDA")

    def test_search_quoted_new_keys_and_asset_type(self, tmp_path: Path) -> None:
        svc = self._service(MarketStore(tmp_path / "market.db"))
        result = _search(svc,"SPY")
        c = result["candidates"][0]
        assert c == {"secid": "107.SPY", "symbol": "SPY", "name": "标普500ETF-SPDR", "market": 107, "asset_type": "etf"}

    def test_quote_and_history_share_exact_filter_and_writeback(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        stub = StubEastMoney(suggest_map={"GME": [
            Instrument("116.09618", "09618", 116, "京东集团-SW", "JDJTW", "stock"),
            Instrument("106.GMED", "GMED", 106, "Globus Medical", None, "stock"),
            _GME,
        ]})
        tx = StubTencent(quotes={"106.GME": _quote("106.GME")})
        svc = self._service(store, stub, tx)
        # quote 入口：.US 形式在线精确（非 US / 非精确 symbol 不接纳）
        outcome = asyncio.run(svc.get_quotes(["GME.US"]))
        assert [q["secid"] for q in outcome.quotes] == ["106.GME"]
        assert outcome.quotes[0]["currency"] == "USD"
        assert store.get_instrument("106.GME") is not None and store.get_instrument("116.09618") is None
        assert stub.suggest_calls == 1
        # history 入口复用同一 resolver 与回写
        resolved = asyncio.run(svc.resolve_one("GME.US"))
        assert isinstance(resolved, Instrument) and resolved.secid == "106.GME"
        assert stub.suggest_calls == 1
        result = _hist(svc,"GME.US", limit=5)
        assert isinstance(result, dict) and "error" in result  # 桩无日K → 结构化 error
        assert stub.kline_calls == 1

    def test_two_exact_us_markets_are_ambiguous(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        stub = StubEastMoney(suggest_map={"FOO": [Instrument("105.FOO", "FOO", 105, "合成A", None, "stock"),
                                                   Instrument("106.FOO", "FOO", 106, "合成B", None, "stock")]})
        svc = self._service(store, stub, StubTencent())
        outcome = asyncio.run(svc.get_quotes(["FOO.US"]))
        assert outcome.quotes == [] and outcome.unresolved[0]["reason"] == "ambiguous"
        assert [c["secid"] for c in cast(list[dict[str, Any]], outcome.unresolved[0]["candidates"])] == ["105.FOO", "106.FOO"]
        assert store.get_instrument("105.FOO") is not None and store.get_instrument("106.FOO") is not None

    def test_wrong_market_secid_not_found_in_all_entries(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        stub = StubEastMoney(suggest_map={"TLT": [Instrument("105.TLT", "TLT", 105, "美国国债20年+ETF-iShares", None, "etf")]})
        svc = self._service(store, stub)
        outcome = asyncio.run(svc.get_quotes(["106.TLT"]))
        assert outcome.quotes == [] and outcome.unresolved[0]["reason"] == "not_found"
        assert isinstance(asyncio.run(svc.resolve_one("106.TLT")), dict)
        result = _search(svc,"106.TLT")
        assert result["candidates"] == []
        assert stub.quote_calls == []

    def test_local_pinyin_collision_merges_online_exact_us(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        store.upsert_instrument(Instrument("0.300999", "300999", 0, "金种子酒", "JDQ", "stock"))
        jd = Instrument("105.JD", "JD", 105, "京东", "YWD", "stock")
        stub = StubEastMoney(suggest_map={"JD": [jd]})
        svc = self._service(store, stub)
        outcome = asyncio.run(svc.get_quotes(["JD"]))
        assert outcome.quotes == []
        assert outcome.unresolved[0]["reason"] == "ambiguous"
        cands = cast(list[dict[str, Any]], outcome.unresolved[0]["candidates"])
        assert [c["secid"] for c in cands] == ["105.JD", "0.300999"]
        assert store.get_instrument("105.JD") is not None
        result = _hist(svc,"JD")
        assert "error" in cast(dict[str, Any], result) and "candidates" in cast(dict[str, Any], result)

    def test_fuzzy_single_online_candidate_not_resolved(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        fuzzy = Instrument("107.NVDXY", "NVDXY", 107, "合成模糊ETF", None, "etf")
        stub = StubEastMoney(suggest_map={"NVDX": [fuzzy]})
        svc = self._service(store, stub)
        outcome = asyncio.run(svc.get_quotes(["NVDX"]))
        assert outcome.quotes == [] and outcome.unresolved[0]["reason"] == "ambiguous"
        assert store.get_instrument("107.NVDXY") is None
        search = _search(svc,"NVDX")
        assert search["candidates"][0]["secid"] == "107.NVDXY" and search["note"]

    def test_suggest_budget_exhausted_before_upstream_never_calls_it(self, tmp_path: Path) -> None:
        """本地查找耗尽预算（步进时钟）：上游零调用，A/H 仍可用，失败不进负缓存。"""
        store = MarketStore(tmp_path / "market.db")
        store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        stub = StubEastMoney()
        clock = _StepClock()
        resolver = InstrumentResolver(store, cast(SearchProvider, stub), suggest_budget=5.0, clock=clock)
        svc = MarketDataService(
            store, eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent(quotes={"1.600519": _MO_Q})),
            list_provider=FailingList(), resolver=resolver,
        )
        clock.step = 10.0  # 每读一次时钟前进 10s：本地查找阶段就把 5s 预算耗尽
        outcome = asyncio.run(svc.get_quotes(["GZMT"]))
        assert [q["secid"] for q in outcome.quotes] == ["1.600519"]  # 原 A/H 拼音能力保留
        assert stub.suggest_calls == 0
        search = _search(svc, "GZMT")
        assert [c["secid"] for c in search["candidates"]] == ["1.600519"] and "unavailable" in search["note"]
        assert stub.suggest_calls == 0
        # 预算恢复后仍会尝试在线：跳过/失败不进负缓存；可信空才进负缓存
        clock.step, clock.t = 0.0, 0.0
        asyncio.run(svc.get_quotes(["GZMT"]))
        assert stub.suggest_calls == 1
        asyncio.run(svc.get_quotes(["GZMT"]))
        assert stub.suggest_calls == 1

    def test_suggest_hanging_after_start_times_out_and_keeps_ah(self, tmp_path: Path) -> None:
        """上游已开始执行后挂起（事件固定时序）：超预算即取消，A/H 照常，失败不进负缓存。"""
        store = MarketStore(tmp_path / "market.db")
        store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        started = asyncio.Event()
        cancelled = [0]

        class HangingStub(StubEastMoney):
            async def fetch_suggest(self, query: str) -> list[Instrument]:
                self.suggest_calls += 1
                started.set()
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    cancelled[0] += 1
                    raise
                return []

        stub = HangingStub()
        svc = self._service(store, stub, StubTencent(quotes={"1.600519": _MO_Q}))
        svc.resolver.suggest_budget = 0.5  # 远大于本地 SQLite 查找耗时，只在挂起后到期

        async def run() -> QuoteOutcome:
            task = asyncio.ensure_future(svc.get_quotes(["GZMT"]))
            await asyncio.wait_for(started.wait(), 5.0)  # 上游确实已开始
            return await asyncio.wait_for(task, 5.0)

        outcome = asyncio.run(run())
        assert [q["secid"] for q in outcome.quotes] == ["1.600519"]
        assert stub.suggest_calls == 1 and cancelled[0] == 1  # 挂起调用被取消
        search = _search(svc, "GZMT")
        assert [c["secid"] for c in search["candidates"]] == ["1.600519"] and "unavailable" in search["note"]
        assert stub.suggest_calls == 2 and cancelled[0] == 2  # 失败不进负缓存：再次调用仍尝试在线并再次取消

    def test_cold_search_keeps_legacy_online_list_order_while_quote_picks_exact(self, tmp_path: Path) -> None:
        """盲审 P2-4：冷启动搜索不缩窄原 A/H 在线候选列表；quote/history 仍精确优先。"""
        store = MarketStore(tmp_path / "market.db")
        hk1 = Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock")
        hk2 = Instrument("116.80700", "80700", 116, "腾讯控股-R", "TXKGR", "stock")
        a_share = Instrument("1.600869", "600869", 1, "远东股份", "YDGF", "stock")
        pypl = Instrument("105.PYPL", "PYPL", 105, "PayPal", None, "stock")  # 非种子 ticker
        stub = StubEastMoney(suggest_map={"腾讯控股": [hk1, hk2], "80700": [hk2, hk1, a_share], "PYPL": [hk1, pypl]})
        svc = self._service(store, stub)
        # 名称：基线 search_stocks 返回上游顺序去重后的全部候选
        assert [c["secid"] for c in _search(svc, "腾讯控股")["candidates"]] == ["116.00700", "116.80700"]
        # 纯数字（旧显式查询，冷库）：全部非 US 候选按上游顺序展示，US 永不混入
        assert [c["secid"] for c in _search(svc, "80700")["candidates"]] == ["116.80700", "116.00700", "1.600869"]
        # 裸代码有精确 US（冷库）：搜索精确在前、旧域候选在后
        assert [c["secid"] for c in _search(svc, "PYPL")["candidates"]] == ["105.PYPL", "116.00700"]
        # 重复搜索仍展示完整列表（与基线一致：搜索不回写，不因上次搜索而缩窄）
        assert [c["secid"] for c in _search(svc, "80700")["candidates"]] == ["116.80700", "116.00700", "1.600869"]
        assert [c["secid"] for c in _search(svc, "腾讯控股")["candidates"]] == ["116.00700", "116.80700"]
        assert [c["secid"] for c in _search(svc, "PYPL")["candidates"]] == ["105.PYPL", "116.00700"]
        assert stub.suggest_calls == 5  # 六次搜索：旧域各在线一次且不回写；重复的裸代码搜索由进程内候选缓存复用，不再询问
        # quote/history：名称/代码精确唯一即可解析，绝不被列表歧义拖累
        assert asyncio.run(svc.resolve_one("腾讯控股")) == hk1
        assert asyncio.run(svc.resolve_one("80700")) == hk2
        assert asyncio.run(svc.resolve_one("PYPL")) == pypl
        assert stub.suggest_calls == 7  # 旧域解析各在线一次并回写；精确 US 已由搜索回写，离线即可解析
        assert asyncio.run(svc.resolve_one("腾讯控股")) == hk1
        assert asyncio.run(svc.resolve_one("80700")) == hk2
        assert asyncio.run(svc.resolve_one("PYPL")) == pypl
        assert stub.suggest_calls == 7  # 解析已回写：重复解析完全离线
        # 同样输入在 quote 入口冷库下也只取精确项（对照搜索的列表）
        fresh = MarketStore(tmp_path / "cold.db")
        svc2 = self._service(fresh, StubEastMoney(suggest_map={"80700": [hk2, hk1, a_share]}))
        assert asyncio.run(svc2.resolve_one("80700")) == hk2

    def test_explicit_us_queries_stay_strict_in_search(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        tlt = Instrument("105.TLT", "TLT", 105, "美国国债20年+ETF-iShares", None, "etf")
        zm, etf1 = Instrument("105.ZM", "ZM", 105, "Zoom", None, "stock"), Instrument("105.ZMD", "ZMD", 105, "ProShares Zoom", None, "etf")
        stub = StubEastMoney(suggest_map={"TLT": [tlt], "ZM": [zm, etf1, _GME]})
        svc = self._service(store, stub)
        assert _search(svc, "106.TLT")["candidates"] == []  # 错误市场：显式 secid 不回退
        assert [c["secid"] for c in _search(svc, "ZM")["candidates"]] == ["105.ZM"]  # 裸代码冷库有精确 US：不展示模糊 US（ETF/同前缀）
        assert store.get_instrument("105.ZM") == zm  # 精确 US 由搜索回写（阶段 0B §2.3 持久化）
        assert [c["secid"] for c in _search(svc, "ZM.US")["candidates"]] == ["105.ZM"]  # .US 形式：只认精确 US（已回写，离线）
        assert [c["secid"] for c in _search(svc, "NVDA")["candidates"]] == ["105.NVDA"]  # 种子精确本地命中：完全离线
        assert stub.suggest_queries == ["TLT", "ZM"]  # 精确 US 与种子命中都不再打上游
        assert asyncio.run(svc.resolve_one("ZM")) == zm
        assert stub.suggest_queries == ["TLT", "ZM"]  # 单标的解析离线复用搜索回写的精确项

    def test_us_compact_restores_legacy_pinyin_on_trusted_empty_and_failure(self, tmp_path: Path) -> None:
        """盲审 P2-5：US 紧凑写法未命中任何 US ticker 时，原 A 股拼音候选不因在线状态丢失。"""
        cn = Instrument("1.600519", "600519", 1, "贵州茅台", "USABC", "stock")
        store = MarketStore(tmp_path / "market.db")
        store.upsert_instrument(cn)
        # 可信空：完整 USABC 与剥前缀 ABC 都在线返回空
        svc = self._service(store, StubEastMoney(suggest_map={"USABC": [], "ABC": []}), StubTencent(quotes={"1.600519": _MO_Q}))
        assert [c["secid"] for c in _search(svc, "USABC")["candidates"]] == ["1.600519"]
        assert [q["secid"] for q in asyncio.run(svc.get_quotes(["USABC"])).quotes] == ["1.600519"]
        resolved = asyncio.run(svc.resolve_one("USABC"))
        assert isinstance(resolved, Instrument) and resolved.secid == "1.600519"
        assert "error" in _hist(svc, "USABC")  # 历史入口同样解析到旧域（桩无日K → 结构化 error）
        # 在线故障：同样恢复旧候选并带未验证说明
        failing = StubEastMoney(fail=True)
        svc2 = self._service(store, failing)
        search = _search(svc2, "USABC")
        assert [c["secid"] for c in search["candidates"]] == ["1.600519"] and search["note"]
        assert isinstance(asyncio.run(svc2.resolve_one("USABC")), Instrument)
        # 真实以 US 开头的 US ticker 不受影响：USO 走种子快捷完全离线
        assert [c["secid"] for c in _search(svc, "USO")["candidates"]] == ["107.USO"]

    def test_legacy_search_keeps_full_list_on_repeat_ambiguity_and_ascii_names(self, tmp_path: Path) -> None:
        """盲审复核 P2-3：旧域搜索不做精确择一、不回写——重复查询、多个精确候选、纯 ASCII
        名称都按上游顺序去重展示全部候选；quote/history 仍精确匹配。"""
        exact = Instrument("116.00700", "00700", 116, "Tencent Holdings", "TXKG", "stock")
        other = Instrument("116.80700", "80700", 116, "Tencent Holdings-R", "TXKGR", "stock")
        word = Instrument("116.00900", "00900", 116, "Tencent", None, "stock")  # 与 exact 不同 secid，避免回写互相覆盖
        bank = Instrument("0.000001", "000001", 0, "平安银行", None, "stock")
        index = Instrument("1.000001", "000001", 1, "上证指数", None, "index")
        extra = Instrument("0.000010", "000010", 0, "相关标的", None, "stock")
        stub = StubEastMoney(suggest_map={
            "Tencent Holdings": [other, exact], "TENCENT": [other, word],  # 裸代码路径按大写 ticker 询问
            "000001": [extra, bank, index, extra],
        })
        svc = self._service(MarketStore(tmp_path / "cold.db"), stub)
        # 名称搜索：首次与重复查询都是上游顺序去重后的完整列表（不因唯一精确命中而折叠）
        first = [c["secid"] for c in _search(svc, "Tencent Holdings")["candidates"]]
        assert first == ["116.80700", "116.00700"]
        assert [c["secid"] for c in _search(svc, "Tencent Holdings")["candidates"]] == first
        # 纯 ASCII 英文名称（走裸代码路径）：同样展示全部候选，重复一致
        assert [c["secid"] for c in _search(svc, "Tencent")["candidates"]] == ["116.80700", "116.00900"]
        assert [c["secid"] for c in _search(svc, "Tencent")["candidates"]] == ["116.80700", "116.00900"]
        # 冷库数字、多个同码精确项：全部非 US 候选按上游顺序展示（含相关项），不只两个同码项
        assert [c["secid"] for c in _search(svc, "000001")["candidates"]] == ["0.000010", "0.000001", "1.000001"]
        assert stub.suggest_calls == 5  # 搜索不回写：每次都询问上游
        # quote/history：精确匹配规则不变
        assert asyncio.run(svc.resolve_one("Tencent Holdings")) == exact
        assert asyncio.run(svc.resolve_one("Tencent")) == word
        ambiguous = asyncio.run(svc.resolve_one("000001"))
        assert isinstance(ambiguous, dict)
        ambiguous_secids = {c["secid"] for c in cast(list[dict[str, Any]], ambiguous["candidates"])}
        assert ambiguous_secids == {"0.000001", "1.000001"}  # 两个同码精确项构成歧义，相关项不算
        assert stub.suggest_calls == 8  # 单标的解析在线一次并回写
        assert asyncio.run(svc.resolve_one("Tencent Holdings")) == exact
        assert stub.suggest_calls == 8  # 之后离线
        # 回写后的本地命中是基线行为（本地有则只展示本地），不再打上游
        assert [c["secid"] for c in _search(svc, "Tencent Holdings")["candidates"]] == ["116.00700"]
        assert stub.suggest_calls == 8

    def test_us_provider_chain_env(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        em, tx = EastMoneyProvider(), TencentProvider()
        monkeypatch.delenv("MARKETDATA_US_PROVIDER_CHAIN", raising=False)
        assert _us_provider_chain(em, tx) == (em, tx)
        monkeypatch.setenv("MARKETDATA_US_PROVIDER_CHAIN", "eastmoney,tencent")
        assert _us_provider_chain(em, tx) == (em, tx)
        monkeypatch.setenv("MARKETDATA_US_PROVIDER_CHAIN", "")  # 空串视同 unset
        assert _us_provider_chain(em, tx) == (em, tx)
        for bad in ("tencent", "eastmoney", "tencent,eastmoney", "eastmoney,tencent,foo", "yahoo", "eastmoney,eastmoney"):
            with pytest.raises(ValueError, match="MARKETDATA_US_PROVIDER_CHAIN"):
                _us_provider_chain(em, tx, requested=bad)
        monkeypatch.setenv("MARKETDATA_US_PROVIDER_CHAIN", "tencent")
        with pytest.raises(ValueError):
            MarketDataService(MarketStore(tmp_path / "m.db"), eastmoney=em, tencent=tx, list_provider=FailingList())
        monkeypatch.setenv("MARKETDATA_US_PROVIDER_CHAIN", "eastmoney,tencent")
        svc = MarketDataService(MarketStore(tmp_path / "m2.db"), eastmoney=em, tencent=tx, list_provider=FailingList())
        assert [p.name for p in svc.quotes._us_providers] == ["eastmoney", "tencent"]
        assert [p.name for p in svc.klines._us_providers] == ["eastmoney", "tencent"]

    def test_entity_master_index_ignores_us_rows(self, tmp_path: Path) -> None:
        from src.entity_master import EntityMasterIndex

        store = MarketStore(tmp_path / "market.db")
        store.replace_instruments(
            [
                Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock"),
                Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock"),
            ]
        )
        baseline = EntityMasterIndex.from_market_store(store)
        self._service(store)  # 真正种下 70 条 US 行
        seeded = EntityMasterIndex.from_market_store(store)
        assert {i.secid for i in seeded._by_secid.values()} == {"1.600519", "116.00700"}
        assert set(seeded._by_secid) == set(baseline._by_secid)
        assert seeded._by_secid["116.00700"].name == "腾讯控股"
        for inst in DEFAULT_US_INSTRUMENTS:
            assert inst.secid not in seeded._by_secid
        from src.entity_master import format_ticker_from_secid

        assert format_ticker_from_secid("105.NVDA") is None
        assert format_ticker_from_secid("106.BRK_B") is None


class TestMcpToolsUsOutput:
    @pytest.fixture()
    def patched_service(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
        import src.marketdata

        store = MarketStore(tmp_path / "market.db")
        store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        em = StubEastMoney(quotes={"105.NVDA": _NVDA_Q, "1.600519": _MO_Q, "106.BRK_B": _quote("106.BRK_B")})
        svc = MarketDataService(store, eastmoney=cast(EastMoneyProvider, em), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList())
        monkeypatch.setattr(src.marketdata, "get_service", lambda: svc)
        return svc, em

    def test_get_stock_quotes_us_fields_via_fastmcp(self, patched_service) -> None:
        from src.mcp_server import create_server

        svc, em = patched_service
        server = create_server()
        tool = server._tool_manager.get_tool("get_stock_quotes")
        assert tool is not None
        result = cast(dict[str, Any], asyncio.run(tool.fn(symbols=["NVDA", "BRK.B", "600519"])))
        quotes = result["quotes"]
        assert [q["secid"] for q in quotes] == ["105.NVDA", "106.BRK_B", "1.600519"]
        nvda = quotes[0]
        assert nvda["currency"] == "USD" and nvda["stale"] is False
        assert nvda["market_time"] == "2026-12-30T16:00:00+00:00"
        assert "currency" not in quotes[2]  # A 股不输出 currency 键
        assert result["quote_count"] == 3 and "degraded" not in result
        # 两个 US secid 合并为一个 US 批，A 股单独一个旧域批
        assert sorted(len(c) for c in em.quote_calls) == [1, 2]

    def test_search_stocks_us_via_fastmcp(self, patched_service) -> None:
        from src.mcp_server import create_server

        server = create_server()
        tool = server._tool_manager.get_tool("search_stocks")
        assert tool is not None
        result = cast(dict[str, Any], asyncio.run(tool.fn(query="BRK.B")))
        assert result["candidates"][0]["secid"] == "106.BRK_B"
        assert result["candidates"][0]["symbol"] == "BRK.B"

    def test_get_stock_history_us_resolves_and_marks_degraded(self, patched_service, monkeypatch: pytest.MonkeyPatch) -> None:
        from src.mcp_server import create_server

        svc, em = patched_service

        class FailAll(HistoryProvider):
            name = "eastmoney"

            async def fetch_klines(self, secid: str, lmt: int, end: str = "20500101") -> list[Any]:
                raise ProviderError(self.name, "down")

        svc.klines = __import__("src.marketdata.klines", fromlist=["KlineService"]).KlineService(
            svc._store, [FailAll()], us_providers=[FailAll()]
        )
        server = create_server()
        tool = server._tool_manager.get_tool("get_stock_history")
        assert tool is not None
        result = cast(dict[str, Any], asyncio.run(tool.fn(symbol="NVDA", limit=5)))
        assert "error" in result and "所有日K源不可用" in result["error"]

    def test_quote_ambiguous_us_not_auto_picked_via_fastmcp(self, patched_service) -> None:
        from src.mcp_server import create_server

        svc, em = patched_service
        svc._store.upsert_instrument(Instrument("0.300999", "300999", 0, "金种子酒", "JDQ", "stock"))
        server = create_server()
        tool = server._tool_manager.get_tool("get_stock_quotes")
        assert tool is not None
        result = cast(dict[str, Any], asyncio.run(tool.fn(symbols=["JD"])))
        assert result["quotes"] == []
        assert result["unresolved"][0]["reason"] == "ambiguous"
        assert [c["secid"] for c in result["unresolved"][0]["candidates"]] == ["105.JD", "0.300999"]

    def test_quote_text_json_never_contains_infinity(self, patched_service) -> None:
        """复核3 P2-1：输出边界兜底——非有限浮点在文本 JSON 中为 null，严格 JSON 可解析，同批正常项保留。"""
        import json
        from mcp.types import TextContent

        from src.mcp_server import create_server

        svc, em = patched_service
        bad = replace(_NVDA_Q, change=float("inf"), change_pct=float("nan"))
        em.quotes["105.NVDA"] = bad
        server = create_server()
        raw_unstructured, raw_structured = asyncio.run(server.call_tool("get_stock_quotes", {"symbols": ["NVDA", "600519"]}))
        unstructured = cast(list[Any], raw_unstructured)
        structured = cast(dict[str, Any], raw_structured)
        text = cast(TextContent, unstructured[0]).text
        assert "Infinity" not in text and "NaN" not in text
        parsed = json.loads(text, parse_constant=lambda c: pytest.fail(f"non-finite constant {c} in MCP text"))
        assert parsed["quote_count"] == 2 and [q["secid"] for q in parsed["quotes"]] == ["105.NVDA", "1.600519"]
        assert parsed["quotes"][0]["change"] is None and parsed["quotes"][0]["change_pct"] is None
        assert parsed["quotes"][1]["price"] == _MO_Q.price  # 同批正常项原样保留
        assert structured["quotes"][0]["change"] is None  # 结构化输出与文本一致


class TestUsSearchPersistence:
    """复核3 P1-2：未入种美股的精确搜索成功后按契约持久化，断网 / 重开服务后仍可解析；
    旧域搜索候选与模糊 / 未验证候选不入库。"""

    @staticmethod
    def _online_gme():
        body = json.loads((FIXTURES / "eastmoney_us_suggest_gme.json").read_text(encoding="utf-8"))

        class Online:
            name = "eastmoney"

            def __init__(self) -> None:
                self.calls: list[str] = []

            async def fetch_suggest(self, query: str) -> list[Instrument]:
                self.calls.append(query)
                return parse_suggest_payload(body)

        return Online()

    @pytest.mark.parametrize("query", ["GME.US", "106.GME", "GME"])
    def test_search_persists_exact_us_and_survives_restart_offline(self, tmp_path: Path, query: str) -> None:
        db = tmp_path / "market.db"
        store = MarketStore(db)
        online = self._online_gme()
        first = asyncio.run(InstrumentResolver(store, cast(SearchProvider, online)).lookup(query, for_search=True))
        assert "106.GME" in {c.secid for c in first.candidates}
        persisted = store.get_instrument("106.GME")
        assert persisted is not None and persisted.symbol == "GME" and persisted.asset_type == "stock"
        # 模糊 / 相关候选不入库（真实夹具里的港股 08188、德国 GME 等）
        assert store.get_instrument("116.08188") is None and store.get_instrument("185.GME") is None
        assert len({i.secid for i in store.find_by_symbol("GME")}) == 1
        # 断开 suggest + 重开 SQLite + 重建 service：报价与历史入口离线解析到同一 secid
        reopened = MarketStore(db)
        offline = StubEastMoney(fail=True, quotes={"106.GME": _quote("106.GME")})
        svc = MarketDataService(
            reopened, eastmoney=cast(EastMoneyProvider, offline), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        resolved = asyncio.run(svc.resolve_one("106.GME"))
        assert isinstance(resolved, Instrument) and resolved.secid == "106.GME"
        assert asyncio.run(svc.resolve_one("GME")) == resolved  # 裸代码同样离线（种子外的回写项）
        outcome = asyncio.run(svc.get_quotes(["GME"]))
        assert [q["secid"] for q in outcome.quotes] == ["106.GME"] and outcome.unresolved == []
        history = _hist(svc, "GME")
        assert "Unknown symbol" not in str(history.get("error", ""))  # 已进入美股日K源（桩无数据）
        assert offline.suggest_calls == 0  # 全部离线，没有再打 suggest

    def test_legacy_search_candidates_are_not_persisted(self, tmp_path: Path) -> None:
        hk1 = Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock")
        hk2 = Instrument("116.80700", "80700", 116, "腾讯控股-R", "TXKGR", "stock")
        store = MarketStore(tmp_path / "legacy.db")
        stub = StubEastMoney(suggest_map={"腾讯控股": [hk1, hk2], "80700": [hk2, hk1]})
        svc = MarketDataService(
            store, eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        _search(svc, "腾讯控股")
        _search(svc, "80700")
        assert store.get_instrument("116.00700") is None and store.get_instrument("116.80700") is None

    def test_repeated_bare_code_search_keeps_candidates_without_requerying(self, tmp_path: Path) -> None:
        """复核4 P2-1：精确 US 回写后的重复裸代码搜索由进程内候选缓存补齐旧域候选，三次一致；旧域候选不落库。"""
        clock = [0.0]
        store = MarketStore(tmp_path / "repeat.db")
        online = self._online_gme()
        resolver = InstrumentResolver(store, cast(SearchProvider, online), clock=lambda: clock[0])
        lists = []
        for now in (0.0, 0.1, 0.2):
            clock[0] = now
            lists.append([c.secid for c in asyncio.run(resolver.lookup("GME", for_search=True)).candidates])
        assert lists == [["106.GME", "116.08188"]] * 3
        assert online.calls == ["GME"]  # 只有首次在线；之后命中缓存（含已确认空结果的语义）
        assert store.get_instrument("116.08188") is None and store.get_instrument("185.GME") is None
        clock[0] = 601.0  # TTL 过期 → 再次在线确认，列表不变
        assert [c.secid for c in asyncio.run(resolver.lookup("GME", for_search=True)).candidates] == ["106.GME", "116.08188"]
        assert online.calls == ["GME", "GME"]
        # 空结果同样被记住：非种子精确 US 没有旧域伴随项时，重复搜索不再询问
        hk_only = Instrument("105.ZM", "ZM", 105, "Zoom", None, "stock")
        online2 = StubEastMoney(suggest_map={"ZM": [hk_only]})
        store2 = MarketStore(tmp_path / "repeat2.db")
        resolver2 = InstrumentResolver(store2, cast(SearchProvider, online2))
        for _ in range(3):
            assert [c.secid for c in asyncio.run(resolver2.lookup("ZM", for_search=True)).candidates] == ["105.ZM"]
        assert online2.suggest_calls == 1

    @pytest.mark.parametrize("secid,symbol,name", [("100.HSI", "HSI", "恒生指数"), ("100.HSTECH", "HSTECH", "恒生科技指数")])
    def test_cached_legacy_index_search_stays_offline(self, tmp_path: Path, secid: str, symbol: str, name: str) -> None:
        """复核4 P2-2：已确认的旧域指数（非 US）本地精确搜索不发 suggest，也不混入旧域伴随项。"""
        index = Instrument(secid, symbol, 100, name, symbol, "index")
        store = MarketStore(tmp_path / "index.db")
        store.replace_instruments(DEFAULT_INDICES)
        companion = Instrument("116.02833", "02833", 116, "伴随港股", None, "stock")
        stub = StubEastMoney(suggest_map={symbol: [index, companion]})
        svc = MarketDataService(
            store, eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        assert [c["secid"] for c in _search(svc, symbol)["candidates"]] == [secid]
        assert [c["secid"] for c in _search(svc, symbol)["candidates"]] == [secid]
        assert stub.suggest_calls == 0
        resolved = asyncio.run(svc.resolve_one(symbol))
        assert isinstance(resolved, Instrument) and resolved.secid == secid and resolved.asset_type == "index"

    def test_exact_chinese_us_name_search_persists_and_resolves_offline_after_restart(self, tmp_path: Path) -> None:
        """复核4 P2-3：精确中文名命中已验证的未入种美股 → 回写；重复搜索列表不变；断网重开后按 secid 解析报价与日K。"""
        db = tmp_path / "name.db"
        store = MarketStore(db)
        online = self._online_gme()
        resolver = InstrumentResolver(store, cast(SearchProvider, online))
        first = [c.secid for c in asyncio.run(resolver.lookup("游戏驿站", for_search=True)).candidates]
        assert "106.GME" in first and len(first) > 1  # 全部候选与顺序原样展示
        persisted = store.get_instrument("106.GME")
        assert persisted is not None and persisted.symbol == "GME" and persisted.market == 106
        assert store.get_instrument("116.08188") is None and store.get_instrument("185.GME") is None  # 旧域 / 其他候选不回写
        assert [c.secid for c in asyncio.run(resolver.lookup("游戏驿站", for_search=True)).candidates] == first
        assert online.calls == ["游戏驿站"]  # 重复搜索：本地精确命中 + 进程内其余候选缓存
        # 断网 + 重开 SQLite + 重建 service：按已返回的精确 secid 查报价和日 K
        reopened = MarketStore(db)
        offline = StubEastMoney(fail=True, quotes={"106.GME": _quote("106.GME")})
        svc = MarketDataService(
            reopened, eastmoney=cast(EastMoneyProvider, offline), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        assert asyncio.run(svc.resolve_one("106.GME")) == persisted
        assert [q["secid"] for q in asyncio.run(svc.get_quotes(["106.GME"])).quotes] == ["106.GME"]
        assert "Unknown symbol" not in str(_hist(svc, "106.GME").get("error", ""))
        assert offline.suggest_calls == 0
        # 旧域精确中文名不回写（对照）
        legacy_store = MarketStore(tmp_path / "legacy-name.db")
        hk = Instrument("116.00700", "00700", 116, "腾讯控股", "TXKG", "stock")
        legacy_resolver = InstrumentResolver(legacy_store, cast(SearchProvider, StubEastMoney(suggest_map={"腾讯控股": [hk]})))
        assert [c.secid for c in asyncio.run(legacy_resolver.lookup("腾讯控股", for_search=True)).candidates] == ["116.00700"]
        assert legacy_store.get_instrument("116.00700") is None

    @staticmethod
    def _gme_fixture_rows() -> tuple[Instrument, Instrument, Instrument]:
        body = json.loads((FIXTURES / "eastmoney_us_suggest_gme.json").read_text(encoding="utf-8"))
        rows = parse_suggest_payload(body)
        gme = next(r for r in rows if r.secid == "106.GME")
        hk = next(r for r in rows if r.secid == "116.08188")
        nearby = next(r for r in rows if r.secid == "106.GMED")
        assert gme.name == "游戏驿站" and hk.market == 116 and nearby.market == 106
        return gme, hk, nearby

    def test_exact_name_search_keeps_upstream_order_across_cold_warm_and_restart(self, tmp_path: Path) -> None:
        """复核5 P2-1：精确名称不在首位、混合市场候选——冷库 / 暖库 / 重启后同一查询顺序一致（含 limit=1）。"""
        gme, hk, nearby = self._gme_fixture_rows()
        upstream = [hk, gme, nearby, hk]  # 港股伴随项在前 + 重复项
        db = tmp_path / "order.db"
        store = MarketStore(db)
        stub = StubEastMoney(suggest_map={"游戏驿站": upstream})
        svc = MarketDataService(
            store, eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        expected = ["116.08188", "106.GME", "106.GMED"]

        def secids(result: dict[str, object]) -> list[str]:
            return [c["secid"] for c in cast(list[dict[str, Any]], result["candidates"])]

        assert secids(_search(svc, "游戏驿站")) == expected  # 冷库：上游顺序去重，精确项落库、伴随项不落库
        assert store.get_instrument("106.GME") is not None and store.get_instrument("116.08188") is None
        assert secids(asyncio.run(svc.search_stocks("游戏驿站", limit=1))) == ["116.08188"]
        assert secids(_search(svc, "游戏驿站")) == expected  # 暖库：重复搜索不询问，顺序不变
        assert secids(asyncio.run(svc.search_stocks("游戏驿站", limit=1))) == ["116.08188"]
        assert stub.suggest_queries == ["游戏驿站"]
        # 暖库重组用的是当前本地记录（本地已更新的字段以本地为准），位置仍是上游位置
        store.upsert_instrument(replace(gme, pinyin="YXYZ"))
        warm = asyncio.run(svc.resolver.lookup("游戏驿站", for_search=True))
        assert [c.secid for c in warm.candidates] == expected and warm.candidates[1].pinyin == "YXYZ"
        assert stub.suggest_queries == ["游戏驿站"]
        # 重启：新 resolver（缓存为空）在同一 SQLite 上重建 service，在线后顺序与冷库一致
        restarted = MarketDataService(
            MarketStore(db), eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        assert secids(_search(restarted, "游戏驿站")) == expected
        assert stub.suggest_queries == ["游戏驿站", "游戏驿站"]
        # 重启后缓存为空且 suggest 故障：只返回本地精确项；恢复后重新取到伴随项（故障未被缓存为可信空）
        stub.fail = True
        offline = MarketDataService(
            MarketStore(db), eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        assert secids(_search(offline, "游戏驿站")) == ["106.GME"]
        stub.fail = False
        assert secids(_search(offline, "游戏驿站")) == expected
        assert stub.suggest_queries == ["游戏驿站", "游戏驿站", "游戏驿站", "游戏驿站"]
        assert store.get_instrument("116.08188") is None and store.get_instrument("106.GMED") is None

    def test_local_substring_name_hit_keeps_legacy_offline_semantics(self, tmp_path: Path) -> None:
        """复核5 P2-2：本地名称包含匹配（部分名称）只返回本地命中，不询问上游、不补候选；精确全等才补候选。"""
        gme, hk, nearby = self._gme_fixture_rows()
        store = MarketStore(tmp_path / "partial.db")
        store.upsert_instrument(gme)
        store.upsert_instrument(Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock"))
        stub = StubEastMoney(suggest_map={"游戏": [hk, nearby], "茅台": [hk], "游戏驿站": [hk, gme, nearby]})
        svc = MarketDataService(
            store, eastmoney=cast(EastMoneyProvider, stub), tencent=cast(TencentProvider, StubTencent()), list_provider=FailingList()
        )
        assert [c["secid"] for c in _search(svc, "游戏")["candidates"]] == ["106.GME"]  # 暖库部分名称：本地包含匹配
        assert [c["secid"] for c in _search(svc, "游戏")["candidates"]] == ["106.GME"]
        assert [c["secid"] for c in _search(svc, "茅台")["candidates"]] == ["1.600519"]  # 旧域部分名称语义不变
        assert stub.suggest_queries == []
        assert store.get_instrument("116.08188") is None and store.get_instrument("106.GMED") is None
        # 精确全等才进入补候选路径，并保持上游顺序
        assert [c["secid"] for c in _search(svc, "游戏驿站")["candidates"]] == ["116.08188", "106.GME", "106.GMED"]
        assert stub.suggest_queries == ["游戏驿站"]

    def test_search_candidate_cache_ttl_eviction_and_failure_recovery(self, tmp_path: Path) -> None:
        """候选缓存 TTL / 容量 / LRU / 只剩精确项 / 故障恢复（经 resolver 真实调用链，可控时钟）。"""
        entries: dict[str, list[Instrument]] = {}
        rows: dict[str, list[str]] = {}
        store = MarketStore(tmp_path / "lifecycle.db")
        for n, ticker in enumerate(("WAVEA", "WAVEB", "WAVEC"), start=1):
            old = Instrument(f"116.0900{n}", f"0900{n}", 116, f"Related {n}", None, "stock")
            us = Instrument(f"105.{ticker}", ticker, 105, f"Target {n}", None, "stock")
            rows[ticker] = [us.secid, old.secid]
            entries[ticker] = [old, us] if n < 3 else [us]
        stub = StubEastMoney(suggest_map=entries)
        clock = [100.0]
        resolver = InstrumentResolver(
            store, cast(SearchProvider, stub), clock=lambda: clock[0], negative_ttl=10, negative_max_keys=2
        )

        async def search(key: str) -> list[str]:
            return [c.secid for c in (await resolver.lookup(key, for_search=True)).candidates]

        assert asyncio.run(search("WAVEA")) == rows["WAVEA"]  # 冷库：精确 US 优先
        assert asyncio.run(search("WAVEB")) == rows["WAVEB"]
        assert asyncio.run(search("WAVEA")) == rows["WAVEA"]  # 保持 A 最近使用
        assert asyncio.run(search("WAVEC")) == rows["WAVEC"][:1]  # 只剩精确项也缓存
        assert asyncio.run(search("WAVEC")) == rows["WAVEC"][:1]
        assert asyncio.run(search("WAVEA")) == rows["WAVEA"]  # B 被淘汰后 A 仍在
        assert stub.suggest_queries == ["WAVEA", "WAVEB", "WAVEC"]
        assert len(resolver._search_extras) == 2
        assert asyncio.run(search("WAVEB")) == rows["WAVEB"]  # LRU 淘汰后重新在线取回
        assert stub.suggest_queries == ["WAVEA", "WAVEB", "WAVEC", "WAVEB"]
        stub.fail = True
        clock[0] += 9.999
        assert asyncio.run(search("WAVEA")) == rows["WAVEA"]  # 未到期：命中缓存，故障期间不询问
        assert stub.suggest_queries.count("WAVEA") == 1
        clock[0] = 110.0
        assert asyncio.run(search("WAVEA")) == rows["WAVEA"][:1]  # 到期且故障：只返回本地精确项
        assert stub.suggest_queries.count("WAVEA") == 2
        stub.fail = False
        assert asyncio.run(search("WAVEA")) == rows["WAVEA"]  # 故障未被缓存为可信空
        assert asyncio.run(search("WAVEA")) == rows["WAVEA"]
        assert stub.suggest_queries.count("WAVEA") == 3
        assert all(store.get_instrument(rows[t][-1]) is None for t in rows)  # 旧域伴随项不入库
