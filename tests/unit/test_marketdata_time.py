"""market_time 测试：ZoneInfo 可用分支与 Windows 无 tzdata 回退分支逐点同值。

本机（Windows）可能没有 IANA tzdata，因此每个用例都显式切换分支：
``force_fallback`` 让 ``_lookup_zone`` 返回 None（模拟 ZoneInfoNotFoundError），
``force_zoneinfo`` 在 tzdata 可用时用真实 ``America/New_York``。所有断言用
固定 UTC 时刻与缓存清理/monkeypatch，不依赖机器时区。
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from src.marketdata import market_time
from src.marketdata.market_time import (
    parse_us_quote_time,
    to_us_eastern,
    us_expected_trade_date,
    us_kline_finalized,
    us_market_open,
    us_today,
)

UTC = timezone.utc


def _z(y: int, m: int, d: int, h: int = 0, mi: int = 0, s: int = 0) -> datetime:
    return datetime(y, m, d, h, mi, s, tzinfo=UTC)


_REAL_ZONE: ZoneInfo | None
try:
    _REAL_ZONE = ZoneInfo("America/New_York")
except ZoneInfoNotFoundError:  # Windows 无 tzdata
    _REAL_ZONE = None


@pytest.fixture()
def force_fallback(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """强制走标准库回退分支（模拟 Windows 无 tzdata）。"""
    monkeypatch.setattr(market_time, "_lookup_zone", lambda: None)
    market_time.reset_zone_cache()
    yield
    market_time.reset_zone_cache()


@pytest.fixture()
def force_zoneinfo(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if _REAL_ZONE is None:
        pytest.skip("IANA tzdata not installed on this machine")
    monkeypatch.setattr(market_time, "_lookup_zone", lambda: _REAL_ZONE)
    yield


# 方案 §7.2 规定的逐点值
_POINTS = [
    # (UTC instant, expected ET wall clock iso)
    (_z(2026, 3, 8, 6, 59, 59), "2026-03-08T01:59:59-05:00"),  # 切换前最后一秒 EST
    (_z(2026, 3, 8, 7, 0, 0), "2026-03-08T03:00:00-04:00"),  # 跳时后 EDT
    (_z(2026, 11, 1, 5, 59, 59), "2026-11-01T01:59:59-04:00"),  # 回拨前最后一秒 EDT
    (_z(2026, 11, 1, 6, 0, 0), "2026-11-01T01:00:00-05:00"),  # 重复小时 EST
    (_z(2026, 12, 30, 21, 0, 0), "2026-12-30T16:00:00-05:00"),  # 东财 f124=1798664400
    (_z(2026, 7, 15, 14, 0, 0), "2026-07-15T10:00:00-04:00"),  # 盛夏 EDT
    (_z(2025, 3, 9, 7, 0, 0), "2025-03-09T03:00:00-04:00"),  # 2025 第二个星期日
    (_z(2027, 11, 7, 5, 59, 59), "2027-11-07T01:59:59-04:00"),  # 2027 第一个星期日
    (_z(2026, 1, 15, 12, 0, 0), "2026-01-15T07:00:00-05:00"),
    (_z(2026, 6, 15, 12, 0, 0), "2026-06-15T08:00:00-04:00"),
]


class TestToUsEastern:
    def test_fallback_points(self, force_fallback) -> None:
        for instant, expected in _POINTS:
            assert to_us_eastern(instant).isoformat() == expected, instant

    def test_zoneinfo_points(self, force_zoneinfo) -> None:
        for instant, expected in _POINTS:
            assert to_us_eastern(instant).isoformat() == expected, instant

    def test_branches_agree_pointwise(self, monkeypatch: pytest.MonkeyPatch) -> None:
        if _REAL_ZONE is None:
            pytest.skip("IANA tzdata not installed on this machine")
        instants = [p[0] for p in _POINTS]
        # 2007 年起每年 DST 边界前后各一秒 + 若干随机日，逐点比对两分支
        for year in range(2007, 2031):
            for m, nth, h in ((3, 2, 7), (11, 1, 6)):
                first = date(year, m, 1)
                day = 1 + (6 - first.weekday()) % 7 + 7 * (nth - 1)
                edge = datetime(year, m, day, h, tzinfo=UTC)
                instants += [edge - timedelta(seconds=1), edge]
            instants.append(datetime(year, 6, 15, 12, tzinfo=UTC))
            instants.append(datetime(year, 1, 15, 12, tzinfo=UTC))
        for inst in instants:
            monkeypatch.setattr(market_time, "_lookup_zone", lambda: _REAL_ZONE)
            a = to_us_eastern(inst)
            monkeypatch.setattr(market_time, "_lookup_zone", lambda: None)
            b = to_us_eastern(inst)
            assert a.isoformat() == b.isoformat(), inst
            assert a.utcoffset() == b.utcoffset(), inst

    def test_accepts_non_utc_aware_input(self, force_fallback) -> None:
        # 2026-12-31 00:30 +08:00 == 2026-12-30 16:30 UTC == 11:30 EST
        bj = datetime(2026, 12, 31, 0, 30, tzinfo=timezone(timedelta(hours=8)))
        assert to_us_eastern(bj).isoformat() == "2026-12-30T11:30:00-05:00"

    def test_naive_rejected(self, force_fallback) -> None:
        with pytest.raises(ValueError, match="aware"):
            to_us_eastern(datetime(2026, 12, 30, 16, 0))

    def test_fallback_rejects_pre_2007(self, force_fallback) -> None:
        with pytest.raises(ValueError, match="2007"):
            to_us_eastern(_z(2006, 12, 29, 21, 0))

    def test_zone_lookup_is_cached(self, force_fallback) -> None:
        # 回退分支下 zoneinfo_available() 走被注入的 lookup，返回 False 且不抛
        assert market_time.zoneinfo_available() is False


class TestParseUsQuoteTime:
    def test_winter_wall_clock(self, force_fallback) -> None:
        dt = parse_us_quote_time("2026-12-30 16:00:01")
        assert dt.isoformat() == "2026-12-30T16:00:01-05:00"
        assert dt.astimezone(UTC).isoformat() == "2026-12-30T21:00:01+00:00"

    def test_summer_wall_clock(self, force_fallback) -> None:
        dt = parse_us_quote_time("2026-07-15 10:00:00")
        assert dt.isoformat() == "2026-07-15T10:00:00-04:00"
        assert dt.astimezone(UTC).isoformat() == "2026-07-15T14:00:00+00:00"

    def test_spring_gap_rejected(self, force_fallback) -> None:
        # 2026-03-08 02:30 不存在：两种偏移反推都对不上墙钟
        with pytest.raises(ValueError, match="ambiguous or nonexistent"):
            parse_us_quote_time("2026-03-08 02:30:00")

    def test_fall_repeated_hour_rejected(self, force_fallback) -> None:
        # 2026-11-01 01:30 出现两次：无 UTC 指示时拒绝，不随意选 fold
        with pytest.raises(ValueError, match="ambiguous or nonexistent"):
            parse_us_quote_time("2026-11-01 01:30:00")

    def test_malformed_rejected(self, force_fallback) -> None:
        with pytest.raises(ValueError):
            parse_us_quote_time("2026/12/30 16:00:01")
        with pytest.raises(ValueError):
            parse_us_quote_time(123)  # type: ignore[arg-type]

    def test_zoneinfo_branch_same_values(self, force_zoneinfo) -> None:
        assert parse_us_quote_time("2026-12-30 16:00:01").isoformat() == (
            "2026-12-30T16:00:01-05:00"
        )
        assert parse_us_quote_time("2026-07-15 10:00:00").isoformat() == (
            "2026-07-15T10:00:00-04:00"
        )
        with pytest.raises(ValueError):
            parse_us_quote_time("2026-11-01 01:30:00")


class TestMarketHoursAndDates:
    def test_open_boundaries_winter_and_summer(self, force_fallback) -> None:
        # 冬 14:30Z 开盘、21:00Z 关盘；夏 13:30Z 开盘、20:00Z 关盘
        tue_dec = date(2026, 12, 15)  # 周二
        assert us_market_open(datetime(2026, 12, 15, 14, 30, tzinfo=UTC)) is True
        assert us_market_open(datetime(2026, 12, 15, 14, 29, 59, tzinfo=UTC)) is False
        assert us_market_open(datetime(2026, 12, 15, 20, 59, 59, tzinfo=UTC)) is True
        assert us_market_open(datetime(2026, 12, 15, 21, 0, 0, tzinfo=UTC)) is False
        assert tue_dec.weekday() == 1
        assert us_market_open(datetime(2026, 7, 15, 13, 30, tzinfo=UTC)) is True
        assert us_market_open(datetime(2026, 7, 15, 13, 29, 59, tzinfo=UTC)) is False
        assert us_market_open(datetime(2026, 7, 15, 19, 59, 59, tzinfo=UTC)) is True
        assert us_market_open(datetime(2026, 7, 15, 20, 0, 0, tzinfo=UTC)) is False

    def test_weekend_closed(self, force_fallback) -> None:
        assert us_market_open(_z(2026, 12, 26, 15, 0)) is False  # 周六
        assert us_market_open(_z(2026, 12, 27, 15, 0)) is False  # 周日
        assert us_market_open(_z(2026, 12, 28, 15, 0)) is True  # 周一

    def test_beijing_cross_day_maps_to_previous_et_date(self, force_fallback) -> None:
        # 北京 2026-12-31 00:30 = 美东 2026-12-30 11:30（盘中）：ET 日期仍是 12-30
        bj = datetime(2026, 12, 31, 0, 30, tzinfo=timezone(timedelta(hours=8)))
        assert us_today(bj).isoformat() == "2026-12-30"
        assert us_expected_trade_date(bj).isoformat() == "2026-12-30"
        assert us_kline_finalized(bj, "2026-12-30") is False  # 11:30 ET 未收盘
        assert us_kline_finalized(bj, "2026-12-31") is False
        # 北京 2026-12-31 05:30 = 美东 2026-12-30 16:30：当日 bar 已定稿
        bj_evening = datetime(2026, 12, 31, 5, 30, tzinfo=timezone(timedelta(hours=8)))
        assert us_kline_finalized(bj_evening, "2026-12-30") is True
        assert us_expected_trade_date(bj_evening).isoformat() == "2026-12-30"

    def test_expected_trade_date(self, force_fallback) -> None:
        # 盘前（09:00 ET）→ 严格前一个工作日；盘中/盘后 → 当日；周末 → 周五
        assert us_expected_trade_date(_z(2026, 12, 28, 14, 0)).isoformat() == "2026-12-25"
        assert us_expected_trade_date(_z(2026, 12, 28, 14, 30)).isoformat() == "2026-12-28"
        assert us_expected_trade_date(_z(2026, 12, 28, 21, 0)).isoformat() == "2026-12-28"
        assert us_expected_trade_date(_z(2026, 12, 27, 12, 0)).isoformat() == "2026-12-25"
        assert us_expected_trade_date(_z(2026, 12, 26, 12, 0)).isoformat() == "2026-12-25"
        assert us_expected_trade_date(_z(2026, 7, 6, 13, 0)).isoformat() == "2026-07-03"

    def test_finalized_gate_at_1605(self, force_fallback) -> None:
        # 16:04 未定稿，16:05 定稿；之后的日期一律定稿
        assert us_kline_finalized(_z(2026, 12, 30, 21, 4), "2026-12-30") is False
        assert us_kline_finalized(_z(2026, 12, 30, 21, 5), "2026-12-30") is True
        assert us_kline_finalized(_z(2026, 12, 31, 12, 0), "2026-12-30") is True
        assert us_kline_finalized(_z(2026, 12, 30, 21, 5), "2026-12-31") is False

    def test_zoneinfo_branch_same_hours(self, force_zoneinfo) -> None:
        assert us_market_open(datetime(2026, 12, 15, 14, 30, tzinfo=UTC)) is True
        assert us_market_open(datetime(2026, 7, 15, 20, 0, tzinfo=UTC)) is False
        bj = datetime(2026, 12, 31, 0, 30, tzinfo=timezone(timedelta(hours=8)))
        assert us_today(bj).isoformat() == "2026-12-30"
