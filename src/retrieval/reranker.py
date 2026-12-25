"""Reranker provider for post-fusion precision re-ranking.

Uses the SiliconFlow rerank API (dedicated /rerank endpoint, NOT the
OpenAI-compatible chat interface), configured via environment variables:

  SILICONFLOW_API_KEY        (required)
  SILICONFLOW_BASE_URL       default https://api.siliconflow.cn/v1
  SILICONFLOW_RERANK_MODEL   default BAAI/bge-reranker-v2-m3
"""

from __future__ import annotations

import atexit
import logging
import os
import time
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import httpx

if TYPE_CHECKING:
    from src.retrieval.resilience import OnlineCircuitBreaker

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_RERANK_MODEL = "BAAI/bge-reranker-v2-m3"

ONLINE_CONNECT_TIMEOUT = 2.0
ONLINE_READ_TIMEOUT = 4.0
ONLINE_MAX_RETRIES = 2  # 1 initial + 1 fast retry on transient 5xx/network
ONLINE_RETRY_DELAY = 0.2


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = float(value.strip())
        return parsed if parsed > 0 else None
    except ValueError:
        return None


@runtime_checkable
class RerankProvider(Protocol):
    """Protocol for rerank providers."""

    def rerank(
        self, query: str, documents: list[str]
    ) -> list[tuple[int, float]]:
        """Return (document_index, relevance_score) sorted by score desc."""
        ...


class SiliconFlowReranker:
    """Rerank via SiliconFlow's dedicated /rerank endpoint.

    Follows the OpenAICompatEmbedding client pattern: direct httpx call,
    Bearer auth, exponential-backoff retries, RuntimeError on exhaustion.
    """

    def __init__(
        self,
        *,
        online: bool = False,
        client: httpx.Client | None = None,
        circuit_breaker: OnlineCircuitBreaker | None = None,
        read_timeout: float = ONLINE_READ_TIMEOUT,
    ) -> None:
        self._base_url = (
            os.environ.get("SILICONFLOW_BASE_URL") or DEFAULT_BASE_URL
        ).rstrip("/")
        self._api_key = os.environ.get("SILICONFLOW_API_KEY", "")
        self._model = os.environ.get(
            "SILICONFLOW_RERANK_MODEL", DEFAULT_RERANK_MODEL
        )

        if not self._api_key:
            raise ValueError("SILICONFLOW_API_KEY not configured")

        self._online = online
        self._owns_client = False
        self._client: httpx.Client | None = client
        self._breaker: OnlineCircuitBreaker | None = circuit_breaker

        if online:
            if self._client is None:
                self._client = httpx.Client(
                    limits=httpx.Limits(
                        max_connections=32,
                        max_keepalive_connections=16,
                    ),
                    timeout=httpx.Timeout(
                        connect=ONLINE_CONNECT_TIMEOUT,
                        read=read_timeout,
                        write=read_timeout,
                        pool=ONLINE_CONNECT_TIMEOUT,
                    ),
                )
                self._owns_client = True
                atexit.register(self.close)
            if self._breaker is None:
                from src.retrieval.resilience import OnlineCircuitBreaker

                self._breaker = OnlineCircuitBreaker(
                    name="reranker",
                    failure_threshold=3,
                    cooldown_seconds=30.0,
                )

    def close(self) -> None:
        """Close the owned pooled httpx client, if any."""
        if self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def rerank(
        self, query: str, documents: list[str], *, retries: int = 3, base_delay: float = 2.0
    ) -> list[tuple[int, float]]:
        if not documents:
            return []
        if self._online:
            return self._rerank_online(query, documents)
        last_exc: Exception | None = None
        for attempt in range(retries):
            try:
                resp = httpx.post(
                    f"{self._base_url}/rerank",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={
                        "model": self._model,
                        "query": query,
                        "documents": documents,
                        "return_documents": False,
                    },
                    timeout=60,
                )
                resp.raise_for_status()
                results = resp.json()["results"]
                ranked = [
                    (int(item["index"]), float(item["relevance_score"]))
                    for item in results
                ]
                ranked.sort(key=lambda pair: pair[1], reverse=True)
                return ranked
            except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                last_exc = exc
                delay = base_delay * (2**attempt)
                logger.warning(
                    "Rerank attempt %d/%d failed: %s — retrying in %.1fs",
                    attempt + 1,
                    retries,
                    exc,
                    delay,
                )
                time.sleep(delay)
        raise RuntimeError(f"Rerank failed after {retries} retries") from last_exc

    def _rerank_online(
        self, query: str, documents: list[str]
    ) -> list[tuple[int, float]]:
        """Fail-fast online rerank with pooled keep-alive + circuit breaker."""
        assert self._client is not None
        assert self._breaker is not None

        with self._breaker.guard():
            for attempt in range(ONLINE_MAX_RETRIES):
                try:
                    resp = self._client.post(
                        f"{self._base_url}/rerank",
                        headers={"Authorization": f"Bearer {self._api_key}"},
                        json={
                            "model": self._model,
                            "query": query,
                            "documents": documents,
                            "return_documents": False,
                        },
                    )
                    resp.raise_for_status()
                    results = resp.json()["results"]
                    ranked = [
                        (int(item["index"]), float(item["relevance_score"]))
                        for item in results
                    ]
                    ranked.sort(key=lambda pair: pair[1], reverse=True)
                    return ranked
                except httpx.HTTPStatusError as exc:
                    status = exc.response.status_code
                    if status == 429:
                        retry_after = _parse_retry_after(
                            exc.response.headers.get("Retry-After")
                        )
                        self._breaker.record_rate_limit(retry_after)
                        raise RuntimeError(
                            "Online rerank rate-limited (429); circuit opened"
                        ) from exc
                    if 400 <= status < 500:
                        self._breaker.record_failure()
                        raise RuntimeError(
                            f"Online rerank client error ({status})"
                        ) from exc
                    if attempt + 1 < ONLINE_MAX_RETRIES:
                        time.sleep(ONLINE_RETRY_DELAY)
                        continue
                    self._breaker.record_failure()
                    raise RuntimeError(
                        f"Online rerank failed after {ONLINE_MAX_RETRIES} attempts"
                    ) from exc
                except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                    if attempt + 1 < ONLINE_MAX_RETRIES:
                        time.sleep(ONLINE_RETRY_DELAY)
                        continue
                    self._breaker.record_failure()
                    raise RuntimeError(
                        f"Online rerank failed after {ONLINE_MAX_RETRIES} attempts"
                    ) from exc
        raise RuntimeError("Online rerank failed")  # pragma: no cover

    @property
    def model_name(self) -> str:
        return self._model


def try_create_reranker(*, online: bool = False) -> SiliconFlowReranker | None:
    """Create the reranker, or return None when unconfigured/disabled.

    Mirrors indexing.try_create_vector_index: absence of configuration is a
    supported degraded mode (weighted-fusion ordering is used instead), not an
    error. KNOWLEDGE_RERANK_DISABLED=1 forces the degraded mode for
    deterministic eval gates and tests.
    """
    if os.environ.get("KNOWLEDGE_RERANK_DISABLED", "") == "1":
        return None
    if not os.environ.get("SILICONFLOW_API_KEY"):
        return None
    try:
        return SiliconFlowReranker(online=online)
    except Exception:
        logger.warning("Reranker creation failed", exc_info=True)
        return None
