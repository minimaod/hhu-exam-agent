"""R005：管理员诊断接口（Trace 查询、指标汇总、Bad Case 标注与脱敏导出）。"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.auth.dependencies import require_admin
from app.auth.models import User
from app.tracing.exporter import export_anonymized_eval_case
from app.tracing.models import (
    BadCaseUpdateRequest,
    ExportEvalResponse,
    TraceMetricsResponse,
    TurnTraceDetail,
    TurnTraceListResponse,
    TurnTraceSummary,
)
from app.tracing.repository import TraceRepository

router = APIRouter(prefix="/admin", tags=["admin"])


def _require_db_path(request: Request):
    store = getattr(request.app.state, "conversation_store", None)
    effective = getattr(store, "effective_store", None) or getattr(store, "db_path", None)
    error = getattr(store, "error", None)
    if effective is None or error is not None:
        raise HTTPException(status_code=503, detail=error or "本地存储暂时不可用。")
    return effective


@router.get("/traces", response_model=TurnTraceListResponse, summary="列出轮次诊断记录")
def list_traces(
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
    conversation_id: str | None = Query(default=None, max_length=80),
    status: str | None = Query(default=None, max_length=20),
    scenario_tag: str | None = Query(default=None, max_length=60),
    bad_case_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> TurnTraceListResponse:
    repo = TraceRepository(_require_db_path(request))
    return repo.list_traces(
        conversation_id=conversation_id,
        status=status,
        scenario_tag=scenario_tag,
        bad_case_only=bad_case_only,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/traces/{conversation_id}/{request_id}",
    response_model=TurnTraceDetail,
    summary="查看单轮诊断时间线与重试尝试",
)
def get_trace_detail(
    conversation_id: str,
    request_id: str,
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
) -> TurnTraceDetail:
    repo = TraceRepository(_require_db_path(request))
    detail = repo.get_trace_detail(conversation_id, request_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="未找到对应的轮次诊断记录。")
    return detail


@router.get("/metrics", response_model=TraceMetricsResponse, summary="查看按场景聚合的延迟与缓存指标")
def get_trace_metrics(
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
) -> TraceMetricsResponse:
    repo = TraceRepository(_require_db_path(request))
    return repo.aggregate_metrics()


@router.post(
    "/traces/{conversation_id}/{request_id}/bad-case",
    response_model=TurnTraceSummary,
    summary="标注或取消 Bad Case",
)
def mark_bad_case(
    conversation_id: str,
    request_id: str,
    payload: BadCaseUpdateRequest,
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
) -> TurnTraceSummary:
    repo = TraceRepository(_require_db_path(request))
    updated = repo.mark_bad_case(
        conversation_id,
        request_id,
        is_bad_case=payload.is_bad_case,
        note=payload.note,
        expected_behavior=payload.expected_behavior,
    )
    if updated is None:
        raise HTTPException(status_code=404, detail="未找到对应的轮次诊断记录。")
    return updated


@router.post(
    "/traces/{conversation_id}/{request_id}/export-eval",
    response_model=ExportEvalResponse,
    summary="预览并导出脱敏后的离线 Eval 样例",
)
def export_eval_case(
    conversation_id: str,
    request_id: str,
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
) -> ExportEvalResponse:
    exported = export_anonymized_eval_case(
        _require_db_path(request),
        conversation_id=conversation_id,
        request_id=request_id,
    )
    if exported is None:
        raise HTTPException(status_code=404, detail="未找到对应的轮次诊断记录。")
    return exported
