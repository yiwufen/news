"""腾讯行情源（备源）：实时 quote（qt.gtimg.cn）+ 日K备份（ifzq.gtimg.cn）。

quote：GBK 编码、A/H 字段位置不同（2026-09-21 盘中实测确认）。
单位对齐东财口径：A股 volume=手、港股 volume=股；amount 统一为
元/港元（腾讯 A股返回万元，×10000）。

kline（2026-09-21 实测）：A股/指数走 fqkline、港股走 hkfqkline 端点，
行格式 ``[日期,开,收,高,低,量,(可选dict)]``——注意收盘在高位前；
**无成交额字段，amount 置 0**；单次行数上限约 800（900+ 截断/空）；
请求 n 根可能返回 n+1 根，解析层按 lmt 截尾归一。端点只支持
"最近 N 根"，忽略 ``end`` 参数（调用方也未使用）。

美股（news#37，2026-12-31 盘后实测）：
- quote ``qt.gtimg.cn/q=usNVDA,usSPY,usQQQ,usBRK.B``（GBK）。字段 0=200，
  1 名、2 ``NVDA.OQ``/``SPY.AM``/``BRK.B.N``（后缀对应东财 105/107/106）、
  3 现价、4 昨收、5 开、30 美东墙钟 ``2026-12-30 16:00:01``、31 涨跌、
  32 涨跌幅、33/34 高低、35 ``USD``、36 股、37 美元（不乘一万）。
- kline 固定 ``/appstock/app/usfqkline/get?param=usNVDA.OQ,day,,,800,qfq``，
  只认 ``data[exact_key].qfqday``；不带后缀或错后缀只返回不连续的 ``day``
  （GLD ``.AM`` 亦只有 ``day``），一律按不支持 qfq / 坏身份处理，禁止退至
  无交易所后缀。响应里的 ``qt``（含盘前/盘后价）与 ``pandata`` 不参与日线。
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx

from src.marketdata.market_time import parse_us_quote_time
from src.marketdata.models import KlineBar, Quote
from src.marketdata.providers.base import (
    HistoryProvider,
    ProviderError,
    QuoteProvider,
)
from src.marketdata.providers.us_http import USRequestGate, us_get
from src.marketdata.symbols import (
    US_DOLLAR,
    canonical_us_secid,
    split_secid,
    us_display_symbol,
    us_market_suffix,
)

logger = logging.getLogger(__name__)

_CST = timezone(timedelta(hours=8))

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Referer": "https://gu.qq.com/",
}

_QUOTE_URL = "https://qt.gtimg.cn/q="
_FQKLINE_URL = "https://ifzq.gtimg.cn/appstock/app/fqkline/get"  # A股/沪深指数
_HKFQKLINE_URL = "https://ifzq.gtimg.cn/appstock/app/hkfqkline/get"  # 港股/港股指数
_USFQKLINE_URL = "https://ifzq.gtimg.cn/appstock/app/usfqkline/get"  # 美股

# ifzq 单次行数上限：实测 n=800 正常返回、900+ 截断到 641 或返回空；美股 800 实测正好 800 根
_TX_KLINE_MAX = 800


def _us_parts(secid: str) -> tuple[str, int] | None:
    """规范 US secid → ``(展示 symbol, 市场)``；非 US/非法返回 None。"""
    canonical = canonical_us_secid(secid)
    if canonical is None:
        return None
    display = us_display_symbol(canonical)
    market = split_secid(canonical)
    if display is None or market is None:
        return None
    return display, market[0]


def secid_to_tencent(secid: str) -> str | None:
    """东财 secid -> 腾讯代码。100/116 港股体系共用 hk 前缀；US→``us{展示symbol}``。"""
    us = _us_parts(secid)
    if us is not None:
        return f"us{us[0]}"
    try:
        market_str, symbol = secid.split(".", 1)
    except ValueError:
        return None
    match market_str:
        case "1":
            return f"sh{symbol}"
        case "0":
            return f"sz{symbol}"
        case "116" | "100":
            return f"hk{symbol}"
    return None


def secid_to_tencent_history(secid: str) -> str | None:
    """日 K 请求键：US 105/106/107 分别映射 ``usSYMBOL.OQ/.N/.AM``（含 ``usBRK.B.N``）；A/H 复用现有代码。"""
    us = _us_parts(secid)
    if us is None:
        return secid_to_tencent(secid)
    display, market = us
    suffix = us_market_suffix(market)
    if suffix is None:
        return None
    return f"us{display}.{suffix}"


def _num(s: str) -> float | None:
    """US/通用数值字段：空串/非数为 None，非有限数作缺失。"""
    if not s:
        return None
    try:
        value = float(s)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _parse_a_share_time(s: str) -> datetime | None:
    try:
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=_CST)
    except ValueError:
        return None


def _parse_hk_time(s: str) -> datetime | None:
    try:
        return datetime.strptime(s, "%Y/%m/%d %H:%M:%S").replace(tzinfo=_CST)
    except ValueError:
        return None


def parse_tencent_quotes(
    body: str, wanted: dict[str, str]
) -> dict[str, Quote]:
    """解析 qt.gtimg.cn 响应。

    ``wanted`` 为 secid -> 腾讯代码映射（由调用方按请求 secids 构建），
    解析出的行按腾讯代码反查回 secid；不在 wanted 中的行忽略。
    schema 不符时抛 ValueError。

    US 行（代码 ``us`` 开头）须至少 38 字段，索引 2 必须等于请求对应的
    ``SYMBOL.OQ/.N/.AM``（防同码串源），索引 35 必须为 ``USD``；坏身份、
    坏时间（含跳时/重复小时）、坏币种的行隔离（跳过并记日志），其余正常行
    不受影响；有 US 行但全部被隔离按源失败。全部请求为 US 时，正文须是
    协议文本（至少一条 ``v_xxx="..."`` 行，如上游无命中时的
    ``v_pv_none_match="1";``）才算正常空（上层按 no_data 处理）；HTML/空
    正文等非协议响应按 schema 错误拒绝，不得记为源成功。A/H 行保留现有
    字段位与运算。
    """
    code_to_secid = {v: k for k, v in wanted.items()}
    quotes: dict[str, Quote] = {}
    us_lines = 0
    isolated = 0
    protocol_lines = 0

    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line.startswith("v_") or '="' not in line:
            continue
        protocol_lines += 1
        head, _, value = line.partition('="')
        code = head[2:]  # v_sh600519 -> sh600519
        fields = value.rstrip('";').split("~")
        secid = code_to_secid.get(code)
        if secid is None:
            continue

        if code.startswith("us"):
            us_lines += 1
            us = _us_parts(secid)
            suffix = us_market_suffix(us[1]) if us else None
            if us is None or suffix is None:
                isolated += 1
                continue
            if len(fields) < 38:
                logger.warning("tencent us quote row %s isolated: %d fields", code, len(fields))
                isolated += 1
                continue
            expected_identity = f"{us[0]}.{suffix}"
            if fields[2] != expected_identity:
                logger.warning(
                    "tencent us quote row %s isolated: identity %r != %r",
                    code, fields[2], expected_identity,
                )
                isolated += 1
                continue
            if fields[35] != US_DOLLAR:
                logger.warning("tencent us quote row %s isolated: currency %r", code, fields[35])
                isolated += 1
                continue
            try:
                market_time = parse_us_quote_time(fields[30])
            except ValueError as exc:
                logger.warning("tencent us quote row %s isolated: %s", code, exc)
                isolated += 1
                continue
            quotes[secid] = Quote(
                secid=secid,
                symbol=us[0],
                name=fields[1],
                price=_num(fields[3]),
                change=_num(fields[31]),
                change_pct=_num(fields[32]),
                open=_num(fields[5]),
                high=_num(fields[33]),
                low=_num(fields[34]),
                pre_close=_num(fields[4]),
                volume=_num(fields[36]),
                amount=_num(fields[37]),
                market_time=market_time,
                source="tencent",
                currency=US_DOLLAR,
            )
            continue

        if len(fields) < 38:
            continue

        is_hk = code.startswith("hk")
        market_time = (
            _parse_hk_time(fields[30])
            if is_hk
            else _parse_a_share_time(fields[30])
        )
        if market_time is None:
            raise ValueError(f"tencent time field malformed: {fields[30]!r}")

        amount = _num(fields[37])
        if amount is not None and not is_hk:
            # 万元换算为元；有限输入相乘也可能溢出，溢出按缺失处理而不是输出 inf
            amount = amount * 10000
            if not math.isfinite(amount):
                amount = None
        currency: Literal["CNY", "HKD", "USD"] | None = None
        quotes[secid] = Quote(
            secid=secid,
            symbol=secid.split(".", 1)[1],
            name=fields[1],
            price=_num(fields[3]),
            change=_num(fields[31]),
            change_pct=_num(fields[32]),
            open=_num(fields[5]),
            high=_num(fields[33]),
            low=_num(fields[34]),
            pre_close=_num(fields[4]),
            volume=_num(fields[36]),
            amount=amount,
            market_time=market_time,
            source="tencent",
            currency=currency,
        )
    if not quotes:
        if us_lines and isolated == us_lines:
            raise ValueError("tencent payload has no parsable rows")
        if us_lines == 0 and all(c.startswith("us") for c in wanted.values()):
            if protocol_lines == 0:
                # 非协议正文（HTML 错误页、空正文、网关页）不是合法空
                raise ValueError("tencent quote response is not protocol text")
            return {}  # 正常空响应：上游无该标的行情（如 v_pv_none_match）
        raise ValueError("tencent payload has no parsable rows")
    return quotes


def parse_tencent_klines(
    payload: dict[str, Any], secid: str, lmt: int
) -> list[KlineBar]:
    """解析 ifzq fqkline / hkfqkline / usfqkline 响应为升序日K（最多 lmt 根）。

    A/H：键优先 ``qfqday``（前复权），指数无复权概念时上游用 ``day``；
    行尾部可能带除权信息 dict（忽略）；无成交额字段，amount=0。

    US：端点必须回 ``code=0`` 与 ``data[exact_key].qfqday``（精确键
    ``usSYMBOL.OQ/.N/.AM``），允许尾部事件字典；只有 ``day`` 按不支持
    qfq、键缺失按坏身份、空数组按合法空分别处理，禁止退至无交易所后缀。
    行校验 ISO 交易日、有限数值、升序无重复。schema 不符时抛 ValueError。
    """
    if canonical_us_secid(secid) is not None:  # 任意已支持写法（含别名 106.BRK.B）
        return _parse_us_klines(payload, secid, lmt)
    code = secid_to_tencent(secid)
    if code is None:
        raise ValueError(f"unmappable secid: {secid}")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get(code), dict):
        raise ValueError("tencent kline data missing")
    node: dict[str, Any] = data[code]
    rows = node.get("qfqday", node.get("day"))
    if not isinstance(rows, list):
        raise ValueError("tencent kline rows missing")

    bars: list[KlineBar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            raise ValueError(f"tencent kline row malformed: {row!r}")
        try:
            bars.append(
                KlineBar(
                    secid=secid,
                    trade_date=str(row[0]),
                    open=float(row[1]),
                    close=float(row[2]),
                    high=float(row[3]),
                    low=float(row[4]),
                    volume=float(row[5]),
                    amount=0.0,
                )
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"tencent kline row malformed: {row!r}") from exc
    return bars[-lmt:]


def _parse_us_klines(payload: dict[str, Any], secid: str, lmt: int) -> list[KlineBar]:
    key = secid_to_tencent_history(secid)
    if key is None:
        raise ValueError(f"unmappable secid: {secid}")
    if payload.get("code") != 0:
        raise ValueError(f"tencent code={payload.get('code')}")
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get(key), dict):
        raise ValueError(f"tencent us kline identity mismatch: missing data[{key}]")
    node: dict[str, Any] = data[key]
    rows = node.get("qfqday")
    if rows is None:
        if isinstance(node.get("day"), list):
            raise ValueError(f"tencent us kline qfq unsupported for {key}: only day")
        raise ValueError("tencent us kline rows missing")
    if not isinstance(rows, list):
        raise ValueError("tencent us kline rows malformed")

    bars: list[KlineBar] = []
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            raise ValueError(f"tencent us kline row malformed: {row!r}")
        try:
            bar = KlineBar(
                secid=secid,
                trade_date=_iso_date(row[0]),
                open=float(row[1]),
                close=float(row[2]),
                high=float(row[3]),
                low=float(row[4]),
                volume=float(row[5]),
                amount=0.0,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"tencent us kline row malformed: {row!r}") from exc
        for value in (bar.open, bar.high, bar.low, bar.close, bar.volume):
            if not math.isfinite(value):
                raise ValueError(f"tencent us kline non-finite value at {bar.trade_date}")
        if bars and bar.trade_date <= bars[-1].trade_date:
            raise ValueError(f"tencent us kline not ascending at {bar.trade_date}")
        bars.append(bar)
    return bars[-lmt:]


def _iso_date(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError("trade date must be a string")
    return datetime.strptime(value, "%Y-%m-%d").date().isoformat()


class TencentProvider(QuoteProvider, HistoryProvider):
    """腾讯实时行情备源 + 日K备份源。US 请求经 ``USRequestGate``。"""

    name = "tencent"
    kline_max_bars = _TX_KLINE_MAX

    def __init__(
        self,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 5.0,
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
        """服务装配可注入与东财共享的同一 gate 实例。"""
        self._gate = value

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self._timeout,
                headers=_HEADERS,
                transport=self._transport,
            )
        return self._client

    async def fetch_quotes(self, secids: list[str]) -> dict[str, Quote]:
        wanted: dict[str, str] = {}
        for secid in secids:
            code = secid_to_tencent(secid)
            if code is not None:
                wanted[secid] = code
        if not wanted:
            raise ProviderError(self.name, f"no mappable secids in {secids}")
        # 路由按“任意已支持写法”判定：别名 106.BRK.B 也走 US 域（经 gate）
        if any(_us_parts(s) is not None for s in wanted):
            return await self._fetch_us_quotes(wanted)

        url = f"{_QUOTE_URL}{','.join(wanted.values())}"
        try:
            resp = await self._get_client().get(url)
            resp.raise_for_status()
            body = resp.content.decode("gbk", errors="replace")
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"http error: {exc}") from exc
        try:
            return parse_tencent_quotes(body, wanted)
        except ValueError as exc:
            raise ProviderError(self.name, f"schema: {exc}") from exc

    async def _fetch_us_quotes(self, wanted: dict[str, str]) -> dict[str, Quote]:
        if not all(_us_parts(s) is not None for s in wanted):
            raise ProviderError(self.name, "us quote batch contains non-us secids")
        url = f"{_QUOTE_URL}{','.join(wanted.values())}"
        resp = await us_get(
            self._get_client(),
            self._gate,
            url,
            provider=self.name,
            timeout=self._timeout,
        )
        body = resp.content.decode("gbk", errors="replace")
        try:
            return parse_tencent_quotes(body, wanted)
        except ValueError as exc:
            raise ProviderError(self.name, f"schema: {exc}", retryable=False) from exc

    async def fetch_klines(
        self, secid: str, lmt: int, end: str = "20500101"
    ) -> list[KlineBar]:
        """拉取最近日K（前复权），最多 ``_TX_KLINE_MAX`` 根。``end`` 忽略。"""
        if _us_parts(secid) is not None:
            return await self._fetch_us_klines(secid, lmt)
        code = secid_to_tencent(secid)
        if code is None:
            raise ProviderError(self.name, f"unmappable secid: {secid}")
        market = secid.split(".", 1)[0]
        endpoint = _FQKLINE_URL if market in ("0", "1") else _HKFQKLINE_URL
        n = min(lmt, _TX_KLINE_MAX)
        try:
            resp = await self._get_client().get(
                endpoint, params={"param": f"{code},day,,,{n},qfq"}
            )
            resp.raise_for_status()
            payload = resp.json()
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"http error: {exc}") from exc
        except ValueError as exc:
            raise ProviderError(self.name, f"non-json body: {exc}") from exc
        try:
            return parse_tencent_klines(payload, secid, lmt)
        except ValueError as exc:
            raise ProviderError(self.name, f"schema: {exc}") from exc

    async def _fetch_us_klines(self, secid: str, lmt: int) -> list[KlineBar]:
        key = secid_to_tencent_history(secid)
        if key is None:
            raise ProviderError(self.name, f"unmappable secid: {secid}", retryable=False)
        n = min(lmt, _TX_KLINE_MAX)
        resp = await us_get(
            self._get_client(),
            self._gate,
            _USFQKLINE_URL,
            params={"param": f"{key},day,,,{n},qfq"},
            provider=self.name,
            timeout=self._timeout,
        )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise ProviderError(self.name, f"non-json body: {exc}", retryable=False) from exc
        try:
            return parse_tencent_klines(payload, secid, lmt)
        except ValueError as exc:
            # 结构错误 / 身份不符 / 无 qfq：首次立即切源，不重试
            raise ProviderError(self.name, f"schema: {exc}", retryable=False) from exc
