"""健康检查与多进程就绪检查接口。

- ``GET /api/health``：仅确认后端进程与路由可访问，不依赖数据库、Redis 或 Qdrant；
- ``GET /api/ready``：探查学习库、Redis 限流服务与 Qdrant 向量检索健康度，
  学习库不可用返回 503，Qdrant 降级关键词或 Redis 故障明确标出 ``degraded`` 以便运维定位。
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

router = APIRouter(tags=["health"])


class HealthResponse(BaseModel):
    """健康检查的成功响应，也是接口契约的代码表达。"""

    status: Literal["ok"]
    service: Literal["hhu-exam-review"]


@router.get("/health", response_model=HealthResponse, summary="检查后端服务")
def read_health() -> HealthResponse:
    """返回固定的服务状态；能到达这里就说明后端进程与路由均已就绪。"""

    return HealthResponse(status="ok", service="hhu-exam-review")


def _probe_store_sync(store_handle: Any) -> tuple[bool, str | None]:
    try:
        with store_handle.read_conn() as conn:
            conn.execute("SELECT 1").fetchone()
        return True, None
    except Exception as exc:
        return False, f"数据库连接失败（{type(exc).__name__}）"


@router.get("/ready", summary="多进程就绪检查（数据库 / Redis / Qdrant）")
async def read_readiness(request: Request) -> JSONResponse:
    node_id = getattr(request.app.state, "node_id", None)
    conv_store = getattr(request.app.state, "conversation_store", None)
    effective = getattr(conv_store, "effective_store", None) if conv_store is not None else None
    store_error = getattr(conv_store, "error", None) if conv_store is not None else "存储未初始化"

    if effective is None or store_error is not None:
        db_status = {
            "ready": False,
            "dialect": getattr(conv_store, "dialect", "unknown") if conv_store else "unknown",
            "error": store_error,
        }
    else:
        ok, err = await asyncio.to_thread(_probe_store_sync, effective)
        db_status = {"ready": ok, "dialect": effective.dialect, "error": err}

    # Redis 状态（仅在启用时探测）
    redis_cfg = getattr(request.app.state, "redis_config", None)
    limiter = getattr(request.app.state, "model_concurrency_limiter", None)
    if redis_cfg is not None and getattr(redis_cfg, "is_enabled", False):
        if redis_cfg.error:
            redis_status: dict[str, Any] = {"enabled": True, "ready": False, "error": redis_cfg.error}
        elif limiter is not None and hasattr(limiter, "ping"):
            ping_ok = await limiter.ping()
            redis_status = {
                "enabled": True,
                "ready": ping_ok,
                "error": None if ping_ok else "Redis 限流服务不可达",
            }
        else:
            redis_status = {"enabled": True, "ready": False, "error": "Redis 限流器未初始化"}
    else:
        redis_status = {"enabled": False, "ready": True, "error": None}

    # 题库与 Qdrant 状态（远程 Qdrant 暂不可用时仍可通过 BM25 关键词查题，记为 degraded）
    runtime = getattr(request.app.state, "question_runtime", None)
    qb_status = (
        await asyncio.to_thread(runtime.vector_health)
        if runtime is not None and hasattr(runtime, "vector_health")
        else {"mode": "disabled", "vector_ready": False, "bm25_ready": False, "degraded_keyword_only": False}
    )

    remote_qdrant_not_ready = (
        qb_status.get("mode") == "remote_qdrant" and not qb_status.get("vector_ready")
    )
    if not db_status["ready"]:
        overall = "unavailable"
        http_status = 503
    elif (
        (redis_status["enabled"] and not redis_status["ready"])
        or qb_status.get("degraded_keyword_only")
        or remote_qdrant_not_ready
    ):
        overall = "degraded"
        http_status = 200
    else:
        overall = "ready"
        http_status = 200

    return JSONResponse(
        status_code=http_status,
        content={
            "status": overall,
            "service": "hhu-exam-review",
            "node_id": node_id,
            "database": db_status,
            "redis": redis_status,
            "question_bank": qb_status,
        },
    )
