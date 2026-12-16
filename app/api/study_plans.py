"""R009 A：冲刺计划与考情画像 HTTP 路由（全部需登录，按 owner_id 隔离）。"""

from __future__ import annotations

import uuid
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from app.api.conversations import (
    ConversationServiceState,
    get_conversation_service_state,
    require_service,
)
from app.auth.dependencies import require_user
from app.auth.models import User
from app.conversations.pending_actions import PendingActionView
from app.conversations.repository import ConversationRepository
from app.papers.repository import PaperRepository
from app.papers.service import DEFAULT_PAPERS_ROOT, PaperService
from app.study_plans.errors import StudyPlanNotFoundError
from app.study_plans.models import (
    CourseExamProfileView,
    ExamType,
    NextVerificationQuestionRequest,
    NextVerificationQuestionResponse,
    ProposePlanSkipRequest,
    ProposePlanUpdateRequest,
    StartPlanItemRequest,
    StartPlanItemResponse,
    StudyPlanListResponse,
    StudyPlanView,
)
from app.study_plans.service import StudyPlanService

router = APIRouter(tags=["study-plans"])


def _plan_service(request: Request, user: User) -> StudyPlanService:
    store = getattr(request.app.state, "conversation_store", None)
    effective = getattr(store, "effective_store", None) or getattr(store, "db_path", None)
    if effective is None or getattr(store, "error", None) is not None:
        raise HTTPException(status_code=503, detail="本地学习数据暂时不可用。")
    question_runtime = getattr(request.app.state, "question_runtime", None)
    if question_runtime is None:
        raise HTTPException(status_code=503, detail="题目运行时尚未就绪。")
    papers: PaperService | None
    try:
        papers = PaperService(PaperRepository(DEFAULT_PAPERS_ROOT))
    except Exception:
        papers = None
    return StudyPlanService(
        effective,
        owner_id=user.id,
        question_runtime=question_runtime,
        papers=papers,
    )


def _require_owned_conversation(
    request: Request, user: User, conversation_id: str
) -> None:
    store = getattr(request.app.state, "conversation_store", None)
    effective = getattr(store, "effective_store", None) or getattr(store, "db_path", None)
    if effective is None or getattr(store, "error", None) is not None:
        raise HTTPException(status_code=503, detail="本地学习数据暂时不可用。")
    if ConversationRepository(effective, owner_id=user.id).get_conversation(conversation_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在。")


@router.get(
    "/study-plans/exam-profile",
    response_model=CourseExamProfileView,
    summary="查询标准化课程的真实考情画像（只读）",
)
def get_course_exam_profile(
    request: Request,
    user: Annotated[User, Depends(require_user)],
    course: str = Query(min_length=1, max_length=40),
    exam_type: ExamType | None = Query(default=None),
) -> CourseExamProfileView:
    svc = _plan_service(request, user)
    return svc.get_exam_profile(course, exam_type=exam_type)


@router.get(
    "/study-plans",
    response_model=StudyPlanListResponse,
    summary="列出当前账号的冲刺计划",
)
def list_study_plans(
    request: Request,
    user: Annotated[User, Depends(require_user)],
    status: str | None = Query(default=None),
    course: str | None = Query(default=None),
) -> StudyPlanListResponse:
    svc = _plan_service(request, user)
    return StudyPlanListResponse(
        items=svc.repository.list_plans(status=status, course=course)
    )


@router.get(
    "/study-plans/{plan_id}",
    response_model=StudyPlanView,
    summary="读取单个冲刺计划及单元进度",
)
def get_study_plan(
    plan_id: UUID,
    request: Request,
    user: Annotated[User, Depends(require_user)],
) -> StudyPlanView:
    svc = _plan_service(request, user)
    plan = svc.repository.get_plan(str(plan_id))
    if plan is None:
        raise StudyPlanNotFoundError("冲刺计划不存在。")
    return plan


@router.post(
    "/study-plans/{plan_id}/propose-update",
    response_model=PendingActionView,
    summary="从计划面板发起手动调整（生成待确认卡片，不直接修改计划）",
)
def propose_plan_update(
    plan_id: UUID,
    payload: ProposePlanUpdateRequest,
    request: Request,
    user: Annotated[User, Depends(require_user)],
) -> PendingActionView:
    _require_owned_conversation(request, user, payload.conversation_id)
    svc = _plan_service(request, user)
    plan = svc.repository.get_plan(str(plan_id))
    if plan is None:
        raise StudyPlanNotFoundError("冲刺计划不存在。")
    action, _ = svc.create_plan_pending_action(
        conversation_id=payload.conversation_id,
        turn_request_id=f"plan-panel-{uuid.uuid4()}",
        course=plan.course,
        exam_type=payload.exam_type if payload.exam_type is not None else plan.exam_type,
        target_date=payload.target_date,
        days_until_exam=payload.days_until_exam,
        daily_minutes=payload.daily_minutes or plan.daily_minutes,
        must_cover=payload.must_cover,
        mode="update",
        plan_id=plan.id,
    )
    return action


@router.post(
    "/study-plans/{plan_id}/items/{item_id}/propose-skip",
    response_model=PendingActionView,
    summary="从计划面板发起跳过单元（生成待确认卡片，不直接修改计划）",
)
def propose_plan_skip_item(
    plan_id: UUID,
    item_id: UUID,
    payload: ProposePlanSkipRequest,
    request: Request,
    user: Annotated[User, Depends(require_user)],
) -> PendingActionView:
    _require_owned_conversation(request, user, payload.conversation_id)
    svc = _plan_service(request, user)
    return svc.create_skip_item_pending_action(
        plan_id=str(plan_id),
        item_id=str(item_id),
        conversation_id=payload.conversation_id,
        turn_request_id=f"plan-panel-{uuid.uuid4()}",
        reason=payload.reason,
    )


@router.post(
    "/study-plans/{plan_id}/items/{item_id}/start",
    response_model=StartPlanItemResponse,
    summary="从冲刺计划开始或继续单元（打开同课同考点真题卡或恢复已有绑定题）",
)
def start_plan_item(
    plan_id: UUID,
    item_id: UUID,
    payload: StartPlanItemRequest,
    request: Request,
    user: Annotated[User, Depends(require_user)],
    state: Annotated[
        ConversationServiceState,
        Depends(get_conversation_service_state),
    ],
) -> StartPlanItemResponse:
    conv_service = require_service(state)
    svc = _plan_service(request, user)
    return svc.start_or_resume_item(
        plan_id=str(plan_id),
        item_id=str(item_id),
        conversation_id=payload.conversation_id,
        conversation_service=conv_service,
    )


@router.post(
    "/study-plans/{plan_id}/items/{item_id}/next-question",
    response_model=NextVerificationQuestionResponse,
    summary="为冲刺单元换一道不同题进行独立验证（优先未做真题，其次讲义题或生成变式）",
)
async def next_plan_verification_question(
    plan_id: UUID,
    item_id: UUID,
    payload: NextVerificationQuestionRequest,
    request: Request,
    user: Annotated[User, Depends(require_user)],
    state: Annotated[
        ConversationServiceState,
        Depends(get_conversation_service_state),
    ],
) -> NextVerificationQuestionResponse:
    conv_service = require_service(state)
    svc = _plan_service(request, user)
    return await svc.start_next_verification_question(
        plan_id=str(plan_id),
        item_id=str(item_id),
        conversation_id=payload.conversation_id,
        conversation_service=conv_service,
        reason=payload.reason,
    )
