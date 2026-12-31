"""Collector abstractions, safe HTTP client, and URL validation helpers."""

from __future__ import annotations

import ipaddress
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse, urlunparse

import httpx

from collectors.database import Database

logger = logging.getLogger(__name__)

MAX_URL_LENGTH = 1024
MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MiB OOM guardrail

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


class FetchError(RuntimeError):
    """Raised when an upstream HTTP fetch fails."""


class FetchRateLimitError(FetchError):
    """Raised when an upstream returns 403/429/503 anti-bot or rate-limit status."""

    def __init__(
        self,
        status_code: int,
        message: str = "",
        *,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message or f"Upstream rate-limited or blocked (HTTP {status_code})")
        self.status_code = status_code
        self.retry_after = retry_after


def _is_forbidden_ip_host(hostname: str) -> bool:
    """Return True if *hostname* is a private, loopback, link-local, or reserved IP."""
    cleaned = hostname.strip("[]")
    if cleaned.lower() in {"localhost", "localhost.localdomain"}:
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def normalize_and_validate_url(
    raw_url: str | None,
    *,
    allowed_hosts: Collection[str],
    upgrade_http_hosts: Collection[str] = (),
) -> str | None:
    """Validate and normalize an external document URL against a host allowlist.

    Rules:
    - Reject empty, control-character, >1024-char, credential-bearing,
      non-http(s), private/loopback IP, or path-traversal (``..``) URLs.
    - Allow ``https`` for any host in *allowed_hosts*.
    - Allow ``http`` ONLY for hosts in *upgrade_http_hosts* (upgraded to ``https``).
    - Invalid URLs degrade to ``None`` with a warning log (never persisted as dirty URLs).
    """
    if not raw_url or not isinstance(raw_url, str):
        return None

    candidate = raw_url.strip()
    if not candidate or len(candidate) > MAX_URL_LENGTH:
        logger.warning("Rejected URL (empty or exceeds %d chars)", MAX_URL_LENGTH)
        return None

    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate) or "\\" in candidate:
        logger.warning("Rejected URL containing control characters or backslashes")
        return None

    try:
        parsed = urlparse(candidate)
    except ValueError:
        logger.warning("Rejected unparseable URL: %r", candidate[:120])
        return None

    try:
        port = parsed.port
    except ValueError:
        logger.warning("Rejected URL with invalid port: %r", candidate[:120])
        return None

    if port is not None and port not in (80, 443):
        logger.warning("Rejected URL with disallowed port %d", port)
        return None

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        logger.warning("Rejected URL with disallowed scheme %r", scheme)
        return None

    if parsed.username or parsed.password:
        logger.warning("Rejected URL with embedded credentials")
        return None

    hostname = (parsed.hostname or "").lower()
    if not hostname or _is_forbidden_ip_host(hostname):
        logger.warning("Rejected URL with invalid or private host %r", hostname)
        return None

    allowed_lower = {h.lower() for h in allowed_hosts}
    if hostname not in allowed_lower:
        logger.warning("Rejected URL with non-allowlisted host %r", hostname)
        return None

    if scheme == "http":
        upgrade_lower = {h.lower() for h in upgrade_http_hosts}
        if hostname not in upgrade_lower:
            logger.warning("Rejected non-HTTPS URL for host %r", hostname)
            return None
        scheme = "https"
        if port == 80:
            port = None

    # Reject path traversal segments
    path_segments = [seg for seg in parsed.path.split("/") if seg]
    if any(seg == ".." or "%2e%2e" in seg.lower() for seg in path_segments):
        logger.warning("Rejected URL with path traversal: %r", candidate[:120])
        return None

    netloc = hostname if port is None else f"{hostname}:{port}"
    normalized = urlunparse(
        (scheme, netloc, parsed.path or "/", parsed.params, parsed.query, "")
    )
    if len(normalized) > MAX_URL_LENGTH:
        logger.warning("Rejected normalized URL exceeding %d chars", MAX_URL_LENGTH)
        return None
    return normalized


def _parse_retry_after(header_value: str | None) -> float | None:
    if not header_value:
        return None
    text = header_value.strip()
    try:
        seconds = float(text)
        return max(0.0, seconds)
    except ValueError:
        return None


@dataclass
class CollectedArticle:
    """Normalized article record produced by any collector."""

    doc_id: str
    title: str
    content: str
    publish_time: str
    source_name: str
    source_type: str
    credibility_tier: int
    category: str
    url: str | None = None
    market: str | None = None
    tickers: list[str] = field(default_factory=list)
    language: str = "zh"
    raw_tags: list[str] = field(default_factory=list)
    raw_metadata: dict[str, Any] = field(default_factory=dict)

    def to_db_dict(self) -> dict[str, Any]:
        """Serialize to the dictionary shape accepted by ``Database.insert_articles_batch``."""
        return {
            "doc_id": self.doc_id,
            "title": self.title,
            "content": self.content,
            "publish_time": self.publish_time,
            "source_name": self.source_name,
            "source_type": self.source_type,
            "credibility_tier": self.credibility_tier,
            "category": self.category,
            "raw_tags": list(self.raw_tags),
            "url": self.url,
            "market": self.market,
            "tickers": list(self.tickers),
            "language": self.language or "zh",
            "raw_metadata": dict(self.raw_metadata),
        }


@dataclass
class CollectRunStats:
    """Summary statistics for a single collector run."""

    source: str
    fetched: int = 0
    inserted: int = 0
    skipped: int = 0
    failed: bool = False
    error: str | None = None
    retry_after: float | None = None


class HttpFetchClient:
    """Bounded, retry-aware HTTP client shared by announcement collectors.

    Guardrails:
    - Short connect/read timeouts (default 5s / 10s).
    - ``follow_redirects=False`` to prevent open-redirect escapes off allowlisted hosts.
    - Streamed body read capped at ``MAX_RESPONSE_BYTES`` (5 MiB) to protect 3.8GB hosts.
    - At most 1 retry on transient timeout/5xx (excluding 503); immediate fail on 403/429/503.
    - Supports injectable ``transport`` and ``sleep_fn`` for deterministic offline unit tests.
    """

    def __init__(
        self,
        *,
        connect_timeout: float = 5.0,
        read_timeout: float = 10.0,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
        max_retries: int = 1,
        retry_delay: float = 1.0,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        default_headers: dict[str, str] | None = None,
    ) -> None:
        self.connect_timeout = connect_timeout
        self.read_timeout = read_timeout
        self.max_response_bytes = max_response_bytes
        self.max_retries = max_retries
        self.retry_delay = retry_delay
        self._transport = transport
        self._sleep = sleep_fn
        self._default_headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        if default_headers:
            self._default_headers.update(default_headers)

    def request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Perform an HTTP request and parse its bounded JSON body."""
        merged_headers = dict(self._default_headers)
        if headers:
            merged_headers.update(headers)

        timeout = httpx.Timeout(
            connect=self.connect_timeout,
            read=self.read_timeout,
            write=5.0,
            pool=5.0,
        )

        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                with httpx.Client(
                    timeout=timeout,
                    follow_redirects=False,
                    transport=self._transport,
                ) as client:
                    with client.stream(
                        method,
                        url,
                        params=params,
                        data=data,
                        headers=merged_headers,
                    ) as response:
                        status = response.status_code
                        if status in (403, 429, 503):
                            retry_after = _parse_retry_after(
                                response.headers.get("Retry-After")
                            )
                            raise FetchRateLimitError(
                                status,
                                f"HTTP {status} from {url}",
                                retry_after=retry_after,
                            )
                        if status >= 500:
                            raise FetchError(f"Server error HTTP {status} from {url}")
                        if status != 200:
                            raise FetchError(f"Unexpected HTTP {status} from {url}")

                        chunks: list[bytes] = []
                        total_bytes = 0
                        for chunk in response.iter_bytes():
                            total_bytes += len(chunk)
                            if total_bytes > self.max_response_bytes:
                                raise FetchError(
                                    f"Response from {url} exceeded limit of {self.max_response_bytes} bytes"
                                )
                            chunks.append(chunk)
                        raw_body = b"".join(chunks)

                try:
                    return httpx.Response(200, content=raw_body).json()
                except ValueError as exc:
                    raise FetchError(f"Invalid JSON from {url}: {exc}") from exc

            except FetchRateLimitError:
                raise
            except (httpx.TimeoutException, httpx.TransportError, FetchError) as exc:
                last_exc = exc
                is_retryable = isinstance(
                    exc, (httpx.TimeoutException, httpx.TransportError)
                ) or "Server error HTTP 5" in str(exc)
                if is_retryable and attempt < self.max_retries:
                    logger.warning(
                        "Transient fetch error for %s (attempt %d/%d): %s",
                        url,
                        attempt + 1,
                        self.max_retries + 1,
                        exc,
                    )
                    self._sleep(self.retry_delay)
                    continue
                if isinstance(exc, FetchError):
                    raise
                raise FetchError(f"Request failed for {url}: {exc}") from exc

        raise FetchError(f"Request failed for {url}: {last_exc}")


class ArticleCollector(ABC):
    """Abstract base class for all news / announcement collectors."""

    name: str = "base"
    last_error: str | None = None
    last_retry_after: float | None = None

    @abstractmethod
    def fetch_articles(self, limit: int = 100) -> list[CollectedArticle] | None:
        """Fetch latest articles.

        Returns:
            - ``list[CollectedArticle]`` on success (possibly empty)
            - ``None`` on fetch failure so the runner can back off this source
        """

    def collect_once(self, db: Database, limit: int = 100) -> CollectRunStats:
        """Run one fetch-and-persist cycle."""
        self.last_error = None
        self.last_retry_after = None
        try:
            articles = self.fetch_articles(limit=limit)
        except Exception as exc:
            logger.error("Collector %s raised unexpected error: %s", self.name, exc)
            return CollectRunStats(
                source=self.name,
                failed=True,
                error=str(exc),
                retry_after=self.last_retry_after,
            )

        if articles is None:
            return CollectRunStats(
                source=self.name,
                failed=True,
                error=self.last_error or "fetch returned None",
                retry_after=self.last_retry_after,
            )

        if not articles:
            return CollectRunStats(source=self.name, fetched=0, inserted=0, skipped=0)

        rows = [article.to_db_dict() for article in articles]
        inserted = db.insert_articles_batch(rows)
        skipped = max(0, len(rows) - inserted)
        return CollectRunStats(
            source=self.name,
            fetched=len(rows),
            inserted=inserted,
            skipped=skipped,
            failed=False,
            retry_after=self.last_retry_after,
        )
