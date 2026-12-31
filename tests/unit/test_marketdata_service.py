"""MarketDataService 门面与 MCP 行情工具校验测试。

MCP 工具校验沿用 test_mcp_server_validation.py 的模式：直接调用注册
工具的 fn，校验失败的分支不得触达真实数据源（get_service 打桩）。

news#37 新增：美股种子冷启动、三入口共享 exact 过滤与回写、本地拼音碰撞在线补、
suggest 超时/负缓存、EntityMasterIndex 不锚定 US，以及经 FastMCP 工具验证
美股出参（currency=USD）。
"""

from __future__ import annotations

import asyncio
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
from src.marketdata.providers.eastmoney import EastMoneyProvider
from src.marketdata.providers.tencent import TencentProvider
from src.marketdata.service import (
    MarketDataService,
    reset_service_singleton,
    _us_provider_chain,
)
from src.marketdata.store import MarketStore
from src.marketdata.us_instruments import DEFAULT_US_INSTRUMENTS

import time
from datetime import datetime, timezone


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

    def test_suggest_timeout_keeps_ah_available_and_negative_cache(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "market.db")
        store.replace_instruments([Instrument("1.600519", "600519", 1, "贵州茅台", "GZMT", "stock")])
        stub = StubEastMoney(hang=1.0)
        svc = self._service(store, stub, StubTencent(quotes={"1.600519": _MO_Q}))
        svc.resolver.suggest_budget = 0.05
        t0 = time.monotonic()
        outcome = asyncio.run(svc.get_quotes(["GZMT"]))
        assert time.monotonic() - t0 < 0.8
        assert [q["secid"] for q in outcome.quotes] == ["1.600519"]  # 原 A/H 拼音能力保留
        assert stub.suggest_calls == 1
        # 失败的探测不进负缓存：再次调用仍会尝试在线
        asyncio.run(svc.get_quotes(["GZMT"]))
        assert stub.suggest_calls == 2
        # 成功空响应进负缓存：600s 内不再探测
        stub_ok = StubEastMoney(suggest_map={"GZMT": []})
        svc2 = self._service(store, stub_ok, StubTencent(quotes={"1.600519": _MO_Q}))
        asyncio.run(svc2.get_quotes(["GZMT"]))
        asyncio.run(svc2.get_quotes(["GZMT"]))
        assert stub_ok.suggest_calls == 1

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
