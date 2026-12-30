"""CNINFO (巨潮资讯网) A-share exchange announcement collector."""

from __future__ import annotations

import hashlib
import html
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
from src.entity_master import format_ticker_from_secid, parse_security_code

logger = logging.getLogger(__name__)

_CST = timezone(timedelta(hours=8))

CNINFO_QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
CNINFO_REFERER = (
    "https://www.cninfo.com.cn/new/commonUrl/pageOfSearch?url=disclosure/list/search"
)
CNINFO_STATIC_BASE = "https://static.cninfo.com.cn"
CNINFO_HOSTS = frozenset({"static.cninfo.com.cn", "www.cninfo.com.cn"})

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WHITESPACE_RE = re.compile(r"\s+")
_BSE_CODE_RE = re.compile(r"^(?:8\d{5}|4\d{5}|920\d{3})$")
_NOISE_TITLE_RE = re.compile(
    r"(?:（英文版）|\(英文版\)|英文版公告|英文版$|摘要附件$)",
    re.IGNORECASE,
)


def _clean_title(raw_title: str) -> str:
    without_tags = _HTML_TAG_RE.sub("", raw_title)
    unescaped = html.unescape(without_tags)
    return _WHITESPACE_RE.sub(" ", unescaped).strip()


def _parse_cninfo_timestamp(raw_time: Any) -> tuple[str, str]:
    """Convert CNINFO announcementTime (epoch ms or CST date string) to (utc_iso, cst_date)."""
    if isinstance(raw_time, (int, float)):
        try:
            dt_utc = datetime.fromtimestamp(float(raw_time) / 1000.0, tz=UTC)
        except (ValueError, OverflowError, OSError) as exc:
            raise ValueError(f"Out-of-range CNINFO announcementTime: {raw_time!r}") from exc
        dt_cst = dt_utc.astimezone(_CST)
        return dt_utc.isoformat(), dt_cst.strftime("%Y-%m-%d")

    if isinstance(raw_time, str):
        text = raw_time.strip()
        if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
            try:
                dt_utc = datetime.fromtimestamp(int(text) / 1000.0, tz=UTC)
            except (ValueError, OverflowError, OSError) as exc:
                raise ValueError(f"Out-of-range CNINFO announcementTime: {raw_time!r}") from exc
            dt_cst = dt_utc.astimezone(_CST)
            return dt_utc.isoformat(), dt_cst.strftime("%Y-%m-%d")
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
            try:
                dt_cst = datetime.strptime(text, fmt).replace(tzinfo=_CST)
                dt_utc = dt_cst.astimezone(UTC)
                return dt_utc.isoformat(), dt_cst.strftime("%Y-%m-%d")
            except ValueError:
                continue

    raise ValueError(f"Unparseable CNINFO announcementTime: {raw_time!r}")


def _map_cninfo_codes(raw_sec_code: Any) -> tuple[list[str], list[str]]:
    """Map CNINFO secCode string(s) into (tickers, secids)."""
    if not raw_sec_code:
        return [], []
    tokens = [
        tok.strip()
        for tok in re.split(r"[,;，；\s]+", str(raw_sec_code))
        if tok.strip()
    ]
    tickers: list[str] = []
    secids: list[str] = []
    seen_tickers: set[str] = set()
    seen_secids: set[str] = set()

    for token in tokens:
        secid = parse_security_code(token)
        if secid is not None:
            ticker = format_ticker_from_secid(secid)
            if ticker and ticker not in seen_tickers:
                seen_tickers.add(ticker)
                tickers.append(ticker)
            if secid not in seen_secids:
                seen_secids.add(secid)
                secids.append(secid)
        elif _BSE_CODE_RE.match(token):
            bse_ticker = f"{token}.BJ"
            if bse_ticker not in seen_tickers:
                seen_tickers.add(bse_ticker)
                tickers.append(bse_ticker)

    return tickers, secids


def _infer_cninfo_category(title: str) -> str:
    if any(w in title for w in ("业绩", "年报", "半年报", "季报", "财务报告", "营收", "净利润")):
        return EventType.FINANCIAL_EARNINGS.name
    if any(w in title for w in ("并购", "收购", "重组", "合并", "分拆")):
        return EventType.CORPORATE_MERGER.name
    if any(w in title for w in ("监管", "处罚", "警示函", "问询函", "立案", "违规")):
        return EventType.REGULATORY_ACTION.name
    if any(w in title for w in ("辞职", "任命", "聘任", "董事长", "高管", "董事")):
        return EventType.EXECUTIVE_CHANGE.name
    if any(w in title for w in ("增发", "配股", "发行股份", "募集资金", "上市")):
        return EventType.IPO_FUNDING.name
    return EventType.MARKET_VOLATILITY.name


def parse_cninfo_payload(
    payload: Any,
    *,
    filter_noise: bool = True,
) -> list[CollectedArticle]:
    """Pure parser converting CNINFO ``hisAnnouncement/query`` JSON into ``CollectedArticle`` list.

    Raises ``ValueError`` if *payload* does not match the expected schema (fail-fast).
    """
    if not isinstance(payload, dict):
        raise ValueError(f"Expected CNINFO payload dict, got {type(payload).__name__}")

    announcements = payload.get("announcements")
    if announcements is None:
        return []
    if not isinstance(announcements, list):
        raise ValueError(
            f"Expected CNINFO 'announcements' list, got {type(announcements).__name__}"
        )

    articles: list[CollectedArticle] = []
    for item in announcements:
        if not isinstance(item, dict):
            continue

        raw_title = str(item.get("announcementTitle") or "")
        title = _clean_title(raw_title)
        if not title:
            continue
        if filter_noise and _NOISE_TITLE_RE.search(title):
            continue

        ann_time = item.get("announcementTime")
        try:
            publish_time, cst_date = _parse_cninfo_timestamp(ann_time)
        except ValueError:
            logger.warning("Skipping CNINFO item with invalid time: %r", ann_time)
            continue

        sec_code = str(item.get("secCode") or "").strip()
        sec_name = _WHITESPACE_RE.sub(" ", str(item.get("secName") or "")).strip()
        tickers, secids = _map_cninfo_codes(sec_code)

        adjunct_url = str(item.get("adjunctUrl") or "").strip()
        raw_url: str | None = None
        if adjunct_url:
            if adjunct_url.startswith(("http://", "https://")):
                raw_url = adjunct_url
            else:
                raw_url = f"{CNINFO_STATIC_BASE}/{adjunct_url.lstrip('/')}"
        valid_url = normalize_and_validate_url(
            raw_url,
            allowed_hosts=CNINFO_HOSTS,
            upgrade_http_hosts=CNINFO_HOSTS,
        )

        ann_id = str(item.get("announcementId") or "").strip()
        if ann_id:
            doc_id = f"cninfo_{ann_id}"
        else:
            digest = hashlib.sha256(
                f"{sec_code}|{ann_time}|{adjunct_url}|{title}".encode("utf-8")
            ).hexdigest()[:16]
            doc_id = f"cninfo_{digest}"

        tickers_str = "、".join(tickers) if tickers else sec_code
        if sec_name and tickers_str:
            issuer_desc = f"{sec_name}（{tickers_str}）"
        elif sec_name:
            issuer_desc = sec_name
        elif tickers_str:
            issuer_desc = tickers_str
        else:
            issuer_desc = "上市公司"

        content = (
            f"【A股交易所公告】{issuer_desc}于{cst_date}通过巨潮资讯网披露公告：《{title}》。"
        )

        raw_tags = ["交易所公告", "巨潮资讯"]
        column_id = str(item.get("columnId") or "").strip()
        adjunct_type = str(item.get("adjunctType") or "").strip()
        if adjunct_type:
            raw_tags.append(adjunct_type)

        raw_metadata: dict[str, Any] = {
            "exchange": "CNINFO",
            "announcement_id": ann_id or None,
            "org_id": item.get("orgId"),
            "sec_code": sec_code or None,
            "sec_name": sec_name or None,
            "secids": secids,
            "column_id": column_id or None,
            "adjunct_type": adjunct_type or None,
            "adjunct_size": item.get("adjunctSize"),
        }

        articles.append(
            CollectedArticle(
                doc_id=doc_id,
                title=title,
                content=content,
                publish_time=publish_time,
                source_name="巨潮资讯网",
                source_type="announcement",
                credibility_tier=1,
                category=_infer_cninfo_category(title),
                url=valid_url,
                market="CN",
                tickers=tickers,
                language="zh",
                raw_tags=raw_tags,
                raw_metadata=raw_metadata,
            )
        )

    return articles


class CninfoCollector(ArticleCollector):
    """Collector for CNINFO (巨潮资讯网) A-share announcements."""

    name = "cninfo"

    def __init__(
        self,
        *,
        max_pages: int = 5,
        page_size: int = 30,
        page_delay: float = 1.0,
        column: str = "szse",
        plate: str = "",
        lookback_days: int = 1,
        filter_noise: bool = True,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.max_pages = max(1, max_pages)
        self.page_size = min(30, max(1, page_size))
        self.page_delay = max(0.0, page_delay)
        self.column = column
        self.plate = plate
        self.lookback_days = max(0, lookback_days)
        self.filter_noise = filter_noise
        self._sleep = sleep_fn
        self._clock = clock or (lambda: datetime.now(_CST))
        self._http = HttpFetchClient(
            transport=transport,
            sleep_fn=sleep_fn,
            default_headers={
                "Referer": CNINFO_REFERER,
                "X-Requested-With": "XMLHttpRequest",
            },
        )

    def _build_date_window(self) -> str:
        now_cst = self._clock()
        if now_cst.tzinfo is None:
            now_cst = now_cst.replace(tzinfo=_CST)
        else:
            now_cst = now_cst.astimezone(_CST)
        start = (now_cst - timedelta(days=self.lookback_days)).strftime("%Y-%m-%d")
        end = now_cst.strftime("%Y-%m-%d")
        return f"{start}~{end}"

    def _query_pages(
        self,
        *,
        limit: int,
        stock: str = "",
        se_date: str | None = None,
    ) -> list[CollectedArticle] | None:
        self.last_error = None
        self.last_retry_after = None
        date_window = se_date or self._build_date_window()

        collected: list[CollectedArticle] = []
        seen_ids: set[str] = set()

        for page_num in range(1, self.max_pages + 1):
            if page_num > 1 and self.page_delay > 0:
                self._sleep(self.page_delay)

            form_data = {
                "pageNum": str(page_num),
                "pageSize": str(self.page_size),
                "column": self.column,
                "tabName": "fulltext",
                "plate": self.plate,
                "stock": stock,
                "searchkey": "",
                "secid": "",
                "category": "",
                "trade": "",
                "seDate": date_window,
                "sortName": "",
                "sortType": "",
                "isHLtitle": "false",
            }
            try:
                payload = self._http.request_json(
                    "POST",
                    CNINFO_QUERY_URL,
                    data=form_data,
                )
                page_items = parse_cninfo_payload(
                    payload, filter_noise=self.filter_noise
                )
            except FetchRateLimitError as exc:
                self.last_error = str(exc)
                self.last_retry_after = exc.retry_after
                logger.warning(
                    "CNINFO rate-limited on page %d (HTTP %d, retry_after=%s); stopping pagination",
                    page_num,
                    exc.status_code,
                    exc.retry_after,
                )
                return collected if collected else None
            except (FetchError, ValueError) as exc:
                self.last_error = str(exc)
                logger.error("CNINFO fetch/parse failed on page %d: %s", page_num, exc)
                return collected if collected else None

            for article in page_items:
                if article.doc_id not in seen_ids:
                    seen_ids.add(article.doc_id)
                    collected.append(article)
                    if len(collected) >= limit:
                        return collected

            has_more = bool(payload.get("hasMore")) if isinstance(payload, dict) else False
            if not has_more or not page_items:
                break

        return collected

    def fetch_articles(self, limit: int = 100) -> list[CollectedArticle] | None:
        return self._query_pages(limit=limit)

    def fetch_by_stock(
        self,
        code: str,
        org_id: str,
        *,
        limit: int = 30,
        se_date: str | None = None,
    ) -> list[CollectedArticle] | None:
        """Targeted backfill for a single A-share issuer."""
        stock_param = f"{code.strip()},{org_id.strip()}"
        return self._query_pages(limit=limit, stock=stock_param, se_date=se_date)
