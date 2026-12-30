"""Entity master data anchoring, name normalization, and subsidiary guardrails.

Provides an in-memory ``EntityMasterIndex`` built from ``market.db`` stock
instruments (zero network calls) plus curated cross-market anchors (e.g.
US-listed / core private companies) and idempotent backfill/seed routines.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Sequence

from src.marketdata.models import Instrument
from src.marketdata.store import MarketStore

if TYPE_CHECKING:
    from src.entities import Entity, EntityRepository

logger = logging.getLogger(__name__)

# Standard EastMoney stock secid: 0=SZ, 1=SH, 116=HK (excludes indices like 100.HSI)
VALID_STOCK_SECID_RE = re.compile(r"^(0|1|116)\.\d{5,6}$")

# Whitelisted identifier keys eligible for security code parsing.
# Excludes dirty historical keys like "alias", "doc_id", "standard_name", "宁德时代".
IDENTIFIER_CODE_KEYS: frozenset[str] = frozenset(
    {"secid", "ticker", "stock_code", "symbol", "code"}
)

_PREFIX_RISK_RE = re.compile(r"^(?:S\*ST|\*ST|SST|ST|XD|XR|DR)", re.IGNORECASE)
_PREFIX_NEW_CN_RE = re.compile(r"^[NC](?=[\u4e00-\u9fff])")
_HK_STAR_SUFFIX_RE = re.compile(r"-(?:SW|SS|W|S|B|U|R)$", re.IGNORECASE)
_SHARE_CLASS_SUFFIX_RE = re.compile(r"[AB]$")
_CN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")

_EXPLICIT_SECID_RE = re.compile(r"^(0|1|116)\.(\d{5,6})$")
_DOT_SH_SZ_RE = re.compile(r"^(\d{6})\.(SH|SZ)$", re.IGNORECASE)
_PREFIX_SH_SZ_RE = re.compile(r"^(SH|SZ)(\d{6})$", re.IGNORECASE)
_DOT_HK_RE = re.compile(r"^(\d{4,5})\.HK$", re.IGNORECASE)
_PREFIX_HK_RE = re.compile(r"^HK(\d{4,5})$", re.IGNORECASE)
_BARE_6_RE = re.compile(r"^(\d{6})$")
_BARE_5_RE = re.compile(r"^(\d{5})$")

# Parenthetical region/location qualifiers (e.g. "特斯拉（上海）有限公司")
_PAREN_CONTENT_RE = re.compile(r"[（(]([^（）()]{1,20})[）)]")

# Common Chinese provinces / municipalities / cities used as subsidiary prefixes or qualifiers
_REGION_NAMES: tuple[str, ...] = tuple(
    sorted(
        {
            "北京", "上海", "天津", "重庆", "深圳", "广州", "杭州", "南京",
            "苏州", "成都", "武汉", "合肥", "西安", "郑州", "长沙", "青岛",
            "大连", "宁波", "厦门", "济南", "福州", "无锡", "佛山", "东莞",
            "昆明", "沈阳", "哈尔滨", "长春", "石家庄", "太原", "南昌", "贵阳",
            "南宁", "海口", "兰州", "银川", "西宁", "乌鲁木齐", "拉萨", "呼和浩特",
            "雄安", "珠海", "惠州", "常州", "南通", "温州", "嘉兴", "绍兴",
            "台州", "徐州", "扬州", "盐城", "泰州", "镇江", "淮安", "连云港",
            "绵阳", "宜宾", "鄂尔多斯", "包头", "唐山", "保定", "廊坊", "沧州",
            "邯郸", "洛阳", "烟台", "潍坊", "淄博", "临沂", "济宁", "威海",
            "泉州", "漳州", "莆田", "芜湖", "马鞍山", "滁州", "阜阳", "蚌埠",
            "赣州", "九江", "宜昌", "襄阳", "岳阳", "株洲", "湘潭", "衡阳",
            "汕头", "湛江", "茂名", "江门", "中山", "肇庆", "柳州", "桂林",
            "遵义", "曲靖", "咸阳", "宝鸡", "榆林", "香港", "澳门", "台湾",
            "中国", "华东", "华南", "华北", "华中", "西南", "西北", "东北",
            "亚太", "欧洲", "北美", "海外", "广东", "江苏", "浙江", "山东",
            "河南", "四川", "湖北", "湖南", "河北", "福建", "安徽", "辽宁",
            "陕西", "江西", "山西", "广西", "云南", "贵州", "甘肃", "海南",
            "宁夏", "青海", "西藏", "新疆", "内蒙古", "黑龙江", "吉林",
        },
        key=len,
        reverse=True,
    )
)

# Subsidiary / branch / independent business-line keywords after core_name
_SUBSIDIARY_KEYWORDS: tuple[str, ...] = (
    # Sales / channels / branches
    "销售服务", "销售", "贸易", "商贸", "分公司", "子公司", "营业部",
    "支行", "分行", "办事处",
    # Financial / real estate / independent lines
    "置业", "地产", "物业", "金融", "基金", "证券", "期货", "信托",
    "保险", "资管", "租赁", "资本", "创投", "投资", "数科", "支付",
    # Tech / manufacturing subsidiaries
    "光电", "显示技术", "显示", "精电", "汽车", "健康", "医疗", "物流",
    "半导体", "微电子", "新能源", "能源", "电池", "终端", "研究院",
    "实验室", "乾崑",
)

# Legal full-name suffixes for listed parent companies that should NOT trigger
# subsidiary guardrails when they immediately follow master_core_name.
_PARENT_LEGAL_SUFFIXES: tuple[str, ...] = (
    "新能源科技股份有限公司",
    "科技集团股份有限公司",
    "科技股份有限公司",
    "集团股份有限公司",
    "控股股份有限公司",
    "股份有限公司",
    "有限责任公司",
    "集团有限公司",
    "控股有限公司",
    "有限公司",
    "集团",
    "控股",
    "股份",
    "公司",
)

_NON_COMPANY_ENTITY_TYPES: frozenset[str] = frozenset(
    {"Person", "Organization", "Product", "Asset"}
)

_HK_HINT_RE = re.compile(r"(?:\.HK$|^HK\d|港股|股份$)", re.IGNORECASE)


@dataclass(frozen=True)
class CuratedCrossMarketMaster:
    """Curated cross-market / core non-A/H company anchor."""

    short_name: str
    aliases: tuple[str, ...]
    ticker: str | None = None
    secid: str | None = None


CURATED_CROSS_MARKET_MASTERS: tuple[CuratedCrossMarketMaster, ...] = (
    CuratedCrossMarketMaster(
        short_name="特斯拉",
        aliases=("tesla", "tesla inc", "tesla motors", "tsla"),
        ticker="TSLA",
        secid=None,
    ),
    CuratedCrossMarketMaster(
        short_name="英伟达",
        aliases=("nvidia", "nvda"),
        ticker="NVDA",
        secid=None,
    ),
    CuratedCrossMarketMaster(
        short_name="苹果",
        aliases=("apple", "apple inc", "aapl"),
        ticker="AAPL",
        secid=None,
    ),
    CuratedCrossMarketMaster(
        short_name="微软",
        aliases=("microsoft", "msft"),
        ticker="MSFT",
        secid=None,
    ),
    CuratedCrossMarketMaster(
        short_name="台积电",
        aliases=("tsmc", "tsm"),
        ticker="TSM",
        secid=None,
    ),
    CuratedCrossMarketMaster(
        short_name="华为",
        aliases=("huawei",),
        ticker=None,
        secid=None,
    ),
)

_CURATED_BY_KEY: dict[str, CuratedCrossMarketMaster] = {}
for _cm in CURATED_CROSS_MARKET_MASTERS:
    _CURATED_BY_KEY[_cm.short_name.lower()] = _cm
    for _al in _cm.aliases:
        _CURATED_BY_KEY[_al.lower()] = _cm


def lookup_curated_master(name_or_alias: str) -> CuratedCrossMarketMaster | None:
    """Return curated cross-market master if *name_or_alias* matches exactly."""
    clean = clean_stock_short_name(name_or_alias).lower()
    if not clean:
        return None
    direct = _CURATED_BY_KEY.get(clean)
    if direct is not None:
        return direct
    # Also check stripped whitespace lowercase for multi-word English aliases ("tesla inc")
    raw_lower = unicodedata.normalize("NFKC", name_or_alias).strip().lower()
    return _CURATED_BY_KEY.get(raw_lower)


def clean_stock_short_name(raw: str) -> str:
    """Normalize a stock short name with NFKC and whitespace removal.

    Examples:
        "京东方Ａ" -> "京东方A"
        "万  科Ａ" -> "万科A"
        "腾讯控股" -> "腾讯控股"
    """
    if not raw:
        return ""
    normalized = unicodedata.normalize("NFKC", raw)
    return re.sub(r"\s+", "", normalized)


def extract_stock_core_name(short_name: str) -> str:
    """Extract normalized core brand name for lookup indexing (not display).

    Strips risk/new-stock prefixes, HK/STAR special suffixes, trailing A/B
    share-class markers (when >= 2 Chinese characters remain), and standard
    corporate suffixes via ``normalize_entity_name``.
    """
    from src.entities import normalize_entity_name

    cleaned = clean_stock_short_name(short_name)
    if not cleaned:
        return ""

    # 1. Strip risk / ex-rights prefix (*ST, ST, XD, XR, DR, N/C + Chinese)
    candidate = _PREFIX_RISK_RE.sub("", cleaned)
    if len(candidate) >= 2:
        cleaned = candidate
    candidate = _PREFIX_NEW_CN_RE.sub("", cleaned)
    if len(candidate) >= 2:
        cleaned = candidate

    # 2. Strip HK / STAR suffixes (-SW, -SS, -W, -S, -B, -U, -R)
    candidate = _HK_STAR_SUFFIX_RE.sub("", cleaned)
    if len(candidate) >= 2:
        cleaned = candidate

    # 3. Strip trailing A/B share class only when >= 2 Chinese chars remain
    if _SHARE_CLASS_SUFFIX_RE.search(cleaned):
        without_ab = _SHARE_CLASS_SUFFIX_RE.sub("", cleaned)
        if len(_CN_CHAR_RE.findall(without_ab)) >= 2:
            cleaned = without_ab

    # 4. Standard corporate suffix stripping
    return normalize_entity_name(cleaned)


def parse_security_code(raw: str) -> str | None:
    """Parse common A-share / HK security code representations into EastMoney secid.

    Returns canonical ``secid`` (e.g. ``0.000725``, ``1.600519``, ``116.00700``),
    or ``None`` if *raw* is not a valid A/H stock code.
    """
    if not raw or not isinstance(raw, str):
        return None
    cleaned = unicodedata.normalize("NFKC", raw).strip()
    if not cleaned:
        return None

    m = _EXPLICIT_SECID_RE.match(cleaned)
    if m:
        market, digits = m.group(1), m.group(2)
        if market in ("0", "1") and len(digits) == 6:
            return f"{market}.{digits}"
        if market == "116" and len(digits) == 5:
            return f"116.{digits}"
        return None

    m = _DOT_SH_SZ_RE.match(cleaned)
    if m:
        digits, exch = m.group(1), m.group(2).upper()
        market = "1" if exch == "SH" else "0"
        return f"{market}.{digits}"

    m = _PREFIX_SH_SZ_RE.match(cleaned)
    if m:
        exch, digits = m.group(1).upper(), m.group(2)
        market = "1" if exch == "SH" else "0"
        return f"{market}.{digits}"

    m = _DOT_HK_RE.match(cleaned)
    if m:
        return f"116.{m.group(1).zfill(5)}"

    m = _PREFIX_HK_RE.match(cleaned)
    if m:
        return f"116.{m.group(1).zfill(5)}"

    m = _BARE_6_RE.match(cleaned)
    if m:
        digits = m.group(1)
        if digits.startswith("6"):
            return f"1.{digits}"
        if digits.startswith(("0", "3")):
            return f"0.{digits}"
        return None

    m = _BARE_5_RE.match(cleaned)
    if m:
        return f"116.{m.group(1)}"

    return None


def format_ticker_from_secid(secid: str) -> str | None:
    """Convert EastMoney secid to exchange-suffixed ticker (e.g. ``000725.SZ``)."""
    if not secid or not VALID_STOCK_SECID_RE.match(secid):
        return None
    market, symbol = secid.split(".", 1)
    if market == "1":
        return f"{symbol}.SH"
    if market == "0":
        return f"{symbol}.SZ"
    if market == "116":
        return f"{symbol}.HK"
    return None


def parse_secid_parts(secid: str | None) -> tuple[int | None, str | None]:
    """Return ``(market, symbol)`` from a valid stock secid, else ``(None, None)``."""
    if not secid or not VALID_STOCK_SECID_RE.match(secid):
        return None, None
    market_str, symbol = secid.split(".", 1)
    return int(market_str), symbol


def _strip_parent_legal_suffix(name: str) -> str:
    """Strip standard listed-parent legal suffixes from a cleaned name."""
    current = name
    changed = True
    while changed:
        changed = False
        for suffix in _PARENT_LEGAL_SUFFIXES:
            if current.endswith(suffix) and len(current) > len(suffix):
                current = current[: -len(suffix)]
                changed = True
                break
    return current


def has_subsidiary_or_region_signal(name: str) -> bool:
    """Return True if *name* itself carries explicit region or subsidiary signals.

    Used by entity search to avoid penalizing subsidiary candidates when the
    user explicitly queries a subsidiary/branch name (e.g. "合肥京东方光电"
    or "特斯拉（上海）有限公司").
    """
    cleaned = clean_stock_short_name(name)
    if not cleaned:
        return False

    for match in _PAREN_CONTENT_RE.finditer(cleaned):
        inside = match.group(1)
        if inside:
            for region in _REGION_NAMES:
                if region in inside:
                    return True

    for kw in _SUBSIDIARY_KEYWORDS:
        if kw in cleaned:
            return True

    for region in _REGION_NAMES:
        if cleaned.startswith(region) and len(cleaned) >= len(region) + 2:
            return True

    return False


def is_subsidiary_or_branch_name(
    name: str,
    master_core_name: str,
    *,
    entity_type: str | None = None,
    master_short_name: str | None = None,
) -> bool:
    """Return True if *name* appears to be a subsidiary/branch of *master_core_name*.

    Guardrails:
    1. Non-Company entity types (Person/Organization/Product/Asset) -> True.
    2. Parenthetical region qualifier (e.g. "（上海）", "（雄安）") not in master -> True.
    3. Leading Chinese province/city prefix before core_name not in master -> True.
    4. Business-line / branch extension keyword after core_name not in master -> True.
       (Allows standard legal full-name suffixes like "科技集团股份有限公司" or
       "新能源科技股份有限公司" when immediately following core_name.)
    """
    if entity_type in _NON_COMPANY_ENTITY_TYPES:
        return True

    cleaned_name = clean_stock_short_name(name)
    if not cleaned_name:
        return False

    cleaned_master_short = clean_stock_short_name(master_short_name or "")
    core = master_core_name.strip().lower()
    if not core:
        return False

    # Exact match with master short name or core name is never a subsidiary
    if cleaned_name.lower() == core or (
        cleaned_master_short and cleaned_name.lower() == cleaned_master_short.lower()
    ):
        return False

    # Guardrail 2: parenthetical region qualifier
    for match in _PAREN_CONTENT_RE.finditer(cleaned_name):
        inside = match.group(1)
        if inside and inside not in cleaned_master_short and inside.lower() not in core:
            for region in _REGION_NAMES:
                if region in inside:
                    return True

    name_lower = cleaned_name.lower()
    master_ref_lower = (cleaned_master_short or core).lower()

    # Guardrail 3: leading region prefix before core_name
    core_pos = name_lower.find(core)
    if core_pos > 0:
        prefix = cleaned_name[:core_pos]
        for region in _REGION_NAMES:
            if prefix.startswith(region) and region not in (cleaned_master_short or master_core_name):
                return True

    # Legal parent full-name exception (only when no region prefix/paren tripped above)
    stripped_legal = _strip_parent_legal_suffix(cleaned_name)
    if stripped_legal.lower() == core or (
        cleaned_master_short and stripped_legal.lower() == cleaned_master_short.lower()
    ):
        return False

    # Guardrail 4: subsidiary/branch business-line keyword after core_name
    if core_pos >= 0:
        after_core = cleaned_name[core_pos + len(core) :]
        after_stripped = _strip_parent_legal_suffix(after_core)
        for kw in _SUBSIDIARY_KEYWORDS:
            if kw in after_stripped and kw.lower() not in master_ref_lower:
                return True
            if kw in after_core and kw.lower() not in master_ref_lower:
                # Double-check it wasn't solely part of a legal parent suffix
                # (already handled by stripped_legal == core above)
                return True
    else:
        # Even if core_name wasn't a direct substring (e.g. "小米汽车" vs core "小米"
        # IS a substring, whereas "平安基金" vs core "中国平安" is not), check if
        # cleaned_name contains subsidiary keywords not in master_short_name.
        for kw in _SUBSIDIARY_KEYWORDS:
            if kw in cleaned_name and kw.lower() not in master_ref_lower:
                return True

    return False


class EntityMasterIndex:
    """In-memory index over listed stock instruments (A-share + HK) from market.db."""

    def __init__(self, instruments: Sequence[Instrument] = ()) -> None:
        self._by_secid: dict[str, Instrument] = {}
        self._by_exact_name: dict[str, list[Instrument]] = {}
        self._by_core_name: dict[str, list[Instrument]] = {}
        self._ambiguous_core_names: set[str] = set()
        self._ah_pairs: dict[str, str] = {}  # a_secid -> hk_secid

        for inst in instruments:
            if inst.asset_type != "stock":
                continue
            if not VALID_STOCK_SECID_RE.match(inst.secid):
                continue
            self._by_secid[inst.secid] = inst
            clean_name = clean_stock_short_name(inst.name)
            if clean_name:
                self._by_exact_name.setdefault(clean_name.lower(), []).append(inst)
            core = extract_stock_core_name(inst.name)
            if core and len(core) >= 2:
                self._by_core_name.setdefault(core, []).append(inst)

        # Resolve A+H dual-listing pairs & detect same-market ambiguities
        for core, group in self._by_core_name.items():
            if len(group) <= 1:
                continue
            a_shares = [i for i in group if i.market in (0, 1)]
            hk_shares = [i for i in group if i.market == 116]
            if len(a_shares) == 1 and len(hk_shares) == 1:
                self._ah_pairs[a_shares[0].secid] = hk_shares[0].secid
            elif len(a_shares) > 1 or len(hk_shares) > 1:
                self._ambiguous_core_names.add(core)

    @classmethod
    def from_market_store(cls, store: MarketStore) -> "EntityMasterIndex":
        return cls(store.list_instruments(asset_type="stock"))

    @classmethod
    def from_market_db(cls, market_db_path: str | Path) -> "EntityMasterIndex":
        path = Path(market_db_path)
        if not path.exists():
            return cls(())
        try:
            store = MarketStore(path)
            return cls.from_market_store(store)
        except sqlite3.Error as exc:
            logger.warning("Failed to load EntityMasterIndex from %s: %s", path, exc)
            return cls(())

    def __len__(self) -> int:
        return len(self._by_secid)

    @property
    def is_empty(self) -> bool:
        return not self._by_secid

    def all_instruments(self) -> list[Instrument]:
        return list(self._by_secid.values())

    def get_by_secid(self, secid: str) -> Instrument | None:
        return self._by_secid.get(secid)

    def get_hk_pair(self, a_secid: str) -> str | None:
        return self._ah_pairs.get(a_secid)

    def is_ambiguous_core(self, core_name: str) -> bool:
        return core_name in self._ambiguous_core_names

    def lookup_by_code(self, raw_code: str) -> Instrument | None:
        secid = parse_security_code(raw_code)
        if secid is None:
            return None
        return self._by_secid.get(secid)

    def lookup_by_identifiers(self, identifiers: dict[str, str]) -> Instrument | None:
        """Resolve an instrument from whitelisted identifier keys."""
        if not identifiers:
            return None
        # Prefer explicit secid first, then ticker/stock_code/symbol/code
        ordered_keys = ("secid", "ticker", "stock_code", "symbol", "code")
        for key in ordered_keys:
            val = identifiers.get(key)
            if not val:
                continue
            inst = self.lookup_by_code(val)
            if inst is not None:
                return inst
        return None

    def lookup_by_exact_name(
        self, name: str, *, prefer_hk: bool = False
    ) -> Instrument | None:
        clean = clean_stock_short_name(name).lower()
        if not clean:
            return None
        matches = self._by_exact_name.get(clean)
        if not matches:
            return None
        return self._pick_single(matches, prefer_hk=prefer_hk)

    def lookup_by_core_name(
        self, name: str, *, prefer_hk: bool = False
    ) -> tuple[Instrument | None, list[Instrument]]:
        """Look up by core name.

        Returns ``(unique_match, all_candidates)``.
        - When unambiguous (or A+H dual-listed pair), ``unique_match`` is set.
        - When ambiguous (multiple same-market companies), ``unique_match`` is
          ``None`` and ``all_candidates`` lists the competing instruments.
        """
        core = extract_stock_core_name(name)
        if not core or len(core) < 2:
            return None, []
        group = self._by_core_name.get(core)
        if not group:
            return None, []
        if core in self._ambiguous_core_names:
            return None, list(group)
        picked = self._pick_single(group, prefer_hk=prefer_hk)
        return picked, list(group)

    def resolve_mention(
        self,
        mention: str,
        *,
        identifiers: dict[str, str] | None = None,
        entity_type: str | None = None,
        cross_lingual_aliases: dict[str, str] | None = None,
    ) -> tuple[Instrument | None, list[Instrument]]:
        """Resolve a mention + optional identifiers against stock master data.

        Returns ``(unique_match, ambiguous_candidates)``. Respects subsidiary
        guardrails so subsidiaries never hijack parent stock secids.
        """
        if entity_type in _NON_COMPANY_ENTITY_TYPES:
            return None, []

        prefer_hk = bool(_HK_HINT_RE.search(mention.strip()))

        # A1: Whitelisted identifier code match
        if identifiers:
            inst = self.lookup_by_identifiers(identifiers)
            if inst is not None:
                core = extract_stock_core_name(inst.name)
                short = clean_stock_short_name(inst.name)
                if not is_subsidiary_or_branch_name(
                    mention,
                    core,
                    entity_type=entity_type,
                    master_short_name=short,
                ):
                    return inst, [inst]
                return None, []

        # Also check if the mention itself is a security code (e.g. "000725.SZ")
        code_inst = self.lookup_by_code(mention)
        if code_inst is not None:
            return code_inst, [code_inst]

        # A2: Exact stock short name match
        exact = self.lookup_by_exact_name(mention, prefer_hk=prefer_hk)
        if exact is not None:
            return exact, [exact]

        # Try cross-lingual alias lookup if provided
        lookup_names = [mention]
        if cross_lingual_aliases:
            zh = cross_lingual_aliases.get(mention.strip().lower())
            if zh and zh not in lookup_names:
                lookup_names.append(zh)

        # Try exact name on cross-lingual alias
        for candidate_name in lookup_names[1:]:
            exact_cl = self.lookup_by_exact_name(candidate_name, prefer_hk=prefer_hk)
            if exact_cl is not None:
                return exact_cl, [exact_cl]

        # A2b: Core name lookup (after stripping legal parent suffixes)
        for candidate_name in lookup_names:
            cleaned = clean_stock_short_name(candidate_name)
            stripped_legal = _strip_parent_legal_suffix(cleaned)
            for probe in dict.fromkeys([candidate_name, stripped_legal]):
                unique, group = self.lookup_by_core_name(probe, prefer_hk=prefer_hk)
                if unique is not None:
                    core = extract_stock_core_name(unique.name)
                    short = clean_stock_short_name(unique.name)
                    if is_subsidiary_or_branch_name(
                        candidate_name,
                        core,
                        entity_type=entity_type,
                        master_short_name=short,
                    ):
                        return None, []
                    return unique, group
                if group:
                    # Ambiguous core name (e.g. "平安")
                    return None, group

        return None, []

    @staticmethod
    def _pick_single(
        matches: list[Instrument], *, prefer_hk: bool = False
    ) -> Instrument | None:
        if len(matches) == 1:
            return matches[0]
        a_shares = [i for i in matches if i.market in (0, 1)]
        hk_shares = [i for i in matches if i.market == 116]
        if prefer_hk and len(hk_shares) == 1:
            return hk_shares[0]
        if len(a_shares) == 1 and len(hk_shares) == 1:
            return a_shares[0]
        return None


@dataclass
class AnchorConflict:
    """Audit record for a skipped or contested anchoring decision."""

    kind: Literal["subsidiary_code_conflict", "secid_competition"]
    entity_id: str
    canonical_name: str
    target_secid: str
    reason: str
    winner_entity_id: str | None = None


@dataclass
class AnchorReport:
    """Summary report returned by ``anchor_entities_with_master``."""

    mode: Literal["backfill", "seed"]
    dry_run: bool
    scanned: int = 0
    anchored: int = 0
    short_name_updated: int = 0
    curated_updated: int = 0
    seeded: int = 0
    skipped: int = 0
    conflicts: list[AnchorConflict] = field(default_factory=list)
    updated_entity_ids: list[str] = field(default_factory=list)

    @property
    def total_written(self) -> int:
        return self.anchored + self.short_name_updated + self.curated_updated + self.seeded


def _apply_instrument_anchor(
    entity: Entity,
    inst: Instrument,
    master_index: EntityMasterIndex,
    now: datetime,
) -> bool:
    """Apply *inst* anchor to *entity* in-place. Returns True if any field changed."""
    changed = False
    short = clean_stock_short_name(inst.name)
    if entity.secid != inst.secid:
        entity.secid = inst.secid
        changed = True
    if entity.short_name != short:
        entity.short_name = short
        changed = True
    if entity.identifiers.get("secid") != inst.secid:
        entity.identifiers["secid"] = inst.secid
        changed = True
    ticker = format_ticker_from_secid(inst.secid)
    if ticker and "ticker" not in entity.identifiers:
        entity.identifiers["ticker"] = ticker
        changed = True
    hk_pair = master_index.get_hk_pair(inst.secid)
    if hk_pair and entity.identifiers.get("hk_secid") != hk_pair:
        entity.identifiers["hk_secid"] = hk_pair
        changed = True
    if changed:
        entity.updated_at = now
    return changed


def _candidate_priority_key(
    entity: Entity, inst: Instrument, has_valid_code: bool
) -> tuple[int, int, int, int, str, str]:
    """Deterministic winner selection when multiple entities compete for one secid."""
    short = clean_stock_short_name(inst.name).lower()
    exact_short_hit = 0 if clean_stock_short_name(entity.canonical_name).lower() == short else 1
    code_rank = 0 if has_valid_code else 1
    return (
        exact_short_hit,
        code_rank,
        -len(entity.source_ku_ids),
        len(entity.canonical_name),
        entity.created_at.isoformat(),
        entity.entity_id,
    )


def anchor_entities_with_master(
    entity_repo: EntityRepository,
    master_index: EntityMasterIndex,
    *,
    mode: Literal["backfill", "seed"] = "backfill",
    dry_run: bool = True,
) -> tuple[AnchorReport, list[Entity]]:
    """Idempotently backfill existing entities (and optionally seed missing stocks).

    Guarantees:
    - Never modifies or deletes existing ``entity_id`` values.
    - Never alters existing ``canonical_name`` values.
    - Enforces subsidiary guardrails (blocks dirty codes like ``小米汽车`` + ``HK01810``).
    - Resolves multi-entity ``secid`` competition deterministically, logging losers
      in ``report.conflicts`` without deleting them.
    - Wraps writes in a single ``BEGIN IMMEDIATE`` transaction when ``dry_run=False``.
    """
    from src.entities import Entity, EntityRepository as _ER, normalize_entity_name

    report = AnchorReport(mode=mode, dry_run=dry_run)
    now = datetime.now(UTC)

    all_entities = entity_repo.get_all()
    report.scanned = len(all_entities)

    # Track already-claimed secids
    claimed_secids: dict[str, str] = {}
    for ent in all_entities:
        if ent.secid:
            claimed_secids[ent.secid] = ent.entity_id

    updated_entities: dict[str, Entity] = {}
    # Unanchored candidates competing for each secid: secid -> [(entity, inst, has_valid_code)]
    competitors: dict[str, list[tuple[Entity, Instrument, bool]]] = {}

    for ent in all_entities:
        if ent.entity_type in _NON_COMPANY_ENTITY_TYPES:
            report.skipped += 1
            continue

        # Case 1: Already anchored with a secid in master_index
        if ent.secid:
            inst = master_index.get_by_secid(ent.secid)
            if inst is not None:
                if _apply_instrument_anchor(ent, inst, master_index, now):
                    updated_entities[ent.entity_id] = ent
                    report.short_name_updated += 1
                else:
                    report.skipped += 1
            else:
                report.skipped += 1
            continue

        # Case 2: Unanchored entity — L1 code match
        inst_by_code = master_index.lookup_by_identifiers(ent.identifiers)
        if inst_by_code is not None:
            core = extract_stock_core_name(inst_by_code.name)
            short = clean_stock_short_name(inst_by_code.name)
            if is_subsidiary_or_branch_name(
                ent.canonical_name,
                core,
                entity_type=ent.entity_type,
                master_short_name=short,
            ):
                report.conflicts.append(
                    AnchorConflict(
                        kind="subsidiary_code_conflict",
                        entity_id=ent.entity_id,
                        canonical_name=ent.canonical_name,
                        target_secid=inst_by_code.secid,
                        reason="Subsidiary/branch name blocked from anchoring to parent secid via dirty code",
                    )
                )
                report.skipped += 1
                continue
            competitors.setdefault(inst_by_code.secid, []).append((ent, inst_by_code, True))
            continue

        # Case 3: Unanchored entity — L2 exact/core name match
        unique_inst, _ = master_index.resolve_mention(
            ent.canonical_name,
            entity_type=ent.entity_type,
            cross_lingual_aliases=_ER._CROSS_LINGUAL_ALIASES,
        )
        if unique_inst is not None:
            competitors.setdefault(unique_inst.secid, []).append((ent, unique_inst, False))
            continue

        report.skipped += 1

    # Adjudicate secid competitions
    for secid, group in sorted(competitors.items()):
        if secid in claimed_secids:
            winner_id = claimed_secids[secid]
            for ent, _inst, _ in group:
                report.conflicts.append(
                    AnchorConflict(
                        kind="secid_competition",
                        entity_id=ent.entity_id,
                        canonical_name=ent.canonical_name,
                        target_secid=secid,
                        reason=f"secid already claimed by {winner_id}",
                        winner_entity_id=winner_id,
                    )
                )
                report.skipped += 1
            continue

        group.sort(key=lambda item: _candidate_priority_key(item[0], item[1], item[2]))
        winner_ent, winner_inst, _ = group[0]
        if _apply_instrument_anchor(winner_ent, winner_inst, master_index, now):
            updated_entities[winner_ent.entity_id] = winner_ent
            report.anchored += 1
        claimed_secids[secid] = winner_ent.entity_id

        for loser_ent, _loser_inst, _ in group[1:]:
            report.conflicts.append(
                AnchorConflict(
                    kind="secid_competition",
                    entity_id=loser_ent.entity_id,
                    canonical_name=loser_ent.canonical_name,
                    target_secid=secid,
                    reason=f"Lost secid competition to {winner_ent.entity_id}",
                    winner_entity_id=winner_ent.entity_id,
                )
            )
            report.skipped += 1

    # Case 4: L3 curated cross-market master display-name fix (e.g. 特斯拉, 英伟达)
    for cm in CURATED_CROSS_MARKET_MASTERS:
        cm_core = normalize_entity_name(cm.short_name)
        matching_parents: list[Entity] = []
        matching_subsidiaries_with_alias: list[Entity] = []

        for ent in all_entities:
            if ent.entity_type in _NON_COMPANY_ENTITY_TYPES or ent.secid is not None:
                continue
            ent_norm = normalize_entity_name(ent.canonical_name)
            is_sub = is_subsidiary_or_branch_name(
                ent.canonical_name,
                cm_core,
                entity_type=ent.entity_type,
                master_short_name=cm.short_name,
            )
            alias_norms = {normalize_entity_name(a) for a in ent.aliases}
            if not is_sub and (
                ent_norm == cm_core
                or ent.canonical_name.strip().lower() in {a.lower() for a in cm.aliases}
            ):
                matching_parents.append(ent)
            elif is_sub and cm_core in alias_norms:
                matching_subsidiaries_with_alias.append(ent)

        if matching_parents:
            # Update parent entity's short_name & ticker; strip bare alias from subsidiaries
            matching_parents.sort(key=lambda e: (-len(e.source_ku_ids), e.entity_id))
            parent = matching_parents[0]
            changed = False
            if parent.short_name != cm.short_name:
                parent.short_name = cm.short_name
                changed = True
            if cm.ticker and "ticker" not in parent.identifiers:
                parent.identifiers["ticker"] = cm.ticker
                changed = True
            if changed:
                parent.updated_at = now
                updated_entities[parent.entity_id] = parent
                report.curated_updated += 1

            for sub in matching_subsidiaries_with_alias:
                new_aliases = [
                    a for a in sub.aliases if normalize_entity_name(a) != cm_core
                ]
                if len(new_aliases) != len(sub.aliases):
                    sub.aliases = new_aliases
                    sub.updated_at = now
                    updated_entities[sub.entity_id] = sub
                    report.curated_updated += 1
        elif len(matching_subsidiaries_with_alias) == 1:
            # Legacy merged entity carrying all news under a subsidiary name:
            # keep its entity_id intact, set short_name & ticker for clean display.
            legacy = matching_subsidiaries_with_alias[0]
            changed = False
            if legacy.short_name != cm.short_name:
                legacy.short_name = cm.short_name
                changed = True
            if cm.ticker and "ticker" not in legacy.identifiers:
                legacy.identifiers["ticker"] = cm.ticker
                changed = True
            if changed:
                legacy.updated_at = now
                updated_entities[legacy.entity_id] = legacy
                report.curated_updated += 1

    # Optional seed mode: create deterministic seed entities for unanchored stocks
    if mode == "seed":
        existing_ids = {e.entity_id for e in all_entities}
        for inst in master_index.all_instruments():
            if inst.secid in claimed_secids:
                continue
            seed_id = f"ent_sec_{inst.secid.replace('.', '_')}"
            if seed_id in existing_ids:
                continue
            short = clean_stock_short_name(inst.name)
            core = extract_stock_core_name(inst.name)
            aliases = [short]
            if core and core != short.lower() and core not in {a.lower() for a in aliases}:
                aliases.append(core)
            identifiers: dict[str, str] = {"secid": inst.secid}
            ticker = format_ticker_from_secid(inst.secid)
            if ticker:
                identifiers["ticker"] = ticker
            hk_pair = master_index.get_hk_pair(inst.secid)
            if hk_pair:
                identifiers["hk_secid"] = hk_pair
            seed_ent = Entity(
                entity_id=seed_id,
                entity_type="Company",
                canonical_name=short,
                short_name=short,
                secid=inst.secid,
                aliases=aliases,
                identifiers=identifiers,
                tags=["listed_seed"],
                source_ku_ids=[],
                created_at=now,
                updated_at=now,
            )
            updated_entities[seed_ent.entity_id] = seed_ent
            claimed_secids[inst.secid] = seed_ent.entity_id
            report.seeded += 1

    to_write = list(updated_entities.values())
    report.updated_entity_ids = [e.entity_id for e in to_write]

    if not dry_run and to_write:
        with entity_repo._connect(write=True) as conn:  # noqa: SLF001
            conn.execute("BEGIN IMMEDIATE")
            try:
                entity_repo.ensure_master_schema(connection=conn)
                entity_repo.save_batch(to_write, connection=conn)
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    return report, to_write
