"""Offline deterministic unit tests for CNINFO / HKEXnews collectors, URL validation, and DB migration."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from collectors.base import (
    ArticleCollector,
    CollectedArticle,
    normalize_and_validate_url,
)
from collectors.cninfo_collector import (
    CNINFO_HOSTS,
    CninfoCollector,
    parse_cninfo_payload,
)
from collectors.database import Database
from collectors.eastmoney_crawler import EastMoneyCrawler
from collectors.hkexnews_collector import (
    HKEX_HOSTS,
    HkexnewsCollector,
    parse_hkexnews_feed_payload,
    parse_hkexnews_search_payload,
)
from collectors.runner import MultiSourceCollectorRunner, SourceSchedule
from src.knowledge_base import adapt_article_to_raw_document

FIXTURES_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "collectors"


def _load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. URL validation & security guardrails
# ---------------------------------------------------------------------------


def test_normalize_and_validate_url_security() -> None:
    # HTTPS on allowed host passes
    assert (
        normalize_and_validate_url(
            "https://static.cninfo.com.cn/finalpage/2026-12-29/1.pdf",
            allowed_hosts=CNINFO_HOSTS,
        )
        == "https://static.cninfo.com.cn/finalpage/2026-12-29/1.pdf"
    )
    # HTTP upgraded to HTTPS when host is in upgrade_http_hosts (dropping :80)
    assert (
        normalize_and_validate_url(
            "http://static.cninfo.com.cn:80/finalpage/2026-12-29/1.pdf",
            allowed_hosts=CNINFO_HOSTS,
            upgrade_http_hosts=CNINFO_HOSTS,
        )
        == "https://static.cninfo.com.cn/finalpage/2026-12-29/1.pdf"
    )
    # HTTP rejected when not in upgrade_http_hosts
    assert (
        normalize_and_validate_url(
            "http://static.cninfo.com.cn/finalpage/1.pdf",
            allowed_hosts=CNINFO_HOSTS,
        )
        is None
    )
    # Non-allowlisted host, invalid/disallowed ports, backslashes, javascript:, data:, file:,
    # credentials, private IPs, path traversal rejected (never raises)
    for bad_url in (
        "https://evil.example.com/1.pdf",
        "https://static.cninfo.com.cn:99999/1.pdf",
        "https://static.cninfo.com.cn:abc/1.pdf",
        "https://static.cninfo.com.cn:8080/1.pdf",
        r"https://static.cninfo.com.cn/a\..\secret.pdf",
        "javascript:alert(1)",
        "data:text/html,abc",
        "file:///etc/passwd",
        "https://user:pass@static.cninfo.com.cn/1.pdf",
        "https://127.0.0.1/1.pdf",
        "https://10.0.0.1/1.pdf",
        "https://static.cninfo.com.cn/a/../secret.pdf",
        "https://static.cninfo.com.cn/" + "a" * 1025,
    ):
        assert normalize_and_validate_url(bad_url, allowed_hosts=CNINFO_HOSTS) is None


# ---------------------------------------------------------------------------
# 2. CNINFO parser & collector
# ---------------------------------------------------------------------------


def test_parse_cninfo_fixture_mapping_and_noise_filter() -> None:
    payload = _load_fixture("cninfo_announcements.json")
    articles = parse_cninfo_payload(payload, filter_noise=True)

    # Item 5 ("英文版") filtered out -> 4 items remain
    assert len(articles) == 4
    by_id = {a.doc_id: a for a in articles}

    catl = by_id["cninfo_1220000001"]
    assert catl.title == "宁德时代：2026年半年度业绩预告 & 经营进展"
    assert catl.tickers == ["300750.SZ"]
    assert catl.raw_metadata["secids"] == ["0.300750"]
    assert catl.url == "https://static.cninfo.com.cn/finalpage/2026-12-29/1220000001.PDF"
    assert catl.source_type == "announcement"
    assert catl.credibility_tier == 1
    assert catl.market == "CN"
    assert "300750.SZ" in catl.content

    moutai = by_id["cninfo_1220000002"]
    assert moutai.tickers == ["600519.SH"]
    assert moutai.raw_metadata["secids"] == ["1.600519"]
    # http:// upgraded to https://
    assert moutai.url == "https://static.cninfo.com.cn/finalpage/2026-12-29/1220000002.PDF"
    assert moutai.publish_time == "2026-12-29T10:30:00+00:00"

    joint = by_id["cninfo_1220000003"]
    assert joint.tickers == ["000725.SZ", "002594.SZ"]
    assert joint.raw_metadata["secids"] == ["0.000725", "0.002594"]

    bse = by_id["cninfo_1220000004"]
    assert bse.tickers == ["830799.BJ"]
    assert bse.raw_metadata["secids"] == []


def test_parse_cninfo_empty_and_invalid_schema() -> None:
    assert parse_cninfo_payload({"announcements": None}) == []
    assert parse_cninfo_payload({"announcements": []}) == []
    with pytest.raises(ValueError):
        parse_cninfo_payload(["not", "a", "dict"])
    with pytest.raises(ValueError):
        parse_cninfo_payload({"announcements": "bad"})


def test_parse_cninfo_out_of_range_timestamps_skipped_safely() -> None:
    payload = {
        "announcements": [
            {
                "announcementId": "bad_overflow",
                "secCode": "300750",
                "secName": "宁德时代",
                "announcementTitle": "越界正时间戳公告",
                "announcementTime": 999999999999999999,
                "adjunctUrl": "finalpage/2026-12-29/1.PDF",
            },
            {
                "announcementId": "bad_negative",
                "secCode": "300750",
                "secName": "宁德时代",
                "announcementTitle": "越界负时间戳公告",
                "announcementTime": -9999999999999999,
                "adjunctUrl": "finalpage/2026-12-29/2.PDF",
            },
            {
                "announcementId": "bad_str_overflow",
                "secCode": "300750",
                "secName": "宁德时代",
                "announcementTitle": "越界字符串时间戳公告",
                "announcementTime": "999999999999999999",
                "adjunctUrl": "finalpage/2026-12-29/3.PDF",
            },
            {
                "announcementId": "good_1",
                "secCode": "300750",
                "secName": "宁德时代",
                "announcementTitle": "正常公告",
                "announcementTime": 1798502400000,
                "adjunctUrl": "finalpage/2026-12-29/4.PDF",
            },
        ]
    }
    articles = parse_cninfo_payload(payload)
    assert len(articles) == 1
    assert articles[0].doc_id == "cninfo_good_1"


def test_cninfo_collector_mock_transport_and_rate_limit() -> None:
    fixture = _load_fixture("cninfo_announcements.json")

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(200, json=fixture)

    collector = CninfoCollector(
        max_pages=2,
        page_delay=0.0,
        transport=httpx.MockTransport(_ok_handler),
        sleep_fn=lambda _: None,
        clock=lambda: datetime(2026, 12, 29, 12, 0, tzinfo=timezone(timedelta(hours=8))),
    )
    articles = collector.fetch_articles(limit=10)
    assert articles is not None
    assert len(articles) == 4

    # 429 rate-limit stops immediately and records retry_after
    calls = 0

    def _rate_limit_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, headers={"Retry-After": "45"})

    rl_collector = CninfoCollector(
        max_pages=3,
        page_delay=0.0,
        transport=httpx.MockTransport(_rate_limit_handler),
        sleep_fn=lambda _: None,
    )
    assert rl_collector.fetch_articles(limit=10) is None
    assert calls == 1
    assert rl_collector.last_retry_after == 45.0


# ---------------------------------------------------------------------------
# 3. HKEXnews parser & collector
# ---------------------------------------------------------------------------


def test_parse_hkexnews_feed_and_search_fixtures() -> None:
    feed_payload = _load_fixture("hkexnews_feed.json")
    feed_articles = parse_hkexnews_feed_payload(feed_payload, filter_derivatives=True)
    # Item 3 (code 54321 CBBC) filtered out -> 2 equity items remain
    assert len(feed_articles) == 2

    tencent = feed_articles[0]
    assert tencent.doc_id == "hkex_11600001"
    assert tencent.tickers == ["00700.HK"]
    assert tencent.raw_metadata["secids"] == ["116.00700"]
    assert tencent.publish_time == "2026-12-29T14:13:00+00:00"
    assert tencent.url == "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/1229/2026122901234.pdf"
    assert tencent.market == "HK"
    assert tencent.source_type == "announcement"
    assert "&" in tencent.title and "&amp;" not in tencent.title

    byd = feed_articles[1]
    assert byd.tickers == ["01211.HK", "81211.HK"]
    assert byd.raw_metadata["secids"] == ["116.01211", "116.81211"]

    search_payload = _load_fixture("hkexnews_search.json")
    search_articles = parse_hkexnews_search_payload(search_payload, filter_derivatives=True)
    assert len(search_articles) == 1
    assert search_articles[0].doc_id == "hkex_11700001"
    assert search_articles[0].tickers == ["00700.HK", "09988.HK"]
    assert search_articles[0].url == "https://www1.hkexnews.hk/listedco/listconews/sehk/2026/1229/2026122909999.pdf"


def test_hkexnews_collector_timeout_and_503() -> None:
    def _timeout_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    collector = HkexnewsCollector(
        transport=httpx.MockTransport(_timeout_handler),
        sleep_fn=lambda _: None,
    )
    assert collector.fetch_articles(limit=10) is None
    assert collector.last_error is not None

    def _503_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": "30"})

    rl_collector = HkexnewsCollector(
        transport=httpx.MockTransport(_503_handler),
        sleep_fn=lambda _: None,
    )
    assert rl_collector.fetch_articles(limit=10) is None
    assert rl_collector.last_retry_after == 30.0
    assert "www1.hkexnews.hk" in HKEX_HOSTS


# ---------------------------------------------------------------------------
# 4. EastMoney URL allowlist, MultiSourceCollectorRunner & DB lazy migration
# ---------------------------------------------------------------------------


def test_eastmoney_crawler_validates_url(tmp_path: Path) -> None:
    fixture = _load_fixture("eastmoney_fastnews.json")
    db_path = str(tmp_path / "em.db")
    crawler = EastMoneyCrawler(db_path=db_path)
    inserted = crawler.process_and_save(fixture["data"]["fastNewsList"])
    assert inserted == 2

    art1 = crawler.db.get_article_by_doc_id("em_202612290001")
    art2 = crawler.db.get_article_by_doc_id("em_202612290002")
    assert art1 is not None and art1["url"] == "https://finance.eastmoney.com/a/202612290001.html"
    assert art2 is not None and art2["url"] is None


def test_database_lazy_migration_and_raw_document_adapter(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create a legacy 9-column news_articles table
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE news_articles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                doc_id TEXT UNIQUE NOT NULL,
                title TEXT NOT NULL,
                content TEXT NOT NULL,
                publish_time TEXT NOT NULL,
                source_name TEXT NOT NULL,
                source_type TEXT,
                credibility_tier INTEGER DEFAULT 2,
                category TEXT NOT NULL,
                raw_tags TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            """
            INSERT INTO news_articles
                (doc_id, title, content, publish_time, source_name, source_type, credibility_tier, category, raw_tags)
            VALUES ('legacy_1', '旧新闻', '旧正文', '2026-12-01T00:00:00+00:00', '东方财富快讯', '财经媒体', 2, 'MARKET_VOLATILITY', '["快讯"]')
            """
        )
        conn.commit()

    # Opening Database does NOT alter the legacy table on read
    db = Database(str(db_path))
    assert db._article_extended_ready is False
    legacy_row = db.get_article_by_doc_id("legacy_1")
    assert legacy_row is not None
    assert legacy_row["url"] is None
    assert legacy_row["tickers"] == []
    assert legacy_row["language"] == "zh"

    # First write lazily migrates and persists full announcement metadata
    cninfo_articles = parse_cninfo_payload(_load_fixture("cninfo_announcements.json"))
    inserted = db.insert_articles_batch([a.to_db_dict() for a in cninfo_articles])
    assert inserted == 4
    assert db._article_extended_ready is True

    # Re-inserting is idempotent
    assert db.insert_articles_batch([a.to_db_dict() for a in cninfo_articles]) == 0

    stored = db.get_article_by_doc_id("cninfo_1220000001")
    assert stored is not None
    raw_doc = adapt_article_to_raw_document(stored)
    assert raw_doc.url == "https://static.cninfo.com.cn/finalpage/2026-12-29/1220000001.PDF"
    assert raw_doc.market == "CN"
    assert raw_doc.tickers == ["300750.SZ"]
    assert raw_doc.raw_metadata["exchange"] == "CNINFO"


def test_multi_source_runner_isolates_failures(tmp_path: Path) -> None:
    class _FailingCollector(ArticleCollector):
        name = "failing_src"

        def fetch_articles(self, limit: int = 100) -> list[CollectedArticle] | None:
            self.last_error = "HTTP 429"
            self.last_retry_after = 120.0
            return None

    class _HealthyCollector(ArticleCollector):
        name = "healthy_src"

        def fetch_articles(self, limit: int = 100) -> list[CollectedArticle] | None:
            return parse_hkexnews_feed_payload(_load_fixture("hkexnews_feed.json"))

    db = Database(str(tmp_path / "runner.db"))
    now = 1000.0
    failing_sched = SourceSchedule(collector=_FailingCollector(), interval=60.0, limit=10)
    healthy_sched = SourceSchedule(collector=_HealthyCollector(), interval=60.0, limit=10)
    runner = MultiSourceCollectorRunner(
        db=db,
        schedules=[failing_sched, healthy_sched],
        clock=lambda: now,
        sleep_fn=lambda _: None,
    )

    stats = runner.run_once()
    by_src = {s.source: s for s in stats}
    assert by_src["failing_src"].failed is True
    assert failing_sched.consecutive_errors == 1
    assert failing_sched.next_run_at == now + 120.0  # respected Retry-After

    assert by_src["healthy_src"].failed is False
    assert by_src["healthy_src"].inserted == 2
    assert healthy_sched.consecutive_errors == 0
    assert healthy_sched.next_run_at == now + 60.0
    assert db.get_article_count() == 2
