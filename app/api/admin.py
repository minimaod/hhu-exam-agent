"""R005 + R013：管理员诊断、运营总览与 Agent 评测中心接口。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.analytics.eval_service import (
    MAX_IMPORT_BYTES,
    EvalBusyError,
    EvalExecutionError,
    EvalImportError,
    EvalUnavailableError,
    build_admin_eval_summary,
    import_eval_report,
    replay_trace_public_eval,
    trigger_offline_eval_run,
)
from app.analytics.models import (
    ALLOWED_RANGE_DAYS,
    AdminEvalSummaryResponse,
    AdminOverviewResponse,
    EvalRunDetail,
    EvalRunListResponse,
    ReplayTraceEvalResponse,
    TriggerEvalRunRequest,
)
from app.analytics.repository import AnalyticsRepository, analytics_db_path_for
from app.analytics.service import build_admin_overview, compute_beijing_window
from app.api.analytics import _read_bounded_body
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


def _require_db_path(request: Request) -> Path:
    store = getattr(request.app.state, "conversation_store", None)
    db_path = getattr(store, "db_path", None)
    error = getattr(store, "error", None)
    if db_path is None or error is not None:
        raise HTTPException(status_code=503, detail=error or "本地存储暂时不可用。")
    return Path(db_path)


def _validate_days(days: int) -> int:
    if days not in ALLOWED_RANGE_DAYS:
        raise HTTPException(
            status_code=422,
            detail="days 仅支持 1（今日）、7（近 7 天）、30（近 30 天）或 0（全部累计）。",
        )
    return days


# ---------------------------------------------------------------------------
# R013 Tab 1：管理员运营总览
# ---------------------------------------------------------------------------


@router.get(
    "/overview",
    response_model=AdminOverviewResponse,
    summary="查看管理员运营总览（精确访客 UV、漏斗、双榜、额度与 Agent 速览）",
)
def get_admin_overview(
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
    days: int = Query(default=7),
) -> AdminOverviewResponse:
    _validate_days(days)
    db_path = _require_db_path(request)
    usage_config = getattr(request.app.state, "usage_config", None)
    return build_admin_overview(db_path, days=days, usage_config=usage_config)


# ---------------------------------------------------------------------------
# R013 Tab 2：Agent 评测中心（线上质量大盘 + 离线回归 + 实模报告归档）
# ---------------------------------------------------------------------------


@router.get(
    "/evals/summary",
    response_model=AdminEvalSummaryResponse,
    summary="查看 Agent 线上质量指标、工具健康、失败分布、确认卡与评测快照",
)
def get_admin_eval_summary(
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
    days: int = Query(default=7),
) -> AdminEvalSummaryResponse:
    _validate_days(days)
    return build_admin_eval_summary(_require_db_path(request), days=days)


@router.get(
    "/evals/runs",
    response_model=EvalRunListResponse,
    summary="列出历史 Agent 评测运行与导入报告快照",
)
def list_admin_eval_runs(
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
    suite: str | None = Query(default=None, max_length=40),
    limit: int = Query(default=20, ge=1, le=100),
) -> EvalRunListResponse:
    repo = AnalyticsRepository(analytics_db_path_for(_require_db_path(request)))
    items, total = repo.list_eval_runs(suite=suite, limit=limit)
    return EvalRunListResponse(items=items, total=total)


@router.get(
    "/evals/runs/{run_id}",
    response_model=EvalRunDetail,
    summary="查看单次 Agent 评测运行或归档报告的逐例明细",
)
def get_admin_eval_run_detail(
    run_id: str,
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
) -> EvalRunDetail:
    repo = AnalyticsRepository(analytics_db_path_for(_require_db_path(request)))
    detail = repo.get_eval_run(run_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="未找到对应的评测记录。")
    return detail


@router.post(
    "/evals/run",
    response_model=EvalRunDetail,
    summary="触发离线 Agent 评测套件（固定 fake 模式、0 付费、可终止隔离子进程）",
)
async def run_admin_offline_eval(
    payload: TriggerEvalRunRequest,
    request: Request,
    admin: Annotated[User, Depends(require_admin)],
) -> EvalRunDetail:
    db_path = _require_db_path(request)
    try:
        return await trigger_offline_eval_run(
            db_path,
            suite=payload.suite,
            label=payload.label,
            admin_user_id=admin.id,
        )
    except EvalBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EvalUnavailableError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except EvalExecutionError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc


@router.post(
    "/evals/import",
    response_model=EvalRunDetail,
    summary="导入本地 CLI 生成的 R005/R006 评测 JSON 报告归档",
)
async def import_admin_eval_report(
    request: Request,
    admin: Annotated[User, Depends(require_admin)],
) -> EvalRunDetail:
    raw_bytes = await _read_bounded_body(request, MAX_IMPORT_BYTES)
    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=422, detail="报告文件不是合法的 UTF-8 JSON。")
    try:
        return import_eval_report(
            _require_db_path(request),
            raw_payload=parsed,
            admin_user_id=admin.id,
        )
    except EvalImportError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# R005 + R013 Tab 3：轮次诊断、Bad Case 标注、脱敏导出与公开样例回放
# ---------------------------------------------------------------------------


@router.get("/traces", response_model=TurnTraceListResponse, summary="列出轮次诊断记录")
def list_traces(
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
    conversation_id: str | None = Query(default=None, max_length=80),
    status: str | None = Query(default=None, max_length=20),
    scenario_tag: str | None = Query(default=None, max_length=60),
    bad_case_only: bool = Query(default=False),
    days: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> TurnTraceListResponse:
    since_iso: str | None = None
    until_iso: str | None = None
    if days is not None:
        _validate_days(days)
        window = compute_beijing_window(days)
        since_iso = window.start_utc_iso
        until_iso = window.end_utc_iso
    repo = TraceRepository(_require_db_path(request))
    return repo.list_traces(
        conversation_id=conversation_id,
        status=status,
        scenario_tag=scenario_tag,
        bad_case_only=bad_case_only,
        since_iso=since_iso,
        until_iso=until_iso,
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
    days: int | None = Query(default=None),
) -> TraceMetricsResponse:
    repo = TraceRepository(_require_db_path(request))
    if days is None:
        return repo.aggregate_metrics()
    _validate_days(days)
    window = compute_beijing_window(days)
    return repo.aggregate_metrics(
        since_iso=window.start_utc_iso,
        until_iso=window.end_utc_iso,
        full_scan=True,
    )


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


@router.post(
    "/traces/{conversation_id}/{request_id}/replay-eval",
    response_model=ReplayTraceEvalResponse,
    summary="执行单轮 Trace 的公开样例离线回放（0 付费、隔离子进程）",
)
async def replay_eval_case(
    conversation_id: str,
    request_id: str,
    request: Request,
    _admin: Annotated[User, Depends(require_admin)],
) -> ReplayTraceEvalResponse:
    try:
        result = await replay_trace_public_eval(
            _require_db_path(request),
            conversation_id=conversation_id,
            request_id=request_id,
        )
    except EvalBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EvalExecutionError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="未找到对应的轮次诊断记录。")
    return result
