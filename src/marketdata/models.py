"""marketdata 数据模型。

secid 统一采用东财体系 ``{market}.{symbol}``：
沪 A/沪指数前缀 1，深 0，港 116，港股指数 100（如 ``100.HSI``）；
美股（news#37）105=NASDAQ、106=NYSE、107=AMEX/NYSE Arca，股类代码用
下划线（``106.BRK_B``），展示 symbol 用 ``BRK.B``（见 symbols.py）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Literal


@dataclass(frozen=True)
class Instrument:
    """股票主数据条目（instruments 表的一行）。"""

    secid: str
    symbol: str
    market: int
    name: str
    pinyin: str | None
    asset_type: str  # "stock" | "index" | "etf"


@dataclass(frozen=True)
class Quote:
    """一次行情快照。停牌标的数值字段可为 None。

    ``currency`` 为最后追加的可选字段，已有位置参数与 A/H/指数返回键保持
    兼容（None 不输出）；两美股 provider 必填 ``"USD"``，本地快照读取 US
    行时也按 secid 市场补 USD。美股 ``volume`` 为股、``amount`` 为美元；
    A股 volume 为手、港股为股，amount 为元/港元。美股 ``market_time``
    为带实际 ``-04:00``/``-05:00`` 偏移的美东时间。
    """

    secid: str
    symbol: str
    name: str
    price: float | None
    change: float | None
    change_pct: float | None
    open: float | None
    high: float | None
    low: float | None
    pre_close: float | None
    volume: float | None  # A股单位:手；港股:股；美股:股
    amount: float | None  # 成交额，A股市值货币单位（元/港元）；美股:美元
    market_time: datetime
    source: str
    currency: Literal["CNY", "HKD", "USD"] | None = None

    def to_dict(self) -> dict[str, object]:
        d: dict[str, object] = {
            "secid": self.secid,
            "symbol": self.symbol,
            "name": self.name,
            "price": self.price,
            "change": self.change,
            "change_pct": self.change_pct,
            "open": self.open,
            "high": self.high,
            "low": self.low,
            "pre_close": self.pre_close,
            "volume": self.volume,
            "amount": self.amount,
            "market_time": self.market_time.isoformat(),
            "source": self.source,
        }
        if self.currency is not None:
            d["currency"] = self.currency
        return d


@dataclass(frozen=True)
class KlineBar:
    """一根日K（前复权）。"""

    secid: str
    trade_date: str  # ISO 日期 "2026-09-21"
    open: float
    high: float
    low: float
    close: float
    volume: float
    amount: float


@dataclass(frozen=True)
class USHistoryState:
    """美股日 K 序列的本地元数据（``meta`` 表 ``history_us:{secid}``）。

    ``limited``：现有序列只来自有界备源（腾讯单次至多 800 根），更早历史
    待主源恢复后全量补齐；``finalized_through``：已确认收盘定稿的最新
    交易日（ISO），之前的 bar 不再反复拉取。缺省/坏 JSON 按保守的
    ``limited=True, finalized_through=None`` 处理。
    """

    limited: bool
    finalized_through: str | None

    def to_json(self) -> str:
        return json.dumps(
            {"limited": self.limited, "finalized_through": self.finalized_through}
        )

    @classmethod
    def from_json(cls, raw: str | None) -> "USHistoryState":
        if raw is None:
            return cls(limited=True, finalized_through=None)
        try:
            data = json.loads(raw)
        except ValueError:
            return cls(limited=True, finalized_through=None)
        if not isinstance(data, dict):
            return cls(limited=True, finalized_through=None)
        finalized = data.get("finalized_through")
        return cls(
            limited=bool(data.get("limited", True)),
            finalized_through=finalized if isinstance(finalized, str) else None,
        )
