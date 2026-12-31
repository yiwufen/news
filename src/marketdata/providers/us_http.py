"""美股 HTTP 共享包装：endpoint 级节流 ``USRequestGate`` + 统一 GET。

东财 push2 在本机有 TLS 指纹域名级滚动封锁史，美股两个源因此共用一套
请求控制（news#37 §3.3）：

- ``USRequestGate`` 每实例按 endpoint（东财 push2 / push2his / searchapi，
  腾讯 qt / ifzq，即请求主机）独立节流：固定最短起始间隔 250ms、最多 2 个
  在途连接、排队超过 2 秒按**本地限流**失败（不记上游源故障、不重试）。
- 识别 429：一次即开该 endpoint 至少 60 秒冷却（解析非负整数秒或 HTTP
  Date，异常 header 用 60 秒），期间新请求直接失败，已排队请求发现冷却
  后退出；冷却同时覆盖直接 suggest。searchapi 的冷却不波及 push2/push2his。
- 使用单调时钟与 ``try/finally`` 释放 slot，取消向上传播；测试可注入
  clock/sleep，避免真实 sleep。等待队列用按需创建的 Future 而不是
  asyncio.Lock/Semaphore，使同一个 gate 可跨多个事件循环复用。一次
  acquire 的全部等待共用一个绝对 deadline；新请求排在队尾不抢空槽，
  被唤醒的队首直接承接空槽，被唤醒却取消的 waiter 把空槽转交给下一项。
- 取得槽后整次网络请求再包一层 ``timeout`` 总时限（排队预算单独计算），
  持续滴答的慢响应不会无限占用槽位；到期按可重试超时处理并释放槽。

分类口径（``ProviderError`` 兼容属性）：timeout / 连接 / TLS / 5xx 为可
重试临时失败；429、普通 4xx、本地限流不重试；429 与本地限流不计入熔断。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from src.marketdata.providers.base import ProviderError

logger = logging.getLogger(__name__)

DEFAULT_MIN_INTERVAL = 0.25
DEFAULT_MAX_INFLIGHT = 2
DEFAULT_MAX_QUEUE_WAIT = 2.0
MIN_RATE_LIMIT_COOLDOWN = 60.0
US_HTTP_TIMEOUT = 5.0


def endpoint_key(url: str) -> str:
    """节流/冷却键：请求主机名。"""
    try:
        return httpx.URL(url).host
    except ValueError:
        return url


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float:
    """429 冷却秒数：非负整数秒或 HTTP Date；缺失/异常/负数一律 60 秒，下限 60 秒。"""
    seconds: float | None = None
    if value is not None:
        text = value.strip()
        if text.isdigit():
            seconds = float(int(text))
        else:
            try:
                retry_at = parsedate_to_datetime(text)
                if retry_at.tzinfo is None:
                    retry_at = retry_at.replace(tzinfo=timezone.utc)
                current = now or datetime.now(timezone.utc)
                seconds = (retry_at - current).total_seconds()
            except (TypeError, ValueError, OverflowError):
                seconds = None
    if seconds is None or seconds < 0:
        seconds = MIN_RATE_LIMIT_COOLDOWN
    return max(MIN_RATE_LIMIT_COOLDOWN, seconds)


class _EndpointState:
    __slots__ = ("next_start_at", "inflight", "cooldown_until", "waiters")

    def __init__(self) -> None:
        self.next_start_at = 0.0
        self.inflight = 0
        self.cooldown_until = 0.0
        self.waiters: deque[asyncio.Future[None]] = deque()


def _local_error(provider: str, reason: str) -> ProviderError:
    return ProviderError(
        provider, reason, retryable=False, counts_toward_breaker=False
    )


class USRequestGate:
    """按 endpoint 独立节流的请求闸门（见模块文档）。"""

    def __init__(
        self,
        *,
        min_interval: float = DEFAULT_MIN_INTERVAL,
        max_inflight: int = DEFAULT_MAX_INFLIGHT,
        max_queue_wait: float = DEFAULT_MAX_QUEUE_WAIT,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._min_interval = min_interval
        self._max_inflight = max_inflight
        self._max_queue_wait = max_queue_wait
        self._clock = clock
        self._sleep = sleep
        self._endpoints: dict[str, _EndpointState] = {}

    @property
    def min_interval(self) -> float:
        return self._min_interval

    @property
    def max_inflight(self) -> int:
        return self._max_inflight

    @property
    def max_queue_wait(self) -> float:
        return self._max_queue_wait

    def _state(self, endpoint: str) -> _EndpointState:
        state = self._endpoints.get(endpoint)
        if state is None:
            state = _EndpointState()
            self._endpoints[endpoint] = state
        return state

    def cooldown_remaining(self, endpoint: str) -> float:
        state = self._endpoints.get(endpoint)
        if state is None:
            return 0.0
        return max(0.0, state.cooldown_until - self._clock())

    def inflight(self, endpoint: str) -> int:
        state = self._endpoints.get(endpoint)
        return state.inflight if state is not None else 0

    def mark_cooldown(self, endpoint: str, seconds: float) -> float:
        """开启（或延长）endpoint 冷却，返回实际冷却秒数；唤醒排队者让其退出。"""
        state = self._state(endpoint)
        duration = max(MIN_RATE_LIMIT_COOLDOWN, float(seconds))
        state.cooldown_until = max(state.cooldown_until, self._clock() + duration)
        self._wake_all(state)
        logger.warning(
            "us endpoint %s cooling for %.0fs after rate limit", endpoint, duration
        )
        return duration

    def _check_cooldown(self, endpoint: str, state: _EndpointState, provider: str) -> None:
        remaining = state.cooldown_until - self._clock()
        if remaining > 0:
            raise _local_error(
                provider,
                f"endpoint {endpoint} cooling after 429 for {remaining:.0f}s",
            )

    @staticmethod
    def _discard_waiter(state: _EndpointState, fut: asyncio.Future[None]) -> None:
        try:
            state.waiters.remove(fut)
        except ValueError:
            pass

    @staticmethod
    def _wake_all(state: _EndpointState) -> None:
        while state.waiters:
            fut = state.waiters.popleft()
            if not fut.done():
                fut.set_result(None)

    def _wake_next(self, state: _EndpointState) -> bool:
        """有空槽时按 FIFO 唤醒一个排队者；返回是否有人被唤醒。"""
        if state.inflight >= self._max_inflight:
            return False
        while state.waiters:
            fut = state.waiters.popleft()
            if not fut.done():
                fut.set_result(None)
                return True
        return False

    async def acquire(self, endpoint: str, *, provider: str) -> None:
        """取得一次请求许可；冷却中/排队超时抛本地限流 ``ProviderError``。

        队列秩序：新请求在任何排队者之后入队，不抢空槽；被 ``_wake_next``
        唤醒的队首在有槽时直接承接该槽（即使后面还有排队者），否则以同一
        绝对 deadline 重新排队。整个等待过程共用一个 deadline；被唤醒的
        waiter 若在拿到槽前被取消，把空槽转交给下一项，不会出现
        ``inflight=0`` 而后续 waiter 仍排队到超时的情况。
        """
        state = self._state(endpoint)
        self._check_cooldown(endpoint, state, provider)

        granted = not state.waiters and state.inflight < self._max_inflight
        deadline: float | None = None
        while not granted:
            if deadline is None:
                deadline = self._clock() + self._max_queue_wait
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            state.waiters.append(fut)
            try:
                remaining = max(0.0, deadline - self._clock())
                await asyncio.wait_for(fut, timeout=remaining)
            except TimeoutError:
                # 排队超时：按本地限流失败，不记上游源故障、不重试
                self._discard_waiter(state, fut)
                self._wake_next(state)
                raise _local_error(
                    provider,
                    f"local rate limit: queue wait exceeded "
                    f"{self._max_queue_wait:.1f}s for {endpoint}",
                ) from None
            except BaseException:
                # 取消向上传播；尚未取得 slot：离开队列，若已被唤醒则把空槽交给下一项
                self._discard_waiter(state, fut)
                self._wake_next(state)
                raise
            # 被唤醒：可能因 429 冷却而唤醒，先退出冷却检查；冷却中则级联唤醒
            # 后续排队者，让它们同样立即以冷却失败而不是睡到排队超时
            try:
                self._check_cooldown(endpoint, state, provider)
            except ProviderError:
                self._wake_next(state)
                raise
            # 被唤醒的队首承接空槽；竞争失败（恢复前槽已被占走）则以同一
            # deadline 重新排队。检查与计数之间没有 await，不会超发
            granted = state.inflight < self._max_inflight

        state.inflight += 1
        try:
            start_at = max(self._clock(), state.next_start_at)
            state.next_start_at = start_at + self._min_interval
            delay = start_at - self._clock()
            if delay > 0:
                await self._sleep(delay)
            # 等待起始间隔期间可能收到 429 冷却：已排队请求发现冷却后退出
            self._check_cooldown(endpoint, state, provider)
        except BaseException:
            self.release(endpoint)
            raise

    def release(self, endpoint: str) -> None:
        """释放 slot（``try/finally`` 调用），并按 FIFO 唤醒一个排队者。"""
        state = self._endpoints.get(endpoint)
        if state is None:
            return
        state.inflight = max(0, state.inflight - 1)
        self._wake_next(state)


async def us_get(
    client: httpx.AsyncClient,
    gate: USRequestGate,
    url: str,
    *,
    params: dict[str, str] | None = None,
    provider: str,
    timeout: float = US_HTTP_TIMEOUT,
) -> httpx.Response:
    """美股域共享 GET：经 gate 节流，HTTP 结果按口径归一为 ``ProviderError``。

    2xx/3xx 返回原响应交解析层；429 开冷却并立即失败；5xx 可重试；其他
    4xx 不重试；网络/超时可重试。取得槽之后整次网络请求受 ``timeout``
    总时限约束（httpx 的分阶段超时之外再包一层 deadline，持续少量滴答
    的慢响应不能无限占用 endpoint 槽）；排队预算在 gate 内单独计算。
    """
    endpoint = endpoint_key(url)
    await gate.acquire(endpoint, provider=provider)
    try:
        try:
            resp = await asyncio.wait_for(
                client.get(url, params=params, timeout=timeout), timeout=timeout
            )
        except TimeoutError as exc:
            # 总时限到期（wait_for 已取消底层请求）：可重试临时失败
            raise ProviderError(
                provider, f"timeout: total budget {timeout:.2f}s exceeded", retryable=True
            ) from exc
        except httpx.TimeoutException as exc:
            raise ProviderError(provider, f"timeout: {exc}", retryable=True) from exc
        except httpx.TransportError as exc:
            raise ProviderError(
                provider, f"transport error: {exc}", retryable=True
            ) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(provider, f"http error: {exc}", retryable=True) from exc
    except BaseException:
        gate.release(endpoint)
        raise
    try:
        if resp.status_code == httpx.codes.TOO_MANY_REQUESTS:
            retry_after = parse_retry_after(resp.headers.get("retry-after"))
            gate.mark_cooldown(endpoint, retry_after)
            raise ProviderError(
                provider,
                f"http 429 rate limited (retry after {retry_after:.0f}s)",
                retryable=False,
                retry_after=retry_after,
                counts_toward_breaker=False,
            )
        if resp.status_code >= 500:
            raise ProviderError(
                provider, f"http {resp.status_code}", retryable=True
            )
        if resp.status_code >= 400:
            raise ProviderError(
                provider, f"http {resp.status_code}", retryable=False
            )
        return resp
    finally:
        gate.release(endpoint)


async def us_get_json(
    client: httpx.AsyncClient,
    gate: USRequestGate,
    url: str,
    *,
    params: dict[str, str] | None = None,
    provider: str,
    timeout: float = US_HTTP_TIMEOUT,
) -> Any:
    """``us_get`` + JSON 解析；非 JSON 正文为源失败。"""
    resp = await us_get(
        client, gate, url, params=params, provider=provider, timeout=timeout
    )
    try:
        return resp.json()
    except ValueError as exc:
        raise ProviderError(provider, f"non-json body: {exc}", retryable=False) from exc


__all__ = [
    "DEFAULT_MAX_INFLIGHT",
    "DEFAULT_MAX_QUEUE_WAIT",
    "DEFAULT_MIN_INTERVAL",
    "MIN_RATE_LIMIT_COOLDOWN",
    "US_HTTP_TIMEOUT",
    "USRequestGate",
    "endpoint_key",
    "parse_retry_after",
    "us_get",
    "us_get_json",
]
