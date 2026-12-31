"""历史日K服务：按需拉取落库、多源 failover、增量合并、除权检测重拉。

落库的是前复权（fqt=1）序列。前复权价格在分红除权后整段变化，因此
每次增量补拉时先比对重叠日期的收盘价：**早于本地最新一根**的日期对不上
说明发生除权（或上游修正数据），删除该 secid 全部本地日K、以新拉序列
重建；仅本地最新一根对不上（盘中未收盘价变动、收盘后修正）只做覆盖
更新，不触发重建。

除权重拉要求全量序列；主源（东财）不可用时备源（腾讯）单次仅约 800
根，若不足以覆盖现有本地序列则放弃重建并返回 ``degraded: true`` +
``warning``（复权保护：宁可返回带降级标记的旧序列，也不把长短不一、复权
基准不同的两段序列拼在一起），TTL 命中期间降级标记持续可见。

所有源失败时：本地有数据返回 ``degraded: true`` 的缓存结果，本地无数据
或请求区间与缓存无交集返回结构化 ``error``（与行情侧 stale 契约一致，
不静默降级、不用 count=0 假装无历史）。

美股（news#37 §4.2）：``get_history`` 先分 US/legacy，legacy 走原算法
（保留 ``_beijing_today``、``_market_open_for`` 测试锚点）。US 走
``_get_us_history``：美东日期（``today_et`` / ``us_expected_trade_date``）、
按 secid 的进程内 async 锁、TTL 限频刷新（收盘后 16:05 定稿窗口内按盘中
TTL 轮询）、收盘定稿（``finalized_through`` 只由本次实际写入且已过定稿点的
bar 推进）、腾讯有界冷启动（``limited``）与主源全量补齐、按 USD 精度容差的
可信增量合并与全覆盖硬条件整段替换。元数据 ``history_us:{secid}`` 与有效
bars 在同一 SQLite 事务提交。结果不添加新的 history 顶层键。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING

from src.marketdata.market_time import (
    to_us_eastern,
    us_expected_trade_date,
    us_kline_finalize_instant,
    us_kline_finalized,
    us_today,
)
from src.marketdata.models import KlineBar, USHistoryState
from src.marketdata.providers.base import ProviderError
from src.marketdata.quotes import (
    RETRY_BACKOFF_SECONDS,
    CircuitBreaker,
    MarketDataSettings,
    USCircuitBreaker,
    cn_market_open,
    hk_market_open,
    quote_ttl_seconds,
)
from src.marketdata.symbols import is_us_secid

if TYPE_CHECKING:
    from src.marketdata.providers.base import HistoryProvider
    from src.marketdata.store import MarketStore

logger = logging.getLogger(__name__)

_CST = timezone(timedelta(hours=8))

# 东财单次 kline 拉取上限（实测贵州茅台全史 6009 根可一次取回）
FULL_HISTORY_LMT = 6500
_OVERLAP_CHECK_BARS = 2

# US 已完成 bar 的报价格式精度差（美元）：不超过视为同一收盘价
US_CLOSE_TOLERANCE = 0.005000001
# US failover 全部失败后，每个 secid 缓存失败状态 10 秒（命中仍带 degraded）
US_FAILURE_CACHE_SECONDS = 10.0
# 收盘定稿轮询窗口：目标 bar 缺失或未定稿时，从 ET 16:00 收盘起（定稿点前
# 300s）到 16:05 定稿点后 300s 按盘中 TTL 轮询，窗口外回落到收盘 TTL
US_FINALIZE_POLL_WINDOW_SECONDS = 300.0
US_FINALIZE_POLL_LEAD_SECONDS = 300.0
TENCENT_PROVIDER_NAME = "tencent"


def _beijing_today() -> str:
    return datetime.now(_CST).date().isoformat()


def _market_open_for(secid: str) -> bool:
    market = secid.split(".", 1)[0]
    now = datetime.now(_CST)
    if market in ("1", "0"):
        return cn_market_open(now)
    return hk_market_open(now)


class KlineService:
    def __init__(
        self,
        store: MarketStore,
        providers: list[HistoryProvider],
        settings: MarketDataSettings | None = None,
        *,
        us_providers: Sequence[HistoryProvider] | None = None,
    ) -> None:
        self._store = store
        self._providers = providers
        self._settings = settings or MarketDataSettings()
        self._breakers = {
            p.name: CircuitBreaker(
                self._settings.breaker_threshold,
                self._settings.breaker_cooldown,
            )
            for p in providers
        }
        self._us_providers: list[HistoryProvider] = (
            list(us_providers) if us_providers is not None else list(providers)
        )
        self._us_breakers = {
            p.name: USCircuitBreaker(
                self._settings.breaker_threshold, self._settings.breaker_cooldown
            )
            for p in self._us_providers
        }
        # 按 secid 的进程内 async 锁（绑定当前事件循环，跨循环自动重建）
        self._us_locks: dict[str, tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}
        self._us_refresh_at: dict[str, float] = {}
        self._us_backfill_at: dict[str, float] = {}
        self._us_fail_at: dict[str, float] = {}
        # 最近一次尾部刷新未成功写入的原因（warning, errors），按 secid；TTL 命中期间持续带 degraded
        self._us_last_failure: dict[str, tuple[str | None, list[str]]] = {}
        # 旧区间全量补齐失败的原因，按 secid，单独由补齐 TTL 管理（不阻断尾部刷新）
        self._us_backfill_failure: dict[str, tuple[str | None, list[str]]] = {}
        # 测试可注入的“当前时刻”与单调时钟（TTL / 失败缓存判定）
        self._now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)
        self._mono: Callable[[], float] = time.monotonic

    # ------------------------------------------------------------------
    # failover 拉取（legacy）
    # ------------------------------------------------------------------

    async def _fetch_klines(
        self, secid: str, lmt: int
    ) -> tuple[list[KlineBar] | None, list[str]]:
        """沿 failover 链拉取。

        返回 ``(bars, errors)``：bars 为 None 表示所有源都失败（errors
        非空）；空列表表示源正常但上游无该标的数据。成功立即返回，
        不再尝试后续源。
        """
        errors: list[str] = []
        for provider in self._providers:
            breaker = self._breakers[provider.name]
            if not breaker.available():
                errors.append(f"[{provider.name}] circuit open, skipped")
                continue
            fetched: list[KlineBar] | None = None
            for attempt in range(self._settings.retries_per_source + 1):
                try:
                    fetched = await provider.fetch_klines(secid, lmt=lmt)
                    break
                except ProviderError as exc:
                    errors.append(str(exc))
                    if attempt < self._settings.retries_per_source:
                        await asyncio.sleep(RETRY_BACKOFF_SECONDS)
            if fetched is None:
                breaker.record_failure()
                continue
            breaker.record_success()
            return fetched, errors
        return None, errors

    # ------------------------------------------------------------------
    # 查询入口
    # ------------------------------------------------------------------

    async def get_history(
        self,
        secid: str,
        start: str | None = None,
        end: str | None = None,
        limit: int = 500,
    ) -> dict[str, object]:
        """返回区间日K（升序、最多 limit 根），必要时先补拉落库。"""
        if is_us_secid(secid):
            async with self._us_lock(secid):
                return await self._get_us_history(secid, start, end, limit)
        return await self._get_legacy_history(secid, start, end, limit)

    async def _get_legacy_history(
        self,
        secid: str,
        start: str | None,
        end: str | None,
        limit: int,
    ) -> dict[str, object]:
        today = _beijing_today()
        effective_end = min(end, today) if end else today
        degraded = False
        warning: str | None = None

        local_max = await asyncio.to_thread(self._store.max_kline_date, secid)
        if local_max is None:
            bars, errors = await self._fetch_klines(secid, FULL_HISTORY_LMT)
            if bars is None:
                return {
                    "error": (
                        "所有日K源不可用，且本地无缓存；请稍后重试。"
                        f"详情: {'; '.join(errors) or 'no provider attempted'}"
                    )
                }
            if not bars:
                return {"error": f"上游无 {secid} 的日K数据"}
            inserted = await asyncio.to_thread(self._store.insert_klines, bars)
            logger.info(
                "kline full fetch %s: %d bars inserted", secid, inserted
            )
        elif local_max < effective_end or (
            local_max == today and _market_open_for(secid)
        ):
            # 缺口增量；或当日盘中快照需要刷新（收盘价未定）
            days = max(
                (datetime.fromisoformat(effective_end)
                 - datetime.fromisoformat(local_max)).days,
                0,
            )
            lmt = min(int(days * 1.6) + 30, FULL_HISTORY_LMT)
            new_bars, errors = await self._fetch_klines(secid, lmt)
            if new_bars is None:
                # 增量失败但有本地数据：显式降级，不静默返回旧数据
                degraded = True
                logger.warning(
                    "kline incremental fetch failed for %s: %s",
                    secid,
                    "; ".join(errors),
                )
            else:
                rebuild = await asyncio.to_thread(
                    _needs_rebuild, self._store, secid, new_bars
                )
                if rebuild:
                    full, _full_errors = await self._fetch_klines(
                        secid, FULL_HISTORY_LMT
                    )
                    local_count = await asyncio.to_thread(
                        self._store.count_klines, secid
                    )
                    if full is not None and len(full) >= local_count:
                        await asyncio.to_thread(
                            self._store.replace_klines, secid, full
                        )
                        action = "replaced"
                    else:
                        # 全量重拉失败或备源覆盖不足：保留旧序列并提示，
                        # 不把新旧复权基准的序列混排
                        action = "rebuild-skipped"
                        warning = (
                            "检测到除权，但全量重拉失败或备源覆盖不足，"
                            "本地序列可能未复权"
                        )
                else:
                    await asyncio.to_thread(
                        self._store.upsert_klines, new_bars
                    )
                    action = "merged"
                logger.info(
                    "kline incremental fetch %s: %d bars %s",
                    secid,
                    len(new_bars),
                    action,
                )

        bars = await asyncio.to_thread(
            self._store.select_klines, secid, start, effective_end
        )
        return _format_result(secid, bars, limit, degraded=degraded, warning=warning)

    # ------------------------------------------------------------------
    # US 历史路径
    # ------------------------------------------------------------------

    def _us_lock(self, secid: str) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        entry = self._us_locks.get(secid)
        if entry is None or entry[0] is not loop:
            entry = (loop, asyncio.Lock())
            self._us_locks[secid] = entry
        return entry[1]

    def _us_in_failure_cache(self, secid: str) -> bool:
        last_fail = self._us_fail_at.get(secid)
        return last_fail is not None and self._mono() - last_fail < US_FAILURE_CACHE_SECONDS

    def _record_us_failure(
        self, secid: str, errors: list[str], *, warning: str | None = None
    ) -> None:
        """记录一次未成功写入：10 秒内不盲拉，TTL 命中期间持续带 degraded。"""
        self._us_fail_at[secid] = self._mono()
        self._us_last_failure[secid] = (warning, list(errors))

    def _clear_us_failure(self, secid: str) -> None:
        self._us_fail_at.pop(secid, None)
        self._us_last_failure.pop(secid, None)

    def _us_unavailable_error(
        self,
        secid: str,
        errors: list[str],
        *,
        local_min: str | None,
        local_max: str | None,
        limited: bool,
        range_text: str,
    ) -> dict[str, object]:
        """结构化不可用响应（绝不返回 count=0 假装无历史）。"""
        if local_min is None:
            # 本地完全没有缓存（空库的保守默认状态可能带 limited，但无序列可指）
            return {
                "error": (
                    f"{secid} 所有日K源不可用，且本地无缓存；请稍后重试。"
                    f"详情: {'; '.join(errors) or 'no provider attempted'}"
                )
            }
        if limited:
            return {
                "error": (
                    f"{secid} 本地仅有备源有限序列（{local_min}~{local_max}），"
                    f"请求区间 {range_text} 无覆盖且主源日K源当前不可用；请稍后重试"
                )
            }
        return {
            "error": (
                f"{secid} 日K源当前不可用，请求区间 {range_text} 内本地无缓存"
                f"（本地仅有 {local_min}~{local_max}）；请稍后重试。"
                f"详情: {'; '.join(errors) or 'no provider attempted'}"
            )
        }

    def _us_refresh_ttl(
        self, secid: str, now: datetime, poll_date: str | None
    ) -> float:
        """按 secid 的刷新 TTL：收盘定稿轮询窗口内按盘中 TTL，其余按开盘状态。

        ``poll_date`` 是正在等待收盘 bar 的交易日（本地尾日未定稿，或目标日
        尚无 bar）。窗口从该日 ET 16:00 收盘起、到 16:05 定稿点后
        ``US_FINALIZE_POLL_WINDOW_SECONDS`` 止：收盘后到定稿点之间上游可能
        尚未给出当日 bar，也按盘中 TTL 轮询，使 16:05 起首次可得的当日 bar
        能被及时取回，而不是等满收盘 TTL。
        """
        base = quote_ttl_seconds(secid, self._settings, now=now)
        if poll_date is None:
            return base
        try:
            threshold = us_kline_finalize_instant(poll_date)
        except ValueError:
            return base
        elapsed = (now - threshold).total_seconds()
        if -US_FINALIZE_POLL_LEAD_SECONDS <= elapsed <= US_FINALIZE_POLL_WINDOW_SECONDS:
            return min(self._settings.quote_ttl_open, self._settings.quote_ttl_closed)
        return base

    def _us_refresh_due(
        self, secid: str, now: datetime, *, poll_date: str | None = None
    ) -> bool:
        """按 secid 的 TTL 限频；尾部刷新失败窗口期内不再盲拉（调用方据此带 degraded）。

        ``poll_date``：本地最新 bar 尚未定稿的日期，或尚未有 bar 的目标日；
        收盘定稿轮询窗口内用盘中 TTL，使收盘版能及时落库。
        """
        if self._us_in_failure_cache(secid):
            return False
        last = self._us_refresh_at.get(secid)
        if last is None:
            return True
        return self._mono() - last >= self._us_refresh_ttl(secid, now, poll_date)

    def _us_backfill_due(self, secid: str) -> bool:
        """旧区间全量补齐按收盘 TTL 单独限频（与尾部刷新的失败窗口互不影响）。"""
        last = self._us_backfill_at.get(secid)
        return last is None or self._mono() - last >= self._settings.quote_ttl_closed

    async def _get_us_history(
        self,
        secid: str,
        start: str | None,
        end: str | None,
        limit: int,
    ) -> dict[str, object]:
        now = self._now()
        today_et = us_today(now).isoformat()
        effective_end = min(end, today_et) if end else today_et
        target = min(effective_end, us_expected_trade_date(now).isoformat())
        degraded = False
        warning: str | None = None
        range_text = f"{start or '最早'}~{effective_end}"

        if start is not None and start > effective_end:
            # 开始日在 effective_end 之后：合法空
            return _format_result(secid, [], limit)

        local_min, local_max, local_count = await asyncio.to_thread(
            self._store.kline_date_bounds, secid
        )
        state = await asyncio.to_thread(self._store.get_us_history_state, secid)

        if local_count == 0:
            last_failure = self._us_last_failure.get(secid)
            if self._us_in_failure_cache(secid) and last_failure is not None:
                # 冷缓存：10 秒失败窗口内不重复盲拉（含排队等锁后到达的请求）
                return self._us_unavailable_error(
                    secid, last_failure[1], local_min=None, local_max=None,
                    limited=state.limited, range_text=range_text,
                )
            self._us_refresh_at[secid] = self._mono()
            bars, source, errors = await self._fetch_us_klines(secid, FULL_HISTORY_LMT)
            if bars is None:
                self._record_us_failure(secid, errors)
                return self._us_unavailable_error(
                    secid, errors, local_min=None, local_max=None,
                    limited=state.limited, range_text=range_text,
                )
            if not bars:
                return {"error": f"上游无 {secid} 的日K数据"}
            bars = [b for b in bars if b.trade_date <= today_et]
            if not bars:
                return {"error": f"上游无 {secid} 的日K数据"}
            limited = source == TENCENT_PROVIDER_NAME
            new_state = USHistoryState(
                limited=limited,
                finalized_through=_finalized_through([b.trade_date for b in bars], None, now, target),
            )
            await asyncio.to_thread(
                self._store.insert_klines, bars, us_state=new_state
            )
            self._clear_us_failure(secid)
            logger.info(
                "domain=history operation=full provider=%s secid=%s bars=%d limited=%s",
                source,
                secid,
                len(bars),
                limited,
            )
            local_min, local_max = bars[0].trade_date, bars[-1].trade_date
            state = new_state
        else:
            local_max_s = local_max or ""
            pending_final = state.finalized_through != local_max
            range_reaches_tail = effective_end >= local_max_s
            if range_reaches_tail and (local_max_s < target or pending_final):
                # 正在等待收盘 bar 的日期：目标日尚无 bar 时按目标日算定稿轮询窗口
                poll_date = target if local_max_s < target else (local_max_s if pending_final else None)
                if self._us_refresh_due(secid, now, poll_date=poll_date):
                    days = _days_between(local_max_s or target, target)
                    lmt = min(int(days * 1.6) + 30, FULL_HISTORY_LMT)
                    self._us_refresh_at[secid] = self._mono()
                    bars, source, errors = await self._fetch_us_klines(secid, lmt)
                    if bars is None:
                        self._record_us_failure(secid, errors)
                        degraded = True
                        warning = None
                        logger.warning(
                            "domain=history operation=incremental secid=%s failed: %s",
                            secid,
                            "; ".join(errors),
                        )
                    elif bars:
                        bars = [b for b in bars if b.trade_date <= today_et]
                        if bars:
                            action, warning = await self._merge_us_incremental(
                                secid, bars, source, now, target, state,
                                local_min, local_max, local_count,
                            )
                            logger.info(
                                "domain=history operation=incremental provider=%s "
                                "secid=%s bars=%d action=%s",
                                source, secid, len(bars), action,
                            )
                            if action == "rebuild-skipped":
                                # 复权保护拒绝了重建：缓存序列原样返回，但必须带降级标记
                                self._record_us_failure(secid, [], warning=warning)
                            else:
                                self._clear_us_failure(secid)
                    else:
                        # 正常空响应：源已恢复；若此前是拉取失败（而非写入被拒）则解除降级
                        last_failure = self._us_last_failure.get(secid)
                        if last_failure is not None and last_failure[1]:
                            self._clear_us_failure(secid)
                    # 仍未成功写入（拉取失败 / 复权保护拒绝重建）：降级标记持续可见
                    last_failure = self._us_last_failure.get(secid)
                    if last_failure is not None:
                        degraded = True
                        warning = last_failure[0]
                else:
                    last_failure = self._us_last_failure.get(secid)
                    if last_failure is not None:
                        # TTL 命中：上次未成功写入的状态持续可见，不假装已恢复
                        degraded = True
                        warning = last_failure[0]
            # 请求区间不触及尾部：已完成的缓存 bar 原样返回

        # 备源有界序列：请求区间超出已知范围时按收盘 TTL 对主源发起一次全量补齐。
        # 补齐失败只记入补齐状态（按补齐 TTL 重试），不写入尾部刷新的失败窗口，
        # 否则旧区间的一次失败会阻断本可成功的近期定稿刷新
        if state.limited:
            count_in_range = await asyncio.to_thread(
                self._store.count_klines_range, secid, start, effective_end
            )
            if _needs_backfill(start, effective_end, limit, local_min or "", count_in_range):
                if self._us_backfill_due(secid):
                    self._us_backfill_at[secid] = self._mono()
                    full, fsource, _errors = await self._fetch_us_klines(
                        secid, FULL_HISTORY_LMT, require_full=True
                    )
                    if full:
                        full = [b for b in full if b.trade_date <= today_et]
                        local_dates = await asyncio.to_thread(
                            self._store.kline_dates, secid
                        )
                        if _covers(full, local_dates, local_min or "", local_max or ""):
                            new_state = USHistoryState(
                                limited=False,
                                finalized_through=_finalized_through([b.trade_date for b in full], state, now, target),
                            )
                            await asyncio.to_thread(
                                self._store.replace_klines, secid, full, us_state=new_state
                            )
                            state = new_state
                            degraded = False
                            warning = None
                            self._clear_us_failure(secid)
                            self._us_backfill_failure.pop(secid, None)
                            logger.info(
                                "domain=history operation=backfill provider=%s secid=%s "
                                "bars=%d limited_cleared=True",
                                fsource, secid, len(full),
                            )
                        else:
                            self._us_backfill_failure[secid] = (
                                "主源全量补齐未覆盖本地备源序列，本地序列保持不变", list(_errors)
                            )
                    elif full is None:
                        self._us_backfill_failure[secid] = (None, list(_errors))
                if state.limited:
                    degraded = True
                    warning = (
                        "本地仅有备源有限序列（约 800 根），主源暂不可用，"
                        "更早历史待主源恢复后补齐"
                    )

        bars = await asyncio.to_thread(
            self._store.select_klines, secid, start, effective_end
        )
        if degraded and not bars:
            # 交集为空：不能用 count=0 假装无历史（备源覆盖不足与双源故障文案分别准确）
            last_failure = self._us_last_failure.get(secid) or self._us_backfill_failure.get(secid)
            return self._us_unavailable_error(
                secid,
                last_failure[1] if last_failure else [],
                local_min=local_min,
                local_max=local_max,
                limited=state.limited,
                range_text=range_text,
            )
        return _format_result(secid, bars, limit, degraded=degraded, warning=warning)

    async def _merge_us_incremental(
        self,
        secid: str,
        bars: list[KlineBar],
        source: str | None,
        now: datetime,
        target: str,
        state: USHistoryState,
        local_min: str | None,
        local_max: str | None,
        local_count: int,
    ) -> tuple[str, str | None]:
        """可信增量合并 / 全量重拉整段替换；返回 ``(action, warning)``。

        定稿状态只依据**本次实际写入**的 bar 推进：增量包缺少目标日 bar
        （只补了早期缺口）时保留待定稿，由 TTL 继续重试；本地盘中旧 bar
        不能充当收盘证据。
        """
        local_dates = await asyncio.to_thread(self._store.kline_dates, secid)
        newest_local = local_max or ""
        completed_overlap = (local_dates & {b.trade_date for b in bars}) - {newest_local}
        status = "none"
        if completed_overlap:
            local_close = {
                b.trade_date: b.close
                for b in await asyncio.to_thread(
                    self._store.select_klines, secid,
                    min(completed_overlap), max(completed_overlap),
                )
            }
            new_close = {b.trade_date: b.close for b in bars}
            mismatched = [
                d for d in completed_overlap
                if abs(local_close[d] - new_close[d]) > US_CLOSE_TOLERANCE
            ]
            status = "mismatch" if mismatched else "verified"

        if status == "verified":
            # 保留已完成的重叠缓存行；最新/盘中可覆写；未覆盖日期在验证成功后追加
            to_write = [
                b for b in bars
                if b.trade_date >= newest_local or b.trade_date not in local_dates
            ]
            if not to_write:
                return "merged", None  # 无新信息：状态原样保留
            new_state = USHistoryState(
                limited=state.limited,
                finalized_through=_finalized_through(
                    [b.trade_date for b in to_write], state, now, target
                ),
            )
            await asyncio.to_thread(
                self._store.upsert_klines, to_write, us_state=new_state
            )
            return "merged", None

        # 无可验证的已完成重叠（含本地只有一根）或重叠不一致：全量重拉，禁止盲拼
        logger.warning(
            "domain=history operation=rebuild secid=%s reason=%s coverage=%s~%s",
            secid, status, local_min, local_max,
        )
        full, fsource, errors = await self._fetch_us_klines(secid, FULL_HISTORY_LMT)
        if full and _covers(full, local_dates, local_min or "", local_max or ""):
            new_state = USHistoryState(
                limited=fsource == TENCENT_PROVIDER_NAME,
                finalized_through=_finalized_through([b.trade_date for b in full], state, now, target),
            )
            await asyncio.to_thread(
                self._store.replace_klines, secid, full, us_state=new_state
            )
            return "replaced", None
        # 较短备源序列 / 重拉失败：原表不动，带 warning，不推进 finalized
        if full is None:
            reason = "全量重拉失败"
        else:
            reason = "备源覆盖不足（短于本地序列）"
        return (
            "rebuild-skipped",
            "检测到复权基准不一致或无可验证重叠，且"
            f"{reason}，本地序列保持不变，当前数据可能未反映最新复权基准",
        )

    # ------------------------------------------------------------------
    # US failover
    # ------------------------------------------------------------------

    async def _fetch_us_klines(
        self, secid: str, lmt: int, *, require_full: bool = False
    ) -> tuple[list[KlineBar] | None, str | None, list[str]]:
        """沿 US 链拉取，返回 ``(bars, source, errors)``。

        bars 为 None 表示所有源都失败；``[]`` 表示源正常但合法空；否则为升序
        bars 与首个返回非空的源名。有效空也继续后源；若没有任何非空，存在合法
        空则 ``[]``，两者均失败才是 None。``require_full`` 只用能给出 ``lmt``
        根的源（主源补齐）。
        """
        errors: list[str] = []
        any_normal = False
        for provider in self._us_providers:
            cap = getattr(provider, "kline_max_bars", None)
            if require_full and cap is not None and cap < lmt:
                continue
            breaker = self._us_breakers[provider.name]
            permit = breaker.acquire()
            if permit is None:
                errors.append(f"[{provider.name}] circuit open, skipped")
                logger.info(
                    "domain=history provider=%s skipped (circuit open) secid=%s",
                    provider.name, secid,
                )
                continue
            try:
                bars, errs, normal, last_exc = await self._call_us_history(
                    provider, secid, lmt
                )
            except BaseException:
                if permit.probe:
                    breaker.record_failure(permit)
                raise
            errors.extend(errs)
            if bars is None:
                counted = last_exc is None or last_exc.counts_toward_breaker
                if counted or permit.probe:
                    breaker.record_failure(permit)
                    logger.warning(
                        "domain=history operation=klines provider=%s failed secid=%s",
                        provider.name, secid,
                    )
                continue
            breaker.record_success(permit)
            any_normal = any_normal or normal
            if bars:
                return bars, provider.name, errors
            logger.info(
                "domain=history operation=klines provider=%s returned no bars secid=%s; "
                "trying next source",
                provider.name, secid,
            )
        if any_normal:
            return [], None, errors
        return None, None, errors

    async def _call_us_history(
        self, provider: HistoryProvider, secid: str, lmt: int
    ) -> tuple[list[KlineBar] | None, list[str], bool, ProviderError | None]:
        errors: list[str] = []
        last_exc: ProviderError | None = None
        retries = self._settings.retries_per_source
        for attempt in range(retries + 1):
            try:
                bars = await provider.fetch_klines(secid, lmt=lmt)
                return bars, errors, True, last_exc
            except ProviderError as exc:
                errors.append(str(exc))
                last_exc = exc
                if not exc.retryable:
                    break
                if attempt < retries:
                    await asyncio.sleep(RETRY_BACKOFF_SECONDS)
            except Exception as exc:
                # 畸形包触发的非 ProviderError 异常：按不可重试 schema 失败切源
                exc = ProviderError(provider.name, f"schema: unexpected {type(exc).__name__}: {exc}", retryable=False)
                logger.warning("domain=history provider=%s unexpected error: %r", provider.name, exc)
                errors.append(str(exc))
                last_exc = exc
                break
        return None, errors, False, last_exc


def _days_between(a: str, b: str) -> int:
    return max((date.fromisoformat(b) - date.fromisoformat(a)).days, 0)


def _finalized_through(
    written: str | Sequence[str] | None,
    prev: USHistoryState | None,
    now: datetime,
    target: str,
) -> str | None:
    """由**本次实际写入**的交易日中已过 ET 16:05 定稿点（且不晚于 target）的最新一根
    推进 ``finalized_through``；只前进不后退。

    只看实际写入的 bar：增量包缺少目标日、或当日仍是盘中 bar 时，本地旧盘中
    bar 不能充当收盘证据，状态保持待定稿；冷启动包里已完成的更早交易日照常
    记为定稿。
    """
    finalized = prev.finalized_through if prev else None
    dates: list[str] = []
    if isinstance(written, str):
        dates = [written]
    elif written is not None:
        dates = [d for d in written if isinstance(d, str)]
    latest: str | None = None
    for d in dates:
        if d <= target and us_kline_finalized(now, d) and (latest is None or d > latest):
            latest = d
    if latest is None:
        return finalized
    return latest if finalized is None or latest > finalized else finalized


def _covers(
    full: Sequence[KlineBar], local_dates: set[str], local_min: str, local_max: str
) -> bool:
    """整段替换硬条件：起始日≤本地首日、结束日≥本地末日、且包含每个本地交易日。"""
    if not full:
        return False
    full_dates = {b.trade_date for b in full}
    return (
        full[0].trade_date <= local_min
        and full[-1].trade_date >= local_max
        and local_dates <= full_dates
    )


def _needs_backfill(
    start: str | None, end: str | None, limit: int, local_min: str, count_in_range: int
) -> bool:
    if start is not None and start < local_min:
        return True
    if end is not None and end < local_min:
        return True
    if start is None and limit > count_in_range:
        return True
    return False


def _format_result(
    secid: str,
    bars: list[KlineBar],
    limit: int,
    *,
    degraded: bool = False,
    warning: str | None = None,
) -> dict[str, object]:
    bars = bars[-limit:]
    result: dict[str, object] = {
        "secid": secid,
        "adjust": "qfq",
        "count": len(bars),
        "first_date": bars[0].trade_date if bars else None,
        "last_date": bars[-1].trade_date if bars else None,
        "bars": [
            {
                "date": b.trade_date,
                "open": b.open,
                "high": b.high,
                "low": b.low,
                "close": b.close,
                "volume": b.volume,
                "amount": b.amount,
            }
            for b in bars
        ],
    }
    if degraded:
        result["degraded"] = True
        result["degraded_note"] = (
            "日K上游源当前不可用，返回本地缓存（可能过期）"
        )
    if warning:
        result["warning"] = warning
    return result


def _needs_rebuild(
    store: MarketStore, secid: str, new_bars: list[KlineBar]
) -> bool:
    """除权检测（同步，由上层下放线程）。

    比对本地最近几根与新拉序列重叠日期的收盘价：**早于本地最新一根**
    的日期不一致说明前复权序列整段漂移（除权/上游修正），需要整段重建；
    仅最新一根不一致是盘中未收盘或收盘修正，由 upsert 覆盖，不算重建。
    US 按 USD 报价格式精度差（``US_CLOSE_TOLERANCE``）比较，A/H 维持 exact。
    """
    if not new_bars:
        return False
    tail = store.tail_klines(secid, _OVERLAP_CHECK_BARS)
    if not tail:
        return False
    newest_local = tail[-1].trade_date
    local_close = {b.trade_date: b.close for b in tail}
    new_close = {b.trade_date: b.close for b in new_bars}
    overlap_older = (local_close.keys() & new_close.keys()) - {newest_local}
    if is_us_secid(secid):
        mismatched = [
            d for d in overlap_older
            if abs(local_close[d] - new_close[d]) > US_CLOSE_TOLERANCE
        ]
    else:
        mismatched = [d for d in overlap_older if local_close[d] != new_close[d]]
    if mismatched:
        logger.warning(
            "kline corporate-action detected for %s on %s; rebuilding series",
            secid,
            min(mismatched),
        )
        return True
    return False


__all__ = ["KlineService", "FULL_HISTORY_LMT", "US_CLOSE_TOLERANCE", "_needs_rebuild"]
