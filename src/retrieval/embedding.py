"""Embedding provider for dense retrieval.

Uses OpenAI-compatible API configured via environment variables:
  OPENAI_EMBEDDING_BASE_URL
  OPENAI_EMBEDDING_API_KEY
  OPENAI_EMBEDDING_MODEL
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

# SiliconFlow's /embeddings endpoint accepts at most 32 input strings per
# request; other OpenAI-compatible providers impose similar caps.
MAX_BATCH = 32

# Per-minute rate limits (SiliconFlow free tier: 2000 RPM / 500K TPM) need a
# full-window cooldown; the seconds-level backoff for transient errors cannot
# outlast them, so 429 gets its own longer wait and attempt budget (offline only).
RATE_LIMIT_COOLDOWN = 60.0
MAX_RATE_LIMIT_WAITS = 10

# Online fail-fast defaults (serve mode)
ONLINE_CONNECT_TIMEOUT = 2.0
ONLINE_READ_TIMEOUT = 5.0
ONLINE_MAX_RETRIES = 2  # 1 initial + 1 fast retry on transient 5xx/network
ONLINE_RETRY_DELAY = 0.2


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    stripped = value.strip()
    try:
        parsed = float(stripped)
        return parsed if parsed > 0 else None
    except ValueError:
        return None


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Protocol for embedding providers."""

    def embed(self, texts: list[str]) -> list[list[float]]: ...

    @property
    def dim(self) -> int: ...

    @property
    def model_name(self) -> str: ...


class OpenAICompatEmbedding:
    """Embedding via OpenAI-compatible API (OpenRouter, etc.).

    Uses httpx directly instead of the OpenAI SDK to avoid
    response-parsing incompatibilities with non-OpenAI providers.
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
            os.environ.get("OPENAI_EMBEDDING_BASE_URL") or ""
        ).rstrip("/")
        self._api_key = os.environ.get("OPENAI_EMBEDDING_API_KEY", "")
        self._model = os.environ.get(
            "OPENAI_EMBEDDING_MODEL", "text-embedding-3-small"
        )

        if not self._api_key:
            raise ValueError("OPENAI_EMBEDDING_API_KEY not configured")

        self._dim: int | None = None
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
                    name="embedding",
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

    def embed(
        self, texts: list[str], *, retries: int = 3, base_delay: float = 2.0
    ) -> list[list[float]]:
        if not texts:
            return []
        if self._online:
            return self._embed_online(texts)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), MAX_BATCH):
            chunk = texts[start : start + MAX_BATCH]
            vectors.extend(
                self._embed_chunk(chunk, retries=retries, base_delay=base_delay)
            )
        return vectors

    def _embed_online(self, texts: list[str]) -> list[list[float]]:
        """Fail-fast online embedding with pooled keep-alive + circuit breaker."""
        assert self._client is not None
        assert self._breaker is not None

        vectors: list[list[float]] = []
        for start in range(0, len(texts), MAX_BATCH):
            chunk = texts[start : start + MAX_BATCH]
            with self._breaker.guard():
                last_exc: Exception | None = None
                for attempt in range(ONLINE_MAX_RETRIES):
                    try:
                        resp = self._client.post(
                            f"{self._base_url}/embeddings",
                            headers={"Authorization": f"Bearer {self._api_key}"},
                            json={"model": self._model, "input": chunk},
                        )
                        resp.raise_for_status()
                        data = resp.json()["data"]
                        chunk_vecs = [
                            d["embedding"]
                            for d in sorted(data, key=lambda d: d["index"])
                        ]
                        if self._dim is None and chunk_vecs:
                            self._dim = len(chunk_vecs[0])
                        vectors.extend(chunk_vecs)
                        last_exc = None
                        break
                    except httpx.HTTPStatusError as exc:
                        last_exc = exc
                        status = exc.response.status_code
                        if status == 429:
                            retry_after = _parse_retry_after(
                                exc.response.headers.get("Retry-After")
                            )
                            self._breaker.record_rate_limit(retry_after)
                            raise RuntimeError(
                                "Online embedding rate-limited (429); circuit opened"
                            ) from exc
                        if 400 <= status < 500:
                            self._breaker.record_failure()
                            raise RuntimeError(
                                f"Online embedding client error ({status})"
                            ) from exc
                        if attempt + 1 < ONLINE_MAX_RETRIES:
                            time.sleep(ONLINE_RETRY_DELAY)
                            continue
                        self._breaker.record_failure()
                        raise RuntimeError(
                            f"Online embedding failed after {ONLINE_MAX_RETRIES} attempts"
                        ) from exc
                    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
                        last_exc = exc
                        if attempt + 1 < ONLINE_MAX_RETRIES:
                            time.sleep(ONLINE_RETRY_DELAY)
                            continue
                        self._breaker.record_failure()
                        raise RuntimeError(
                            f"Online embedding failed after {ONLINE_MAX_RETRIES} attempts"
                        ) from exc
                if last_exc is not None:  # pragma: no cover
                    self._breaker.record_failure()
                    raise RuntimeError("Online embedding failed") from last_exc
        return vectors

    def _embed_chunk(
        self, texts: list[str], *, retries: int, base_delay: float
    ) -> list[list[float]]:
        last_exc: Exception | None = None
        attempts = 0
        rate_limit_waits = 0
        while attempts < retries:
            try:
                resp = httpx.post(
                    f"{self._base_url}/embeddings",
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    json={"model": self._model, "input": texts},
                    timeout=120,
                )
                resp.raise_for_status()
                data = resp.json()["data"]
                vectors = [
                    d["embedding"] for d in sorted(data, key=lambda d: d["index"])
                ]
                if self._dim is None and vectors:
                    self._dim = len(vectors[0])
                return vectors
            except (httpx.HTTPError, KeyError) as exc:
                last_exc = exc
                if (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code == 429
                    and rate_limit_waits < MAX_RATE_LIMIT_WAITS
                ):
                    rate_limit_waits += 1
                    retry_after = exc.response.headers.get("Retry-After", "")
                    cooldown = (
                        float(retry_after)
                        if retry_after.isdigit()
                        else RATE_LIMIT_COOLDOWN
                    )
                    cooldown = max(cooldown, RATE_LIMIT_COOLDOWN)
                    logger.warning(
                        "Embedding rate-limited (429) — cooldown %.0fs (wait %d/%d)",
                        cooldown,
                        rate_limit_waits,
                        MAX_RATE_LIMIT_WAITS,
                    )
                    time.sleep(cooldown)
                    continue
                attempts += 1
                delay = base_delay * (2 ** (attempts - 1))
                logger.warning(
                    "Embedding attempt %d/%d failed: %s — retrying in %.1fs",
                    attempts,
                    retries,
                    exc,
                    delay,
                )
                time.sleep(delay)
        raise RuntimeError(f"Embedding failed after {retries} retries") from last_exc

    @property
    def dim(self) -> int:
        if self._dim is None:
            sample = self.embed(["test"])
            self._dim = len(sample[0])
        return self._dim

    @property
    def model_name(self) -> str:
        return self._model
