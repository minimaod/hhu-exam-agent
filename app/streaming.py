"""通用 SSE 业务事件运行器。

查询和辅导都需要：在后台执行模型/工作流、把进度事件交给接口层、限制总时长、
在客户端断开时取消任务。这里只处理调度，不认识具体事件类型；终止事件和
超时事件由调用方提供。
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import suppress
from typing import Any, TypeVar

import anyio
from fastapi import Request
from starlette.responses import StreamingResponse
from starlette.types import Receive, Scope, Send

T = TypeVar("T")

DISCONNECT_POLL_SECONDS = 0.2
SENTINEL = object()


class ClosingStreamingResponse(StreamingResponse):
    """发送失败或响应取消时显式关闭生成器；未开始迭代也释放预占用。"""

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        on_close: Callable[[], None],
        **kwargs: Any,
    ) -> None:
        super().__init__(content, **kwargs)
        self._content = content
        self._on_close = on_close

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            # ASGI 2.4 的 send 错误可能发生在生成器 yield 之后；框架不会替我们
            # 关闭暂停的业务流。2.3 的取消作用域也不能打断这段清理。
            with anyio.CancelScope(shield=True):
                try:
                    await self._content.aclose()
                finally:
                    self._on_close()


async def stream_events(
    produce: Callable[[asyncio.Queue[object]], Awaitable[None]],
    request: Request,
    *,
    timeout: float,
    timeout_event: T,
    is_terminal: Callable[[T], bool],
    stage_timeout: Callable[[T], tuple[float, float] | None] | None = None,
    timeout_event_factory: Callable[[bool], T] | None = None,
) -> AsyncIterator[T]:
    """执行 produce 并把事件逐条产出；断开或超时结束。

    produce 必须在结束时向队列放入 SENTINEL；它产生的异常由 produce 自己
    转成业务错误事件，未捕获异常只终止流，不把原始异常交给客户端。

    若提供 stage_timeout，则每次收到非终态事件时调用：
    - 返回 None：沿用普通轮次的固定 timeout；
    - 返回 (stage_seconds, max_total_seconds)：切换到长任务模式，
      以 stage_seconds 刷新当前阶段无进度超时，并以 max_total_seconds 作为整轮硬上限。
    """

    queue: asyncio.Queue[object] = asyncio.Queue()
    worker = asyncio.create_task(produce(queue))
    getter = asyncio.create_task(queue.get())
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    deadline = started_at + timeout
    in_staged_mode = False

    try:
        while True:
            remaining = deadline - loop.time()
            if remaining <= 0:
                event_to_yield = (
                    timeout_event_factory(in_staged_mode)
                    if timeout_event_factory is not None
                    else timeout_event
                )
                yield event_to_yield
                return

            done, _ = await asyncio.wait(
                {getter},
                timeout=min(DISCONNECT_POLL_SECONDS, remaining),
            )

            if getter not in done:
                if await request.is_disconnected():
                    return
                continue

            event = getter.result()
            if event is SENTINEL:
                return

            yield event  # type: ignore[misc]
            if is_terminal(event):  # type: ignore[arg-type]
                return

            if stage_timeout is not None:
                override = stage_timeout(event)  # type: ignore[arg-type]
                if override is not None:
                    stage_seconds, max_total_seconds = override
                    in_staged_mode = True
                    now = loop.time()
                    deadline = min(now + stage_seconds, started_at + max_total_seconds)

            getter = asyncio.create_task(queue.get())
    finally:
        with anyio.CancelScope(shield=True):
            getter.cancel()
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await getter
            with suppress(asyncio.CancelledError):
                await worker
