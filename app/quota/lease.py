"""进程内执行占用登记。

数据库里的 ``user_active_turns`` 是跨请求的权威记录；本登记表只用于确认
“这次执行是否还在本进程内运行”，从而避免仅凭时间回收一个仍然活跃的轮次。
当前部署以单后端进程为前提。
"""

from __future__ import annotations

import asyncio
import os
import re
import socket
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable


DEFAULT_RECLAIM_SECONDS = 15 * 60


def resolve_node_id() -> str:
    """确定当前 API 进程的稳定节点标识，用于多进程场景下归属明确的启动/退出恢复。

    - 显式配置 ``HHU_NODE_ID`` 时使用配置值（多实例同机部署必须分别设置不同值）；
    - 未显式配置时使用稳定的主机名标识（不含随机后缀或 PID），确保单实例重启后仍能
      精确识别并回收上一任进程遗留的本节点占用。
    """

    raw = (os.environ.get("HHU_NODE_ID") or "").strip()
    if raw:
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "-", raw).strip("-")
        if safe:
            return safe[:48]
    host = re.sub(r"[^a-zA-Z0-9._-]+", "-", socket.gethostname()).strip("-") or "host"
    return f"host-{host[:40]}"


def make_node_lease_token(node_id: str) -> str:
    """签发带节点归属前缀的租约令牌（``<node_id>:<uuid>``）。"""

    clean = re.sub(r"[:\s]+", "-", (node_id or "node").strip()) or "node"
    return f"{clean}:{uuid.uuid4().hex}"


@dataclass
class _LeaseState:
    created_at: float
    started_at: float | None = None
    task: asyncio.Task | None = None
    release_pending: bool = False


@dataclass
class LeaseRegistry:
    reclaim_seconds: float = DEFAULT_RECLAIM_SECONDS
    clock: Callable[[], float] = time.monotonic
    node_id: str = field(default_factory=resolve_node_id)
    _leases: dict[str, _LeaseState] = field(default_factory=dict)
    _account_tasks: dict[str, set[str]] = field(default_factory=dict)

    def issue_token(self) -> str:
        """为当前节点签发唯一租约令牌。"""

        return make_node_lease_token(self.node_id)

    def acquire_account_task(self, owner_id: str, token: str) -> None:
        """登记账号级进程内执行占用（供 /query、资料评价/OCR/解答及会话共享互斥）。"""

        self._account_tasks.setdefault(owner_id, set()).add(token)

    def release_account_task(self, owner_id: str, token: str) -> None:
        tokens = self._account_tasks.get(owner_id)
        if not tokens:
            return
        tokens.discard(token)
        if not tokens:
            self._account_tasks.pop(owner_id, None)

    def has_active_account_task(self, owner_id: str) -> bool:
        return bool(self._account_tasks.get(owner_id))

    def prepare(self, token: str) -> None:
        self._leases[token] = _LeaseState(created_at=self.clock())

    def mark_started(self, token: str, task: asyncio.Task | None = None) -> None:
        state = self._leases.get(token)
        if state is None:
            state = _LeaseState(created_at=self.clock())
            self._leases[token] = state
        state.started_at = self.clock()
        state.task = task

    def finish(self, token: str) -> None:
        self._leases.pop(token, None)

    def mark_release_pending(self, token: str) -> None:
        """执行已经结束、但数据库释放失败；下一次请求优先重试释放。"""

        state = self._leases.get(token)
        if state is not None:
            state.task = None
            state.release_pending = True

    def is_active(self, token: str) -> bool:
        state = self._leases.get(token)
        if state is None:
            return False
        if state.release_pending:
            return True
        if state.task is not None:
            return not state.task.done()
        return True

    def orphans(self) -> list[str]:
        """只返回能确认已经结束的执行。

        - ``prepared`` 且超过回收门槛、从未开始执行：请求在建立 SSE 前消失；
        - ``started`` 但任务已经结束：生成器没有走完 finally 的兜底；
        - ``release_pending``：执行已结束，但上一次数据库释放失败。
        仍存活的任务无论多久都不回收。
        """

        now = self.clock()
        result: list[str] = []
        for token, state in list(self._leases.items()):
            if state.release_pending:
                result.append(token)
                continue
            if state.task is not None:
                if state.task.done():
                    result.append(token)
                continue
            if now - state.created_at >= self.reclaim_seconds:
                result.append(token)
        return result