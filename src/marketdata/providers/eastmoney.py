"""东方财富行情源（主源）。

接口均为 quote.eastmoney.com 网页自用 AJAX 接口，无官方 SLA；
响应 schema 校验 fail-fast（形状不对按源失败处理，不吐脏数据）。

字段映射（2026-09-21 盘中实测确认）：
- ulist: f2 现价 f3 涨跌幅% f5 成交量(A股:手/港股:股) f6 成交额
         f12 代码 f13 市场 f14 名称 f15 最高 f16 最低 f17 今开
         f18 昨收 f124 行情时间戳(unix 秒)；停牌时数值字段为 "-"
- kline: 每行 "日期,开,收,高,低,量,额,..."
- suggest: QuotationCodeTable.Data[].QuoteID 即 secid

美股（news#37，2026-12-31 盘后实测）：105=NASDAQ、106=NYSE、107=AMEX/
NYSE Arca；f12 为东财代码（``BRK_B``），f5 为股、f6 为美元，f124 为 unix
秒（1798664400 = 2026-12-30 16:00:00 ET）。suggest ``Classify="UsStock"``，
``TypeUS`` 1/3=正股/ADR、5=ETF，8/9 等权证/单位过滤。``106.BRK_B`` 日 K
在部署路径实测可用（rc=0）；``106.BRK.B`` 返回 rc=100。美股请求全部经
``USRequestGate`` 节流，解析保持纯函数。
"""

from __future__ import annotations

import logging
import math
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal, cast

import httpx

from src.marketdata.market_time import to_us_eastern
from src.marketdata.models import Instrument, KlineBar, Quote
from src.marketdata.providers.base import (
    HistoryProvider,
    ProviderError,
    QuoteProvider,
    SearchProvider,
)
from src.marketdata.providers.us_http import USRequestGate, us_get_json
from src.marketdata.symbols import (
    US_DOLLAR,
    canonical_us_secid,
    is_us_market,
    normalize_us_symbol,
    split_secid,
    us_display_symbol,
    us_request_code,
)

logger = logging.getLogger(__name__)

_CST = timezone(timedelta(hours=8))
_UTC = timezone.utc

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_HEADERS = {
    "User-Agent": _UA,
    "Referer": "https://quote.eastmoney.com/",
    "Accept": "application/json, text/plain, */*",
}

_QUOTE_FIELDS = "f2,f3,f5,f6,f12,f13,f14,f15,f16,f17,f18,f124"

_REQUEST_TIMEOUT = 5.0

_ULIST_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
_KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_SUGGEST_URL = "https://searchapi.eastmoney.com/api/suggest/get"

# 东财单次 kline 上限（实测贵州茅台全史 6009 根、NVDA 6500 根可一次取回）
KLINE_MAX_BARS = 6500


def _num(v: object) -> float | None:
    """东财 fltt=2 下数值字段；停牌/缺失时为 '-' 或异常类型 → None。

    JSON 整数过大时 ``float()`` 抛 ``OverflowError``：这是越界数值而非停牌占位，
    由调用方决定是整包失败（旧域）还是按行隔离（US 子批）。
    """
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        f = float(v)
        return f if math.isfinite(f) else None
    return None


def _derived(value: float) -> float:
    """派生计算结果必须有限：有限输入相减/相乘也可能溢出为 inf，按坏行处理。"""
    if not math.isfinite(value):
        raise ValueError(f"derived value not finite: {value!r}")
    return value


def _as_object(payload: object, what: str) -> dict[str, Any]:
    """顶层必须是 JSON 对象（HTTP 200 的 JSON 数组/标量按 schema 错误拒绝）。"""
    if not isinstance(payload, dict):
        raise ValueError(f"eastmoney {what} payload is not an object: {type(payload).__name__}")
    return payload


def _row_time(ts: int, tz: timezone) -> datetime:
    """逐行时间转换；越界 epoch 在行级隔离（ValueError/OverflowError/OSError）。"""
    return datetime.fromtimestamp(ts, tz=tz)


def _quote_from_row(
    item: dict[str, Any],
    *,
    secid: str,
    display: str,
    name: str,
    currency: Literal["CNY", "HKD", "USD"] | None,
    tz: timezone,
    us_row: bool,
) -> Quote:
    """单行数值转换与派生计算；越界数值（OverflowError）由调用方按行隔离。"""
    market_time = to_us_eastern(_row_time(item["f124"], tz)) if us_row else _row_time(item["f124"], tz)
    price = _num(item.get("f2"))
    pre_close = _num(item.get("f18"))
    change = (
        _derived(round(price - pre_close, 4))  # 有限输入相减也可能溢出
        if price is not None and pre_close is not None
        else None
    )
    return Quote(
        secid=secid,
        symbol=display,
        name=name,
        price=price,
        change=change,
        change_pct=_num(item.get("f3")),
        open=_num(item.get("f17")),
        high=_num(item.get("f15")),
        low=_num(item.get("f16")),
        pre_close=pre_close,
        volume=_num(item.get("f5")),
        amount=_num(item.get("f6")),
        market_time=market_time,
        source="eastmoney",
        currency=currency,
    )


def parse_quote_payload(
    payload: dict[str, Any], *, isolate_bad_rows: bool = False
) -> dict[str, Quote]:
    """解析 ulist.np 响应为 secid -> Quote。schema 不符时抛 ValueError。

    ``f13`` 属于美股市场（105/106/107）的行走 US 口径：``f12/f13`` 经规范
    化得到唯一 secid（``BRK_B`` → ``106.BRK_B``，symbol 展示为 ``BRK.B``），
    币种 USD，``f124`` 为 epoch 秒，转 UTC 再换美东时间。其余行保持原
    A/H/指数口径（CST 时间）。

    ``isolate_bad_rows``（US 子批使用）：部分畸形 US 响应只隔离坏行并记录
    日志，仍尝试备源补其缺口；全部行都畸形则为源失败。时间戳越界、数值
    溢出（如 ``f2=10**400`` 的 ``OverflowError``）等转换错误同样按行隔离，
    同批正常标的保留；停牌占位 ``-`` 不是坏行（字段为 None）。响应正常但
    ``diff`` 为空集合返回空 dict（区分无数据）；顶层不是对象、``data`` 不是
    对象为整体 schema 错误。
    """
    _as_object(payload, "quote")
    if payload.get("rc") != 0:
        raise ValueError(f"eastmoney rc={payload.get('rc')}")
    data = payload.get("data")
    if data is not None and not isinstance(data, dict):
        raise ValueError("eastmoney quote data malformed")
    diff = (data or {}).get("diff")
    if not isinstance(diff, list):
        raise ValueError("eastmoney diff missing")

    quotes: dict[str, Quote] = {}
    bad_rows = 0
    for item in diff:
        if not isinstance(item, dict):
            bad_rows += 1
            if not isolate_bad_rows:
                raise ValueError("eastmoney quote item malformed")
            continue
        symbol = item.get("f12")
        market = item.get("f13")
        name = item.get("f14")
        ts = item.get("f124")
        if (
            not isinstance(symbol, str)
            or not isinstance(market, int)
            or isinstance(market, bool)
        ):
            if isolate_bad_rows:
                bad_rows += 1
                continue
            raise ValueError("eastmoney quote item missing f12/f13")
        us_row = is_us_market(market)
        if not isinstance(name, str) or not isinstance(ts, int) or isinstance(ts, bool):
            if isolate_bad_rows:
                bad_rows += 1
                logger.warning("eastmoney quote row %s.%s isolated: bad f14/f124", market, symbol)
                continue
            raise ValueError("eastmoney quote item missing f14/f124")

        currency: Literal["CNY", "HKD", "USD"] | None
        tz: timezone
        if us_row:
            secid = canonical_us_secid(f"{market}.{symbol}")
            if secid is None:
                if isolate_bad_rows:
                    bad_rows += 1
                    logger.warning("eastmoney quote row %s.%s isolated: bad us code", market, symbol)
                    continue
                raise ValueError(f"eastmoney us quote code invalid: {symbol!r}")
            display = us_display_symbol(secid) or symbol
            currency = US_DOLLAR
            tz = _UTC
        else:
            secid = f"{market}.{symbol}"
            display = symbol
            currency = None
            tz = _CST

        try:
            quotes[secid] = _quote_from_row(
                item, secid=secid, display=display, name=name,
                currency=currency, tz=tz, us_row=us_row,
            )
        except (ValueError, OverflowError, OSError) as exc:
            # 时间戳越界、数值溢出（如 f2=10**400）等转换错误：US 子批按行隔离，
            # 只丢该标的并交备源补缺；旧域保持整包失败
            if isolate_bad_rows:
                bad_rows += 1
                logger.warning(
                    "eastmoney quote row %s isolated: bad field value (%s: %s)",
                    secid, type(exc).__name__, exc,
                )
                continue
            raise ValueError(f"eastmoney quote row {secid} bad field value: {exc}") from exc
    if bad_rows and not quotes:
        raise ValueError(f"eastmoney quote: all {bad_rows} rows malformed")
    return quotes


def parse_kline_payload(payload: dict[str, Any]) -> list[KlineBar]:
    """解析 push2his kline 响应（升序）。schema 不符时抛 ValueError。"""
    _as_object(payload, "kline")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("eastmoney kline data missing")
    secid = f"{data.get('market')}.{data.get('code')}"
    klines = data.get("klines")
    if not isinstance(klines, list):
        raise ValueError("eastmoney klines missing")

    bars: list[KlineBar] = []
    for line in klines:
        parts = line.split(",")
        if len(parts) < 7:
            raise ValueError(f"eastmoney kline row malformed: {line!r}")
        try:
            bars.append(
                KlineBar(
                    secid=secid,
                    trade_date=parts[0],
                    open=float(parts[1]),
                    close=float(parts[2]),
                    high=float(parts[3]),
                    low=float(parts[4]),
                    volume=float(parts[5]),
                    amount=float(parts[6]),
                )
            )
        except ValueError as exc:
            raise ValueError(f"eastmoney kline row malformed: {line!r}") from exc
    return bars


def parse_us_kline_payload(payload: dict[str, Any], secid: str) -> list[KlineBar]:
    """美股日 K 严格解析：``rc=0`` 且 ``data.market/code`` 精确回带身份。

    七列顺序日期/开/收/高/低/量/额；校验 ISO 交易日、有限数值、升序无重复。
    HTTP 错误、``rc!=0``、身份不符和畸形抛 ValueError（provider 转
    ProviderError）；合法空数组返回 ``[]`` 交 US 服务继续尝试备源。顶层不是
    JSON 对象（如 HTTP 200 的数组）同样按 schema 错误拒绝。
    """
    _as_object(payload, "us kline")
    if payload.get("rc") != 0:
        raise ValueError(f"eastmoney rc={payload.get('rc')}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise ValueError("eastmoney kline data missing")
    expected = split_secid(secid)
    market, code = data.get("market"), data.get("code")
    if (
        expected is None
        or market != expected[0]
        or code != us_request_code(secid)
    ):
        raise ValueError(
            f"eastmoney us kline identity mismatch: asked {secid} got {market}.{code}"
        )
    klines = data.get("klines")
    if not isinstance(klines, list):
        raise ValueError("eastmoney klines missing")
    bars: list[KlineBar] = []
    for line in klines:
        if not isinstance(line, str):
            raise ValueError(f"eastmoney kline row malformed: {line!r}")
        parts = line.split(",")
        if len(parts) < 7:
            raise ValueError(f"eastmoney kline row malformed: {line!r}")
        try:
            bar = KlineBar(
                secid=secid,
                trade_date=_iso_date(parts[0]),
                open=float(parts[1]),
                close=float(parts[2]),
                high=float(parts[3]),
                low=float(parts[4]),
                volume=float(parts[5]),
                amount=float(parts[6]),
            )
        except ValueError as exc:
            raise ValueError(f"eastmoney kline row malformed: {line!r}") from exc
        _validate_us_bar(bar)
        if bars and bar.trade_date <= bars[-1].trade_date:
            raise ValueError(f"eastmoney us kline not ascending at {bar.trade_date}")
        bars.append(bar)
    return bars


def _iso_date(text: str) -> str:
    parsed = datetime.strptime(text, "%Y-%m-%d").date()
    return parsed.isoformat()


def _validate_us_bar(bar: KlineBar) -> None:
    """有限数值 + ISO 交易日（周末日期视为上游脏数据）。"""
    for value in (bar.open, bar.high, bar.low, bar.close, bar.volume, bar.amount):
        if not math.isfinite(value):
            raise ValueError(f"eastmoney us kline non-finite value at {bar.trade_date}")
    if date.fromisoformat(bar.trade_date).weekday() >= 5:
        raise ValueError(f"eastmoney us kline weekend trade date {bar.trade_date}")


# suggest 只保留这些类别（Classify 实测值）；OTCBB 粉单、Fund 等干扰项丢弃
_SUGGEST_ALLOWED_CLASSIFY = {"AStock": "stock", "HK": "stock", "Index": "index"}
# 美股 TypeUS：1 正股、3 交易所上市 ADR、5 ETF；其余（空、OTC、权证 8、单位 9、优先股）过滤
_SUGGEST_US_TYPE = {"1": "stock", "3": "stock", "5": "etf"}


def parse_suggest_payload(payload: dict[str, Any]) -> list[Instrument]:
    """解析 searchapi suggest 响应为候选 Instrument（pinyin 一并带出）。

    独立 US 分支：要求 ``Classify=="UsStock"``、``QuoteID`` 能规范化且市场在
    105/106/107 白名单、``Code`` 规范化后与 quote id 的 symbol 一致；
    ``TypeUS`` 转字符串后 1/3→stock、5→etf，其余过滤。遇 ``Fund`` 不凭名称
    含 ETF 扩大覆盖；US 市场号若被归入其他 Classify 也排除。旧
    AStock/HK/Index 分支保持原判定；``Data:null`` 正常空结果。
    """
    _as_object(payload, "suggest")
    table = payload.get("QuotationCodeTable")
    if not isinstance(table, dict):
        raise ValueError("eastmoney suggest table missing")
    items = table.get("Data")
    if items is None:  # 无命中时上游返回 null 而非空数组（实测）
        return []
    if not isinstance(items, list):
        raise ValueError("eastmoney suggest Data malformed")

    result: list[Instrument] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        classify = str(it.get("Classify"))
        secid_raw = it.get("QuoteID")
        code = it.get("Code")
        if classify == "UsStock":
            inst = _parse_us_suggest_item(it, secid_raw, code)
            if inst is not None:
                result.append(inst)
            continue
        asset_type = _SUGGEST_ALLOWED_CLASSIFY.get(classify)
        if asset_type is None or not isinstance(secid_raw, str) or not isinstance(code, str):
            continue
        try:
            market = int(secid_raw.split(".")[0])
        except (TypeError, ValueError):
            continue
        if is_us_market(market):
            # US 市场号异常归入其他 Classify：排除，不按旧分支接纳
            continue
        result.append(
            Instrument(
                secid=secid_raw,
                symbol=code,
                market=market,
                name=str(it.get("Name") or code),
                pinyin=str(it["PinYin"]) if it.get("PinYin") else None,
                asset_type=asset_type,
            )
        )
    return result


def _parse_us_suggest_item(it: dict[str, Any], secid_raw: Any, code: Any) -> Instrument | None:
    if not isinstance(secid_raw, str) or not isinstance(code, str):
        return None
    secid = canonical_us_secid(secid_raw)
    if secid is None:
        return None
    normalized_code = normalize_us_symbol(code)
    display = us_display_symbol(secid)
    if normalized_code is None or display is None or normalized_code != display:
        return None
    asset_type = _SUGGEST_US_TYPE.get(str(it.get("TypeUS")))
    if asset_type is None:
        return None
    market = int(secid.split(".", 1)[0])
    return Instrument(
        secid=secid,
        symbol=display,
        market=market,
        name=str(it.get("Name") or display),
        pinyin=str(it["PinYin"]) if it.get("PinYin") else None,
        asset_type=asset_type,
    )


class EastMoneyProvider(QuoteProvider, HistoryProvider, SearchProvider):
    """东财 quote / kline / suggest 适配（主数据列表已移新浪源）。

    美股请求经 ``USRequestGate``（可注入共享实例）；A/H/指数请求沿用原
    直连路径与重试语义，互不影响。
    """

    name = "eastmoney"
    kline_max_bars = KLINE_MAX_BARS

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = _REQUEST_TIMEOUT,
        gate: USRequestGate | None = None,
    ) -> None:
        self._transport = transport
        self._timeout = timeout
        self._gate = gate or USRequestGate()
        self._client: httpx.AsyncClient | None = None

    @property
    def gate(self) -> USRequestGate:
        return self._gate

    @gate.setter
    def gate(self, value: USRequestGate) -> None:
        """服务装配可注入与腾讯共享的同一 gate 实例。"""
        self._gate = value

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers=_HEADERS,
                transport=self._transport,
            )
        return self._client

    async def _get_json(self, url: str, params: dict[str, str]) -> Any:
        try:
            resp = await self._get_client().get(url, params=params)
            resp.raise_for_status()
            return resp.json()
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"http error: {exc}") from exc
        except ValueError as exc:
            raise ProviderError(self.name, f"non-json body: {exc}") from exc

    async def fetch_quotes(self, secids: list[str]) -> dict[str, Quote]:
        # 路由按“任意已支持写法”判定：别名 106.BRK.B 也走 US 域（经 gate）
        if any(canonical_us_secid(s) is not None for s in secids):
            return await self._fetch_us_quotes(secids)
        payload = await self._get_json(
            _ULIST_URL,
            {
                "secids": ",".join(secids),
                "fields": _QUOTE_FIELDS,
                "fltt": "2",
                "invt": "2",
            },
        )
        try:
            return parse_quote_payload(payload)
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise ProviderError(self.name, f"schema: {exc}") from exc

    async def _fetch_us_quotes(self, secids: list[str]) -> dict[str, Quote]:
        canonical = [canonical_us_secid(s) for s in secids]
        if any(c is None for c in canonical):
            raise ProviderError(self.name, "us quote batch contains non-us secids")
        # 东财只认规范 secid（106.BRK_B）；别名形式（106.BRK.B）在发请求前归一
        canonical = cast(list[str], canonical)
        payload = await us_get_json(
            self._get_client(),
            self._gate,
            _ULIST_URL,
            params={
                "secids": ",".join(canonical),
                "fields": _QUOTE_FIELDS,
                "fltt": "2",
                "invt": "2",
            },
            provider=self.name,
            timeout=self._timeout,
        )
        try:
            parsed = parse_quote_payload(payload, isolate_bad_rows=True)
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise ProviderError(self.name, f"schema: {exc}", retryable=False) from exc
        wanted = set(canonical)
        extra = set(parsed) - wanted
        if extra:
            logger.warning("eastmoney us quote dropped extra rows: %s", sorted(extra))
        return {k: v for k, v in parsed.items() if k in wanted}

    async def fetch_klines(
        self, secid: str, lmt: int, end: str = "20500101"
    ) -> list[KlineBar]:
        if canonical_us_secid(secid) is not None:
            return await self._fetch_us_klines(secid, lmt, end)
        payload = await self._get_json(
            _KLINE_URL,
            {
                "secid": secid,
                "klt": "101",
                "fqt": "1",  # 前复权
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
                "end": end,
                "lmt": str(lmt),
            },
        )
        try:
            bars = parse_kline_payload(payload)
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise ProviderError(self.name, f"schema: {exc}") from exc
        if bars and bars[0].secid != secid:
            raise ProviderError(
                self.name,
                f"kline secid mismatch: asked {secid} got {bars[0].secid}",
            )
        return bars

    async def _fetch_us_klines(self, secid: str, lmt: int, end: str) -> list[KlineBar]:
        canonical = canonical_us_secid(secid)
        if canonical is None:
            raise ProviderError(self.name, f"invalid us secid: {secid!r}", retryable=False)
        payload = await us_get_json(
            self._get_client(),
            self._gate,
            _KLINE_URL,
            params={
                "secid": canonical,
                "klt": "101",
                "fqt": "1",
                "fields1": "f1,f2,f3,f4,f5,f6",
                "fields2": "f51,f52,f53,f54,f55,f56,f57",
                "end": end,
                "lmt": str(min(lmt, KLINE_MAX_BARS)),
            },
            provider=self.name,
            timeout=self._timeout,
        )
        try:
            return parse_us_kline_payload(payload, canonical)
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise ProviderError(self.name, f"schema: {exc}", retryable=False) from exc

    async def fetch_suggest(self, query: str) -> list[Instrument]:
        payload = await us_get_json(
            self._get_client(),
            self._gate,
            _SUGGEST_URL,
            params={
                "input": query,
                "type": "14",
                # 东财网页搜索的公开固定 token（非鉴权凭据）
                "token": "D43BF722C8E33BDC906FB84D85E326E8",
                "count": "10",
            },
            provider=self.name,
            timeout=self._timeout,
        )
        try:
            return parse_suggest_payload(payload)
        except (ValueError, TypeError, OverflowError, OSError) as exc:
            raise ProviderError(self.name, f"schema: {exc}", retryable=False) from exc
