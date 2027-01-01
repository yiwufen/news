"""Reranker provider for post-fusion precision re-ranking.

Uses the SiliconFlow rerank API (dedicated /rerank endpoint, NOT the
OpenAI-compatible chat interface), configured via environment variables:

  RERANK_API_KEY        (required)
  RERANK_BASE_URL       default https://api.siliconflow.cn/v1
  RERANK_MODEL          default BAAI/bge-reranker-v2-m3
"""

from __future__ import annotations

import logging
import os
import time
import weakref
from typing import TYPE_CHECKING, Protocol, runtime_checkable

import httpx

from src.offline_health import category
from src.provider_env import AmbiguousProvider, credentials, provider_env

if TYPE_CHECKING:
    from src.retrieval.resilience import OnlineCircuitBreaker

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.siliconflow.cn/v1"
DEFAULT_RERANK_MODEL = "BAAI/bge-reranker-v2-m3"

ONLINE_CONNECT_TIMEOUT = 2.0
ONLINE_READ_TIMEOUT = 4.0
ONLINE_MAX_RETRIES = 2  # 1 initial + 1 fast retry on transient 5xx/connect error
ONLINE_RETRY_DELAY = 0.2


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
        self._api_key, self._base_url = credentials("RERANK", "SILICONFLOW", default_url=DEFAULT_BASE_URL)
        self._model = provider_env("RERANK_MODEL", "SILICONFLOW_RERANK_MODEL", DEFAULT_RERANK_MODEL)

        if not self._api_key:
            raise ValueError("RERANK_API_KEY (formerly SILICONFLOW_API_KEY) not configured")

        self._online = online
        self._owns_client = False
        self._client: httpx.Client | None = client
        self._finalizer: weakref.finalize | None = None
        self._breaker: OnlineCircuitBreaker | None = circuit_breaker

        if online:
            if self._client is None:
                pooled = httpx.Client(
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
                self._client = pooled
                self._owns_client = True
                self._finalizer = weakref.finalize(self, pooled.close)
            if self._breaker is None:
                from src.retrieval.resilience import OnlineCircuitBreaker

                self._breaker = OnlineCircuitBreaker(
                    name="reranker",
                    failure_threshold=3,
                    cooldown_seconds=30.0,
                )

    def close(self) -> None:
        """Close the owned pooled httpx client, if any."""
        if self._finalizer is not None:
            self._finalizer()
            self._finalizer = None
        elif self._owns_client and self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
        if self._owns_client:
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
                    category(exc),
                    delay,
                )
                time.sleep(delay)
        raise RuntimeError(f"Rerank failed after {retries} retries") from last_exc

    def _rerank_online(
        self, query: str, documents: list[str]
    ) -> list[tuple[int, float]]:
        """Fail-fast online rerank with pooled keep-alive + circuit breaker."""
        from src.retrieval.resilience import parse_retry_after

        client = self._client
        breaker = self._breaker
        if client is None or breaker is None:
            raise RuntimeError("Online rerank client is closed")

        with breaker.guard() as guard:
            for attempt in range(ONLINE_MAX_RETRIES):
                try:
                    resp = client.post(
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
                        retry_after = parse_retry_after(
                            exc.response.headers.get("Retry-After")
                        )
                        guard.record_rate_limit(retry_after)
                        raise RuntimeError(
                            "Online rerank rate-limited (429); circuit opened"
                        ) from exc
                    if status in (401, 403, 408):
                        guard.record_failure()
                        raise RuntimeError(
                            f"Online rerank upstream auth/timeout error ({status})"
                        ) from exc
                    if 400 <= status < 500:
                        guard.record_client_error()
                        raise RuntimeError(
                            f"Online rerank client error ({status})"
                        ) from exc
                    if attempt + 1 < ONLINE_MAX_RETRIES:
                        time.sleep(ONLINE_RETRY_DELAY)
                        continue
                    guard.record_failure()
                    raise RuntimeError(
                        f"Online rerank failed after {ONLINE_MAX_RETRIES} attempts"
                    ) from exc
                except httpx.TimeoutException as exc:
                    guard.record_failure()
                    raise RuntimeError("Online rerank timed out") from exc
                except (KeyError, ValueError, TypeError) as exc:
                    guard.record_failure()
                    raise RuntimeError(
                        "Online rerank malformed response"
                    ) from exc
                except httpx.HTTPError as exc:
                    if attempt + 1 < ONLINE_MAX_RETRIES:
                        time.sleep(ONLINE_RETRY_DELAY)
                        continue
                    guard.record_failure()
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
    if not (os.getenv("RERANK_API_KEY", "").strip() or os.getenv("SILICONFLOW_API_KEY", "").strip()):
        return None
    try:
        return SiliconFlowReranker(online=online)
    except AmbiguousProvider:
        logger.warning("Reranking disabled. Check RERANK_API_KEY and RERANK_BASE_URL together.")
        return None
    except Exception:
        logger.warning("Reranker creation failed")
        return None
