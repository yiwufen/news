"""美东时间与美股交易日推导（news#37）。

Windows 开发/部署机可能没有 IANA tzdata（``pyproject.toml`` 按红线
不新增第三方依赖），因此 :func:`to_us_eastern` 优先用已缓存的
``ZoneInfo("America/New_York")``，找不到时按标准库计算 2007 年起
适用的美东夏令时规则：

- UTC 落在 ``[三月第二个星期日 07:00 UTC, 十一月第一个星期日 06:00 UTC)``
  为 EDT（UTC−04:00），其余为 EST（UTC−05:00）。
- 界点一律从 UTC 计算；只缓存 zone 查找结果，不缓存系统时区或日期。
- 回退分支对 2007 年前带时刻的输入报清晰异常；日 K 只按 ``YYYY-MM-DD``
  字符串读写，不受影响。
- 若未来美国修改夏令时法规，回退规则需随法更新；MCP 工具文档已注明
  当前规则适用期。

行情时间字段与服务层决策全部经由本模块，避免依赖开发机系统时区。
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

US_EASTERN_TZ_NAME = "America/New_York"
US_MARKET_OPEN = time(9, 30)
US_MARKET_CLOSE = time(16, 0)
# 收盘后视为当日日线定稿的 ET 钟点（给上游落盘留出缓冲）
US_KLINE_FINALIZED_AT = time(16, 5)

_EST = timezone(timedelta(hours=-5), "EST")
_EDT = timezone(timedelta(hours=-4), "EDT")
_UTC = timezone.utc

# 回退规则的适用起点（2007 年美国能源政策法案后的 DST 规则）
_US_DST_RULES_SINCE_YEAR = 2007

_zone_cache: ZoneInfo | None = None
_zone_lookup_done = False


def reset_zone_cache() -> None:
    """测试钩子：清空 zone 查找缓存，下次调用重新查找。"""
    global _zone_cache, _zone_lookup_done
    _zone_cache = None
    _zone_lookup_done = False


def zoneinfo_available() -> bool:
    """IANA ``America/New_York`` 是否可用（触发一次惰性查找）。"""
    return _lookup_zone() is not None


def _lookup_zone() -> ZoneInfo | None:
    """惰性查找并缓存 ``America/New_York``；找不到时缓存失败结果。"""
    global _zone_cache, _zone_lookup_done
    if not _zone_lookup_done:
        _zone_lookup_done = True
        try:
            _zone_cache = ZoneInfo(US_EASTERN_TZ_NAME)
        except ZoneInfoNotFoundError:
            logger.warning(
                "IANA tzdata for %s not found; using stdlib US/Eastern DST "
                "fallback (rules valid for dates since %d)",
                US_EASTERN_TZ_NAME,
                _US_DST_RULES_SINCE_YEAR,
            )
            _zone_cache = None
        except Exception:  # pragma: no cover - 防御性：损坏的 tzdata
            logger.warning("zoneinfo lookup failed; using DST fallback", exc_info=True)
            _zone_cache = None
    return _zone_cache


@lru_cache(maxsize=256)
def _dst_bounds_utc(year: int) -> tuple[datetime, datetime]:
    """该年美东 DST 窗口的 UTC 界点：``(三月第二个星期日 07:00Z, 十一月第一个星期日 06:00Z)``。"""
    return (
        _nth_weekday_utc(year, 3, 2, 6, 7, 0),  # Sunday=6
        _nth_weekday_utc(year, 11, 1, 6, 6, 0),
    )


def _nth_weekday_utc(
    year: int, month: int, nth: int, weekday: int, hour: int, minute: int
) -> datetime:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    day = 1 + offset + 7 * (nth - 1)
    return datetime(year, month, day, hour, minute, tzinfo=_UTC)


def _fallback_us_eastern(instant: datetime) -> datetime:
    utc = instant.astimezone(_UTC)
    if utc.year < _US_DST_RULES_SINCE_YEAR:
        raise ValueError(
            "US/Eastern fallback DST rules only cover instants from "
            f"{_US_DST_RULES_SINCE_YEAR}; got {instant.isoformat()}"
        )
    dst_start, dst_end = _dst_bounds_utc(utc.year)
    tz = _EDT if dst_start <= utc < dst_end else _EST
    return utc.astimezone(tz)


def to_us_eastern(instant: datetime) -> datetime:
    """任意 aware 时刻 → 美东时刻（带实际 ``-04:00``/``-05:00`` 偏移）。

    要求 aware datetime；naive 输入按错误处理（禁止用系统时区补齐）。
    """
    if instant.tzinfo is None or instant.tzinfo.utcoffset(instant) is None:
        raise ValueError("to_us_eastern() requires an aware datetime")
    zone = _lookup_zone()
    if zone is not None:
        return instant.astimezone(zone)
    return _fallback_us_eastern(instant)


def parse_us_quote_time(text: str) -> datetime:
    """解析腾讯美股墙钟 ``%Y-%m-%d %H:%M:%S``（美东当地时间）。

    分别按 EST/EDT 两种偏移反推 UTC，再各自经 :func:`to_us_eastern`
    转换，与原墙钟相同者才是候选：恰有一个才成功。春季跳时（无解）与
    秋季重复小时（两解）在没有 UTC 指示时拒绝该行，不按系统时区或随意
    选 fold。东财 epoch 秒天然无歧义，不走本函数。
    """
    if not isinstance(text, str):
        raise ValueError(f"us quote time must be a string, got {type(text).__name__}")
    naive = datetime.strptime(text.strip(), "%Y-%m-%d %H:%M:%S")
    candidates: list[datetime] = []
    for tz in (_EST, _EDT):
        utc_guess = naive.replace(tzinfo=tz).astimezone(_UTC)
        roundtrip = to_us_eastern(utc_guess)
        if roundtrip.replace(tzinfo=None) == naive:
            candidates.append(roundtrip)
    if len(candidates) != 1:
        raise ValueError(
            f"us quote time {text!r} is ambiguous or nonexistent in US/Eastern "
            f"({len(candidates)} candidates)"
        )
    return candidates[0]


def us_market_open(instant: datetime) -> bool:
    """美股常规时段：美东工作日 ``[09:30, 16:00)``。

    仅按星期与钟点判断，不含节假日/半日市日历：节假日只会促成限频后的
    额外查询，永不合成 bar；半日市只会让 TTL 偏保守。
    """
    local = to_us_eastern(instant)
    if local.weekday() >= 5:
        return False
    return US_MARKET_OPEN <= local.time() < US_MARKET_CLOSE


def us_today(instant: datetime) -> date:
    """美东当地日期。"""
    return to_us_eastern(instant).date()


def previous_us_weekday(day: date) -> date:
    """严格早于 ``day`` 的最近一个工作日。"""
    candidate = day - timedelta(days=1)
    while candidate.weekday() >= 5:
        candidate -= timedelta(days=1)
    return candidate


def us_expected_trade_date(instant: datetime) -> date:
    """此刻“应已存在”的最新交易日：工作日 ET ≥09:30 取当日，否则取严格前一个工作日。

    盘前不会把当天当成缺 K；周末/盘前都落到上一个工作日。
    """
    local = to_us_eastern(instant)
    today = local.date()
    if local.weekday() < 5 and local.time() >= US_MARKET_OPEN:
        return today
    return previous_us_weekday(today)


def us_kline_finalized(instant: datetime, trade_date: str | date) -> bool:
    """该交易日 bar 是否已到定稿时刻（ET 16:05 后，或之后的任何日期）。"""
    local = to_us_eastern(instant)
    day = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date
    if day > local.date():
        return False
    if day < local.date():
        return True
    return local.time() >= US_KLINE_FINALIZED_AT


def us_kline_finalize_instant(trade_date: str | date) -> datetime:
    """该交易日 bar 定稿时刻（ET 16:05）对应的 UTC 时刻。

    16:05 本地永远不会落在 DST 切换点（切换发生在 01:00–03:00 本地），因此
    回退分支以当日正午 UTC 判定 EDT/EST 即可得到 16:05 的正确偏移。
    """
    day = date.fromisoformat(trade_date) if isinstance(trade_date, str) else trade_date
    hour, minute = US_KLINE_FINALIZED_AT.hour, US_KLINE_FINALIZED_AT.minute
    zone = _lookup_zone()
    if zone is not None:
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).astimezone(_UTC)
    if day.year < _US_DST_RULES_SINCE_YEAR:
        raise ValueError(f"US/Eastern fallback DST rules only cover dates from {_US_DST_RULES_SINCE_YEAR}")
    noon = datetime(day.year, day.month, day.day, 12, 0, tzinfo=_UTC)
    offset = _fallback_us_eastern(noon).tzinfo
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=offset).astimezone(_UTC)


__all__ = [
    "US_EASTERN_TZ_NAME",
    "US_KLINE_FINALIZED_AT",
    "US_MARKET_CLOSE",
    "US_MARKET_OPEN",
    "parse_us_quote_time",
    "reset_zone_cache",
    "to_us_eastern",
    "us_expected_trade_date",
    "us_kline_finalize_instant",
    "us_kline_finalized",
    "us_market_open",
    "us_today",
    "zoneinfo_available",
]
