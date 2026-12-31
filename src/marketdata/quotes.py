"""实时行情服务：多源 failover + 熔断冷却 + TTL 缓存 + 显式 stale 降级。

稳定性语义（设计文档第五节）：
- failover 链按序尝试；超时/5xx 同源快速重试 1 次后立即切源；
- 某源连续失败达到阈值进入冷却，冷却期内直接跳过（半开恢复）；
- 相同 secid 盘中 TTL 10s、收盘后 10min 命中内存缓存直接返回；
- 所有源失败时返回本地快照并显式标 ``stale``；无快照才抛
  :class:`AllSourcesUnavailable`（fail-fast，禁止静默降级）。

美股（news#37 §3.1/§3.3）：合法 secid 市场扩为 0/1/100/116/105/106/107。
QuoteService 在 lookup、内存 TTL 检查后按 secid 去重，把未命中分成原 A/H/指数
批和 US 批；旧域继续原单批行为（``_fetch_with_failover``），US 批
（``_fetch_us_quotes``）按输入顺序切片、单批最多 20、最多 3 批，一个批只把
缺失项发给备源，两域与批失败互不丢行。US 熔断按 ``(domain, provider.name)``
分桶（:class:`USCircuitBreaker`）：普通失败连续 3 次进入 60 秒冷却，冷却内跳过，
期满每个 US 源桶只允许一个 in-flight 探针，成功关、失败重开；429 与本地限流
不计入熔断（由 endpoint 冷却单独处理）。杂合请求一边失败仍交付另一边结果。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Sequence

from src.marketdata.market_time import us_market_open
from src.marketdata.models import Instrument, Quote
from src.marketdata.providers.base import ProviderError
from src.marketdata.symbols import is_us_market, is_us_secid
from src.marketdata.universe import (
    InstrumentResolver,
    LEGACY_SECID_FORM,
    lookup_instruments,  # noqa: F401  (re-export for existing callers)
    pick_suggest_result,  # noqa: F401  (既有调用兼容)
    suggest_query_for,  # noqa: F401  (既有调用兼容)
)

if TYPE_CHECKING:
    from src.marketdata.providers.base import QuoteProvider, SearchProvider
    from src.marketdata.store import MarketStore

logger = logging.getLogger(__name__)

_CST = timezone(timedelta(hours=8))

# 同源快速重试之间的间隔：对刚触发限流的源避免毫秒级连打
RETRY_BACKOFF_SECONDS = 0.3

# 旧域 secid 形式输入（"116.00700"）：保留为非 US 分支；US 走共用规范化
_SECID_RE = LEGACY_SECID_FORM

# US 批切分：单批最多 20 个 secid，一次调用最多 3 批（MCP 上限 50 → 20/20/10）
US_QUOTE_BATCH_SIZE = 20
US_QUOTE_MAX_BATCHES = 3


class AllSourcesUnavailable(Exception):
    """failover 链上所有源都失败，且本地无任何快照可降级。"""

    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors) or "no provider attempted")
        self.errors = errors


@dataclass
class MarketDataSettings:
    quote_ttl_open: float = 10.0  # 盘中缓存秒
    quote_ttl_closed: float = 600.0  # 收盘后缓存秒
    breaker_threshold: int = 3  # 连续失败多少次进入冷却
    breaker_cooldown: float = 60.0  # 冷却秒
    retries_per_source: int = 1  # 同源快速重试次数（不含首次）


class CircuitBreaker:
    """连续失败计数熔断：达到阈值进入冷却，冷却期满半开恢复（A/H 旧域）。"""

    def __init__(self, threshold: int, cooldown: float) -> None:
        self._threshold = threshold
        self._cooldown = cooldown
        self._failures = 0
        self._open_until = 0.0

    def available(self) -> bool:
        return time.monotonic() >= self._open_until

    def record_success(self) -> None:
        self._failures = 0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self._threshold:
            self._open_until = time.monotonic() + self._cooldown
            self._failures = 0
            logger.warning(
                "provider circuit opened for %.0fs", self._cooldown
            )


@dataclass(frozen=True)
class BreakerPermit:
    """一次源调用的熔断许可：``probe`` 表示这是半开期的唯一探针。"""

    probe: bool


class USCircuitBreaker:
    """US 域熔断桶（按 ``(domain, provider.name)`` 由服务实例分桶）。

    普通失败按一次源调用记数，连续达阈值进入冷却；冷却内跳过；期满半开，
    每个桶只允许一个 in-flight 探针——探针成功关闭熔断、失败重开。非探针的
    在途结果不能提前关闭已开熔断。429/本地限流不计入（调用方不调 record）。
    """

    def __init__(
        self,
        threshold: int,
        cooldown: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = threshold
        self._cooldown = cooldown
        self._clock = clock
        self._failures = 0
        self._open_until = 0.0
        self._probe_inflight = False

    def available(self) -> bool:
        """闭态或半开（有探针名额）时为 True；仅供观测/测试。"""
        return self._clock() >= self._open_until

    def is_open(self) -> bool:
        return self._clock() < self._open_until

    def acquire(self) -> BreakerPermit | None:
        """取得调用许可；熔断中（含探针已被占用）返回 None。"""
        now = self._clock()
        if now < self._open_until:
            return None
        if self._open_until > 0.0:
            # 半开：冷却已期满但尚未被探针关闭
            if self._probe_inflight:
                return None
            self._probe_inflight = True
            return BreakerPermit(probe=True)
        return BreakerPermit(probe=False)

    def record_success(self, permit: BreakerPermit) -> None:
        if permit.probe:
            self._open_until = 0.0
            self._failures = 0
            self._probe_inflight = False
            logger.info("us provider probe succeeded; circuit closed")
            return
        if self._open_until == 0.0:
            self._failures = 0

    def record_failure(self, permit: BreakerPermit) -> None:
        if permit.probe:
            self._open_until = self._clock() + self._cooldown
            self._failures = 0
            self._probe_inflight = False
            logger.warning("us provider probe failed; circuit re-opened for %.0fs", self._cooldown)
            return
        if self._open_until > 0.0:
            return  # 非探针在途结果：不提前关闭，也不重复延长
        self._failures += 1
        if self._failures >= self._threshold:
            self._open_until = self._clock() + self._cooldown
            self._failures = 0
            logger.warning("us provider circuit opened for %.0fs", self._cooldown)


def cn_market_open(now: datetime) -> bool:
    """A股交易时段。仅按星期与钟点判断；节假日误判只影响 TTL 长短，无害。"""
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return (570 <= minutes <= 690) or (780 <= minutes <= 900)  # 9:30-11:30 / 13:00-15:00


def hk_market_open(now: datetime) -> bool:
    if now.weekday() >= 5:
        return False
    minutes = now.hour * 60 + now.minute
    return (570 <= minutes <= 720) or (780 <= minutes <= 960)  # 9:30-12:00 / 13:00-16:00


def quote_ttl_seconds(
    secid: str,
    settings: MarketDataSettings,
    *,
    now: datetime | None = None,
) -> float:
    """按 secid 市场与可注入的统一时刻决定 TTL；US 用美东常规时段判定。"""
    market = secid.split(".", 1)[0]
    if now is None:
        now_cst = datetime.now(_CST)
    else:
        now_cst = now.astimezone(_CST)
    if market in ("1", "0") and cn_market_open(now_cst):
        return settings.quote_ttl_open
    if market in ("116", "100") and hk_market_open(now_cst):
        return settings.quote_ttl_open
    if is_us_market(market) and us_market_open(now_cst):
        return settings.quote_ttl_open
    return settings.quote_ttl_closed


@dataclass
class QuoteOutcome:
    """get_stock_quotes 的输出契约。"""

    quotes: list[dict[str, object]] = field(default_factory=list)
    unresolved: list[dict[str, object]] = field(default_factory=list)
    degraded: bool = False  # 有任何一条来自 stale 快照即为 True


class QuoteService:
    def __init__(
        self,
        store: MarketStore,
        providers: list[QuoteProvider],
        settings: MarketDataSettings | None = None,
        suggest_provider: SearchProvider | None = None,
        *,
        resolver: InstrumentResolver | None = None,
        us_providers: Sequence[QuoteProvider] | None = None,
    ) -> None:
        self._store = store
        self._providers = providers
        self._settings = settings or MarketDataSettings()
        self._suggest = suggest_provider
        self._breakers = {
            p.name: CircuitBreaker(
                self._settings.breaker_threshold,
                self._settings.breaker_cooldown,
            )
            for p in providers
        }
        # US 链默认复用同一组 provider 实例（facade 显式注入 US 链）
        self._us_providers: list[QuoteProvider] = (
            list(us_providers) if us_providers is not None else list(providers)
        )
        self._us_breakers = {
            p.name: USCircuitBreaker(
                self._settings.breaker_threshold, self._settings.breaker_cooldown
            )
            for p in self._us_providers
        }
        self._resolver = resolver or InstrumentResolver(store, suggest_provider)
        self._cache: dict[str, tuple[Quote, float]] = {}

    @property
    def resolver(self) -> InstrumentResolver:
        return self._resolver

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------

    async def _resolve(
        self, symbols: list[str]
    ) -> tuple[dict[str, Instrument], list[dict[str, object]]]:
        """共享 resolver 解析：唯一候选解析成功；多候选 ambiguous；空 not_found。"""
        resolved: dict[str, Instrument] = {}
        unresolved: list[dict[str, object]] = []
        lookups = await self._resolver.lookup_batch(symbols)
        for sym, lookup in zip(symbols, lookups):
            inst = lookup.resolved
            if inst is not None:
                resolved[sym] = inst
            elif lookup.candidates:
                unresolved.append(
                    {
                        "symbol": sym,
                        "reason": "ambiguous",
                        "candidates": [_inst_dict(i) for i in lookup.candidates[:5]],
                    }
                )
            else:
                if lookup.note:
                    logger.info("resolve %r: %s", sym, lookup.note)
                unresolved.append(
                    {"symbol": sym, "reason": "not_found", "candidates": []}
                )
        return resolved, unresolved

    # ------------------------------------------------------------------
    # 行情获取
    # ------------------------------------------------------------------

    async def get_quotes(self, symbols: list[str]) -> QuoteOutcome:
        resolved, unresolved = await self._resolve(symbols)

        # 保持输入顺序输出；同 secid 可能被多个 symbol 命中，只拉一次
        secid_of: dict[str, str] = {
            sym: inst.secid for sym, inst in resolved.items()
        }
        outcome = QuoteOutcome(unresolved=unresolved)
        fresh_by_secid: dict[str, dict[str, object]] = {}

        needed_legacy: list[str] = []
        needed_us: list[str] = []
        for secid in dict.fromkeys(secid_of.values()):  # 去重且保序
            cached = self._cache.get(secid)
            if cached is not None and cached[1] > time.monotonic():
                fresh_by_secid[secid] = _quote_dict(cached[0], stale=False)
            elif is_us_secid(secid):
                needed_us.append(secid)
            else:
                needed_legacy.append(secid)

        # 两域互不丢行：一边全部失败仍交付另一边结果；失败域的 symbol 以
        # sources_unavailable 显式暴露，只有所有已解析 secid 都拿不到行才整体报错
        failed_secids: set[str] = set()
        domain_errors: list[str] = []
        for domain, needed in (("legacy", needed_legacy), ("us", needed_us)):
            if not needed:
                continue
            try:
                if domain == "legacy":
                    fetched, degraded = await self._fetch_with_failover(needed)
                else:
                    fetched, degraded = await self._fetch_us_quotes(needed)
            except AllSourcesUnavailable as exc:
                domain_errors.extend(exc.errors)
                failed_secids.update(needed)
                logger.warning(
                    "domain=quote %s sources unavailable for %d symbols: %s",
                    domain, len(needed), "; ".join(exc.errors),
                )
                continue
            fresh_by_secid.update(fetched)
            outcome.degraded = outcome.degraded or degraded
        if failed_secids and not fresh_by_secid:
            raise AllSourcesUnavailable(domain_errors)

        for sym in symbols:
            secid = secid_of.get(sym)
            if secid is None:
                continue  # 解析失败的已在 unresolved 中
            if secid in fresh_by_secid:
                outcome.quotes.append(fresh_by_secid[secid])
            elif secid in failed_secids:
                outcome.unresolved.append(
                    {"symbol": sym, "reason": "sources_unavailable", "candidates": []}
                )
            else:
                # 上游未返回该 secid 且本地无快照：显式暴露，不静默跳过
                outcome.unresolved.append(
                    {"symbol": sym, "reason": "no_data", "candidates": []}
                )
        return outcome

    async def _fetch_with_failover(
        self, secids: list[str]
    ) -> tuple[dict[str, dict[str, object]], bool]:
        """沿 failover 链拉取；部分覆盖时下一源只补缺失项。

        主源响应正常但缺个别 secid（如东财不覆盖某指数）不算源失败，
        不触发熔断，但缺失项会继续走下一源补拉；全部源失败时显式降级
        到本地快照。
        """
        errors: list[str] = []
        result: dict[str, Quote] = {}
        pending = list(secids)

        for provider in self._providers:
            if not pending:
                break
            breaker = self._breakers[provider.name]
            if not breaker.available():
                errors.append(f"[{provider.name}] circuit open, skipped")
                continue

            fetched: dict[str, Quote] = {}
            for attempt in range(self._settings.retries_per_source + 1):
                try:
                    fetched = await provider.fetch_quotes(pending)
                    break
                except ProviderError as exc:
                    errors.append(str(exc))
                    if attempt < self._settings.retries_per_source:
                        await asyncio.sleep(RETRY_BACKOFF_SECONDS)

            if fetched:
                breaker.record_success()
                result.update(fetched)
                pending = [s for s in pending if s not in fetched]
            else:
                breaker.record_failure()

        if result:
            self._write_cache(result)
            await asyncio.to_thread(
                self._store.upsert_snapshots, list(result.values())
            )
            return _quotes_to_dicts(result, stale=False), False

        # 全部源失败：显式 stale 降级（有快照才有得降）
        snapshots = await asyncio.to_thread(
            self._store.get_snapshots, secids
        )
        if snapshots:
            logger.warning(
                "all quote sources failed, returning %d stale snapshots: %s",
                len(snapshots),
                "; ".join(errors),
            )
            return snapshots, True
        raise AllSourcesUnavailable(errors)

    # ------------------------------------------------------------------
    # US 域
    # ------------------------------------------------------------------

    async def _fetch_us_quotes(
        self, secids: list[str]
    ) -> tuple[dict[str, dict[str, object]], bool]:
        """US 批：按输入顺序切片（≤20/批、≤3 批）并发；缺项交备源；仍缺查本地旧快照。

        返回 ``(secid -> row, degraded)``。只有没有任何可返回行且源均不可用时
        才抛 :class:`AllSourcesUnavailable`；可解析的正常空响应而无快照时返回空
        dict（上层按 no_data 暴露）。缓存落库与 TTL 只写新回包，stale 快照不进入
        新鲜内存缓存。
        """
        batches = [
            secids[i : i + US_QUOTE_BATCH_SIZE]
            for i in range(0, len(secids), US_QUOTE_BATCH_SIZE)
        ][:US_QUOTE_MAX_BATCHES]
        outcomes = await asyncio.gather(
            *(self._fetch_us_batch(batch) for batch in batches)
        )
        result: dict[str, Quote] = {}
        errors: list[str] = []
        any_normal = False
        for fetched, batch_errors, normal in outcomes:
            result.update(fetched)
            errors.extend(batch_errors)
            any_normal = any_normal or normal

        if result:
            self._write_cache(result)
            await asyncio.to_thread(
                self._store.upsert_snapshots, list(result.values())
            )

        missing = [s for s in secids if s not in result]
        stale = (
            await asyncio.to_thread(self._store.get_snapshots, missing)
            if missing
            else {}
        )
        if not result and not stale:
            if any_normal:
                return {}, False  # 正常空响应：上层按 no_data 暴露
            raise AllSourcesUnavailable(errors)
        if stale:
            logger.warning(
                "us quote sources unavailable for %d symbols; returning stale "
                "snapshots: %s",
                len(stale),
                "; ".join(errors),
            )
        rows = _quotes_to_dicts(result, stale=False)
        rows.update(stale)
        return rows, bool(stale)

    async def _fetch_us_batch(
        self, batch: list[str]
    ) -> tuple[dict[str, Quote], list[str], bool]:
        """单批沿 US 链：一个批只把缺失项发给备源；返回 (fetched, errors, any_normal)。"""
        errors: list[str] = []
        result: dict[str, Quote] = {}
        pending = list(batch)
        any_normal = False

        for provider in self._us_providers:
            if not pending:
                break
            breaker = self._us_breakers[provider.name]
            permit = breaker.acquire()
            if permit is None:
                errors.append(f"[{provider.name}] circuit open, skipped")
                logger.info(
                    "domain=quote us provider=%s skipped (circuit open) affected=%d",
                    provider.name,
                    len(pending),
                )
                continue
            try:
                fetched, batch_errors, normal, last_exc = await self._call_us_provider(
                    provider, pending, self._settings.retries_per_source
                )
            except BaseException:
                # 取消/未知异常：探针名额必须释放，否则半开永久卡死
                if permit.probe:
                    breaker.record_failure(permit)
                raise
            errors.extend(batch_errors)
            if fetched is None:
                counted = last_exc is None or last_exc.counts_toward_breaker
                if counted or permit.probe:
                    breaker.record_failure(permit)
                    logger.warning(
                        "domain=quote operation=quotes provider=%s failed affected=%d",
                        provider.name,
                        len(pending),
                    )
                else:
                    logger.warning(
                        "domain=quote operation=quotes provider=%s rate limited "
                        "affected=%d; switching source without breaker count",
                        provider.name,
                        len(pending),
                    )
                continue
            breaker.record_success(permit)
            any_normal = any_normal or normal
            if fetched:
                result.update(fetched)
                pending = [s for s in pending if s not in fetched]
                if provider is not self._us_providers[0]:
                    logger.info(
                        "domain=quote operation=quotes provider=%s backup took over "
                        "affected=%d",
                        provider.name,
                        len(fetched),
                    )
            else:
                logger.info(
                    "domain=quote operation=quotes provider=%s returned no rows for "
                    "affected=%d; trying next source",
                    provider.name,
                    len(pending),
                )
        return result, errors, any_normal

    async def _call_us_provider(
        self, provider: QuoteProvider, secids: list[str], retries: int
    ) -> tuple[dict[str, Quote] | None, list[str], bool, ProviderError | None]:
        """带同源重试的单次源调用：临时性失败首试 + 0.3s 后重试 1 次；其余立即切源。

        返回 ``(fetched, errors, normal, last_exc)``；``normal`` 表示源正常响应。
        非 ``ProviderError`` 的异常（解析器缺陷、畸形包触发的溢出等）按不可重试
        schema 失败处理并计入熔断，绝不从 ``gather`` 冒出而丢掉同批正常行。
        """
        errors: list[str] = []
        last_exc: ProviderError | None = None
        for attempt in range(retries + 1):
            try:
                fetched = await provider.fetch_quotes(secids)
                return fetched, errors, True, last_exc
            except ProviderError as exc:
                errors.append(str(exc))
                last_exc = exc
                if not exc.retryable:
                    break
                if attempt < retries:
                    await asyncio.sleep(RETRY_BACKOFF_SECONDS)
            except Exception as exc:
                exc = ProviderError(provider.name, f"schema: unexpected {type(exc).__name__}: {exc}", retryable=False)
                logger.warning("domain=quote provider=%s unexpected error: %r", provider.name, exc)
                errors.append(str(exc))
                last_exc = exc
                break
        return None, errors, False, last_exc

    def _write_cache(self, quotes: dict[str, Quote]) -> None:
        now = time.monotonic()
        now_dt = datetime.now(timezone.utc)
        for secid, quote in quotes.items():
            ttl = quote_ttl_seconds(secid, self._settings, now=now_dt)
            self._cache[secid] = (quote, now + ttl)


def _inst_dict(inst: Instrument) -> dict[str, object]:
    return {
        "secid": inst.secid,
        "symbol": inst.symbol,
        "name": inst.name,
        "market": inst.market,
        "asset_type": inst.asset_type,
    }


def _quote_dict(quote: Quote, stale: bool) -> dict[str, object]:
    d = quote.to_dict()
    d["stale"] = stale
    if stale:
        d["as_of"] = d["market_time"]
    return d


def _quotes_to_dicts(
    quotes: dict[str, Quote], stale: bool
) -> dict[str, dict[str, object]]:
    return {secid: _quote_dict(q, stale) for secid, q in quotes.items()}
