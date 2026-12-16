"""进程内模型并发上限与异步排队许可（普通聊天 / 资料生成独立通道）。

说明：
- 两组通道（``chat``、``material``）各自拥有独立的 ``asyncio.Semaphore`` 与等待超时，
  资料生成满载时不会阻塞普通聊天，也不会阻塞查卷、下载与历史回看。
- 排队等待纯异步执行，绝不阻塞事件循环；等待超时或取消时不消耗额度、不占槽位。
- 许可归还幂等：流正常读完、关闭、异常或取消均安全归还一次，防止槽位泄漏。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Callable, Literal

from app.quota.errors import ModelBusyError

ModelLane = Literal["chat", "material"]


def normalize_lane(lane: str | None) -> ModelLane:
    return "material" if lane == "material" else "chat"


class ConcurrencyPermit:
    """单次物理模型请求的并发许可；支持幂等归还。"""

    def __init__(self, lane: ModelLane, release_fn: Callable[[], None]) -> None:
        self.lane: ModelLane = lane
        self._release_fn = release_fn
        self._released = False

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> bool:
        if self._released:
            return False
        self._released = True
        self._release_fn()
        return True


@dataclass
class _LaneBucket:
    limit: int
    wait_seconds: float
    in_flight: int = 0
    waiting: int = 0
    max_in_flight: int = 0
    _loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)
    _semaphore: asyncio.Semaphore | None = field(default=None, repr=False)

    def semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._loop is not loop:
            self._loop = loop
            self._semaphore = asyncio.Semaphore(self.limit)
            self.in_flight = 0
            self.waiting = 0
        return self._semaphore


class ModelConcurrencyLimiter:
    """管理普通聊天与资料生成两组独立的模型并发上限。"""

    def __init__(
        self,
        *,
        chat_limit: int = 8,
        material_limit: int = 2,
        chat_wait_seconds: float = 10.0,
        material_wait_seconds: float = 15.0,
    ) -> None:
        if chat_limit < 1 or material_limit < 1:
            raise ValueError("并发上限必须为正整数。")
        if chat_wait_seconds < 0 or material_wait_seconds < 0:
            raise ValueError("等待时长不能为负数。")
        self._buckets: dict[ModelLane, _LaneBucket] = {
            "chat": _LaneBucket(limit=chat_limit, wait_seconds=chat_wait_seconds),
            "material": _LaneBucket(limit=material_limit, wait_seconds=material_wait_seconds),
        }

    async def acquire(self, lane: str | None = "chat") -> ConcurrencyPermit:
        target = normalize_lane(lane)
        bucket = self._buckets[target]
        sem = bucket.semaphore()

        # 等待时长为 0 时直接尝试非阻塞获取，避免无意义排队。
        if bucket.wait_seconds <= 0:
            if sem.locked():
                raise ModelBusyError(target)
            await sem.acquire()
        else:
            bucket.waiting += 1
            acquire_task = asyncio.create_task(sem.acquire())
            try:
                await asyncio.wait_for(asyncio.shield(acquire_task), timeout=bucket.wait_seconds)
            except TimeoutError:
                acquire_task.cancel()
                try:
                    await acquire_task
                except asyncio.CancelledError:
                    pass
                else:
                    # 极小边界：超时瞬间刚好拿到信号量，必须立即归还防止泄漏。
                    sem.release()
                raise ModelBusyError(target) from None
            except asyncio.CancelledError:
                acquire_task.cancel()
                try:
                    await acquire_task
                except asyncio.CancelledError:
                    pass
                else:
                    sem.release()
                raise
            finally:
                bucket.waiting = max(0, bucket.waiting - 1)

        bucket.in_flight += 1
        if bucket.in_flight > bucket.max_in_flight:
            bucket.max_in_flight = bucket.in_flight

        def _release() -> None:
            bucket.in_flight = max(0, bucket.in_flight - 1)
            sem.release()

        return ConcurrencyPermit(target, _release)

    def snapshot(self) -> dict[str, dict[str, int | float]]:
        return {
            lane: {
                "limit": bucket.limit,
                "wait_seconds": bucket.wait_seconds,
                "in_flight": bucket.in_flight,
                "waiting": bucket.waiting,
                "max_in_flight": bucket.max_in_flight,
            }
            for lane, bucket in self._buckets.items()
        }
