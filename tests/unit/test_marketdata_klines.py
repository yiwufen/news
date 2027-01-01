"""KlineService 测试：按需全量拉取、本地命中、增量合并、除权重拉、
多源 failover、降级契约、limit 截断；以及 news#37 美股历史路径（美东日期、
TTL 限频、收盘定稿、腾讯有界冷启动与主源补齐、精度容差合并与全覆盖替换）。"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from src.marketdata.klines import (
    FULL_HISTORY_LMT,
    KlineService,
    US_CLOSE_TOLERANCE,
    _covers,
    _finalized_through,
    _needs_backfill,
    _needs_rebuild,
    US_FINALIZE_POLL_WINDOW_SECONDS,
)
from src.marketdata.models import KlineBar, USHistoryState
from src.marketdata.providers.base import HistoryProvider, ProviderError
from src.marketdata.providers.eastmoney import parse_us_kline_payload
from src.marketdata.providers.tencent import parse_tencent_klines
from src.marketdata.quotes import MarketDataSettings, quote_ttl_seconds
from src.marketdata.store import MarketStore, us_history_state_key

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures" / "marketdata"
UTC = timezone.utc


def _bars(secid: str, dates: list[str], close_base: float = 100.0) -> list[KlineBar]:
    return [
        KlineBar(
            secid=secid,
            trade_date=d,
            open=close_base + i,
            high=close_base + i + 1,
            low=close_base + i - 1,
            close=close_base + i,
            volume=1000.0 + i,
            amount=100000.0 + i,
        )
        for i, d in enumerate(dates)
    ]


def _load_json(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _weekdays(start: date, end: date) -> list[str]:
    out: list[str] = []
    d = start
    while d <= end:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


class FakeHistory(HistoryProvider):
    """按 lmt 返回最近 N 根的 fake 日K源，统计调用。"""

    def __init__(self, all_bars: list[KlineBar]) -> None:
        self.name = "fake_history"
        self._all = sorted(all_bars, key=lambda b: b.trade_date)
        self.calls: list[int] = []  # 每次 fetch 的 lmt

    async def fetch_klines(
        self, secid: str, lmt: int, end: str = "20500101"
    ) -> list[KlineBar]:
        self.calls.append(lmt)
        bars = [b for b in self._all if b.secid == secid]
        return bars[-lmt:]


class FailingHistory(HistoryProvider):
    """恒定失败的 fake 日K源。"""

    def __init__(self, name: str = "failing") -> None:
        self.name = name
        self.calls = 0

    async def fetch_klines(
        self, secid: str, lmt: int, end: str = "20500101"
    ) -> list[KlineBar]:
        self.calls += 1
        raise ProviderError(self.name, "boom")


@pytest.fixture()
def store(tmp_path: Path) -> MarketStore:
    return MarketStore(tmp_path / "market.db")


_DATES = ["2026-09-14", "2026-09-15", "2026-09-16", "2026-09-17", "2026-09-18"]


def _freeze_time(monkeypatch: pytest.MonkeyPatch, today: str) -> None:
    """固定 klines 模块的“今天”与盘中判定，避免测试依赖真实时钟。"""
    monkeypatch.setattr("src.marketdata.klines._beijing_today", lambda: today)
    monkeypatch.setattr(
        "src.marketdata.klines._market_open_for", lambda secid: False
    )


class TestGetHistory:
    def test_first_call_fetches_full_and_persists(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _freeze_time(monkeypatch, "2026-09-18")
        provider = FakeHistory(_bars("1.600519", _DATES))
        svc = KlineService(store, [provider])
        result = asyncio.run(svc.get_history("1.600519"))
        assert result["count"] == 5
        assert result["first_date"] == "2026-09-14"
        assert result["adjust"] == "qfq"
        assert provider.calls == [6500]
        assert store.max_kline_date("1.600519") == "2026-09-18"

    def test_second_call_hits_local_cache(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _freeze_time(monkeypatch, "2026-09-18")
        provider = FakeHistory(_bars("1.600519", _DATES))
        svc = KlineService(store, [provider])
        asyncio.run(svc.get_history("1.600519"))
        # 本地已覆盖到 effective_end（今天），不再打上游
        result = asyncio.run(svc.get_history("1.600519"))
        assert result["count"] == 5
        assert provider.calls == [6500]

    def test_date_range_filter_and_limit(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _freeze_time(monkeypatch, "2026-09-18")
        provider = FakeHistory(_bars("1.600519", _DATES))
        svc = KlineService(store, [provider])
        asyncio.run(svc.get_history("1.600519"))
        result = asyncio.run(
            svc.get_history("1.600519", start="2026-09-16", limit=2)
        )
        bars = cast(list[dict[str, Any]], result["bars"])
        assert [b["date"] for b in bars] == [
            "2026-09-17",
            "2026-09-18",
        ]
        assert result["first_date"] == "2026-09-17"

    def test_incremental_merge_on_gap(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 本地先落 3 根；上游有 5 根（尾部多 2 根）→ 增量合并
        _freeze_time(monkeypatch, "2026-09-18")
        provider = FakeHistory(_bars("1.600519", _DATES))
        store.insert_klines(_bars("1.600519", _DATES[:3]))
        svc = KlineService(store, [provider])

        future = "2099-01-01"
        result = asyncio.run(svc.get_history("1.600519", end=future))
        assert result["count"] == 5
        # 增量路径：小 lmt 拉取而非 6500 全量
        assert provider.calls and provider.calls[0] < 100
        assert provider.calls[0] > 5

    def test_corporate_action_rebuilds_series(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 本地 3 根（close 100/101/102）；上游同日期价格整体偏移（模拟除权）
        _freeze_time(monkeypatch, "2026-09-18")
        corporate_action_bars = _bars("1.600519", _DATES, close_base=90.0)
        provider = FakeHistory(corporate_action_bars)
        store.insert_klines(_bars("1.600519", _DATES[:3]))
        svc = KlineService(store, [provider])

        future = "2099-01-01"
        asyncio.run(svc.get_history("1.600519", end=future))

        # 重叠日期 close 不一致 → 触发全量重拉并整段替换
        assert 6500 in provider.calls
        local = store.select_klines("1.600519")
        assert local[0].close == pytest.approx(90.0)  # 已是新序列

    def test_intraday_refresh_when_local_has_today(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """本地 max == 今天且盘中 → 仍刷新当日未收盘数据（不视为已覆盖）。"""
        monkeypatch.setattr(
            "src.marketdata.klines._beijing_today", lambda: "2026-09-18"
        )
        monkeypatch.setattr(
            "src.marketdata.klines._market_open_for", lambda secid: True
        )
        provider = FakeHistory(_bars("1.600519", _DATES))
        store.insert_klines(_bars("1.600519", _DATES))  # 本地已含“今天”
        svc = KlineService(store, [provider])
        asyncio.run(svc.get_history("1.600519"))
        # 盘中场景：即使本地已有今日K线也要刷新
        assert len(provider.calls) == 1

    def test_intraday_price_change_no_rebuild_storm(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """盘中最新一根 close 变化是正常现象：只覆盖更新，不触发全量重拉。

        修复前的行为：_needs_rebuild 把"今日 close 变了"误判为除权，
        盘中每次调用都退化为 增量+全量 双请求 + 整表重建。
        """
        monkeypatch.setattr(
            "src.marketdata.klines._beijing_today", lambda: "2026-09-18"
        )
        monkeypatch.setattr(
            "src.marketdata.klines._market_open_for", lambda secid: True
        )
        store.insert_klines(_bars("1.600519", _DATES))
        # 上游同序列，仅最新一根（今天）close 不同（盘中价格移动）
        moved = _bars("1.600519", _DATES)
        moved[-1] = replace(moved[-1], close=moved[-1].close + 5.0)
        provider = FakeHistory(moved)
        svc = KlineService(store, [provider])

        for _ in range(2):
            asyncio.run(svc.get_history("1.600519"))
        result = asyncio.run(svc.get_history("1.600519"))

        # 每次只有一次小 lmt 增量，绝不出现 6500 全量
        assert provider.calls == [30, 30, 30]
        assert 6500 not in provider.calls
        # 今日 close 已被覆盖为新值
        bars = cast(list[dict[str, Any]], result["bars"])
        assert bars[-1]["close"] == pytest.approx(109.0)

    def test_after_hours_no_refresh_when_local_has_today(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """收盘后本地已含今日K线 → 纯本地返回，不打上游。"""
        monkeypatch.setattr(
            "src.marketdata.klines._beijing_today", lambda: "2026-09-18"
        )
        monkeypatch.setattr(
            "src.marketdata.klines._market_open_for", lambda secid: False
        )
        provider = FakeHistory(_bars("1.600519", _DATES))
        store.insert_klines(_bars("1.600519", _DATES))
        svc = KlineService(store, [provider])
        result = asyncio.run(svc.get_history("1.600519"))
        assert result["count"] == 5
        assert provider.calls == []


class TestFailoverAndDegradation:
    def test_failover_to_backup(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _freeze_time(monkeypatch, "2026-09-18")
        primary = FailingHistory("p")
        backup = FakeHistory(_bars("1.600519", _DATES))
        svc = KlineService(store, [primary, backup])

        result = asyncio.run(svc.get_history("1.600519"))
        assert result["count"] == 5
        assert primary.calls == 2  # 首次 + 快速重试后切源
        assert backup.calls == [6500]  # 备源一次全量拉取成功

    def test_all_fail_no_local_returns_error(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _freeze_time(monkeypatch, "2026-09-18")
        svc = KlineService(
            store, [FailingHistory("p"), FailingHistory("b")]
        )
        result = asyncio.run(svc.get_history("1.600519"))
        assert isinstance(result, dict)
        error = cast(str, result["error"])
        assert "所有日K源不可用" in error
        assert "boom" in error

    def test_all_fail_local_data_returns_degraded(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """源全挂但本地有缓存：显式 degraded 返回，不静默冒充新数据。"""
        _freeze_time(monkeypatch, "2026-09-25")  # 本地到 09-18，有缺口
        store.insert_klines(_bars("1.600519", _DATES))
        svc = KlineService(
            store, [FailingHistory("p"), FailingHistory("b")]
        )
        result = asyncio.run(svc.get_history("1.600519"))
        assert result["count"] == 5
        assert result["degraded"] is True
        assert "degraded_note" in result

    def test_upstream_empty_returns_error(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """源正常但无该标的数据（如未知 secid）→ 结构化 error 而非源失败。"""
        _freeze_time(monkeypatch, "2026-09-18")
        provider = FakeHistory(_bars("0.000001", _DATES))  # 只有别的 secid
        svc = KlineService(store, [provider])
        result = asyncio.run(svc.get_history("1.600519"))
        assert isinstance(result, dict)
        assert "上游无" in cast(str, result["error"])

    def test_rebuild_skipped_when_full_fetch_short(
        self, store: MarketStore, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """除权重拉时备源序列短于本地（截断）→ 不替换、不混排，给 warning。"""
        _freeze_time(monkeypatch, "2026-09-25")
        local_dates = [f"2026-09-{d:02d}" for d in range(7, 15)]  # 8 根
        store.insert_klines(_bars("1.600519", local_dates))
        # 备源只有最近 5 根且整段偏移（除权）
        provider = FakeHistory(
            _bars("1.600519", local_dates[-5:], close_base=90.0)
        )
        svc = KlineService(store, [provider])

        result = asyncio.run(svc.get_history("1.600519"))
        assert result["warning"]
        assert result["count"] == 8  # 本地序列原样保留
        local = store.select_klines("1.600519")
        assert local[0].close == pytest.approx(100.0)


class TestNeedsRebuildLogic:
    def test_no_overlap_no_rebuild(self, store: MarketStore) -> None:
        """增量区间与本地无重叠（本地数据较新）时不得触发重建。"""
        store.insert_klines(_bars("1.600519", _DATES[:3]))
        new = _bars("1.600519", _DATES[3:])  # 无重叠日期
        assert _needs_rebuild(store, "1.600519", new) is False

    def test_overlap_price_change_triggers_rebuild(
        self, store: MarketStore
    ) -> None:
        store.insert_klines(_bars("1.600519", _DATES[:3]))
        shifted = _bars("1.600519", _DATES[:4], close_base=99.0)  # 重叠+偏移
        assert _needs_rebuild(store, "1.600519", shifted) is True

    def test_overlap_same_price_no_rebuild(self, store: MarketStore) -> None:
        store.insert_klines(_bars("1.600519", _DATES[:3]))
        same = _bars("1.600519", _DATES[:4])  # 重叠且价格一致
        assert _needs_rebuild(store, "1.600519", same) is False

    def test_mismatch_only_on_newest_bar_no_rebuild(
        self, store: MarketStore
    ) -> None:
        """仅本地最新一根不一致（盘中未收盘/收盘修正）→ upsert 覆盖即可。"""
        store.insert_klines(_bars("1.600519", _DATES[:3]))
        moved = _bars("1.600519", _DATES[:3])
        moved[-1] = replace(moved[-1], close=moved[-1].close + 5.0)
        assert _needs_rebuild(store, "1.600519", moved) is False


# ---------------------------------------------------------------------------
# news#37：US 历史路径
# ---------------------------------------------------------------------------

EM_NVDA = parse_us_kline_payload(_load_json("eastmoney_kline_us_nvda_closed.json"), "105.NVDA")
TX_NVDA = parse_tencent_klines(_load_json("tencent_kline_us_nvda_closed.json"), "105.NVDA", 30)
EM_SPY = parse_us_kline_payload(_load_json("eastmoney_kline_us_spy_closed.json"), "107.SPY")
TX_BRK = parse_tencent_klines(_load_json("tencent_kline_us_brk_b_closed.json"), "106.BRK_B", 30)
EM_BRK = parse_us_kline_payload(_load_json("eastmoney_kline_us_brk_b_closed.json"), "106.BRK_B")
EM_SPLIT = parse_us_kline_payload(_load_json("eastmoney_kline_us_nvda_split.json"), "105.NVDA")
TX_SPLIT = parse_tencent_klines(_load_json("tencent_kline_us_nvda_split.json"), "105.NVDA", 6)
_LAST = EM_NVDA[-1].trade_date  # 2026-12-30


def _z(y: int, m: int, d: int, h: int = 0, mi: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, tzinfo=UTC)


# 2026-12-30 21:10Z = 16:10 EST：收盘且已过 16:05 定稿点
_CLOSED = _z(2026, 12, 30, 21, 10)


class FakeUSHistory(HistoryProvider):
    """按请求 lmt 返回 series 尾部的 fake 源；``cap`` 模拟腾讯 800 根上界。"""

    def __init__(
        self,
        name: str,
        series: list[KlineBar] | None = None,
        *,
        cap: int | None = None,
        max_bars: int | None = None,
        fail: ProviderError | None = None,
        empty: bool = False,
        delay: float = 0.0,
    ) -> None:
        self.name = name
        self._series = sorted(series or [], key=lambda b: b.trade_date)
        self._cap = cap
        self.kline_max_bars = max_bars
        self.fail = fail
        self.empty = empty
        self.delay = delay
        self.calls: list[tuple[str, int]] = []

    async def fetch_klines(
        self, secid: str, lmt: int, end: str = "20500101"
    ) -> list[KlineBar]:
        self.calls.append((secid, lmt))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        if self.empty:
            return []
        bars = [b for b in self._series if b.secid == secid]
        n = min(lmt, self._cap) if self._cap else lmt
        return bars[-n:]


def _retry(name: str) -> ProviderError:
    return ProviderError(name, "timeout", retryable=True)


def _us_service(
    store: MarketStore,
    em: HistoryProvider,
    tx: HistoryProvider,
    now: datetime,
    settings: MarketDataSettings | None = None,
) -> tuple[KlineService, list[float]]:
    svc = KlineService(store, [], settings, us_providers=[em, tx])
    svc._now = lambda: now
    clock = [1000.0]
    svc._mono = lambda: clock[0]
    return svc, clock


def _hist(svc: KlineService, symbol: str, **kw: Any) -> dict[str, Any]:
    return cast(dict[str, Any], asyncio.run(svc.get_history(symbol, **kw)))


def _state(store: MarketStore, secid: str) -> USHistoryState:
    return store.get_us_history_state(secid)


class TestUsHistoryRealShapes:
    def test_primary_real_shape_cold_start(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        em, tx = FakeUSHistory("eastmoney", EM_NVDA, max_bars=6500), FakeUSHistory("tencent", TX_NVDA, cap=800, max_bars=800)
        # 2026-12-30 21:00Z = 16:00 EST，收盘后；用 limit=20 使请求被 30 根满足
        svc, clock = _us_service(store, em, tx, _CLOSED)
        result = _hist(svc, "105.NVDA", limit=20)
        assert result["count"] == 20 and result["last_date"] == _LAST and result["adjust"] == "qfq"
        assert result["bars"][-1]["close"] == EM_NVDA[-1].close and result["bars"][-1]["amount"] > 0
        assert "degraded" not in result and "warning" not in result
        assert set(result) == {"secid", "adjust", "count", "first_date", "last_date", "bars"}  # 无新顶层键
        assert em.calls == [("105.NVDA", FULL_HISTORY_LMT)] and tx.calls == []
        assert _state(store, "105.NVDA") == USHistoryState(limited=False, finalized_through=_LAST)
        assert store.max_kline_date("105.NVDA") == _LAST
        # 同日已定稿：不再拉取
        _hist(svc, "105.NVDA", limit=20)
        assert len(em.calls) == 1

    def test_backup_real_shape_marks_limited(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        em = FakeUSHistory("eastmoney", EM_NVDA, max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", TX_NVDA, cap=800, max_bars=800)
        svc, clock = _us_service(store, em, tx, _CLOSED)
        result = _hist(svc, "105.NVDA", limit=20)
        assert result["count"] == 20 and result["bars"][-1]["amount"] == 0.0  # 腾讯无成交额
        assert "degraded" not in result  # 请求区间已被满足
        assert _state(store, "105.NVDA") == USHistoryState(limited=True, finalized_through=_LAST)
        assert json.loads(cast(str, store.get_meta(us_history_state_key("105.NVDA")))) == {"limited": True, "finalized_through": _LAST}
        assert len(em.calls) == 2 and tx.calls == [("105.NVDA", FULL_HISTORY_LMT)]  # 主源重试 1 次后切备源

    def test_brk_b_primary_and_backup_agree(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        em, tx = FakeUSHistory("eastmoney", EM_BRK, max_bars=6500), FakeUSHistory("tencent", TX_BRK, cap=800, max_bars=800)
        svc, clock = _us_service(store, em, tx, _CLOSED)
        r1 = _hist(svc, "106.BRK_B", limit=5)
        assert r1["secid"] == "106.BRK_B" and r1["last_date"] == _LAST and r1["bars"][-1]["close"] == 591.36
        # 腾讯同日 OHLC 与东财一致（成交量级一致），跨源增量重叠在容差内 → 可信合并
        assert TX_BRK[-1].close == EM_BRK[-1].close and TX_BRK[-1].open == EM_BRK[-1].open

    def test_spy_etf_and_real_split_cross_check(self, tmp_path: Path) -> None:
        assert EM_SPY[-1].trade_date == _LAST and EM_SPY[-1].close == pytest.approx(729.61, abs=0.01)
        # 两源 qfq 在 1 拆 10 窗口内价格连续（无 10 倍跳变），确认均为前复权
        em_c = {b.trade_date: b.close for b in EM_SPLIT}
        tx_c = {b.trade_date: b.close for b in TX_SPLIT}
        assert tx_c["2024-06-07"] == 120.32 and tx_c["2024-06-10"] == 121.22
        assert 115 < em_c["2024-06-07"] < 125 and 115 < em_c["2024-06-10"] < 125
        assert max(tx_c.values()) / min(tx_c.values()) < 1.1
        # 两源报价格式精度差超过 USD 容差：东财本地 + 腾讯增量 → 判定需要重建，禁止盲拼
        store = MarketStore(tmp_path / "split.db")
        store.insert_klines(EM_SPLIT, us_state=USHistoryState(limited=False, finalized_through=None))
        assert _needs_rebuild(store, "105.NVDA", TX_SPLIT) is True
        assert _needs_rebuild(store, "105.NVDA", EM_SPLIT) is False
        # 容差内的小数差不触发重建
        nudged = [replace(b, close=b.close + 0.004) for b in EM_SPLIT]
        assert _needs_rebuild(store, "105.NVDA", nudged) is False
        nudged2 = [replace(b, close=b.close + 0.006) for b in EM_SPLIT]
        assert _needs_rebuild(store, "105.NVDA", nudged2) is True
        assert US_CLOSE_TOLERANCE == 0.005000001


class TestUsHistoryTime:
    def test_beijing_cross_day_uses_et_date_and_finalizes_after_close(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 11, 2), date(2026, 12, 30))
        series = _bars("105.NVDA", dates)
        em, tx = FakeUSHistory("eastmoney", series, max_bars=6500), FakeUSHistory("tencent", [], cap=800, max_bars=800)
        # 本地：到 12-29（周一）收盘已定稿
        store.insert_klines(_bars("105.NVDA", dates[:-1]), us_state=USHistoryState(False, "2026-12-29"))
        # 北京 2026-12-31 00:30 = 美东 12-30 11:30（盘中）：target 是 12-30，不是 12-31
        now = datetime(2026, 12, 31, 0, 30, tzinfo=timezone(timedelta(hours=8)))
        svc, clock = _us_service(store, em, tx, now)
        result = _hist(svc, "105.NVDA", limit=5)
        assert result["last_date"] == "2026-12-30" and em.calls[0][1] == 31  # int(1*1.6)+30
        assert _state(store, "105.NVDA").finalized_through == "2026-12-29"  # 盘中写入不定稿
        # 收盘后（北京 05:30 = 美东 16:30）跨 TTL 再来：定稿 12-30，之后同日不再拉
        clock = clock
        clock[0] += 601
        svc._now = lambda: datetime(2026, 12, 31, 5, 30, tzinfo=timezone(timedelta(hours=8)))
        _hist(svc, "105.NVDA", limit=5)
        assert _state(store, "105.NVDA").finalized_through == "2026-12-30"
        n = len(em.calls)
        clock[0] += 601
        _hist(svc, "105.NVDA", limit=5)
        assert len(em.calls) == n

    def test_pre_open_does_not_treat_today_as_gap(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 30))
        store.insert_klines(_bars("105.NVDA", [d for d in dates if d <= "2026-12-28"]), us_state=USHistoryState(False, "2026-12-28"))
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _z(2026, 12, 29, 14, 0))  # 周二 09:00 EST
        result = _hist(svc, "105.NVDA")
        assert em.calls == [] and result["last_date"] == "2026-12-28"

    def test_weekend_uses_friday_and_does_not_fetch(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 25))
        store.insert_klines(_bars("105.NVDA", dates), us_state=USHistoryState(False, "2026-12-25"))
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _z(2026, 12, 26, 15, 0))  # 周六
        result = _hist(svc, "105.NVDA")
        assert em.calls == [] and result["last_date"] == "2026-12-25" and result["count"] > 0

    def test_intraday_refresh_is_ttl_gated(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 30))
        store.insert_klines(_bars("105.NVDA", [d for d in dates if d <= "2026-12-29"]), us_state=USHistoryState(False, "2026-12-29"))
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _z(2026, 12, 30, 15, 0))  # 周二 10:00 EST 盘中
        r1 = _hist(svc, "105.NVDA")
        assert r1["last_date"] == "2026-12-30" and len(em.calls) == 1
        _hist(svc, "105.NVDA")
        assert len(em.calls) == 1  # 盘中 TTL 10s 内不重复拉
        clock[0] += 11
        _hist(svc, "105.NVDA")
        assert len(em.calls) == 2
        assert _state(store, "105.NVDA").finalized_through == "2026-12-29"

    def test_old_range_filter_no_fetch_and_limit(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 1, 1), date(2026, 12, 30))
        store.insert_klines(_bars("105.NVDA", dates), us_state=USHistoryState(False, "2026-12-30"))
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _CLOSED)
        result = _hist(svc, "105.NVDA", start="2026-03-02", end="2026-03-31", limit=5)
        assert em.calls == [] and result["count"] == 5
        assert result["first_date"] == "2026-03-25" and result["last_date"] == "2026-03-31"  # 最近的 5 根
        empty = _hist(svc, "105.NVDA", start="2027-01-05")
        assert empty["count"] == 0 and empty["first_date"] is None and em.calls == []

    def test_future_end_is_capped_to_today_et(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 30))
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates + ["2026-12-31"]), max_bars=6500)  # 上游多给“明天”
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _CLOSED)
        result = _hist(svc, "105.NVDA", end="2027-06-01")
        assert result["last_date"] == _LAST and store.max_kline_date("105.NVDA") == _LAST  # 超过 today_et 的行不持久化


class TestUsHistoryFailures:
    def test_double_failure_no_cache_is_structured_error(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        em = FakeUSHistory("eastmoney", EM_NVDA, max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", TX_NVDA, cap=800, max_bars=800, fail=ProviderError("tencent", "schema", retryable=False))
        svc, clock = _us_service(store, em, tx, _CLOSED)
        result = _hist(svc, "105.NVDA")
        assert "所有日K源不可用" in result["error"] and "bars" not in result
        assert len(em.calls) == 2 and len(tx.calls) == 1

    def test_failure_with_cache_degraded_and_ten_second_cache(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 29))
        store.insert_klines(_bars("105.NVDA", dates), us_state=USHistoryState(False, "2026-12-29"))
        em = FakeUSHistory("eastmoney", [], max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", [], max_bars=800, fail=_retry("tencent"))
        # 盘中（10:00 EST），盘中 TTL 调成 2s 以区分 TTL 与 10s 失败缓存
        svc, clock = _us_service(
            store, em, tx, _z(2026, 12, 30, 15, 0),
            MarketDataSettings(quote_ttl_open=2.0, quote_ttl_closed=600.0),
        )
        result = _hist(svc, "105.NVDA")
        assert result["degraded"] is True and "degraded_note" in result and result["last_date"] == "2026-12-29"
        n = len(em.calls) + len(tx.calls)
        clock[0] += 3  # TTL 已过，但 10 秒失败缓存仍命中：不盲拉，仍带 degraded
        again = _hist(svc, "105.NVDA")
        assert len(em.calls) + len(tx.calls) == n and again["degraded"] is True
        clock[0] += 8
        _hist(svc, "105.NVDA")
        assert len(em.calls) + len(tx.calls) > n

    def test_valid_empty_upstream_no_cache_is_error_not_degraded(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        em = FakeUSHistory("eastmoney", [], max_bars=6500, empty=True)
        tx = FakeUSHistory("tencent", [], max_bars=800, empty=True)
        svc, clock = _us_service(store, em, tx, _CLOSED)
        result = _hist(svc, "105.NVDA")
        assert result == {"error": "上游无 105.NVDA 的日K数据"}
        assert len(em.calls) == 1 and len(tx.calls) == 1  # 合法空继续后源


class TestUsHistoryMergeAndRebuild:
    def test_trusted_incremental_keeps_completed_rows(self, tmp_path: Path) -> None:
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 30))
        local = _bars("105.NVDA", dates[:-1])
        store = MarketStore(tmp_path / "m.db")
        # 本地最新一根（12-29）是盘中写入的未定稿值
        local[-1] = replace(local[-1], close=local[-1].close + 3.0)
        store.insert_klines(local, us_state=USHistoryState(False, "2026-12-28"))
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _CLOSED)
        result = _hist(svc, "105.NVDA")
        assert result["count"] == len(dates) and result["last_date"] == "2026-12-30"
        # 已完成重叠行原样保留；最新/新日期被覆写
        kept = store.select_klines("105.NVDA", "2026-12-01", "2026-12-28")
        assert [b.close for b in kept] == [b.close for b in local[:-1]]
        assert store.select_klines("105.NVDA", "2026-12-29", "2026-12-29")[0].close == local[-1].close - 3.0
        assert _state(store, "105.NVDA").finalized_through == "2026-12-30"

    def test_mismatch_triggers_full_refetch_and_replace_when_covering(self, tmp_path: Path) -> None:
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 30))
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines(_bars("105.NVDA", dates[:-1]), us_state=USHistoryState(False, "2026-12-29"))
        shifted = [replace(b, close=b.close + 2.0) for b in _bars("105.NVDA", dates)]
        em = FakeUSHistory("eastmoney", shifted, max_bars=6500)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _CLOSED)
        result = _hist(svc, "105.NVDA")
        assert [c[1] for c in em.calls] == [31, FULL_HISTORY_LMT]  # 增量 → 全量重拉
        assert result["count"] == len(dates) and "warning" not in result
        assert store.select_klines("105.NVDA", "2026-12-01", "2026-12-01")[0].close == shifted[0].close  # 整段替换

    def test_shorter_backup_cannot_destroy_local(self, tmp_path: Path) -> None:
        dates = _weekdays(date(2025, 1, 1), date(2026, 12, 29))  # ~520 根
        store = MarketStore(tmp_path / "m.db")
        local = _bars("105.NVDA", dates)
        store.insert_klines(local, us_state=USHistoryState(False, "2026-12-29"))
        em = FakeUSHistory("eastmoney", [], max_bars=6500, fail=_retry("eastmoney"))
        shifted = [replace(b, close=b.close + 2.0) for b in _bars("105.NVDA", dates)]
        tx = FakeUSHistory("tencent", shifted, cap=300, max_bars=800)  # 备源只有 300 根 < 本地
        svc, clock = _us_service(store, em, tx, _CLOSED)
        result = _hist(svc, "105.NVDA")
        assert "warning" in result and result["last_date"] == "2026-12-29"
        assert store.select_klines("105.NVDA", "2025-01-01", "2025-01-01")[0].close == local[0].close  # 原表不动
        assert _state(store, "105.NVDA").finalized_through == "2026-12-29"  # 不推进
        # 增量(31) → 全量重拉：东财失败两次后腾讯再给一次有界序列
        assert [c[1] for c in tx.calls] == [31, FULL_HISTORY_LMT]

    def test_single_local_bar_replaced_only_if_covering(self, tmp_path: Path) -> None:
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 30))
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines(_bars("105.NVDA", ["2026-12-29"]), us_state=USHistoryState(True, None))
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _CLOSED)
        result = _hist(svc, "105.NVDA")
        assert result["count"] == len(dates) and store.count_klines("105.NVDA") == len(dates)
        assert _state(store, "105.NVDA").limited is False

    def test_covers_requires_every_local_date(self) -> None:
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 30))
        full = _bars("105.NVDA", dates)
        assert _covers(full, set(dates), dates[0], dates[-1]) is True
        assert _covers(full[:-1], set(dates), dates[0], dates[-1]) is False  # 结束日不够
        assert _covers(full[1:], set(dates), dates[0], dates[-1]) is False  # 起始日不够
        same_count = full[:-1] + [_bars("105.NVDA", ["2026-12-31"])[0]]  # 根数相同但缺 12-30
        assert _covers(same_count, set(dates), dates[0], dates[-1]) is False

    def test_concurrent_same_secid_single_fetch(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        em = FakeUSHistory("eastmoney", EM_NVDA, max_bars=6500, delay=0.05)
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _CLOSED)

        async def run() -> list[dict[str, object]]:
            return await asyncio.gather(*(svc.get_history("105.NVDA") for _ in range(4)))

        results = asyncio.run(run())
        assert all(r["count"] == 30 for r in results) and len(em.calls) == 1
        assert store.count_klines("105.NVDA") == 30

    def test_state_and_bars_commit_atomically(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        with store._conn() as conn:
            conn.execute(
                "CREATE TRIGGER reject_meta BEFORE INSERT ON meta WHEN NEW.key LIKE 'history_us:%' "
                "BEGIN SELECT RAISE(ABORT, 'meta rejected'); END"
            )
        with pytest.raises(Exception, match="meta rejected"):
            store.insert_klines(EM_NVDA, us_state=USHistoryState(False, _LAST))
        assert store.count_klines("105.NVDA") == 0  # bars 随元数据一起回滚
        assert store.get_us_history_state("105.NVDA") == USHistoryState(True, None)  # 保守默认
        with store._conn() as conn:
            conn.execute("DROP TRIGGER reject_meta")
        store.set_meta(us_history_state_key("105.NVDA"), "{not json")
        assert store.get_us_history_state("105.NVDA") == USHistoryState(True, None)  # 坏 JSON 容错

    def test_finalized_through_only_moves_forward(self) -> None:
        now = _CLOSED
        assert _finalized_through("2026-12-30", None, now, "2026-12-30") == "2026-12-30"
        assert _finalized_through("2026-12-30", USHistoryState(True, "2026-12-29"), now, "2026-12-30") == "2026-12-30"
        assert _finalized_through("2026-12-29", USHistoryState(True, "2026-12-30"), now, "2026-12-30") == "2026-12-30"
        assert _finalized_through("2026-12-30", None, _z(2026, 12, 30, 15, 0), "2026-12-30") is None  # 盘中
        assert _finalized_through(["2026-12-30", "2026-12-31"], None, now, "2026-12-30") == "2026-12-30"  # 不超过 target
        assert _finalized_through("2026-12-31", None, now, "2026-12-30") is None  # 未写入 target 本身：保守不推进
        assert _needs_backfill(None, None, 500, "2026-01-01", 300) is True
        assert _needs_backfill(None, None, 500, "2026-01-01", 800) is False
        assert _needs_backfill("2025-01-01", None, 500, "2026-01-01", 300) is True
        assert _needs_backfill(None, "2025-06-01", 500, "2026-01-01", 0) is True
        assert _needs_backfill("2026-06-01", "2026-12-01", 500, "2026-01-01", 100) is False


class TestUsHistoryLimitedBackfill:
    def _long(self) -> list[str]:
        return _weekdays(date(2025, 1, 1), date(2026, 12, 30))

    def test_cold_backup_satisfied_request_is_clean(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = self._long()
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", _bars("105.NVDA", dates), cap=800, max_bars=800)
        svc, clock = _us_service(store, em, tx, _CLOSED)
        result = _hist(svc, "105.NVDA")  # limit 500 < 800 可用
        assert result["count"] == 500 and "degraded" not in result and "warning" not in result
        assert _state(store, "105.NVDA").limited is True

    def test_earlier_range_backfill_attempt_and_degraded_warning(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = self._long()
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", _bars("105.NVDA", dates), cap=800, max_bars=800)
        svc, clock = _us_service(store, em, tx, _CLOSED)
        result = _hist(svc, "105.NVDA", start="2024-06-01")
        assert result["degraded"] is True and result["degraded_note"] and "warning" in result
        assert result["first_date"] > "2024-06-01" and result["count"] > 0  # 返回交集
        # 主源补齐只走能给全量的源：腾讯未被要求补齐
        assert all(secid == "105.NVDA" for secid, _ in tx.calls)
        assert [l for _, l in em.calls].count(FULL_HISTORY_LMT) >= 2  # 冷启动 + 一次补齐
        # 补齐按收盘 TTL：再次请求不立刻再打主源
        n = len(em.calls)
        _hist(svc, "105.NVDA", start="2024-06-01")
        assert len(em.calls) == n
        assert _state(store, "105.NVDA").limited is True

    def test_empty_intersection_is_coverage_error_not_zero(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = self._long()
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", _bars("105.NVDA", dates), cap=800, max_bars=800)
        svc, clock = _us_service(store, em, tx, _CLOSED)
        _hist(svc, "105.NVDA")
        result = _hist(svc, "105.NVDA", start="2020-01-01", end="2020-12-31")
        assert "error" in result and "count" not in result and "有限序列" in result["error"]

    def test_main_recovery_backfills_and_clears_limited(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = self._long()
        em = FakeUSHistory("eastmoney", _bars("105.NVDA", dates), max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", _bars("105.NVDA", dates), cap=800, max_bars=800)
        svc, clock = _us_service(store, em, tx, _CLOSED)
        r1 = _hist(svc, "105.NVDA", start="2024-06-01")
        assert r1["degraded"] is True
        em.fail = None  # 主源恢复
        clock[0] += 601  # 补齐 TTL 到期
        r2 = _hist(svc, "105.NVDA", start="2024-06-01")
        assert "degraded" not in r2 and "warning" not in r2
        assert len(dates) > 500
        assert r2["count"] == 500 and r2["first_date"] == dates[-500]  # 返回值按 limit 截尾
        assert _state(store, "105.NVDA").limited is False
        assert json.loads(cast(str, store.get_meta(us_history_state_key("105.NVDA"))))["limited"] is False
        assert store.kline_date_bounds("105.NVDA") == ("2025-01-01", _LAST, len(dates))  # 全史已补齐落库
        r_all = _hist(svc, "105.NVDA", start="2025-01-01", end="2025-03-31")
        assert r_all["first_date"] == "2025-01-01"

    def test_legacy_ah_path_untouched(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        store = MarketStore(tmp_path / "m.db")
        provider = FakeHistory(_bars("1.600519", _DATES))
        svc = KlineService(store, [provider])
        _freeze_time(monkeypatch, "2026-09-18")
        result = _hist(svc, "1.600519")
        assert result["count"] == 5 and provider.calls == [6500]
        assert store.get_us_history_state("1.600519") == USHistoryState(True, None)  # 旧域不写 US 元数据


# ---------------------------------------------------------------------------
# news#37 阶段 2（盲审 P1-2 / P1-3 / P1-4 / P2-2 回归）
# ---------------------------------------------------------------------------


class ScriptedHistory(HistoryProvider):
    """按调用脚本依次返回的 fake 源：``None`` 表示明确失败，列表表示返回该序列。"""

    def __init__(self, name: str, *responses: list[KlineBar] | None, cap: int | None = None) -> None:
        self.name = name
        self._script = list(responses)
        self._cap = cap
        self.kline_max_bars = 800 if cap else 6500
        self.calls: list[int] = []

    async def fetch_klines(self, secid: str, lmt: int, end: str = "20500101") -> list[KlineBar]:
        self.calls.append(lmt)
        response = self._script.pop(0) if self._script else []
        if response is None:
            raise ProviderError(self.name, "fixture unavailable", retryable=False)
        if self._cap:
            response = response[-self._cap:]
        return list(response)


def _bar(day: str, close: float) -> KlineBar:
    return KlineBar("105.NVDA", day, close, close, close, close, 1.0, 1.0)


_D24, _D28, _D29, _D30 = "2026-12-24", "2026-12-28", "2026-12-29", "2026-12-30"
_AFTER_CLOSE_1606 = _z(2026, 12, 30, 21, 6)  # 16:06 EST：定稿点已过


class TestFinalizeOnlyFromWrittenBars:
    def test_early_backfill_missing_target_bar_keeps_pending_then_recovers(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines(
            [_bar(_D28, 100), _bar(_D29, 100), _bar(_D30, 101)],  # 30 日为盘中未定稿 bar
            us_state=USHistoryState(False, _D28),
        )
        em = ScriptedHistory(
            "eastmoney",
            [_bar(_D24, 99), _bar(_D28, 100), _bar(_D29, 100)],  # 补了早期缺口，缺 30 日
            [_bar(_D24, 99), _bar(_D28, 100), _bar(_D29, 100), _bar(_D30, 102)],  # 收盘版
        )
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _AFTER_CLOSE_1606)
        # 第一步：缺口补上，旧 30 日 bar 原值保留，定稿不推进（本地盘中 bar 不是收盘证据）
        r1 = _hist(svc, "105.NVDA")
        assert [b["date"] for b in r1["bars"]] == [_D24, _D28, _D29, _D30]
        assert r1["bars"][-1]["close"] == 101 and "degraded" not in r1
        assert store.get_us_history_state("105.NVDA").finalized_through == _D28
        # 第二步：TTL 到期后再拉 → 收盘版落库并定稿
        clock[0] += 11
        r2 = _hist(svc, "105.NVDA")
        assert r2["bars"][-1]["close"] == 102
        assert store.get_us_history_state("105.NVDA").finalized_through == _D30
        # 第三步：已定稿且无缺口 → 同日不再拉
        n = len(em.calls)
        clock[0] += 601
        _hist(svc, "105.NVDA")
        assert len(em.calls) == n

    def test_real_monotonic_clock_1559_to_1605_refreshes_for_finalize(self, tmp_path: Path) -> None:
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 29))
        store = MarketStore(tmp_path / "m.db")
        local = _bars("105.NVDA", dates)
        store.insert_klines(local, us_state=USHistoryState(False, _D29))
        tail = local[-3:]  # 与本地重叠的已完成 bar，供增量校验
        em = ScriptedHistory("eastmoney", tail + [_bar(_D30, 101)], tail + [_bar(_D30, 102)], [])
        instant = [_z(2026, 12, 30, 20, 59)]  # 15:59 EST 盘中
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), instant[0])
        svc._now = lambda: instant[0]
        r1 = _hist(svc, "105.NVDA")
        assert r1["bars"][-1]["close"] == 101 and store.get_us_history_state("105.NVDA").finalized_through == _D29
        # 真实单调时钟推进 360s 到 16:05：定稿窗口内按盘中 TTL，立即刷新而不是等满收盘 TTL(600s)
        instant[0], clock[0] = _z(2026, 12, 30, 21, 5), clock[0] + 360
        r2 = _hist(svc, "105.NVDA")
        assert r2["bars"][-1]["close"] == 102 and em.calls == [31, 30]  # 第二次无日期缺口 → 下限 30
        assert store.get_us_history_state("105.NVDA").finalized_through == _D30
        _hist(svc, "105.NVDA")
        assert len(em.calls) == 2  # 定稿后不再拉

    def test_finalize_window_boundary_falls_back_to_closed_ttl(self, tmp_path: Path) -> None:
        dates = _weekdays(date(2026, 12, 1), date(2026, 12, 29))
        store = MarketStore(tmp_path / "m.db")
        local = _bars("105.NVDA", dates)
        store.insert_klines(local, us_state=USHistoryState(False, _D29))
        tail = local[-3:]
        em = ScriptedHistory("eastmoney", tail + [_bar(_D30, 101)], tail + [_bar(_D30, 102)])
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _z(2026, 12, 30, 20, 59))
        _hist(svc, "105.NVDA")
        # 距 16:05 已超过 5 分钟定稿窗口：回落到收盘 TTL(600s)，360s 内不重复拉
        late = _z(2026, 12, 30, 21, 5) + timedelta(seconds=US_FINALIZE_POLL_WINDOW_SECONDS + 1)
        svc._now = lambda: late
        clock[0] += 361
        _hist(svc, "105.NVDA")
        assert len(em.calls) == 1
        assert store.get_us_history_state("105.NVDA").finalized_through == _D29  # 仍待定稿
        clock[0] += 240  # 收盘 TTL 到期 → 恢复刷新
        _hist(svc, "105.NVDA")
        assert len(em.calls) == 2 and store.get_us_history_state("105.NVDA").finalized_through == _D30

    def test_time_helper_finalize_threshold(self) -> None:
        from src.marketdata.market_time import us_kline_finalize_instant, us_kline_finalized

        assert us_kline_finalized(datetime(2026, 12, 30, 21, 4, 59, tzinfo=UTC), _D30) is False
        assert us_kline_finalized(datetime(2026, 12, 30, 21, 5, 0, tzinfo=UTC), _D30) is True
        assert us_kline_finalized(_CLOSED, _D29) is True  # 更早的交易日恒为已定稿
        # 定稿时刻的 UTC 换算：冬季 EST 为 21:05Z，夏季 EDT 为 20:05Z（ZoneInfo 与回退分支同值）
        assert us_kline_finalize_instant(_D30) == datetime(2026, 12, 30, 21, 5, tzinfo=UTC)
        assert us_kline_finalize_instant("2026-07-01") == datetime(2026, 7, 1, 20, 5, tzinfo=UTC)


class TestFinalizePollWindow:
    """盲审复核 P2-1：当日 bar 尚缺时，定稿轮询窗口从 ET 16:00 收盘起算而非 16:05。"""

    def test_missing_target_bar_polled_from_close_and_finalizes_at_1605(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines([_bar(_D28, 100), _bar(_D29, 100)], us_state=USHistoryState(False, _D29))
        tail = [_bar(_D28, 100), _bar(_D29, 100)]
        em = ScriptedHistory("eastmoney", tail, tail + [_bar(_D30, 102)], [])
        instant = [_z(2026, 12, 30, 21, 4)]  # 16:04 EST：上游还只有 29 日
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), instant[0])
        svc._now = lambda: instant[0]
        r1 = _hist(svc, "105.NVDA")
        assert r1["last_date"] == _D29 and em.calls == [31]
        # 实际经过 60s 到 16:05：当日 bar 首次可得，按盘中 TTL 立即刷新并定稿
        instant[0], clock[0] = _z(2026, 12, 30, 21, 5), clock[0] + 60
        r2 = _hist(svc, "105.NVDA")
        assert r2["last_date"] == _D30 and r2["bars"][-1]["close"] == 102 and em.calls == [31, 31]
        assert store.get_us_history_state("105.NVDA").finalized_through == _D30
        instant[0], clock[0] = _z(2026, 12, 30, 21, 14), clock[0] + 540
        _hist(svc, "105.NVDA")
        assert len(em.calls) == 2  # 已定稿：不再拉

    def test_lead_window_refreshes_by_open_ttl_before_threshold_only(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines([_bar(_D28, 100), _bar(_D29, 100)], us_state=USHistoryState(False, _D29))
        tail = [_bar(_D28, 100), _bar(_D29, 100)]
        em = ScriptedHistory("eastmoney", tail, tail + [_bar(_D30, 102)], tail + [_bar(_D30, 102)])
        instant = [_z(2026, 12, 30, 21, 2)]  # 16:02 EST：收盘后、定稿点前
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), instant[0])
        svc._now = lambda: instant[0]
        _hist(svc, "105.NVDA")
        instant[0], clock[0] = _z(2026, 12, 30, 21, 2) + timedelta(seconds=11), clock[0] + 11
        _hist(svc, "105.NVDA")
        assert em.calls == [31, 31]  # 窗口内按盘中 TTL(10s) 刷新，而不是等收盘 TTL(600s)
        assert store.get_us_history_state("105.NVDA").finalized_through == _D29  # 定稿点前写入的 30 日 bar 仍待定稿
        # 到 16:05 定稿点：再次按盘中 TTL 刷新 → 收盘版定稿
        instant[0], clock[0] = _z(2026, 12, 30, 21, 5), clock[0] + 179
        r3 = _hist(svc, "105.NVDA")
        assert r3["bars"][-1]["close"] == 102 and em.calls == [31, 31, 30]
        assert store.get_us_history_state("105.NVDA").finalized_through == _D30
        # 窗口外（16:11 起，当日 bar 仍缺）：回落收盘 TTL
        store2 = MarketStore(tmp_path / "late.db")
        store2.insert_klines([_bar(_D28, 100), _bar(_D29, 100)], us_state=USHistoryState(False, _D29))
        em2 = ScriptedHistory("eastmoney", tail, tail)
        late = [_z(2026, 12, 30, 21, 11)]
        svc2, clock2 = _us_service(store2, em2, FakeUSHistory("tencent", [], max_bars=800), late[0])
        svc2._now = lambda: late[0]
        _hist(svc2, "105.NVDA")
        late[0], clock2[0] = _z(2026, 12, 30, 21, 11) + timedelta(seconds=11), clock2[0] + 11
        _hist(svc2, "105.NVDA")
        assert em2.calls == [31]


class TestBackfillFailureIsolation:
    """盲审复核 P2-2：旧区间回填失败只按补齐 TTL 管理，不阻断可成功的近期定稿刷新。"""

    def test_old_range_failure_does_not_block_recent_finalize_refresh(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines(
            [_bar(_D28, 125), _bar(_D29, 126), _bar(_D30, 129)],  # 腾讯有界缓存，30 日暂定收盘价
            us_state=USHistoryState(True, _D29),
        )
        em = ScriptedHistory(
            "eastmoney", None, [_bar(_D28, 125), _bar(_D29, 126), _bar(_D30, 131)],
            [_bar(_D28, 125), _bar(_D29, 126), _bar(_D30, 131)],
        )
        svc, clock = _us_service(store, em, FakeUSHistory("tencent", [], max_bars=800), _AFTER_CLOSE_1606)
        old = dict(start="2020-01-01", end="2020-01-10")
        r1 = _hist(svc, "105.NVDA", **old)
        assert "error" in r1 and em.calls == [6500]  # 旧区间全量回填失败 → 结构化 error
        clock[0] += 1  # 1 秒后：失败窗口内，但近期定稿刷新不受旧区间失败影响
        r2 = _hist(svc, "105.NVDA", start=_D30)
        assert r2["bars"][-1]["close"] == 131 and "degraded" not in r2 and em.calls == [6500, 30]
        assert store.get_us_history_state("105.NVDA").finalized_through == _D30
        clock[0] += 10
        _hist(svc, "105.NVDA", start=_D30)
        assert len(em.calls) == 2  # 已定稿不再拉
        # 旧区间重复查询：补齐 TTL 内不再全量拉，仍带备源有界序列的降级说明
        r3 = _hist(svc, "105.NVDA")
        assert r3["degraded"] is True and "备源有限序列" in r3["warning"] and len(em.calls) == 2
        assert "error" in _hist(svc, "105.NVDA", **old)
        # 补齐 TTL 到期后重试补齐：成功 → 有界标记与降级解除
        clock[0] += 600
        r4 = _hist(svc, "105.NVDA", start="2020-01-01")
        assert "degraded" not in r4 and r4["last_date"] == _D30 and em.calls == [6500, 30, 6500]
        assert store.get_us_history_state("105.NVDA") == USHistoryState(False, _D30)
        # 近期刷新自身失败仍按其失败窗口回放（与补齐状态互不干扰）
        assert svc._us_backfill_failure == {}  # type: ignore[attr-defined]


class TestRebuildSkippedDegraded:
    def test_coverage_shortfall_marks_degraded_and_persists_until_recovered(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        local = [_bar(_D24, 100), _bar(_D28, 100), _bar(_D29, 100)]
        store.insert_klines(local, us_state=USHistoryState(False, _D29))
        em = ScriptedHistory("eastmoney", None, None, local + [_bar(_D30, 103)])
        snap = [_bar(_D28, 50), _bar(_D29, 50), _bar(_D30, 51)]  # 复权价差超阈值 → 必须重建
        tx = ScriptedHistory("tencent", snap, snap, cap=300)
        svc, clock = _us_service(store, em, tx, _AFTER_CLOSE_1606)
        r1 = _hist(svc, "105.NVDA")
        assert r1["degraded"] is True and "degraded_note" in r1
        assert "备源覆盖不足" in r1["warning"] and r1["last_date"] == _D29
        assert [b.close for b in store.select_klines("105.NVDA", _D24, _D29)] == [100, 100, 100]  # 原表不动
        assert store.get_us_history_state("105.NVDA").finalized_through == _D29  # 不推进
        # 重复查询（失败窗口 / TTL 命中）：降级标记持续可见，不重复盲拉
        n = len(em.calls) + len(tx.calls)
        r2 = _hist(svc, "105.NVDA")
        assert r2["degraded"] is True and "degraded_note" in r2 and r2["warning"] == r1["warning"]
        assert len(em.calls) + len(tx.calls) == n
        # 主源恢复且 TTL 到期：全量重建覆盖 → 降级解除
        clock[0] += 601
        r3 = _hist(svc, "105.NVDA")
        assert "degraded" not in r3 and "warning" not in r3 and r3["last_date"] == _D30
        assert store.select_klines("105.NVDA", _D28, _D28)[0].close == 100
        assert store.get_us_history_state("105.NVDA").finalized_through == _D30

    def test_refetch_failure_warning_is_specific(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines([_bar(_D28, 100), _bar(_D29, 100)], us_state=USHistoryState(False, _D29))
        em = ScriptedHistory("eastmoney", None, None)
        tx = ScriptedHistory("tencent", [_bar(_D29, 50), _bar(_D30, 51)], None)
        svc, _ = _us_service(store, em, tx, _AFTER_CLOSE_1606)
        r = _hist(svc, "105.NVDA")
        assert r["degraded"] is True and "全量重拉失败" in r["warning"]

    def test_recovered_source_empty_packet_clears_failure_but_not_write_rejection(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines([_bar(_D28, 100), _bar(_D29, 100)], us_state=USHistoryState(False, _D29))
        # 拉取失败 → 源恢复且正常空：降级解除，TTL 命中也保持干净
        em = ScriptedHistory("eastmoney", None, None)
        tx = ScriptedHistory("tencent", None, [])
        svc, clock = _us_service(store, em, tx, _AFTER_CLOSE_1606)
        assert _hist(svc, "105.NVDA")["degraded"] is True
        clock[0] += 5  # 定稿轮询窗口内按盘中 TTL(10s)：仍是 TTL 命中
        assert _hist(svc, "105.NVDA")["degraded"] is True  # TTL 命中：失败状态持续可见
        clock[0] += 600
        assert "degraded" not in _hist(svc, "105.NVDA")
        assert "degraded" not in _hist(svc, "105.NVDA")
        # 复权保护拒绝重建 → 源恢复但正常空（没有成功写入）：降级与 warning 持续
        snap = [_bar(_D28, 50), _bar(_D29, 50), _bar(_D30, 51)]
        tx2 = ScriptedHistory("tencent", snap, [], cap=300)
        svc2, clock2 = _us_service(store, ScriptedHistory("eastmoney", None, None), tx2, _AFTER_CLOSE_1606)
        r1 = _hist(svc2, "105.NVDA")
        assert r1["degraded"] is True and "备源覆盖不足" in r1["warning"]
        clock2[0] += 601
        r2 = _hist(svc2, "105.NVDA")
        assert r2["degraded"] is True and r2["warning"] == r1["warning"] and tx2.calls[-1] == 31  # 增量拉取确实发生


class TestDoubleFailureNoIntersection:
    def test_not_limited_empty_intersection_is_structured_error(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines([_bar(_D28, 100), _bar(_D29, 100)], us_state=USHistoryState(False, _D29))
        em, tx = ScriptedHistory("eastmoney", None, None), ScriptedHistory("tencent", None, None)
        svc, _ = _us_service(store, em, tx, _AFTER_CLOSE_1606)
        result = _hist(svc, "105.NVDA", start=_D30)
        assert "count" not in result and "bars" not in result
        assert "日K源当前不可用" in result["error"] and "本地无缓存" in result["error"]
        assert "备源有限序列" not in result["error"]  # 文案不混淆：这不是有界序列
        # 有交集的请求仍返回缓存并带 degraded
        r2 = _hist(svc, "105.NVDA")
        assert r2["degraded"] is True and r2["count"] == 2 and r2["last_date"] == _D29

    def test_limited_empty_intersection_keeps_specific_message(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        store.insert_klines([_bar(_D28, 100), _bar(_D29, 100)], us_state=USHistoryState(True, _D29))
        em, tx = ScriptedHistory("eastmoney", None), ScriptedHistory("tencent", None)
        svc, _ = _us_service(store, em, tx, _AFTER_CLOSE_1606)
        result = _hist(svc, "105.NVDA", start=_D30)
        assert "备源有限序列" in result["error"]


class TestColdFailureWindow:
    def test_consecutive_cold_queries_share_failure_window_then_recover(self, tmp_path: Path) -> None:
        store = MarketStore(tmp_path / "m.db")
        dates = _weekdays(date(2026, 11, 2), date(2026, 12, 30))
        em = ScriptedHistory("eastmoney", None, _bars("105.NVDA", dates))
        tx = ScriptedHistory("tencent", None, [])
        svc, clock = _us_service(store, em, tx, _CLOSED)
        r1 = _hist(svc, "105.NVDA")
        r2 = _hist(svc, "105.NVDA")  # 同一单调时刻：旧实现两源各再收一次 lmt=6500
        assert "error" in r1 and "error" in r2 and "所有日K源不可用" in r2["error"]
        assert em.calls == [6500] and tx.calls == [6500]
        clock[0] += 11  # 失败窗口过期 → 恢复探测
        r3 = _hist(svc, "105.NVDA")
        assert r3["count"] > 0 and r3["last_date"] == _D30
        assert em.calls == [6500, 6500] and tx.calls == [6500]


class TestRealIntradayPacket:
    def test_real_intraday_tencent_kline_cold_start_keeps_today_unfinalized(self, tmp_path: Path) -> None:
        """阶段 2 补采的真实盘中日K（2026-12-31 11:12 EST）：当日 bar 落库但不定稿。"""
        intraday = parse_tencent_klines(_load_json("tencent_kline_us_nvda_open.json"), "105.NVDA", 5)
        assert intraday[-1].trade_date == "2026-12-31" and intraday[-1].close == 134.95
        now = datetime(2026, 12, 31, 16, 12, tzinfo=UTC)  # 11:12 EST 盘中
        em = FakeUSHistory("eastmoney", [], max_bars=6500, fail=_retry("eastmoney"))
        tx = FakeUSHistory("tencent", intraday, cap=800, max_bars=800)
        store = MarketStore(tmp_path / "m.db")
        svc, clock = _us_service(store, em, tx, now)
        result = _hist(svc, "105.NVDA", limit=3)
        assert result["last_date"] == "2026-12-31" and result["bars"][-1]["close"] == 134.95
        state = store.get_us_history_state("105.NVDA")
        assert state.limited is True and state.finalized_through == "2026-12-30"  # 当日盘中 bar 不定稿
        assert quote_ttl_seconds("105.NVDA", svc._settings, now=now) == svc._settings.quote_ttl_open  # 盘中按 open TTL
        # 盘中 TTL 到期后再拉：当日 bar 可被新值覆写，仍不定稿
        clock[0] += 11
        tx._series = intraday[:-1] + [replace(intraday[-1], close=135.10)]
        r2 = _hist(svc, "105.NVDA", limit=3)
        assert r2["bars"][-1]["close"] == 135.10 and store.get_us_history_state("105.NVDA").finalized_through == "2026-12-30"
        # 收盘定稿后（16:05 ET）的刷新才推进定稿
        clock[0] += 11
        svc._now = lambda: datetime(2026, 12, 31, 21, 6, tzinfo=UTC)
        tx._series = intraday[:-1] + [replace(intraday[-1], close=135.40)]
        _hist(svc, "105.NVDA", limit=3)
        assert store.get_us_history_state("105.NVDA").finalized_through == "2026-12-31"
