"""HKEXnews (港交所披露易) Hong Kong exchange announcement collector."""

from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import httpx

from collectors.base import (
    ArticleCollector,
    CollectedArticle,
    FetchError,
    FetchRateLimitError,
    HttpFetchClient,
    normalize_and_validate_url,
)
from collectors.config import EventType

logger = logging.getLogger(__name__)

_HKT = timezone(timedelta(hours=8))

HKEX_MAIN_FEED_URL = "https://www1.hkexnews.hk/ncms/json/eds/lcisehk1relsdc_1.json"
HKEX_GEM_FEED_URL = "https://www1.hkexnews.hk/ncms/json/eds/lcigem1relsdc_1.json"
HKEX_REFERER = "https://www1.hkexnews.hk/index_c.htm"
HKEX_BASE_URL = "https://www1.hkexnews.hk"
HKEX_HOSTS = frozenset({"www1.hkexnews.hk", "www.hkexnews.hk"})

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_DIGITS_ONLY_RE = re.compile(r"^\d{1,5}$")


def _clean_text(raw: str) -> str:
    without_tags = _HTML_TAG_RE.sub("", raw)
    unescaped = html.unescape(without_tags)
    return _WHITESPACE_RE.sub(" ", unescaped).strip()


def _is_hk_equity_code(code5: str) -> bool:
    """Return True for HK main/GEM equities (00001-09999) and RMB dual-counter (80000-89999).

    Excludes structured products / warrants / CBBCs / bonds (10000-79999).
    """
    if not code5.isdigit() or len(code5) != 5:
        return False
    num = int(code5)
    return (1 <= num <= 9999) or (80000 <= num <= 89999)


def _parse_hkt_timestamp(raw_time: Any) -> tuple[str, str]:
    """Parse HKEXnews HKT timestamp into (utc_iso, hkt_date)."""
    if not isinstance(raw_time, str) or not raw_time.strip():
        raise ValueError(f"Unparseable HKEXnews timestamp: {raw_time!r}")
    text = raw_time.strip()
    for fmt in (
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y/%m/%d %H:%M:%S",
        "%Y/%m/%d %H:%M",
    ):
        try:
            dt_hkt = datetime.strptime(text, fmt).replace(tzinfo=_HKT)
            return dt_hkt.astimezone(UTC).isoformat(), dt_hkt.strftime("%Y-%m-%d")
        except ValueError:
            continue
    raise ValueError(f"Unparseable HKEXnews timestamp: {raw_time!r}")


def _infer_hkex_category(title: str, categories: list[str]) -> str:
    combined = f"{title} {' '.join(categories)}"
    if any(w in combined for w in ("業績", "业绩", "年報", "年报", "中期報告", "財務", "财务", "盈利")):
        return EventType.FINANCIAL_EARNINGS.name
    if any(w in combined for w in ("收購", "收购", "合併", "合并", "重組", "重组", "須予公布的交易", "须予公布的交易")):
        return EventType.CORPORATE_MERGER.name
    if any(w in combined for w in ("董事", "行政總裁", "高管", "辭任", "辞任", "委任")):
        return EventType.EXECUTIVE_CHANGE.name
    if any(w in combined for w in ("配售", "發行股份", "发行股份", "上市", "供股", "集資")):
        return EventType.IPO_FUNDING.name
    if any(w in combined for w in ("停牌", "復牌", "复牌", "監管", "监管", "訴訟", "诉讼")):
        return EventType.REGULATORY_ACTION.name
    return EventType.MARKET_VOLATILITY.name


def _build_hkex_article(
    *,
    news_id: str,
    raw_title: str,
    rel_time: Any,
    web_path: str,
    stocks: list[tuple[str, str]],
    categories: list[str],
    filter_derivatives: bool,
    feed_type: str,
) -> CollectedArticle | None:
    title = _clean_text(raw_title)
    if not title:
        return None

    try:
        publish_time, hkt_date = _parse_hkt_timestamp(rel_time)
    except ValueError:
        logger.warning("Skipping HKEXnews item with invalid relTime: %r", rel_time)
        return None

    tickers: list[str] = []
    secids: list[str] = []
    stock_labels: list[str] = []
    seen_codes: set[str] = set()
    had_numeric_code = False

    for raw_code, raw_name in stocks:
        code_clean = raw_code.strip()
        if not _DIGITS_ONLY_RE.match(code_clean):
            continue
        had_numeric_code = True
        code5 = code_clean.zfill(5)
        if filter_derivatives and not _is_hk_equity_code(code5):
            continue
        if code5 in seen_codes:
            continue
        seen_codes.add(code5)
        ticker = f"{code5}.HK"
        secid = f"116.{code5}"
        tickers.append(ticker)
        secids.append(secid)
        name_clean = _clean_text(raw_name)
        if name_clean:
            stock_labels.append(f"{name_clean}（{ticker}）")
        else:
            stock_labels.append(ticker)

    # If the announcement explicitly carried stock codes and every single one
    # was a filtered derivative/warrant/CBBC code, drop the noisy item.
    if filter_derivatives and had_numeric_code and not tickers:
        return None

    web_path_clean = web_path.strip()
    raw_url: str | None = None
    if web_path_clean:
        if web_path_clean.startswith(("http://", "https://")):
            raw_url = web_path_clean
        else:
            raw_url = f"{HKEX_BASE_URL}/{web_path_clean.lstrip('/')}"
    valid_url = normalize_and_validate_url(
        raw_url,
        allowed_hosts=HKEX_HOSTS,
        upgrade_http_hosts=HKEX_HOSTS,
    )

    clean_news_id = news_id.strip()
    if clean_news_id:
        doc_id = f"hkex_{clean_news_id}"
    else:
        digest = hashlib.sha256(
            f"{','.join(tickers)}|{rel_time}|{web_path_clean}|{title}".encode("utf-8")
        ).hexdigest()[:16]
        doc_id = f"hkex_{digest}"

    stock_desc = "、".join(stock_labels) if stock_labels else "港股上市公司"
    clean_cats = [c for c in (_clean_text(c) for c in categories) if c]
    if clean_cats:
        cat_str = "、".join(clean_cats)
        content = (
            f"【港股交易所公告】{stock_desc}于{hkt_date}通过港交所披露易发布公告"
            f"（分类：{cat_str}）：《{title}》。"
        )
    else:
        content = f"【港股交易所公告】{stock_desc}于{hkt_date}通过港交所披露易发布公告：《{title}》。"

    raw_tags = ["交易所公告", "港交所披露易", *clean_cats]
    raw_metadata: dict[str, Any] = {
        "exchange": "HKEX",
        "feed_type": feed_type,
        "news_id": clean_news_id or None,
        "raw_title": raw_title,
        "secids": secids,
        "hkex_categories": clean_cats,
    }

    return CollectedArticle(
        doc_id=doc_id,
        title=title,
        content=content,
        publish_time=publish_time,
        source_name="港交所披露易",
        source_type="announcement",
        credibility_tier=1,
        category=_infer_hkex_category(title, clean_cats),
        url=valid_url,
        market="HK",
        tickers=tickers,
        language="zh",
        raw_tags=raw_tags,
        raw_metadata=raw_metadata,
    )


def parse_hkexnews_feed_payload(
    payload: Any,
    *,
    filter_derivatives: bool = True,
) -> list[CollectedArticle]:
    """Parse HKEXnews JSON feed (``lcisehk1relsdc_1.json`` / ``lcigem1relsdc_1.json``)."""
    if not isinstance(payload, dict):
        raise ValueError(f"Expected HKEXnews feed dict, got {type(payload).__name__}")

    items = payload.get("newsInfoLst")
    if items is None:
        return []
    if not isinstance(items, list):
        raise ValueError(
            f"Expected HKEXnews 'newsInfoLst' list, got {type(items).__name__}"
        )

    articles: list[CollectedArticle] = []
    for item in items:
        if not isinstance(item, dict):
            continue

        raw_stocks = item.get("stock") or []
        stocks: list[tuple[str, str]] = []
        if isinstance(raw_stocks, list):
            for st in raw_stocks:
                if isinstance(st, dict):
                    stocks.append((str(st.get("sc") or ""), str(st.get("sn") or "")))

        categories: list[str] = []
        for cat_key in ("lTxt", "sTxt"):
            val = item.get(cat_key)
            if isinstance(val, str) and val.strip():
                categories.append(val.strip())

        article = _build_hkex_article(
            news_id=str(item.get("newsId") or ""),
            raw_title=str(item.get("title") or ""),
            rel_time=item.get("relTime"),
            web_path=str(item.get("webPath") or ""),
            stocks=stocks,
            categories=categories,
            filter_derivatives=filter_derivatives,
            feed_type="eds_json",
        )
        if article is not None:
            articles.append(article)

    return articles


def parse_hkexnews_search_payload(
    payload: Any,
    *,
    filter_derivatives: bool = True,
) -> list[CollectedArticle]:
    """Parse HKEXnews ``titleSearchServlet.do`` JSON response."""
    if not isinstance(payload, dict):
        raise ValueError(f"Expected HKEXnews search dict, got {type(payload).__name__}")

    raw_result = payload.get("result")
    if raw_result is None:
        return []
    if isinstance(raw_result, str):
        try:
            items = json.loads(raw_result)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid HKEXnews search 'result' JSON: {exc}") from exc
    elif isinstance(raw_result, list):
        items = raw_result
    else:
        raise ValueError(
            f"Expected HKEXnews 'result' list or JSON string, got {type(raw_result).__name__}"
        )

    if not isinstance(items, list):
        raise ValueError(
            f"Expected parsed HKEXnews search items list, got {type(items).__name__}"
        )

    articles: list[CollectedArticle] = []
    for item in items:
        if not isinstance(item, dict):
            continue

        codes = [c.strip() for c in str(item.get("STOCK_CODE") or "").split("<br/>") if c.strip()]
        names = [n.strip() for n in str(item.get("STOCK_NAME") or "").split("<br/>") if n.strip()]
        stocks = [
            (code, names[idx] if idx < len(names) else "")
            for idx, code in enumerate(codes)
        ]

        categories: list[str] = []
        for key in ("LONG_TEXT", "SHORT_TEXT"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                categories.append(val.strip())

        article = _build_hkex_article(
            news_id=str(item.get("NEWS_ID") or ""),
            raw_title=str(item.get("TITLE") or ""),
            rel_time=item.get("DATE_TIME"),
            web_path=str(item.get("FILE_LINK") or ""),
            stocks=stocks,
            categories=categories,
            filter_derivatives=filter_derivatives,
            feed_type="title_search",
        )
        if article is not None:
            articles.append(article)

    return articles


class HkexnewsCollector(ArticleCollector):
    """Collector for HKEXnews (港交所披露易) announcements."""

    name = "hkexnews"

    def __init__(
        self,
        *,
        include_gem: bool = False,
        filter_derivatives: bool = True,
        page_delay: float = 0.5,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.include_gem = include_gem
        self.filter_derivatives = filter_derivatives
        self.page_delay = max(0.0, page_delay)
        self._sleep = sleep_fn
        self._http = HttpFetchClient(
            transport=transport,
            sleep_fn=sleep_fn,
            default_headers={"Referer": HKEX_REFERER},
        )

    def fetch_articles(self, limit: int = 100) -> list[CollectedArticle] | None:
        self.last_error = None
        self.last_retry_after = None

        urls = [HKEX_MAIN_FEED_URL]
        if self.include_gem:
            urls.append(HKEX_GEM_FEED_URL)

        collected: list[CollectedArticle] = []
        seen_ids: set[str] = set()
        any_succeeded = False

        for idx, url in enumerate(urls):
            if idx > 0 and self.page_delay > 0:
                self._sleep(self.page_delay)
            try:
                payload = self._http.request_json("GET", url)
                items = parse_hkexnews_feed_payload(
                    payload, filter_derivatives=self.filter_derivatives
                )
                any_succeeded = True
            except FetchRateLimitError as exc:
                self.last_error = str(exc)
                self.last_retry_after = exc.retry_after
                logger.warning(
                    "HKEXnews rate-limited on %s (HTTP %d, retry_after=%s)",
                    url,
                    exc.status_code,
                    exc.retry_after,
                )
                break
            except (FetchError, ValueError) as exc:
                self.last_error = str(exc)
                logger.error("HKEXnews fetch/parse failed on %s: %s", url, exc)
                continue

            for article in items:
                if article.doc_id not in seen_ids:
                    seen_ids.add(article.doc_id)
                    collected.append(article)
                    if len(collected) >= limit:
                        return collected

        if not any_succeeded:
            return None
        return collected
