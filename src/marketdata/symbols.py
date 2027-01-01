"""美股行情标识与统一解析（news#37）。

secid 仍以东方财富为持久化权威：``{market}.{code}``，其中
``105``=NASDAQ、``106``=NYSE、``107``=东财 AMEX/NYSE Arca 分组。
东财 secid 一律用下划线股类后缀（``106.BRK_B``），展示用 symbol
用点（``BRK.B``）；腾讯 quote 用 ``usBRK.B``，日 K 用
``usBRK.B.N``。展示代码永远不写成东财请求符号或 SQLite 主键。

本模块只做纯字符串归一化，不触网、不读库；既有的
``600519.SH``/``sh600519``/``00700.HK``/``hk00700`` 与
``0.*``/``1.*``/``116.*``/``100.*`` 旧语义不在此处改变。
"""

from __future__ import annotations

import re

US_MARKETS: frozenset[int] = frozenset({105, 106, 107})

# 与 contracts/v1/kg-contract.json ``marketdata.us_secid_pattern`` 一致
US_SECID_PATTERN = r"^(105|106|107)[.][A-Z][A-Z0-9]{0,9}(?:_[A-Z])?$"

US_DOLLAR = "USD"

# 腾讯交易所后缀：105→.OQ（NASDAQ）、106→.N（NYSE）、107→.AM（AMEX/Arca）
_TENCENT_SUFFIX: dict[int, str] = {105: "OQ", 106: "N", 107: "AM"}

_US_SECID_RE = re.compile(US_SECID_PATTERN)
# 展示代码：ASCII 字母开头，最长 10 位，允许单字符股类后缀 .X / _X / -X
_US_SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}(?:[._-][A-Z])?$")
_US_SUFFIX_CODE_RE = re.compile(r"^[A-Z][A-Z0-9]{0,9}\.[A-Z]$")
_CLASS_SEPARATOR_RE = re.compile(r"[._-](?=[A-Z]$)")

# 旧域 secid（非 US 分支保留原语义）
LEGACY_SECID_RE = re.compile(r"^(?:0|1|100|116)\.([0-9A-Za-z]+)$")


def is_us_market(market: int | str | None) -> bool:
    """市场号是否属于美股白名单（105/106/107）。"""
    if market is None:
        return False
    try:
        return int(market) in US_MARKETS
    except (TypeError, ValueError):
        return False


def is_us_secid(secid: str | None) -> bool:
    """已是规范形态的美股 secid（``105.NVDA`` / ``106.BRK_B``）。"""
    return bool(secid) and _US_SECID_RE.match(secid) is not None


def normalize_us_symbol(symbol: str) -> str | None:
    """归一化美股代码为展示形态（``brk_b``/``BRK-B``/``BRK.B`` → ``BRK.B``）。

    外层去空白并转大写；仅在美股分支把单字符股类后缀 ``_X``/``-X``/``.X``
    归一为展示用 ``.X``。形状不符返回 None。
    """
    if not isinstance(symbol, str):
        return None
    upper = symbol.strip().upper()
    if not upper or not _US_SYMBOL_RE.match(upper):
        return None
    return _CLASS_SEPARATOR_RE.sub(".", upper)


def canonical_us_secid(secid: str) -> str | None:
    """任意已支持写法 → 唯一东财 secid；市场不在白名单或代码非法返回 None。

    按第一个点切分市场与代码，因此 ``106.BRK.B``、``106.brk-b``、
    ``106.BRK_B`` 都指向 ``106.BRK_B``；``106.TLT`` 保持 ``106.TLT``
    （错误市场不会退回 ``105.TLT``，由上层按精确查找失败处理）。
    """
    if not isinstance(secid, str):
        return None
    stripped = secid.strip()
    market_str, sep, code = stripped.partition(".")
    if not sep:
        return None
    try:
        market = int(market_str)
    except ValueError:
        return None
    if market not in US_MARKETS:
        return None
    normalized = normalize_us_symbol(code)
    if normalized is None:
        return None
    return f"{market}.{_to_request_code(normalized)}"


def split_secid(secid: str) -> tuple[int, str] | None:
    """``{market}.{code}`` → ``(market, 原样代码)``；无数字市场前缀返回 None。"""
    market_str, sep, code = secid.partition(".")
    if not sep or not market_str.isdigit() or not code:
        return None
    return int(market_str), code


def us_display_symbol(secid: str) -> str | None:
    """规范 secid → 展示 symbol（``106.BRK_B`` → ``BRK.B``）。"""
    canonical = canonical_us_secid(secid)
    if canonical is None:
        return None
    _, _, code = canonical.partition(".")
    return normalize_us_symbol(code)


def _to_request_code(display_symbol: str) -> str:
    """展示 symbol → 东财请求代码（``BRK.B`` → ``BRK_B``）。"""
    return display_symbol.replace(".", "_").replace("-", "_")


def us_request_code(secid: str) -> str | None:
    """规范 secid 的东财代码部分（``106.BRK_B`` → ``BRK_B``），供 suggest 查询。"""
    canonical = canonical_us_secid(secid)
    if canonical is None:
        return None
    return canonical.partition(".")[2]


def display_to_request_code(symbol: str) -> str | None:
    """展示 symbol → suggest 用的东财代码（``BRK.B`` → ``BRK_B``）。"""
    normalized = normalize_us_symbol(symbol)
    return None if normalized is None else _to_request_code(normalized)


def us_market_suffix(market: int) -> str | None:
    """东财市场号 → 腾讯交易所后缀（105→OQ、106→N、107→AM）。"""
    return _TENCENT_SUFFIX.get(market)


def parse_us_secid_input(query: str) -> str | None:
    """输入若是显式美股 secid（``105.NVDA``/``106.BRK.B``）返回其规范形态。

    非美股市场前缀（含 ``153.TCTZF`` 等未知数字前缀）返回 None，
    由调用方保留原本地精确查找语义，不会成为新的 US provider 请求。
    """
    if not isinstance(query, str):
        return None
    market_str, sep, _ = query.strip().partition(".")
    if not sep or not market_str.isdigit():
        return None
    if not is_us_market(market_str):
        return None
    return canonical_us_secid(query)


def strip_us_suffix(query: str) -> str | None:
    """``NVDA.US`` → ``NVDA``、``BRK.B.US`` → ``BRK.B``、``nvda.us`` → ``NVDA``。

    只剥最后的 ``.US``；剥掉后不是合法美股代码形态则返回 None。
    """
    if not isinstance(query, str):
        return None
    upper = query.strip().upper()
    if not upper.endswith(".US"):
        return None
    return normalize_us_symbol(upper[: -len(".US")])


def is_bare_us_code(query: str) -> bool:
    """裸 US 风格代码（``NVDA``/``BRK.B``/``BRK-B``/``brk_b``）。"""
    return normalize_us_symbol(query) is not None


def has_share_class_suffix(symbol: str) -> bool:
    """展示代码是否带单字符股类后缀（``BRK.B``）。"""
    normalized = normalize_us_symbol(symbol)
    return normalized is not None and _US_SUFFIX_CODE_RE.match(normalized) is not None


def us_compact_candidate(query: str) -> tuple[str, str | None] | None:
    """``US`` 前缀紧凑写法 → ``(完整代码, 剥前缀候选)``。

    完整代码本身必须是合法 ticker 形状（``USO``、``USNVDA``、``USBRK.B``）。
    剥去 ``US`` 后不再是合法代码形状（``US1``、``US``）时第二项为 None，
    调用方只允许做完整精确代码查找。
    """
    if not isinstance(query, str):
        return None
    upper = query.strip().upper()
    if len(upper) <= 2 or not upper.startswith("US"):
        return None
    full = normalize_us_symbol(upper)
    if full is None:
        return None
    stripped = normalize_us_symbol(upper[2:])
    return full, stripped


__all__ = [
    "LEGACY_SECID_RE",
    "US_DOLLAR",
    "US_MARKETS",
    "US_SECID_PATTERN",
    "canonical_us_secid",
    "display_to_request_code",
    "has_share_class_suffix",
    "is_bare_us_code",
    "is_us_market",
    "is_us_secid",
    "normalize_us_symbol",
    "parse_us_secid_input",
    "split_secid",
    "strip_us_suffix",
    "us_compact_candidate",
    "us_display_symbol",
    "us_market_suffix",
    "us_request_code",
]
