"""股票主数据（universe）：全量列表落库、本地符号解析与共享在线解析器。

设计要点（见 docs/design-issues/marketdata-mcp-design.md）：
- 主数据同步是懒加载：超过 24h 由服务层触发重拉，无后台定时任务；
- 名称/代码/拼音解析一律走本地 instruments 表，不打上游；
- suggest 在线搜索仅作冷门标的兜底：高置信的**精确 US 候选**在三入口（含
  search）一律回写落库，断网 / 重启后仍可按 secid 离线解析；**旧域（A/H/指数）
  的搜索候选只展示不回写**，重复搜索与首次展示一致（与基线一致），模糊 /
  未验证候选永不入库。

美股扩展（news#37 §2.2）：输入只分类一次，search / quote / history 三工具
共用 :class:`InstrumentResolver`。解析顺序（本地和在线决策）：

| 输入 | 决策 |
| --- | --- |
| 美股显式 secid（``105.NVDA``/``106.BRK.B``） | 规范化索引精确查找；缺时 suggest 用东财代码，结果按完整 secid 精确筛，无精确则空。错误市场（``106.TLT``）不退回。 |
| ``CODE.US`` | 仅 ``find_by_symbol`` 的 105/106/107 精确行；缺时 suggest 查规范东财代码，仍按 US 市场及展示 symbol 全等筛。 |
| ``USCODE`` | 完整 ticker 本地精确优先；六个离线快捷拼写直接用种子；其他先在线精确查完整代码，无精确项才查剥去 ``US`` 的本地/在线精确 US 候选；探测报错保留旧非 US 拼音候选，否则未找到并引导 ``.US``；不猜剥前缀。``USO`` 精确命中压过 ``O``。 |
| 裸 US 风格代码 | ``find_by_symbol`` 精确候选在前；纯字母再合并旧拼音路径的非 US 候选（按 secid 去重、保持旧相对次序）。``JD`` 与 A 股拼音同时存在即歧义；``100.HSI/100.HSTECH`` 为精确代码。带股类后缀只精确，不走拼音。 |
| 裸纯字母仅有本地拼音候选 | 用在线结果补查是否存在精确同名 US ticker，假阳性模糊结果不合并；查到即缓存并返回歧义；在线故障保留本地 A/H 拼音能力（搜索带 note、其他入口记日志）。仅对“成功响应、无精确 US 候选”的裸拼音探测加 600 秒进程内负缓存。 |
| 裸字母/带股类的本地空查询 | 在线精确 US 优先；无精确 US 时裸无点字母保留历史非 US suggest 规则，带股类只接受精确 US；搜索可展示同前缀候选，quote/history 不把模糊 US 候选当唯一匹配。 |
| A/H 数字、后缀、显式 secid、中文名 | 原本地路径优先；在线路由禁止数字 / 非 US 显式标识拾取美股。名称先按非 US 域 exact→包含，无命中再查 US 域，并允许在线精确美股名。 |

A/H 精确输入的本地命中完全离线；Quote 单调用内复用归一后的同一 suggest
请求、冷 miss 并发 4、共享 5 秒 suggest 预算，超预算取消未完请求。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import TYPE_CHECKING

from src.marketdata.models import Instrument
from src.marketdata.providers.base import ProviderError
from src.marketdata.providers.sina import NODE_CN_STOCKS
from src.marketdata.symbols import (
    canonical_us_secid,
    display_to_request_code,
    has_share_class_suffix,
    is_us_market,
    is_us_secid,
    normalize_us_symbol,
    parse_us_secid_input,
    strip_us_suffix,
    us_compact_candidate,
    us_request_code,
)
from src.marketdata.store import UNIVERSE_SYNC_KEY
from src.marketdata.us_instruments import DEFAULT_US_INSTRUMENTS, US_COMPACT_SHORTCUTS

if TYPE_CHECKING:
    from src.marketdata.providers.base import ListProvider, SearchProvider
    from src.marketdata.store import MarketStore

logger = logging.getLogger(__name__)

# 常用指数硬编码（决策点 2）：clist 不含指数，secid 来自东财体系。
DEFAULT_INDICES: list[Instrument] = [
    Instrument("1.000001", "000001", 1, "上证指数", "SZZS", "index"),
    Instrument("0.399001", "399001", 0, "深证成指", "SZZC", "index"),
    Instrument("0.399006", "399006", 0, "创业板指", "CYBZ", "index"),
    Instrument("100.HSI", "HSI", 100, "恒生指数", "HSZS", "index"),
    Instrument("100.HSTECH", "HSTECH", 100, "恒生科技指数", "HSTECH", "index"),
]

UNIVERSE_TTL = timedelta(hours=24)

_SUFFIX_MARKET = {".SH": 1, ".SZ": 0, ".HK": 116}
_PREFIX_MARKET = {"SH": 1, "SZ": 0, "HK": 116}

# 旧域 secid 形式（"116.00700"）：东财 suggest 不识别这种形式（实测返回 null），
# 需取代码部分查询后再按 secid 精确过滤。US 走共用规范化，不走此正则。
LEGACY_SECID_FORM = re.compile(r"^(?:0|1|100|116)\.([0-9A-Za-z]+)$")

# suggest 调用共享预算 / 并发 / 负缓存
SUGGEST_BUDGET_SECONDS = 5.0
SUGGEST_MAX_CONCURRENCY = 4
SUGGEST_NEGATIVE_TTL_SECONDS = 600.0
SUGGEST_NEGATIVE_MAX_KEYS = 512

NOTE_USE_DOT_US = (
    "no exact US ticker found online; use 'CODE.US' or an explicit US secid "
    "(e.g. 105.NVDA) to force a US lookup"
)
NOTE_US_UNVERIFIED = (
    "online US verification unavailable; showing local matches only "
    "(use 'CODE.US' to force a US lookup)"
)
NOTE_FUZZY_ONLINE = "no exact ticker match; online candidates shown for disambiguation"


def universe_is_stale(store: MarketStore) -> bool:
    """主数据缺失或超过 TTL 时需要重同步。"""
    last = store.get_meta(UNIVERSE_SYNC_KEY)
    if last is None:
        return True
    try:
        synced = datetime.fromisoformat(last)
    except ValueError:
        return True
    if synced.tzinfo is None:
        synced = synced.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - synced > UNIVERSE_TTL


async def sync_universe(
    store: MarketStore, provider: ListProvider
) -> int:
    """同步主数据：A股全量（新浪源）+ 硬编码指数，替换 A股域。

    港股不落全量：2026-09-21 实测东财 clist 翻页触发域名级封禁（连坐
    行情接口），且无其他已验证的港股全量源；港股解析走 suggest 在线
    兜底 + 回写累积（热门标的自然沉淀，且不随 A股域全量替换清除——
    见 store.replace_instruments）。美股种子由 MarketDataService 独立注入，
    不在此处同步，清理范围保持 market IN (0,1) 不变。
    """
    items: dict[str, Instrument] = {}
    for inst in await provider.fetch_instruments(NODE_CN_STOCKS):
        items[inst.secid] = inst
    for inst in DEFAULT_INDICES:
        items[inst.secid] = inst

    count = await asyncio.to_thread(
        store.replace_instruments, list(items.values())
    )
    logger.info("universe synced: %d instruments", count)
    return count


def _suffixed_to_secid(query: str) -> str | None:
    """``600519.SH`` / ``SH600519`` / ``00700.HK`` 等原一对一 A/H 形式。

    只负责原 A/H 输入（代码全数字）；多市场 US 解析（``NVDA.US`` 等）留给
    共用 resolver 的 ``strip_us_suffix``。
    """
    upper = query.upper()
    for suffix, market in _SUFFIX_MARKET.items():
        if upper.endswith(suffix):
            symbol = upper[: -len(suffix)]
            if symbol.isdigit():
                return f"{market}.{symbol}"
    for prefix, market in _PREFIX_MARKET.items():
        if upper.startswith(prefix) and upper[len(prefix) :].isdigit():
            return f"{market}.{upper[len(prefix) :]}"
    return None


# ---------------------------------------------------------------------------
# 输入分类（只做一次）
# ---------------------------------------------------------------------------


class QueryKind(str, Enum):
    US_SECID = "us_secid"  # 105.NVDA / 106.BRK.B / 106.brk-b
    US_SUFFIX = "us_suffix"  # NVDA.US / BRK.B.US
    US_COMPACT = "us_compact"  # USNVDA / USBRK.B / USO
    BARE_CODE = "bare_code"  # NVDA / BRK.B / GZMT / HSI
    LEGACY_SECID = "legacy_secid"  # 116.00700 / 153.TCTZF
    LEGACY_SUFFIX = "legacy_suffix"  # 600519.SH / sh600519 / hk00700
    DIGITS = "digits"  # 600519 / 00700
    NAME = "name"


@dataclass(frozen=True)
class ParsedQuery:
    raw: str
    kind: QueryKind
    us_secid: str | None = None  # US_SECID 规范形态
    symbol: str | None = None  # 归一化展示代码（US_SUFFIX / US_COMPACT 完整代码 / BARE_CODE）
    stripped: str | None = None  # US_COMPACT 剥去 US 后的候选
    legacy_secid: str | None = None  # LEGACY_SUFFIX 解析出的 secid


def parse_query(query: str) -> ParsedQuery:
    """把输入分类一次（见模块表格）。"""
    q = query.strip()
    if not q:
        return ParsedQuery(q, QueryKind.NAME)

    us_secid = parse_us_secid_input(q)
    if us_secid is not None:
        return ParsedQuery(q, QueryKind.US_SECID, us_secid=us_secid)

    # 原 A/H 一对一后缀形式（代码全数字）；与显式数字前缀 secid 模式互不重叠
    legacy_secid = _suffixed_to_secid(q)
    if legacy_secid is not None:
        return ParsedQuery(q, QueryKind.LEGACY_SUFFIX, legacy_secid=legacy_secid)

    # 显式数字前缀 secid（含未知数字前缀：保持原本地精确查找语义，不成为 US 请求）
    head, sep, tail = q.partition(".")
    if sep and head.isdigit() and tail:
        return ParsedQuery(q, QueryKind.LEGACY_SECID)

    code = strip_us_suffix(q)
    if code is not None:
        return ParsedQuery(q, QueryKind.US_SUFFIX, symbol=code)

    compact = us_compact_candidate(q)
    if compact is not None:
        return ParsedQuery(q, QueryKind.US_COMPACT, symbol=compact[0], stripped=compact[1])

    bare = normalize_us_symbol(q)
    if bare is not None:
        return ParsedQuery(q, QueryKind.BARE_CODE, symbol=bare)

    if q.isdigit():
        return ParsedQuery(q, QueryKind.DIGITS)
    return ParsedQuery(q, QueryKind.NAME)


# ---------------------------------------------------------------------------
# 本地查找（同步）
# ---------------------------------------------------------------------------


def _us_only(items: list[Instrument]) -> list[Instrument]:
    return [i for i in items if is_us_market(i.market)]


# 内置种子美股（service 启动即写入本地）：搜索命中种子完全离线，不询问上游
_US_SEED_SECIDS = frozenset(i.secid for i in DEFAULT_US_INSTRUMENTS)


def _verified_us(inst: Instrument) -> bool:
    """在线候选的 US 身份已验证：US 市场码且 secid 与 ``market.symbol`` 的规范形态一致。

    suggest 解析层已按白名单过滤（UsStock / 市场码 / 代码一致），这里是对
    “高置信精确 US 候选才回写”的最后一道守卫；旧域、模糊候选一律不算。
    """
    return is_us_market(inst.market) and canonical_us_secid(f"{inst.market}.{inst.symbol}") == inst.secid


def _dedup(items: Sequence[Instrument]) -> list[Instrument]:
    """按 secid 去重并保持首次出现次序。"""
    seen: OrderedDict[str, Instrument] = OrderedDict()
    for inst in items:
        seen.setdefault(inst.secid, inst)
    return list(seen.values())


def _us_symbol_lookup(store: MarketStore, symbol: str) -> list[Instrument]:
    return _us_only(store.find_by_symbol(symbol))


def _local_lookup(store: MarketStore, query: str) -> list[Instrument]:
    """按分类做本地查找（同步，由上层下放线程）。"""
    pq = parse_query(query)
    q = pq.raw
    match pq.kind:
        case QueryKind.US_SECID:
            inst = store.get_instrument(pq.us_secid or "")
            return [inst] if inst else []
        case QueryKind.LEGACY_SECID:
            inst = store.get_instrument(q)
            return [inst] if inst else []
        case QueryKind.LEGACY_SUFFIX:
            inst = store.get_instrument(pq.legacy_secid or "")
            return [inst] if inst else []
        case QueryKind.US_SUFFIX:
            return _us_symbol_lookup(store, pq.symbol or "")
        case QueryKind.US_COMPACT:
            # 完整 ticker 的本地精确项优先（真实以 US 开头的 ticker 如 USO）
            exact = _us_symbol_lookup(store, pq.symbol or "")
            if exact:
                return exact
            seed_secid = US_COMPACT_SHORTCUTS.get(pq.symbol or "")
            if seed_secid:
                inst = store.get_instrument(seed_secid)
                return [inst] if inst else []
            return []
        case QueryKind.DIGITS:
            return store.find_by_symbol(q)
        case QueryKind.BARE_CODE:
            symbol = pq.symbol or ""
            exact = store.find_by_symbol(symbol)
            if symbol.isalpha():
                # 纯字母：精确候选在前，再合并旧拼音路径的非 US 候选
                return _dedup(
                    exact + store.find_by_pinyin_prefix(symbol, exclude_us=True)
                )
            # 带股类后缀：直接精确查找，不走拼音
            return exact
        case QueryKind.NAME:
            non_us = store.find_by_name(q, us_only=False)
            if non_us:
                return non_us
            return store.find_by_name(q, us_only=True)
    return []


def lookup_instruments(store: MarketStore, query: str) -> list[Instrument]:
    """本地解析 query，返回按确定性排序的候选（同步函数，上层下放线程）。

    解析顺序：secid 精确 > 带市场后缀 > ``CODE.US``/``USCODE`` > 纯数字代码
    > 裸代码精确 + 拼音前缀 > 名称（非 US 域优先，再 US 域）。代码命中多条
    （如 000001 = 平安银行 + 上证指数，或 JD = 京东 + A 股拼音）时全部返回，
    由调用方决定是否歧义。
    """
    if not query or not query.strip():
        return []
    return _local_lookup(store, query)


# ---------------------------------------------------------------------------
# suggest 候选挑选（非 US 旧规则；quotes.py 再导出以保持既有调用兼容）
# ---------------------------------------------------------------------------


def suggest_query_for(query: str) -> str:
    """suggest 实际查询词：secid 形式取东财代码部分（``106.BRK_B``→``BRK_B``，``116.00700``→``00700``）。"""
    if parse_us_secid_input(query) is not None:
        return us_request_code(query) or query
    m = LEGACY_SECID_FORM.match(query)
    return m.group(1) if m else query


def pick_suggest_result(
    query: str, results: list[Instrument]
) -> Instrument | list[Instrument] | None:
    """从 suggest 候选中挑选解析结果（非 US 旧规则，US 结果由 resolver 先过滤）。

    优先级：secid 精确（query 为 secid 形式时）> 名称精确 > 代码精确
    > 全部候选（交上层判歧义）。空候选返回 None（上层按 not_found 处理）。
    """
    if not results:
        return None
    us_secid = parse_us_secid_input(query)
    if us_secid is not None:
        # US 显式 secid 委托新规则：按完整 secid 精确筛，无精确则空
        exact = [r for r in results if r.secid == us_secid]
        return exact[0] if len(exact) == 1 else None
    if LEGACY_SECID_FORM.match(query):
        exact = [r for r in results if r.secid == query]
        return exact[0] if len(exact) == 1 else results
    exact_name = [r for r in results if r.name == query]
    if len(exact_name) == 1:
        return exact_name[0]
    if exact_name:
        return exact_name
    # 纯代码查询（如 '00700'）会带出同数字串的 A股候选，代码精确的
    # 候选通常唯一，可直接解析
    exact_symbol = [r for r in results if r.symbol == query]
    if len(exact_symbol) == 1:
        return exact_symbol[0]
    if exact_symbol:
        return exact_symbol
    return results


# ---------------------------------------------------------------------------
# 共享在线解析器
# ---------------------------------------------------------------------------


@dataclass
class InstrumentLookup:
    """一次解析结果：确定排序的候选、是否用了在线搜索及可选故障说明。

    ``force_ambiguous``：候选来自模糊在线结果时为 True，即便只有一条也不得
    被当作唯一匹配（quote/history 不自动挑；搜索只作展示）。
    """

    candidates: list[Instrument]
    used_online: bool = False
    note: str | None = None
    force_ambiguous: bool = False
    online_failed: bool = False

    @property
    def resolved(self) -> Instrument | None:
        if self.force_ambiguous or len(self.candidates) != 1:
            return None
        return self.candidates[0]


def _failed_lookup(note: str | None = None) -> InstrumentLookup:
    return InstrumentLookup([], note=note, online_failed=True)


class _NegativeCache:
    """进程内负缓存：限 key 数，过期/最旧淘汰；只缓存“成功响应、无精确 US 候选”的裸拼音探测。"""

    def __init__(self, ttl: float, max_keys: int, clock: Callable[[], float]) -> None:
        self._ttl = ttl
        self._max = max_keys
        self._clock = clock
        self._entries: OrderedDict[str, float] = OrderedDict()

    def hit(self, key: str) -> bool:
        expiry = self._entries.get(key)
        if expiry is None:
            return False
        if expiry <= self._clock():
            self._entries.pop(key, None)
            return False
        return True

    def set(self, key: str) -> None:
        self._entries[key] = self._clock() + self._ttl
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)


class _SearchExtrasCache:
    """搜索路径冷库搜索实际展示的完整有序候选列表的进程内 TTL 缓存（含已确认只剩精确项），
    限 key 数、最旧淘汰。

    只用于让精确项回写后的重复搜索与首次冷库搜索展示一致（顺序相同）；**不落库**。
    """

    def __init__(self, ttl: float, max_keys: int, clock: Callable[[], float]) -> None:
        self._ttl = ttl
        self._max = max_keys
        self._clock = clock
        self._entries: OrderedDict[str, tuple[float, list[Instrument]]] = OrderedDict()

    def get(self, key: str) -> list[Instrument] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        expiry, items = entry
        if expiry <= self._clock():
            self._entries.pop(key, None)
            return None
        self._entries.move_to_end(key)
        return list(items)

    def set(self, key: str, items: list[Instrument]) -> None:
        self._entries[key] = (self._clock() + self._ttl, list(items))
        self._entries.move_to_end(key)
        while len(self._entries) > self._max:
            self._entries.popitem(last=False)

    def __len__(self) -> int:
        return len(self._entries)


class _CallContext:
    """单次工具调用共享：suggest 预算、并发上限与同词请求复用。"""

    def __init__(self, resolver: InstrumentResolver, deadline: float) -> None:
        self._resolver = resolver
        self.deadline = deadline
        self._sem = asyncio.Semaphore(resolver.suggest_max_concurrency)
        self._inflight: dict[str, asyncio.Task[list[Instrument] | None]] = {}

    def budget_left(self) -> float:
        return self.deadline - self._resolver._clock()

    async def suggest(self, query: str) -> list[Instrument] | None:
        """归一后的同一 suggest 请求在调用内复用；超预算/失败返回 None。"""
        key = query.strip().upper()
        task = self._inflight.get(key)
        if task is None:
            task = asyncio.ensure_future(self._fetch(query))
            self._inflight[key] = task
        remaining = self.budget_left()
        if remaining <= 0:
            _cancel_quietly(task)
            return None
        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
        except TimeoutError:
            _cancel_quietly(task)
            logger.warning("suggest budget exhausted for %r; cancelling", query)
            return None

    async def _fetch(self, query: str) -> list[Instrument] | None:
        provider = self._resolver._provider
        if provider is None:
            return None
        async with self._sem:
            if self.budget_left() <= 0:
                return None
            try:
                return await provider.fetch_suggest(query)
            except ProviderError as exc:
                logger.warning("suggest failed for %r: %s", query, exc)
                return None
            except Exception:  # pragma: no cover - 防御：suggest 永不以未捕获异常结束
                logger.warning("suggest crashed for %r", query, exc_info=True)
                return None


def _cancel_quietly(task: asyncio.Task[list[Instrument] | None]) -> None:
    if not task.done():
        task.cancel()


class InstrumentResolver:
    """三工具共用的解析器（每个 service 实例一个，持有进程内负缓存）。"""

    def __init__(
        self,
        store: MarketStore,
        provider: SearchProvider | None,
        *,
        suggest_budget: float = SUGGEST_BUDGET_SECONDS,
        suggest_max_concurrency: int = SUGGEST_MAX_CONCURRENCY,
        negative_ttl: float = SUGGEST_NEGATIVE_TTL_SECONDS,
        negative_max_keys: int = SUGGEST_NEGATIVE_MAX_KEYS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._provider = provider
        self.suggest_budget = suggest_budget
        self.suggest_max_concurrency = suggest_max_concurrency
        self._clock = clock
        self._negative = _NegativeCache(negative_ttl, negative_max_keys, clock)
        # 搜索路径冷库搜索实际展示的完整有序候选列表（含已确认只剩精确项），TTL 内复用、不落库
        self._search_extras = _SearchExtrasCache(negative_ttl, negative_max_keys, clock)

    @property
    def provider(self) -> SearchProvider | None:
        return self._provider

    async def lookup(
        self, query: str, *, for_search: bool = False
    ) -> InstrumentLookup:
        ctx = _CallContext(self, self._clock() + self.suggest_budget)
        return await self._resolve(ctx, query, for_search)

    async def lookup_batch(
        self, queries: Sequence[str], *, for_search: bool = False
    ) -> list[InstrumentLookup]:
        """一次工具调用内批量解析：共享 suggest 预算与并发上限，同词请求复用。"""
        ctx = _CallContext(self, self._clock() + self.suggest_budget)
        return list(
            await asyncio.gather(
                *(self._resolve(ctx, q, for_search) for q in queries)
            )
        )

    # ------------------------------------------------------------------
    # 内部：按分类分发
    # ------------------------------------------------------------------

    async def _resolve(
        self, ctx: _CallContext, query: str, for_search: bool
    ) -> InstrumentLookup:
        if not query or not query.strip():
            return InstrumentLookup([])
        pq = parse_query(query)
        local = await asyncio.to_thread(_local_lookup, self._store, query)
        match pq.kind:
            case QueryKind.US_SECID:
                return await self._resolve_us_secid(ctx, pq, local)
            case QueryKind.US_SUFFIX:
                return await self._resolve_us_suffix(ctx, pq, local)
            case QueryKind.US_COMPACT:
                return await self._resolve_us_compact(ctx, pq, local, for_search)
            case QueryKind.BARE_CODE:
                return await self._resolve_bare_code(ctx, pq, local, for_search)
            case QueryKind.NAME:
                return await self._resolve_name(ctx, pq, local, for_search)
            case _:
                return await self._resolve_legacy(ctx, pq, local, for_search)

    async def _cache_online(self, inst: Instrument) -> None:
        """准确在线候选一律回写（含碰撞时得到的精确项）；模糊/拒绝候选不缓存。"""
        await asyncio.to_thread(self._store.upsert_instrument, inst)

    @staticmethod
    def _exact_us(results: list[Instrument], symbol: str) -> list[Instrument]:
        return [r for r in results if is_us_secid(r.secid) and r.symbol == symbol]

    async def _settle_exact_us(
        self, exact: list[Instrument], *, cache: bool = True
    ) -> InstrumentLookup:
        """精确 US 候选：唯一则回写并解析；多于一个（同 ticker 多市场）返回歧义。

        高置信的精确 US 候选在三入口（含搜索）一律回写（阶段 0B §2.3：断网 /
        重启后仍可按 secid 离线解析）；只有模糊 / 未验证候选不缓存。
        """
        if len(exact) == 1:
            if cache:
                await self._cache_online(exact[0])
            return InstrumentLookup([exact[0]], used_online=True)
        if exact:
            if cache:
                await asyncio.gather(*(self._cache_online(i) for i in exact))
            return InstrumentLookup(exact, used_online=True, force_ambiguous=True)
        return InstrumentLookup([], used_online=True)

    @staticmethod
    def _same_prefix(results: list[Instrument], symbol: str) -> list[Instrument]:
        return [r for r in results if r.symbol.upper().startswith(symbol)]

    async def _legacy_pinyin(self, query: str) -> list[Instrument]:
        """旧域非 US 的拼音前缀候选（任何纯 ASCII 字母查询历史上都走这条路）。"""
        return await asyncio.to_thread(
            self._store.find_by_pinyin_prefix, query, exclude_us=True
        )

    async def _resolve_us_secid(
        self, ctx: _CallContext, pq: ParsedQuery, local: list[Instrument]
    ) -> InstrumentLookup:
        secid = pq.us_secid or ""
        if local:
            return InstrumentLookup(local)
        results = await ctx.suggest(us_request_code(secid) or secid)
        if results is None:
            return _failed_lookup(NOTE_US_UNVERIFIED)
        exact = [r for r in results if r.secid == secid]
        if exact:
            await self._cache_online(exact[0])  # 精确 US 一律回写（含搜索）
            return InstrumentLookup([exact[0]], used_online=True)
        return InstrumentLookup([], used_online=True)

    async def _resolve_us_suffix(
        self, ctx: _CallContext, pq: ParsedQuery, local: list[Instrument]
    ) -> InstrumentLookup:
        symbol = pq.symbol or ""
        if local:
            return InstrumentLookup(local)
        results = await ctx.suggest(display_to_request_code(symbol) or symbol)
        if results is None:
            return _failed_lookup(NOTE_US_UNVERIFIED)
        lookup = await self._settle_exact_us(self._exact_us(results, symbol))
        if lookup.candidates:
            return lookup
        return InstrumentLookup([], used_online=True)

    async def _resolve_us_compact(
        self,
        ctx: _CallContext,
        pq: ParsedQuery,
        local: list[Instrument],
        for_search: bool,
    ) -> InstrumentLookup:
        """``USCODE`` 紧凑写法：完整 ticker（如 USO）> 种子快捷 > 剥前缀别名。

        既未查到完整 US ticker、也无可确认的紧凑别名时（上游可信空或故障），
        恢复旧域非 US 的拼音前缀候选——旧解析对所有纯 ASCII 字母都走拼音，
        不能因在线接口状态而丢失原 A/H 候选。
        """
        full = pq.symbol or ""
        note_search = NOTE_USE_DOT_US if for_search else None
        if local:
            return InstrumentLookup(local)
        results = await ctx.suggest(display_to_request_code(full) or full)
        online_failed = results is None
        lookup = (
            await self._settle_exact_us(self._exact_us(results or [], full))
            if not online_failed
            else InstrumentLookup([], used_online=True)
        )
        if lookup.candidates:
            return lookup
        stripped = pq.stripped
        if stripped is not None and not online_failed:
            # 成功返回无精确项：才允许查询剥去 US 后的本地/在线精确 US 候选
            local_stripped = await asyncio.to_thread(_us_symbol_lookup, self._store, stripped)
            if local_stripped:
                return InstrumentLookup(local_stripped, used_online=True)
            results2 = await ctx.suggest(display_to_request_code(stripped) or stripped)
            if results2 is not None:
                lookup2 = await self._settle_exact_us(self._exact_us(results2, stripped))
                if lookup2.candidates:
                    return lookup2
            else:
                online_failed = True
        pinyin = await self._legacy_pinyin(full)
        if pinyin:
            if not for_search:
                logger.warning(
                    "compact us probe for %r found no us ticker; keeping %d legacy "
                    "pinyin candidates (use .US to force US)",
                    full,
                    len(pinyin),
                )
            return InstrumentLookup(
                pinyin,
                used_online=True,
                online_failed=online_failed,
                note=NOTE_US_UNVERIFIED if (online_failed and for_search) else note_search,
            )
        if online_failed:
            return _failed_lookup(note_search)
        return InstrumentLookup([], used_online=True, note=note_search)

    async def _search_with_extras(
        self,
        ctx: _CallContext,
        exact: Instrument,
        *,
        key: str,
        query: str,
        order: Callable[[list[Instrument], Instrument], list[Instrument]],
    ) -> InstrumentLookup:
        """搜索路径：本地已有非种子的精确 US 时，重现首次冷库搜索的完整候选列表。

        排序契约（同一查询冷库 / 暖库 / 重启后一致）：缓存保存冷库搜索实际
        展示的**完整有序列表**（含已确认只剩精确项的情况），暖库命中时按缓存
        顺序重组，只把精确项换成当前本地记录——名称搜索保留上游顺序（精确项
        可能不在首位），裸代码搜索沿用“精确项在前”规则。候选只展示、不落库；
        在线故障且无缓存时只返回本地精确项。
        """
        cached = self._search_extras.get(key)
        if cached is None:
            results = await ctx.suggest(query)
            if results is None:
                return InstrumentLookup([exact])
            cached = order(results, exact)
            self._search_extras.set(key, cached)
        return InstrumentLookup(
            self._replay_order(cached, exact), used_online=True, force_ambiguous=len(cached) > 1
        )

    @staticmethod
    def _replay_order(cached: list[Instrument], exact: Instrument) -> list[Instrument]:
        """按缓存顺序重组：精确项换成当前本地记录；缓存里没有精确项时精确项在前。"""
        if not any(c.secid == exact.secid for c in cached):
            return [exact] + cached
        return [exact if c.secid == exact.secid else c for c in cached]

    @staticmethod
    def _legacy_search_candidates(
        results: list[Instrument], *, exclude: Instrument
    ) -> list[Instrument]:
        """裸代码搜索附带展示的旧域非 US 候选（上游顺序去重，排除已持有的精确项）。"""
        return _dedup([
            r for r in results if not is_us_secid(r.secid) and r.secid != exclude.secid
        ])

    @staticmethod
    def _bare_code_search_order(
        results: list[Instrument], exact: Instrument
    ) -> list[Instrument]:
        """裸代码搜索的完整候选：精确 US 在前，旧域非 US 候选按上游顺序去重跟在后。"""
        return [exact] + InstrumentResolver._legacy_search_candidates(results, exclude=exact)

    @staticmethod
    def _name_search_order(
        results: list[Instrument], exact: Instrument
    ) -> list[Instrument]:
        """名称搜索的完整候选：上游顺序去重（含 US 同前缀项），精确项换成已回写的本地记录；
        上游未返回精确项时精确项在前。"""
        ordered = _dedup(results)
        return InstrumentResolver._replay_order(ordered, exact)

    async def _resolve_bare_code(
        self,
        ctx: _CallContext,
        pq: ParsedQuery,
        local: list[Instrument],
        for_search: bool,
    ) -> InstrumentLookup:
        symbol = pq.symbol or ""
        has_class = has_share_class_suffix(symbol)
        exact_local = [i for i in local if i.symbol == symbol]

        if len(local) == 1 and exact_local:
            if (
                for_search
                and exact_local[0].secid not in _US_SEED_SECIDS
                and is_us_market(exact_local[0].market)
            ):
                # 搜索：非种子的本地精确 US（多为此前在线确认后回写）重现冷库搜索
                # 的完整候选列表；已确认的旧域精确项（A/H/指数）、种子、quote/history
                # 完全离线
                return await self._search_with_extras(
                    ctx, exact_local[0], key=symbol,
                    query=display_to_request_code(symbol) or symbol,
                    order=self._bare_code_search_order,
                )
            # 完整 ticker 的本地精确项：完全离线，拼音路径抢不走
            return InstrumentLookup(local)
        if len(local) >= 2:
            # 已知 US 代码与 A 股拼音候选同时存在：明确歧义（exact symbol 在前）
            return InstrumentLookup(
                _dedup(exact_local + [i for i in local if i.secid not in {e.secid for e in exact_local}])
            )
        if len(local) == 1:
            # 仅有本地拼音候选：在线补查是否存在精确同名 US ticker
            if self._negative.hit(symbol):
                return InstrumentLookup(local)
            results = await ctx.suggest(symbol)
            if results is None:
                if not for_search:
                    logger.warning(
                        "US ticker %r unverified (suggest unavailable); returning "
                        "local match only (use .US to force US)",
                        symbol,
                    )
                return InstrumentLookup(
                    local, note=NOTE_US_UNVERIFIED if for_search else None
                )
            exact_us = self._exact_us(results, symbol)
            if exact_us:
                await self._cache_online(exact_us[0])
                return InstrumentLookup(_dedup(exact_us + local), used_online=True)
            self._negative.set(symbol)
            return InstrumentLookup(local, used_online=True)

        # 本地空查询：在线精确 US 优先（精确 US 一律回写；搜索附带的旧域候选不回写）
        results = await ctx.suggest(display_to_request_code(symbol) or symbol)
        if results is None:
            return _failed_lookup(NOTE_US_UNVERIFIED if for_search else None)
        lookup = await self._settle_exact_us(self._exact_us(results, symbol))
        if lookup.candidates:
            if for_search:
                # 搜索是候选展示：精确 US 在前，旧域非 US 候选按上游顺序跟在后
                # （冷启动不缩窄原 A/H 在线列表）；quote/history 仍只取精确项。
                # 唯一精确时把完整有序列表存入进程内缓存，供回写后的重复搜索重现
                legacy = self._legacy_search_candidates(results, exclude=lookup.candidates[0])
                ordered = lookup.candidates + legacy
                if len(lookup.candidates) == 1:
                    self._search_extras.set(symbol, ordered)
                return InstrumentLookup(
                    ordered, used_online=True, force_ambiguous=lookup.force_ambiguous
                )
            return lookup
        if has_class:
            # 带股类点/下划线/连字符只接受精确 US
            return InstrumentLookup(
                [], used_online=True, note=NOTE_USE_DOT_US if for_search else None
            )
        non_us = _dedup([r for r in results if not is_us_secid(r.secid)])
        same_prefix = self._same_prefix(
            [r for r in results if is_us_secid(r.secid)], symbol
        )
        if for_search:
            # 搜索是候选展示（旧契约）：上游顺序去重展示全部非 US 候选，不精确择一、
            # 不回写；无精确 US ticker 时同前缀 US 候选跟在后供消歧
            candidates = non_us + [r for r in same_prefix if r.secid not in {c.secid for c in non_us}]
            if not candidates:
                return InstrumentLookup([], used_online=True, note=NOTE_USE_DOT_US)
            return InstrumentLookup(
                candidates, used_online=True,
                note=NOTE_FUZZY_ONLINE if same_prefix else None,
                force_ambiguous=len(candidates) > 1,
            )
        picked = pick_suggest_result(pq.raw, non_us)
        if isinstance(picked, Instrument):
            await self._cache_online(picked)
            return InstrumentLookup([picked], used_online=True)
        # 无精确 US，也无精确非 US：历史非 US suggest 规则（全部候选 → 歧义）
        legacy_candidates = list(picked) if isinstance(picked, list) else []
        # quote/history：模糊 US 候选只作歧义候选，绝不当作唯一匹配
        if legacy_candidates:
            return InstrumentLookup(legacy_candidates, used_online=True, force_ambiguous=True)
        if same_prefix:
            return InstrumentLookup(same_prefix, used_online=True, force_ambiguous=True)
        return InstrumentLookup([], used_online=True)

    async def _resolve_name(
        self, ctx: _CallContext, pq: ParsedQuery, local: list[Instrument], for_search: bool
    ) -> InstrumentLookup:
        """名称查询：quote/history 精确优先；搜索按上游顺序展示全部在线候选（旧契约）。

        排序契约：同一精确名称查询在冷库、暖库（已回写）与重启后都按上游顺序
        去重展示（精确项可能不在首位），暖库按进程内缓存顺序重组并换入当前
        本地精确记录。本地名称**包含匹配**（部分名称）沿用旧域语义：只返回本地
        命中，不询问上游。唯一精确命中且 US 身份已验证的候选回写，旧域不回写。
        """
        if local:
            if (
                for_search
                and len(local) == 1
                and _verified_us(local[0])
                and local[0].secid not in _US_SEED_SECIDS
                and local[0].name == pq.raw  # 只有精确名称才补候选；包含匹配保持本地语义
            ):
                # 搜索：已回写的精确 US 名称命中本地，重现首次冷库搜索的完整列表与顺序
                return await self._search_with_extras(
                    ctx, local[0], key=pq.raw, query=pq.raw,
                    order=self._name_search_order,
                )
            return InstrumentLookup(local)
        results = await ctx.suggest(pq.raw)
        if results is None:
            return _failed_lookup()
        if for_search:
            # 搜索是候选展示：不因唯一名称精确命中而折叠掉其余相关候选。
            # 唯一精确命中且 US 身份已验证（如未入种美股的精确中文名）→ 回写，
            # 断网 / 重开后可按 secid 离线解析（阶段 0B §2.3）；旧域精确名、
            # 模糊候选不回写
            ordered = _dedup(results)
            picked = pick_suggest_result(pq.raw, results)
            if isinstance(picked, Instrument) and _verified_us(picked):
                await self._cache_online(picked)
                self._search_extras.set(pq.raw, ordered)
            return InstrumentLookup(
                ordered, used_online=True, force_ambiguous=len(results) > 1
            )
        picked = pick_suggest_result(pq.raw, results)  # 允许在线精确美股名
        if isinstance(picked, Instrument):
            await self._cache_online(picked)
            return InstrumentLookup([picked], used_online=True)
        if isinstance(picked, list):
            return InstrumentLookup(picked, used_online=True, force_ambiguous=True)
        return InstrumentLookup([], used_online=True)

    async def _resolve_legacy(
        self, ctx: _CallContext, pq: ParsedQuery, local: list[Instrument], for_search: bool
    ) -> InstrumentLookup:
        """数字 / 旧显式 secid / 旧后缀：在线路由禁止拾取美股。

        quote/history 用旧挑选规则（代码精确唯一即可解析）；搜索与基线
        ``search_stocks`` 一致：上游顺序去重展示全部非 US 候选（含同码多项
        与相关项），不精确择一、不回写。
        """
        if local:
            return InstrumentLookup(local)
        results = await ctx.suggest(suggest_query_for(pq.raw))
        if results is None:
            return _failed_lookup()
        non_us = _dedup([r for r in results if not is_us_secid(r.secid)])
        if for_search:
            return InstrumentLookup(
                non_us, used_online=True, force_ambiguous=len(non_us) > 1
            )
        picked = pick_suggest_result(pq.raw, non_us)
        if isinstance(picked, Instrument):
            await self._cache_online(picked)
            return InstrumentLookup([picked], used_online=True)
        if isinstance(picked, list):
            return InstrumentLookup(picked, used_online=True, force_ambiguous=True)
        return InstrumentLookup([], used_online=True)


__all__ = [
    "DEFAULT_INDICES",
    "InstrumentLookup",
    "InstrumentResolver",
    "ParsedQuery",
    "QueryKind",
    "UNIVERSE_TTL",
    "lookup_instruments",
    "parse_query",
    "pick_suggest_result",
    "suggest_query_for",
    "sync_universe",
    "universe_is_stale",
]
