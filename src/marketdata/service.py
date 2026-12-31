"""行情服务门面：组合 quotes/klines/universe，并以单例暴露给 MCP 层。

单例是必要的：熔断状态、TTL 缓存、httpx 连接池都要跨请求共享。
universe 同步采用懒加载——首次调用发现主数据缺失/过期时后台触发
（不阻塞当前请求），锁防止并发重复同步。

美股装配（news#37）：沿用同一进程级东财/腾讯实例；``__init__`` 一次性把
``DEFAULT_US_INSTRUMENTS`` 种子用 ``insert_missing_instruments`` 补齐（Sina
同步失败也能离线搜索）；US provider 链由 ``_us_provider_chain`` 按
``MARKETDATA_US_PROVIDER_CHAIN`` 装配（unset 默认且唯一支持
``eastmoney,tencent``，未知值装配时明确配置错误；不提供降为单一源的配置）；
search / quote / history 共用一个 :class:`InstrumentResolver`，在线精确候选
的回写决策只在 resolver 内发生一次。
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Sequence

from src.marketdata.models import Instrument
from src.marketdata.providers.base import ListProvider, ProviderError
from src.marketdata.providers.eastmoney import EastMoneyProvider
from src.marketdata.providers.sina import SinaListProvider
from src.marketdata.providers.tencent import TencentProvider
from src.marketdata.providers.us_http import USRequestGate
from src.marketdata.quotes import (
    AllSourcesUnavailable,
    MarketDataSettings,
    QuoteOutcome,
    QuoteService,
    pick_suggest_result,  # noqa: F401  (既有导出兼容)
    suggest_query_for,  # noqa: F401  (既有导出兼容)
)
from src.marketdata.klines import KlineService
from src.marketdata.store import MarketStore
from src.marketdata.universe import (
    InstrumentResolver,
    lookup_instruments,  # noqa: F401  (既有导出兼容)
    sync_universe,
    universe_is_stale,
)
from src.marketdata.us_instruments import DEFAULT_US_INSTRUMENTS

if TYPE_CHECKING:
    from src.marketdata.providers.base import HistoryProvider, QuoteProvider

logger = logging.getLogger(__name__)

DEFAULT_MARKET_DB = str(
    Path(__file__).resolve().parent.parent.parent / "data" / "market.db"
)

US_PROVIDER_CHAIN_ENV = "MARKETDATA_US_PROVIDER_CHAIN"
DEFAULT_US_PROVIDER_CHAIN = "eastmoney,tencent"


def _settings_from_env() -> MarketDataSettings:
    def _f(name: str, default: float) -> float:
        try:
            return float(os.environ.get(name, "") or default)
        except ValueError:
            return default

    def _i(name: str, default: int) -> int:
        try:
            return int(os.environ.get(name, "") or default)
        except ValueError:
            return default

    return MarketDataSettings(
        quote_ttl_open=_f("MARKETDATA_QUOTE_TTL_OPEN", 10.0),
        quote_ttl_closed=_f("MARKETDATA_QUOTE_TTL_CLOSED", 600.0),
        breaker_threshold=_i("MARKETDATA_BREAKER_THRESHOLD", 3),
        breaker_cooldown=_f("MARKETDATA_BREAKER_COOLDOWN", 60.0),
    )


def _us_provider_chain(
    eastmoney: EastMoneyProvider,
    tencent: TencentProvider,
    *,
    requested: str | None = None,
) -> tuple[EastMoneyProvider, TencentProvider]:
    """US provider 链装配（保留未来扩展点）。

    ``requested`` 为 None 时读 ``MARKETDATA_US_PROVIDER_CHAIN``；unset 默认
    ``eastmoney,tencent``，也是当前唯一已支持的值——任何其他值（含单一源、
    顺序调换、未知名字、重复）在装配时抛 ValueError 明确配置错误。
    """
    raw = requested if requested is not None else os.environ.get(US_PROVIDER_CHAIN_ENV)
    value = (raw or DEFAULT_US_PROVIDER_CHAIN).strip().lower()
    parts = [p.strip() for p in value.split(",") if p.strip()]
    if parts != DEFAULT_US_PROVIDER_CHAIN.split(","):
        raise ValueError(
            f"unsupported {US_PROVIDER_CHAIN_ENV}: {raw!r}; only "
            f"{DEFAULT_US_PROVIDER_CHAIN!r} is supported (US markets require a "
            "primary and an independent backup source)"
        )
    return eastmoney, tencent


class MarketDataService:
    def __init__(
        self,
        store: MarketStore,
        eastmoney: EastMoneyProvider,
        tencent: TencentProvider,
        list_provider: ListProvider | None = None,
        settings: MarketDataSettings | None = None,
        *,
        us_quote_providers: Sequence[QuoteProvider] | None = None,
        us_history_providers: Sequence[HistoryProvider] | None = None,
        us_gate: USRequestGate | None = None,
        resolver: InstrumentResolver | None = None,
        us_provider_chain: str | None = None,
    ) -> None:
        self._store = store
        self._eastmoney = eastmoney
        # 主数据源与行情源分域（clist 限流连坐事故的整改）：默认新浪
        self._list_provider = list_provider or SinaListProvider()
        settings = settings or _settings_from_env()

        # 一次性补齐美股种子（INSERT OR IGNORE，单事务）：任何现有/新 DB 都可
        # 立即离线搜索；禁止逐行 upsert 覆盖已有 suggest 记录
        seeded = store.insert_missing_instruments(DEFAULT_US_INSTRUMENTS)
        if seeded:
            logger.info("seeded %d US instruments into market.db", seeded)

        # US provider 链：默认复用同一进程级东财/腾讯实例
        chain_em, chain_tx = _us_provider_chain(
            eastmoney, tencent, requested=us_provider_chain
        )
        if us_gate is not None:
            chain_em.gate = us_gate
            chain_tx.gate = us_gate
        us_quotes = (
            list(us_quote_providers)
            if us_quote_providers is not None
            else [chain_em, chain_tx]
        )
        us_history = (
            list(us_history_providers)
            if us_history_providers is not None
            else [chain_em, chain_tx]
        )

        # 三工具共享一个 resolver（在线精确候选回写只在这里发生）
        self.resolver = resolver or InstrumentResolver(store, eastmoney)
        self.quotes = QuoteService(
            store,
            [eastmoney, tencent],
            settings,
            suggest_provider=eastmoney,
            resolver=self.resolver,
            us_providers=us_quotes,
        )
        # 日K主源东财，备源腾讯（ifzq fqkline，见 providers/tencent.py）
        self.klines = KlineService(
            store, [eastmoney, tencent], settings, us_providers=us_history
        )
        self._universe_lock = asyncio.Lock()
        self._sync_task: asyncio.Task[None] | None = None

    # ------------------------------------------------------------------
    # universe 懒同步
    # ------------------------------------------------------------------

    async def _sync_universe_locked(self) -> None:
        async with self._universe_lock:
            stale = await asyncio.to_thread(universe_is_stale, self._store)
            if not stale:
                return
            try:
                await sync_universe(self._store, self._list_provider)
            except Exception as exc:
                # fire-and-forget 任务：任何同步失败都不允许以未捕获异常
                # 结束（否则主数据可能被清到一半）。同步失败不阻塞查询
                # 链路：解析层还有 suggest 兜底；此处只记日志等下次触发。
                logger.warning("universe sync failed, will retry: %s", exc)

    def _ensure_universe(self) -> None:
        """主数据过期时后台同步（fire-and-forget，不阻塞当前请求）。"""
        if self._sync_task is not None and not self._sync_task.done():
            return
        self._sync_task = asyncio.get_running_loop().create_task(
            self._sync_universe_locked()
        )

    # ------------------------------------------------------------------
    # 工具门面方法
    # ------------------------------------------------------------------

    async def search_stocks(
        self, query: str, limit: int = 10
    ) -> dict[str, object]:
        self._ensure_universe()
        lookup = await self.resolver.lookup(query, for_search=True)
        items = lookup.candidates[:limit]

        note: str | None = lookup.note
        if note is None and lookup.used_online:
            note = "local universe miss; results from online search"
        if not items and lookup.online_failed and note is None:
            note = "local universe empty and online search failed"
        return {
            "candidates": [
                {
                    "secid": i.secid,
                    "symbol": i.symbol,
                    "name": i.name,
                    "market": i.market,
                    "asset_type": i.asset_type,
                }
                for i in items
            ],
            **({"note": note} if note else {}),
        }

    async def get_quotes(self, symbols: list[str]) -> QuoteOutcome:
        self._ensure_universe()
        return await self.quotes.get_quotes(symbols)

    async def resolve_one(self, symbol: str) -> Instrument | dict[str, object]:
        """get_stock_history 用的单符号解析：返回 Instrument 或 error dict。"""
        lookup = await self.resolver.lookup(symbol)
        inst = lookup.resolved
        if inst is not None:
            return inst
        if lookup.candidates:
            return _ambiguous_error(symbol, lookup.candidates[:5])
        hint = f" ({lookup.note})" if lookup.note else ""
        return {"error": f"Unknown symbol: {symbol!r}{hint}"}

    async def get_history(
        self,
        symbol: str,
        start: str | None = None,
        end: str | None = None,
        limit: int = 500,
    ) -> dict[str, object]:
        self._ensure_universe()
        resolved = await self.resolve_one(symbol)
        if isinstance(resolved, dict):
            return resolved
        return await self.klines.get_history(
            resolved.secid, start=start, end=end, limit=limit
        )


def _ambiguous_error(
    symbol: str, candidates: list[Instrument]
) -> dict[str, object]:
    return {
        "error": (
            f"Ambiguous symbol: {symbol!r}. Call search_stocks first and "
            "pass the exact symbol/secid (an explicit market secid such as "
            "'105.NVDA' or '1.600519' always disambiguates)."
        ),
        "candidates": [
            {
                "secid": i.secid,
                "symbol": i.symbol,
                "name": i.name,
                "market": i.market,
                "asset_type": i.asset_type,
            }
            for i in candidates
        ],
    }


# ---------------------------------------------------------------------------
# 进程级单例
# ---------------------------------------------------------------------------

_singleton: MarketDataService | None = None
_singleton_lock = threading.Lock()


def get_service(db_path: str | None = None) -> MarketDataService:
    global _singleton
    if _singleton is None:
        with _singleton_lock:
            if _singleton is None:
                store = MarketStore(db_path or DEFAULT_MARKET_DB)
                _singleton = MarketDataService(
                    store,
                    eastmoney=EastMoneyProvider(),
                    tencent=TencentProvider(),
                )
    return _singleton


def reset_service_singleton() -> None:
    """测试专用：清空单例。"""
    global _singleton
    with _singleton_lock:
        _singleton = None


__all__ = [
    "AllSourcesUnavailable",
    "MarketDataService",
    "get_service",
    "reset_service_singleton",
    "DEFAULT_MARKET_DB",
    "DEFAULT_US_PROVIDER_CHAIN",
    "US_PROVIDER_CHAIN_ENV",
    "_us_provider_chain",
]
