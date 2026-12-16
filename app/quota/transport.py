"""按登录账号记账与双通道并发控制的 httpx 传输层包装。

放在真正发往供应商的 HTTP 边界：
1. 先按通道（``chat`` / ``material``）异步申请并发许可；排队等待不阻塞事件循环，
   超时或排队期间取消直接退出，零扣额、不发供应商。
2. 取得许可后在工作线程执行发送前记账短事务（每次物理请求含 SDK 重试独立记账）；
   超限或用量库不可用时在发送前抛出并归还许可，供应商收不到请求。
3. 响应流正常读完、关闭、失败或取消时幂等归还许可；若线程内扣额事务已启动时外层
   协程被取消，当前协程立即停止且绝不继续转发供应商，许可待该短事务线程结束时自动归还。
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from typing import Any, AsyncIterator, Iterator

import httpx

from app.quota.concurrency import (
    ConcurrencyPermit,
    ModelConcurrencyLimiter,
    normalize_lane,
)
from app.quota.gate import UsageGate, acquire_model_request_async

_ACTOR: ContextVar[str | None] = ContextVar("hhu_quota_actor", default=None)
_REQUEST_ID: ContextVar[str | None] = ContextVar(
    "hhu_quota_request_id", default=None
)
_CONVERSATION_ID: ContextVar[str | None] = ContextVar(
    "hhu_quota_conversation_id", default=None
)
_BILLING_SOURCE: ContextVar[str] = ContextVar(
    "hhu_quota_billing_source", default="platform"
)
_LANE: ContextVar[str] = ContextVar("hhu_quota_lane", default="chat")


def current_actor() -> str | None:
    return _ACTOR.get()


def current_billing_source() -> str:
    return _BILLING_SOURCE.get()


def current_lane() -> str:
    return _LANE.get()


def set_actor(owner_id: str | None) -> None:
    """认证依赖成功时绑定账号；流式 worker 会继承当前上下文。"""

    _ACTOR.set(owner_id)


@contextmanager
def bind_actor(
    owner_id: str,
    *,
    request_id: str | None = None,
    conversation_id: str | None = None,
    billing_source: str = "platform",
    lane: str | None = None,
) -> Iterator[None]:
    """在流式生成器/`/reply`/资料生成内绑定当前账号、计费来源与并发通道。"""

    source = "personal" if billing_source == "personal" else "platform"
    tokens = [
        _ACTOR.set(owner_id),
        _REQUEST_ID.set(request_id),
        _CONVERSATION_ID.set(conversation_id),
        _BILLING_SOURCE.set(source),
    ]
    lane_token = _LANE.set(normalize_lane(lane)) if lane is not None else None
    try:
        yield
    finally:
        if lane_token is not None:
            _LANE.reset(lane_token)
        _BILLING_SOURCE.reset(tokens[3])
        _CONVERSATION_ID.reset(tokens[2])
        _REQUEST_ID.reset(tokens[1])
        _ACTOR.reset(tokens[0])


def _permit_is_lost(permit: Any) -> bool:
    return bool(permit is not None and getattr(permit, "is_lost", False))


def _permit_lost_error(permit: Any) -> Exception:
    factory = getattr(permit, "lost_error", None)
    if callable(factory):
        return factory()
    from app.quota.errors import ModelLimiterUnavailableError

    return ModelLimiterUnavailableError()


class _ReleasingAsyncStream(httpx.AsyncByteStream):
    """包装响应流，确保读完、关闭、异常、取消或跨进程许可失租时安全关闭并幂等归还许可。"""

    def __init__(
        self,
        inner: httpx.AsyncByteStream,
        permit: Any,
    ) -> None:
        self._inner = inner
        self._permit = permit

    async def _release_permit(self) -> None:
        arelease = getattr(self._permit, "arelease", None)
        if callable(arelease):
            await arelease()
        else:
            self._permit.release()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        lost_event = getattr(self._permit, "lost_event", None)
        try:
            if lost_event is None:
                async for chunk in self._inner:
                    yield chunk
                return

            aiter = self._inner.__aiter__()
            while True:
                if _permit_is_lost(self._permit):
                    with suppress(Exception):
                        await self._inner.aclose()
                    raise _permit_lost_error(self._permit)

                next_task = asyncio.create_task(aiter.__anext__())
                lost_task = asyncio.create_task(self._permit.wait_lost())
                try:
                    done, _ = await asyncio.wait(
                        {next_task, lost_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    next_task.cancel()
                    lost_task.cancel()
                    with suppress(BaseException):
                        await next_task
                    with suppress(BaseException):
                        await lost_task
                    with suppress(Exception):
                        await self._inner.aclose()
                    raise

                if lost_task in done and _permit_is_lost(self._permit):
                    next_task.cancel()
                    with suppress(BaseException):
                        await next_task
                    with suppress(Exception):
                        await self._inner.aclose()
                    raise _permit_lost_error(self._permit)

                lost_task.cancel()
                with suppress(asyncio.CancelledError):
                    await lost_task

                try:
                    chunk = next_task.result()
                except StopAsyncIteration:
                    break

                if _permit_is_lost(self._permit):
                    with suppress(Exception):
                        await self._inner.aclose()
                    raise _permit_lost_error(self._permit)
                yield chunk
        finally:
            await self._release_permit()

    async def aclose(self) -> None:
        try:
            await self._inner.aclose()
        finally:
            await self._release_permit()


class QuotaTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        gate: UsageGate,
        inner: httpx.AsyncBaseTransport | None = None,
        *,
        limiter: ModelConcurrencyLimiter | None = None,
    ) -> None:
        self._gate = gate
        self._inner = inner or httpx.AsyncHTTPTransport()
        self._limiter = limiter

    async def _acquire_quota(
        self,
        owner_id: str,
        *,
        conversation_id: str | None,
        request_id: str | None,
        billing_source: str,
    ) -> None:
        await acquire_model_request_async(
            self._gate,
            owner_id,
            conversation_id=conversation_id,
            request_id=request_id,
            billing_source=billing_source,
        )

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        owner_id = current_actor()
        if not owner_id:
            # 生产路径必须在请求/流式执行内绑定账号；没有身份时不放行。
            from app.quota.errors import QuotaStorageError

            raise QuotaStorageError()

        conversation_id = _CONVERSATION_ID.get()
        request_id = _REQUEST_ID.get()
        billing_source = current_billing_source()
        lane = current_lane()

        # 1. 先异步申请通道并发许可：排队等待超时或取消均不扣额度、不发供应商。
        permit: ConcurrencyPermit | None = None
        if self._limiter is not None:
            permit = await self._limiter.acquire(lane)

        handed_off = False
        deferred_release = False
        try:
            # 2. 在工作线程执行发送前扣额短事务。若许可在此前已失效，零扣额直接中止。
            if _permit_is_lost(permit):
                raise _permit_lost_error(permit)

            quota_task = asyncio.create_task(
                self._acquire_quota(
                    owner_id,
                    conversation_id=conversation_id,
                    request_id=request_id,
                    billing_source=billing_source,
                )
            )
            try:
                await asyncio.shield(quota_task)
            except asyncio.CancelledError:
                if permit is not None:
                    if quota_task.done():
                        if not quota_task.cancelled():
                            quota_task.exception()
                        permit.release()
                    else:
                        deferred_release = True

                        def _on_dangling_quota_done(done_task: asyncio.Task[None]) -> None:
                            try:
                                if not done_task.cancelled():
                                    done_task.exception()
                            finally:
                                permit.release()

                        quota_task.add_done_callback(_on_dangling_quota_done)
                else:
                    if not quota_task.done():
                        quota_task.add_done_callback(
                            lambda t: None if t.cancelled() else t.exception()
                        )
                raise

            # 3. 转发物理请求：若跨进程许可在等待响应头期间失租，确定取消在途请求并抛不可用异常；
            #    若响应已关闭或流已消费，直接归还许可；否则将许可生命周期交给响应流。
            if _permit_is_lost(permit):
                raise _permit_lost_error(permit)

            lost_event = getattr(permit, "lost_event", None) if permit is not None else None
            if lost_event is None:
                response = await self._inner.handle_async_request(request)
            else:
                req_task = asyncio.create_task(self._inner.handle_async_request(request))
                lost_task = asyncio.create_task(permit.wait_lost())  # type: ignore[union-attr]
                try:
                    done, _ = await asyncio.wait(
                        {req_task, lost_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                except asyncio.CancelledError:
                    req_task.cancel()
                    lost_task.cancel()
                    with suppress(BaseException):
                        await req_task
                    with suppress(BaseException):
                        await lost_task
                    raise

                if lost_task in done and _permit_is_lost(permit):
                    req_task.cancel()
                    with suppress(BaseException):
                        maybe_resp = await req_task
                        if isinstance(maybe_resp, httpx.Response):
                            with suppress(Exception):
                                await maybe_resp.aclose()
                    raise _permit_lost_error(permit)

                lost_task.cancel()
                with suppress(asyncio.CancelledError):
                    await lost_task
                response = req_task.result()
                if _permit_is_lost(permit):
                    with suppress(Exception):
                        await response.aclose()
                    raise _permit_lost_error(permit)

            if permit is not None:
                if response.is_closed or response.is_stream_consumed:
                    arelease = getattr(permit, "arelease", None)
                    if callable(arelease):
                        await arelease()
                    else:
                        permit.release()
                else:
                    response.stream = _ReleasingAsyncStream(response.stream, permit)
                    handed_off = True
            return response
        finally:
            if permit is not None and not handed_off and not deferred_release:
                arelease = getattr(permit, "arelease", None)
                if callable(arelease):
                    await arelease()
                else:
                    permit.release()

    async def aclose(self) -> None:
        await self._inner.aclose()
