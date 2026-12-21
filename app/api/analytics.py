"""R013：公开匿名访问埋点上报接口（解析前限长、CSRF 校验与非阻塞异步入队）。"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import ValidationError

from app.analytics.models import AnalyticsEventInput
from app.analytics.service import enqueue_client_event
from app.auth.dependencies import require_public_csrf

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/analytics", tags=["analytics"])

MAX_EVENT_BODY_BYTES = 4096


async def _read_bounded_body(request: Request, max_bytes: int) -> bytes:
    """在解析 JSON 前按真实读取字节数硬限长，挡住超长或分块大包。"""

    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise HTTPException(status_code=413, detail="事件数据过大。")
        chunks.append(chunk)
    return b"".join(chunks)


@router.post(
    "/event",
    status_code=204,
    dependencies=[Depends(require_public_csrf)],
    summary="上报匿名访问与查卷埋点事件",
)
async def ingest_analytics_event(request: Request) -> Response:
    """校验同源安全头、4KB 上限与白名单负载后非阻塞入队落盘。"""

    raw_bytes = await _read_bounded_body(request, MAX_EVENT_BODY_BYTES)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
        payload = AnalyticsEventInput.model_validate(parsed)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError):
        raise HTTPException(status_code=422, detail="埋点请求格式无效。")

    store = getattr(request.app.state, "conversation_store", None)
    db_path = getattr(store, "db_path", None)
    error = getattr(store, "error", None)
    if db_path is not None and error is None:
        try:
            enqueue_client_event(Path(db_path), payload)
        except Exception:
            logger.debug("入队前端埋点事件失败（静默忽略）", exc_info=True)
    return Response(status_code=204)
