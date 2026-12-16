"""R009 A：冲刺计划应用服务。

协调：
1. 考情画像（QuestionRuntime.course_exam_profile）；
2. 学习记忆有效证据（LearningMemoryService）；
3. 已授权且关联到当前会话的讲义（仅当 catalog_only / 无真题样本时作为备选依据）；
4. PendingAction 确认卡生成、版本校验、同事务执行与恢复；
5. 单元首次选题与跨会话恢复（打开现有真题卡，走实际提交/评价与答案门禁）。
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.conversations.pending_actions import PendingActionService, PendingActionView
from app.db.runtime import StoreHandle, coerce_store_handle
from app.materials.repository import MaterialRepository
from app.memory.service import LearningMemoryService
from app.papers.courses import normalize_course
from app.questions.runtime import QuestionRuntime
from app.study_plans.errors import (
    StudyPlanConflictError,
    StudyPlanInvalidError,
    StudyPlanNotFoundError,
)
from app.study_plans.models import (
    AdaptAction,
    CourseExamProfileView,
    DiagnosisCategory,
    HintLevel,
    NextVerificationQuestionResponse,
    SourceKind,
    StartPlanItemResponse,
    StudyPlanProposal,
    StudyPlanView,
    UnitDiagnosisOutcome,
    feedback_for_attempt,
)
from app.study_plans.planner import (
    build_study_plan_proposal,
    resolve_target_date,
)
from app.study_plans.repository import StudyPlanRepository

logger = logging.getLogger(__name__)


def _proposal_to_card_payload(
    proposal: StudyPlanProposal,
    *,
    mode: str,
    plan_id: str | None = None,
    plan_version: int | None = None,
    must_cover: list[str] | None = None,
) -> tuple[str, str, str | None, str, list[dict[str, Any]], dict[str, Any], list[str], dict[str, Any]]:
    """构造 PendingAction 确认卡的 title/consequence/target_ref/target_version/defaults/editable_fields/extra。"""

    exam_label = {"midterm": "期中", "final": "期末", "other": "综合"}.get(
        proposal.exam_type or "", ""
    )
    if mode == "update" and plan_id is not None and plan_version is not None:
        title = f"确认调整《{proposal.course}》{exam_label}冲刺计划"
        consequence = (
            f"目标日期 {proposal.target_date}（约 {proposal.days_remaining} 天），"
            f"每日 {proposal.daily_minutes} 分钟，保留已完成与进行中进度，仅调整剩余单元。"
        )
        target_ref = plan_id
        target_version = f"{plan_id}:{plan_version}"
    else:
        title = f"确认创建《{proposal.course}》{exam_label}冲刺计划"
        if proposal.existing_active_plan is not None:
            old = proposal.existing_active_plan
            consequence = (
                f"确认后将归档当前《{old.course}》活跃计划（已过关 {old.passed_count}/{old.total_items}、"
                f"进行中 {old.in_progress_count}、已跳过 {old.skipped_count}）并启用新计划。"
            )
            target_ref = old.plan_id
            target_version = f"{old.plan_id}:{old.version}"
        else:
            consequence = (
                f"确认后将保存《{proposal.course}》冲刺计划（目标日期 {proposal.target_date}，"
                f"每日 {proposal.daily_minutes} 分钟，共 {len(proposal.items)} 个单元）。"
            )
            target_ref = proposal.course
            target_version = "none"

    all_draft_items = [
        item.model_dump(mode="json")
        for item in (*proposal.items, *proposal.deferred_items)
    ]
    deferred_keys = {item.item_key for item in proposal.deferred_items}
    options = [
        {
            "id": item.item_key,
            "label": item.knowledge_point,
            "description": f"预计 {item.estimated_minutes} 分钟 · {item.priority_reason}",
            "meta": {
                "estimated_minutes": item.estimated_minutes,
                "priority_tier": item.priority_tier,
                "deferred": item.item_key in deferred_keys,
                "kp_slug": item.kp_slug,
            },
        }
        for item in (*proposal.items, *proposal.deferred_items)
    ]
    defaults = {
        "course": proposal.course,
        "exam_type": proposal.exam_type,
        "target_date": proposal.target_date,
        "daily_minutes": proposal.daily_minutes,
        "selected_item_keys": [item.item_key for item in proposal.items],
        "must_cover": list(must_cover or []),
    }
    editable_fields = [
        "target_date",
        "daily_minutes",
        "selected_item_keys",
    ]
    extra_payload = {
        "proposal": proposal.model_dump(mode="json"),
        "candidate_items": all_draft_items,
        "mode": mode,
        "plan_id": plan_id,
        "plan_version": plan_version,
        "meta": {
            "course": proposal.course,
            "exam_type": proposal.exam_type,
            "days_remaining": proposal.days_remaining,
            "scheduled_minutes": proposal.scheduled_minutes,
            "total_budget_minutes": proposal.total_budget_minutes,
            "basis_summary": proposal.basis_summary,
            "existing_active_plan": (
                proposal.existing_active_plan.model_dump(mode="json")
                if proposal.existing_active_plan is not None
                else None
            ),
            "exam_profile": {
                "bank_status": proposal.exam_profile.bank_status,
                "paper_count": proposal.exam_profile.paper_count,
                "question_count": proposal.exam_profile.question_count,
                "known_years": proposal.exam_profile.known_years,
                "missing_year_paper_count": proposal.exam_profile.missing_year_paper_count,
                "low_kp_coverage": proposal.exam_profile.low_kp_coverage,
                "verified_kp_coverage_ratio": proposal.exam_profile.verified_kp_coverage_ratio,
                "message": proposal.exam_profile.message,
            },
        },
    }
    return (
        title,
        consequence,
        target_ref,
        target_version,
        options,
        defaults,
        editable_fields,
        extra_payload,
    )


class StudyPlanService:
    def __init__(
        self,
        db_path: Path | StoreHandle,
        *,
        owner_id: str,
        question_runtime: QuestionRuntime,
        papers: Any | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = coerce_store_handle(db_path)
        self._db_path = self._store.db_path
        self._owner_id = owner_id
        self._repo = StudyPlanRepository(self._store, owner_id=owner_id)
        self._questions = question_runtime
        self._papers = papers
        self._clock = clock

    @property
    def store(self) -> StoreHandle:
        return self._store

    @property
    def repository(self) -> StudyPlanRepository:
        return self._repo

    # ------------------------------------------------------------------
    # 考情画像与提案
    # ------------------------------------------------------------------

    def get_exam_profile(
        self, course: str, *, exam_type: str | None = None
    ) -> CourseExamProfileView:
        raw = self._questions.course_exam_profile(course, exam_type=exam_type)
        return CourseExamProfileView.model_validate(raw)

    def _memory_summary_safe(self, course: str) -> Any | None:
        try:
            mem_svc = LearningMemoryService(
                self._store,
                owner_id=self._owner_id,
                papers=self._papers,
                clock=self._clock,
            )
            return mem_svc.summary(course=course, days=180, limit=50)
        except Exception:
            logger.info("读取学习记忆失败，冲刺规划将降级为仅按考情与自报重点", exc_info=True)
            return None

    def _conversation_material_topics(self, conversation_id: str) -> list[dict[str, Any]]:
        """仅读取已授权且明确关联到当前会话的个人讲义标题（绝不读取讲义原文）作为降级单元候选。"""

        try:
            mat_repo = MaterialRepository(self._store, owner_id=self._owner_id)
            linked = mat_repo.list_conversation_materials(conversation_id)
        except Exception:
            return []
        topics: list[dict[str, Any]] = []
        for entry in linked:
            mat = getattr(entry, "material", entry)
            display_name = str(getattr(mat, "display_name", "") or "").strip()
            title = display_name.rsplit(".", 1)[0].strip() if display_name else ""
            if not title:
                continue
            topics.append(
                {
                    "material_id": str(getattr(mat, "id", "")),
                    "title": title,
                    "page_count": int(getattr(mat, "page_count", 0) or 0),
                    "reason": f"依据当前会话已关联讲义《{title}》安排复习",
                }
            )
        return topics

    def build_proposal(
        self,
        *,
        course: str,
        conversation_id: str,
        exam_type: str | None = None,
        target_date: str | None = None,
        days_until_exam: int | None = None,
        daily_minutes: int = 120,
        must_cover: list[str] | None = None,
        selected_item_keys: list[str] | None = None,
        for_update_plan: StudyPlanView | None = None,
    ) -> StudyPlanProposal:
        canonical = normalize_course(course)
        if canonical is None:
            raise StudyPlanInvalidError("请指定要冲刺复习的课程。")
        now = self._clock() if self._clock is not None else None
        resolved_date, days_remaining = resolve_target_date(
            target_date=target_date,
            days_until_exam=days_until_exam,
            now=now,
        )
        profile = self.get_exam_profile(canonical, exam_type=exam_type)
        memory_view = self._memory_summary_safe(canonical)
        material_topics = (
            self._conversation_material_topics(conversation_id)
            if profile.bank_status in ("catalog_only", "no_samples_for_exam_type", "unreviewed")
            or not profile.knowledge_points
            else []
        )
        existing_impact = (
            None
            if for_update_plan is not None
            else self._repo.active_plan_impact(canonical)
        )
        return build_study_plan_proposal(
            course=canonical,
            exam_type=exam_type,
            target_date=resolved_date,
            days_remaining=days_remaining,
            daily_minutes=daily_minutes,
            exam_profile=profile,
            must_cover=must_cover,
            memory_view=memory_view,
            material_topics=material_topics,
            existing_active_plan=existing_impact,
            selected_item_keys=selected_item_keys,
        )

    def create_plan_pending_action(
        self,
        *,
        conversation_id: str,
        turn_request_id: str,
        course: str,
        exam_type: str | None = None,
        target_date: str | None = None,
        days_until_exam: int | None = None,
        daily_minutes: int = 120,
        must_cover: list[str] | None = None,
        mode: str = "create",
        plan_id: str | None = None,
    ) -> tuple[PendingActionView, StudyPlanProposal]:
        target_plan: StudyPlanView | None = None
        if mode == "update":
            if plan_id:
                target_plan = self._repo.get_plan(plan_id)
            else:
                canonical = normalize_course(course)
                if canonical:
                    target_plan = self._repo.get_active_plan_for_course(canonical)
            if target_plan is None:
                raise StudyPlanNotFoundError("未找到可调整的冲刺计划。")
            course = target_plan.course
            if exam_type is None:
                exam_type = target_plan.exam_type
            if target_date is None and days_until_exam is None:
                target_date = target_plan.target_date
            if daily_minutes is None:
                daily_minutes = target_plan.daily_minutes
            if must_cover is None:
                preserved_self = [
                    it.knowledge_point
                    for it in target_plan.items
                    if it.evidence.get("source") == "must_cover"
                ]
                if preserved_self:
                    must_cover = preserved_self

        proposal = self.build_proposal(
            course=course,
            conversation_id=conversation_id,
            exam_type=exam_type,
            target_date=target_date,
            days_until_exam=days_until_exam,
            daily_minutes=daily_minutes,
            must_cover=must_cover,
            for_update_plan=target_plan,
        )
        (
            title,
            consequence,
            target_ref,
            target_version,
            options,
            defaults,
            editable_fields,
            extra_payload,
        ) = _proposal_to_card_payload(
            proposal,
            mode="update" if target_plan is not None else "create",
            plan_id=target_plan.id if target_plan is not None else None,
            plan_version=target_plan.version if target_plan is not None else None,
            must_cover=must_cover,
        )
        action_type = "study_plan_update" if target_plan is not None else "study_plan_create"
        pa_svc = PendingActionService(self._store)
        action = pa_svc.create(
            owner_id=self._owner_id,
            conversation_id=conversation_id,
            turn_request_id=turn_request_id,
            action_type=action_type,  # type: ignore[arg-type]
            title=title,
            consequence=consequence,
            target_ref=target_ref,
            target_version=target_version,
            options=options,
            defaults=defaults,
            editable_fields=editable_fields,
            extra_payload=extra_payload,
        )
        return action, proposal

    def create_skip_item_pending_action(
        self,
        *,
        plan_id: str,
        item_id: str,
        conversation_id: str,
        turn_request_id: str,
        reason: str | None = None,
    ) -> PendingActionView:
        plan = self._repo.get_plan(plan_id)
        if plan is None:
            raise StudyPlanNotFoundError("冲刺计划不存在。")
        item = next((it for it in plan.items if it.id == item_id), None)
        if item is None:
            raise StudyPlanNotFoundError("计划单元不存在。")
        if item.status == "passed":
            raise StudyPlanInvalidError("已过关的单元无需跳过。")
        if item.status == "skipped":
            raise StudyPlanInvalidError("该单元已跳过。")

        remaining_after = sum(
            1
            for it in plan.items
            if it.id != item_id and it.status not in ("passed", "skipped")
        )
        finish_note = (
            "跳过后所有单元均已处理，本计划将自动标记为已完成。"
            if remaining_after == 0
            else f"跳过后仍有 {remaining_after} 个待完成单元。"
        )
        pa_svc = PendingActionService(self._store)
        return pa_svc.create(
            owner_id=self._owner_id,
            conversation_id=conversation_id,
            turn_request_id=turn_request_id,
            action_type="study_plan_skip_item",
            title=f"确认跳过单元「{item.knowledge_point}」",
            consequence=f"将把《{plan.course}》计划中的「{item.knowledge_point}」标记为已跳过。{finish_note}",
            target_ref=item.id,
            target_version=f"{plan.id}:{plan.version}",
            defaults={
                "plan_id": plan.id,
                "item_id": item.id,
                "reason": reason or "",
            },
            editable_fields=["reason"],
            extra_payload={
                "plan_id": plan.id,
                "item_id": item.id,
                "course": plan.course,
                "knowledge_point": item.knowledge_point,
                "plan_version": plan.version,
            },
        )

    # ------------------------------------------------------------------
    # 确认卡版本校验、同事务执行与恢复
    # ------------------------------------------------------------------

    def check_pending_action_version(
        self, view: PendingActionView, params: dict[str, Any]
    ) -> bool:
        expected = view.target_version
        if not expected:
            return False
        if view.action_type == "study_plan_create":
            course = normalize_course(str(params.get("course") or view.defaults.get("course") or ""))
            if not course:
                return False
            active = self._repo.get_active_plan_for_course(course)
            actual = f"{active.id}:{active.version}" if active is not None else "none"
            return actual == expected
        if view.action_type in ("study_plan_update", "study_plan_skip_item"):
            plan_id = str(params.get("plan_id") or view.defaults.get("plan_id") or "")
            if not plan_id and ":" in expected:
                plan_id = expected.split(":", 1)[0]
            if not plan_id:
                return False
            plan = self._repo.get_plan(plan_id)
            if plan is None:
                return False
            return f"{plan.id}:{plan.version}" == expected
        return False

    def check_recovered_receipt(
        self, conn: sqlite3.Connection, view: PendingActionView
    ) -> dict[str, Any] | None:
        """恢复边界检查：核对是否已因进程退出前的提交而落盘业务结果。"""

        if view.action_type in ("study_plan_create", "study_plan_update"):
            plan = self._repo.find_plan_by_source_action(conn, view.id)
            if plan is None:
                return None
            return {
                "plan_id": plan.id,
                "course": plan.course,
                "status": plan.status,
                "version": plan.version,
                "target_date": plan.target_date,
                "daily_minutes": plan.daily_minutes,
                "plan": plan.model_dump(mode="json"),
                "recovered": True,
                "message": f"已确认并保存《{plan.course}》冲刺计划（v{plan.version}）。",
            }
        if view.action_type == "study_plan_skip_item":
            found = self._repo.find_skipped_item_by_action(conn, view.id)
            if found is None:
                return None
            plan, item = found
            return {
                "plan_id": plan.id,
                "item_id": item.id,
                "course": plan.course,
                "knowledge_point": item.knowledge_point,
                "item_status": item.status,
                "plan_status": plan.status,
                "version": plan.version,
                "plan": plan.model_dump(mode="json"),
                "recovered": True,
                "message": f"已跳过单元「{item.knowledge_point}」。",
            }
        return None

    def execute_pending_action_in_tx(
        self,
        conn: sqlite3.Connection,
        view: PendingActionView,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        """在 PendingActionService 事务内执行计划创建/调整/跳过，保证业务与回执原子提交。"""

        if view.action_type == "study_plan_create":
            course = str(params.get("course") or view.defaults.get("course") or "")
            proposal = self.build_proposal(
                course=course,
                conversation_id=view.conversation_id,
                exam_type=params.get("exam_type"),
                target_date=str(params.get("target_date") or view.defaults.get("target_date") or ""),
                daily_minutes=int(params.get("daily_minutes") or view.defaults.get("daily_minutes") or 120),
                must_cover=params.get("must_cover"),
                selected_item_keys=params.get("selected_item_keys"),
            )
            if not proposal.items:
                raise StudyPlanInvalidError(
                    f"当前总可用时间（{proposal.total_budget_minutes} 分钟）不足以排入任何单元，"
                    "请增加每日学习时间或延后目标日期后再确认。"
                )
            plan, archived_id = self._repo.create_or_replace_in_tx(
                conn,
                course=proposal.course,
                exam_type=proposal.exam_type,
                target_date=proposal.target_date,
                daily_minutes=proposal.daily_minutes,
                items=proposal.items,
                deferred_items=proposal.deferred_items,
                profile_snapshot=proposal.exam_profile.model_dump(mode="json"),
                source_action_id=view.id,
                expected_active_version=view.target_version,
            )
            msg = (
                f"已归档旧计划并启用新的《{plan.course}》冲刺计划（共 {len(plan.items)} 个单元）。"
                if archived_id
                else f"已保存《{plan.course}》冲刺计划（共 {len(plan.items)} 个单元），可直接在计划面板点击「开始」做题。"
            )
            return {
                "plan_id": plan.id,
                "archived_plan_id": archived_id,
                "course": plan.course,
                "status": plan.status,
                "version": plan.version,
                "target_date": plan.target_date,
                "daily_minutes": plan.daily_minutes,
                "plan": plan.model_dump(mode="json"),
                "message": msg,
            }

        if view.action_type == "study_plan_update":
            plan_id = str(params.get("plan_id") or view.target_ref or "")
            if not plan_id and view.target_version and ":" in view.target_version:
                plan_id = view.target_version.split(":", 1)[0]
            expected_ver = int(view.target_version.split(":", 1)[1]) if view.target_version and ":" in view.target_version else 1
            existing = self._repo.get_plan_in_conn(conn, plan_id)
            if existing is None:
                raise StudyPlanNotFoundError("冲刺计划不存在。")
            effective_must_cover = params.get("must_cover")
            if not effective_must_cover:
                effective_must_cover = [
                    it.knowledge_point
                    for it in existing.items
                    if it.evidence.get("source") == "must_cover"
                ] or None
            proposal = self.build_proposal(
                course=existing.course,
                conversation_id=view.conversation_id,
                exam_type=params.get("exam_type") if "exam_type" in params else existing.exam_type,
                target_date=str(params.get("target_date") or existing.target_date),
                daily_minutes=int(params.get("daily_minutes") or existing.daily_minutes),
                must_cover=effective_must_cover,
                selected_item_keys=params.get("selected_item_keys"),
                for_update_plan=existing,
            )
            if not proposal.items and not any(
                it.status in ("passed", "skipped", "in_progress", "needs_review")
                for it in existing.items
            ):
                raise StudyPlanInvalidError(
                    f"当前总可用时间（{proposal.total_budget_minutes} 分钟）不足以排入任何单元，"
                    "请增加每日学习时间或延后目标日期后再确认。"
                )
            updated = self._repo.update_plan_in_tx(
                conn,
                plan_id=plan_id,
                expected_version=expected_ver,
                exam_type=proposal.exam_type,
                target_date=proposal.target_date,
                daily_minutes=proposal.daily_minutes,
                items=proposal.items,
                deferred_items=proposal.deferred_items,
                source_action_id=view.id,
            )
            return {
                "plan_id": updated.id,
                "course": updated.course,
                "status": updated.status,
                "version": updated.version,
                "target_date": updated.target_date,
                "daily_minutes": updated.daily_minutes,
                "plan": updated.model_dump(mode="json"),
                "message": f"已更新《{updated.course}》冲刺计划（版本 v{updated.version}）。",
            }

        if view.action_type == "study_plan_skip_item":
            plan_id = str(params.get("plan_id") or view.defaults.get("plan_id") or "")
            item_id = str(params.get("item_id") or view.defaults.get("item_id") or view.target_ref or "")
            expected_ver = int(view.target_version.split(":", 1)[1]) if view.target_version and ":" in view.target_version else 1
            updated_plan, updated_item = self._repo.skip_item_in_tx(
                conn,
                plan_id=plan_id,
                item_id=item_id,
                expected_version=expected_ver,
                skip_action_id=view.id,
                reason=str(params.get("reason") or "").strip() or None,
            )
            extra = (
                f" 全部单元已处理（过关 {updated_plan.counts.passed}，跳过 {updated_plan.counts.skipped}），计划已完成。"
                if updated_plan.status == "completed"
                else ""
            )
            return {
                "plan_id": updated_plan.id,
                "item_id": updated_item.id,
                "course": updated_plan.course,
                "knowledge_point": updated_item.knowledge_point,
                "item_status": updated_item.status,
                "plan_status": updated_plan.status,
                "version": updated_plan.version,
                "plan": updated_plan.model_dump(mode="json"),
                "message": f"已跳过单元「{updated_item.knowledge_point}」。{extra}",
            }

        raise StudyPlanInvalidError("不支持的冲刺计划确认类型。")

    # ------------------------------------------------------------------
    # 开始第一题与跨会话恢复
    # ------------------------------------------------------------------

    def start_or_resume_item(
        self,
        *,
        plan_id: str,
        item_id: str,
        conversation_id: str,
        conversation_service: Any,
    ) -> StartPlanItemResponse:
        """校验归属与状态，首次选题或恢复已绑定真题，并通过现有真题卡打开。"""

        conversation_service._require_owned_conversation(conversation_id)
        plan = self._repo.get_plan(plan_id)
        if plan is None:
            raise StudyPlanNotFoundError("冲刺计划不存在。")
        if plan.status == "archived":
            raise StudyPlanConflictError("已归档的冲刺计划不能再开始练习。")
        item = next((it for it in plan.items if it.id == item_id), None)
        if item is None:
            raise StudyPlanNotFoundError("计划单元不存在。")
        if item.status == "skipped":
            raise StudyPlanConflictError("已跳过的单元无法直接开始练习。")

        # 0. 若当前单元绑定的是讲义题或生成变式，优先恢复该练习卡
        if item.active_exercise_id and item.active_source_kind in (
            "material_question",
            "generated_variant",
        ):
            resumed_ex = conversation_service.resume_plan_exercise_in_conversation(
                conversation_id=conversation_id,
                exercise_id=item.active_exercise_id,
                course=plan.course,
                plan_id=plan.id,
                item_id=item.id,
                knowledge_point=item.knowledge_point,
                source_kind=item.active_source_kind,
            )
            if resumed_ex is not None:
                turn_request_id, ex_view = resumed_ex
                existing_vm = (
                    item.evidence.get("verification_material")
                    if isinstance(item.evidence, dict)
                    else None
                )
                updated_plan, updated_item = self._repo.bind_item_verification_source(
                    plan_id=plan.id,
                    item_id=item.id,
                    source_kind=item.active_source_kind,
                    conversation_id=conversation_id,
                    exercise_id=ex_view.id,
                    verification_material=(
                        existing_vm if isinstance(existing_vm, dict) else None
                    ),
                )
                label = "讲义验证题" if item.active_source_kind == "material_question" else "生成变式题"
                return StartPlanItemResponse(
                    plan=updated_plan,
                    item=updated_item,
                    status="resumed_existing",
                    message=f"已恢复单元「{item.knowledge_point}」的{label}，可继续作答。",
                    exercise=ex_view.model_dump(mode="json"),
                    turn_request_id=turn_request_id,
                )

        # 1. 优先恢复单元已绑定的题目（支持刷新、重复点击与换会话继续）
        if item.active_question_id:
            status, card, reason_msg = self._questions.card_by_question_id(
                item.active_question_id,
                expected_build_id=item.active_build_id,
                expected_content_sha256=item.active_content_sha256,
                conversation_id=conversation_id,
            )
            if status == "ok" and card is not None:
                prior_attempt = self._repo.find_prior_attempt_summary(
                    question_id=card.question_id,
                    build_id=card.build_id,
                    content_sha256=card.content_sha256,
                    selection_id=item.active_selection_id,
                    source_conversation_id=item.active_conversation_id,
                )
                turn_request_id, selection = conversation_service.open_plan_question_in_conversation(
                    conversation_id=conversation_id,
                    card=card,
                    course=plan.course,
                    plan_id=plan.id,
                    item_id=item.id,
                    knowledge_point=item.knowledge_point,
                    resumed=True,
                    prior_attempt_text=(
                        prior_attempt.student_answer_excerpt if prior_attempt else None
                    ),
                )
                updated_plan, updated_item = self._repo.bind_item_question(
                    plan_id=plan.id,
                    item_id=item.id,
                    question_id=card.question_id,
                    build_id=card.build_id,
                    content_sha256=card.content_sha256,
                    selection_id=selection.id,
                    conversation_id=conversation_id,
                )
                return StartPlanItemResponse(
                    plan=updated_plan,
                    item=updated_item,
                    status="resumed_existing",
                    message=(
                        f"已恢复单元「{item.knowledge_point}」的第 {card.number_label} 题"
                        + ("（已保留此前作答记录）。" if prior_attempt else "。")
                    ),
                    question=card.model_copy(update={"selected": True}).model_dump(mode="json"),
                    turn_request_id=turn_request_id,
                    selection_id=selection.id,
                    prior_attempt=prior_attempt,
                )
            # 原绑定题因 build 变更或审核撤销而不可用时，记录原因并回退重新选题
            logger.info(
                "计划单元 %s 原绑定题 %s 不可恢复（%s），将尝试重新选题",
                item.id,
                item.active_question_id,
                reason_msg,
            )

        # 2. 首次开始（或原绑定题失效）：按稳定规则选题并排除账号可追溯已做题
        excluded = self._repo.list_account_attempted_question_ids(plan.course)
        pick_status, card, pick_msg, reused_attempted = self._questions.pick_plan_question(
            plan.course,
            kp_slug=item.kp_slug,
            knowledge_point=item.knowledge_point,
            exam_type=plan.exam_type,
            exclude_question_ids=excluded,
            conversation_id=conversation_id,
        )
        if pick_status != "ok" or card is None:
            updated_plan, updated_item = self._repo.bind_item_question(
                plan_id=plan.id,
                item_id=item.id,
                question_id=None,
                build_id=None,
                content_sha256=None,
                selection_id=None,
                conversation_id=conversation_id,
            )
            return StartPlanItemResponse(
                plan=updated_plan,
                item=updated_item,
                status="no_question_available",
                reason_code=pick_status,
                message=pick_msg
                or f"暂未找到单元「{item.knowledge_point}」的合格真题，可结合讲义或自报重点复习。",
            )

        turn_request_id, selection = conversation_service.open_plan_question_in_conversation(
            conversation_id=conversation_id,
            card=card,
            course=plan.course,
            plan_id=plan.id,
            item_id=item.id,
            knowledge_point=item.knowledge_point,
            resumed=False,
        )
        updated_plan, updated_item = self._repo.bind_item_question(
            plan_id=plan.id,
            item_id=item.id,
            question_id=card.question_id,
            build_id=card.build_id,
            content_sha256=card.content_sha256,
            selection_id=selection.id,
            conversation_id=conversation_id,
        )
        return StartPlanItemResponse(
            plan=updated_plan,
            item=updated_item,
            status="opened_new",
            message=(
                f"已为单元「{item.knowledge_point}」打开第 {card.number_label} 题"
                + ("（同考点可用真题均已做过，已为你调出可核验原题重练）。" if reused_attempted else "，可直接作答。")
            ),
            question=card.model_copy(update={"selected": True}).model_dump(mode="json"),
            turn_request_id=turn_request_id,
            selection_id=selection.id,
            reused_attempted_question=reused_attempted,
        )

    # ------------------------------------------------------------------
    # R009 B：作答诊断、提示记录、工作区摘要与换不同题验证
    # ------------------------------------------------------------------

    def record_plan_hint(
        self,
        *,
        conversation_id: str,
        turn_request_id: str,
        hint_level: str,
        source_action: str,
        question_id: str | None = None,
        build_id: str | None = None,
        content_sha256: str | None = None,
        exercise_id: str | None = None,
    ) -> None:
        """服务端可靠提示写入钩子：仅绑定到当前账号活跃计划单元时写入。"""

        level = "substantive" if hint_level == "substantive" else "light"
        located = None
        question_key = ""
        if question_id:
            located = self._repo.find_active_item_for_question(
                question_id,
                build_id=build_id,
                content_sha256=content_sha256,
                conversation_id=conversation_id,
            )
            question_key = question_id
        elif exercise_id:
            located = self._repo.find_active_item_for_exercise(
                exercise_id,
                conversation_id=conversation_id,
            )
            question_key = exercise_id
        if located is None or not question_key:
            return
        plan, item = located
        self._repo.record_hint(
            plan_id=plan.id,
            item_id=item.id,
            conversation_id=conversation_id,
            turn_request_id=turn_request_id,
            question_key=question_key,
            hint_level=level,  # type: ignore[arg-type]
            source_action=source_action,
        )

    def record_plan_attempt_and_diagnose(
        self,
        *,
        conversation_id: str,
        turn_request_id: str,
        source_kind: SourceKind,
        question_key: str,
        before_iso: str,
        question_id: str | None = None,
        build_id: str | None = None,
        content_sha256: str | None = None,
        problem_id: str | None = None,
        exercise_id: str | None = None,
        attempt_id: str | None = None,
        answered_after_revealed: bool = False,
        raw_diagnosis: DiagnosisCategory | None = None,
        is_correct: bool | None = None,
        needs_supplement: bool = False,
        evaluation_failed: bool = False,
        detail: dict[str, Any] | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> UnitDiagnosisOutcome | None:
        """根据持久化评价与冻结的提交前时序记录诊断证据并推进单元状态（支持复用外层写事务连接）。"""

        located = None
        if source_kind == "real_question" and question_id:
            located = self._repo.find_active_item_for_question(
                question_id,
                build_id=build_id,
                content_sha256=content_sha256,
                conversation_id=conversation_id,
                conn=conn,
            )
        elif exercise_id:
            located = self._repo.find_active_item_for_exercise(
                exercise_id,
                conversation_id=conversation_id,
                conn=conn,
            )
        if located is None:
            return None

        plan, item = located

        # 再验证题源版本与哈希（真题必须与当前绑定及题库可核验版本一致）
        source_verified = True
        if source_kind == "real_question" and question_id:
            if item.active_build_id and build_id and item.active_build_id != build_id:
                source_verified = False
            elif (
                item.active_content_sha256
                and content_sha256
                and item.active_content_sha256 != content_sha256
            ):
                source_verified = False
            else:
                try:
                    st, card, _ = self._questions.card_by_question_id(
                        question_id,
                        expected_build_id=build_id,
                        expected_content_sha256=content_sha256,
                        conversation_id=conversation_id,
                    )
                    if st != "ok" or card is None:
                        source_verified = False
                except Exception:
                    source_verified = False

        # 冻结检查提交前跨会话/跨重建/跨替换计划的答案揭示与提示等级（后续揭示绝不反向污染）
        prior_revealed, prior_hint_level = self._repo.has_prior_reveal_or_hint(
            item_id=item.id,
            question_key=question_key,
            question_id=question_id,
            build_id=build_id,
            content_sha256=content_sha256,
            exercise_id=exercise_id,
            before_iso=before_iso,
            conn=conn,
        )
        effective_revealed = bool(answered_after_revealed or prior_revealed)

        updated_plan, updated_item, ev, _created = self._repo.record_evidence_and_apply_diagnosis(
            plan_id=plan.id,
            item_id=item.id,
            conversation_id=conversation_id,
            turn_request_id=turn_request_id,
            source_kind=source_kind,
            question_key=question_key,
            build_id=build_id,
            content_sha256=content_sha256,
            problem_id=problem_id,
            exercise_id=exercise_id,
            attempt_id=attempt_id,
            answered_after_revealed=effective_revealed,
            prior_hint_level=prior_hint_level,
            source_verified=source_verified,
            raw_diagnosis=raw_diagnosis,
            is_correct=is_correct,
            needs_supplement=needs_supplement,
            evaluation_failed=evaluation_failed,
            detail=dict(detail or {}),
            before_iso=before_iso,
            conn=conn,
        )

        # 确定下一步 Adapt 动作与推荐单元
        next_item = next(
            (
                it
                for it in updated_plan.items
                if it.id != updated_item.id
                and it.status in ("pending", "in_progress", "needs_review")
            ),
            None,
        )
        adapt_action: AdaptAction
        guidance: str
        if ev.diagnosis == "independent_pass" and ev.independence_verified:
            if updated_plan.status == "completed" or next_item is None:
                adapt_action = "plan_completed"
                guidance = (
                    f"单元「{updated_item.knowledge_point}」已独立验证过关！全部冲刺单元均已处理"
                    f"（过关 {updated_plan.counts.passed} / 跳过 {updated_plan.counts.skipped}）。"
                )
            else:
                adapt_action = "advance_next_unit"
                guidance = (
                    f"单元「{updated_item.knowledge_point}」已独立验证过关，建议进入下一单元「{next_item.knowledge_point}」。"
                )
        else:
            feedback = feedback_for_attempt(
                ev.diagnosis, is_correct=ev.is_correct,
                needs_supplement=ev.needs_supplement,
                gate_reason=ev.detail.get("gate_reason"),
            )
            adapt_action = feedback.action
            guidance = feedback.message or "请补充关键步骤或重新评价。"

        replan_suggested = updated_item.distinct_stuck_questions >= 2 and updated_item.status != "passed"
        replan_reason = (
            f"单元「{updated_item.knowledge_point}」已在 {updated_item.distinct_stuck_questions} 道不同题上出现有效独立卡点，建议重排剩余冲刺计划。"
            if replan_suggested
            else None
        )
        return UnitDiagnosisOutcome(
            plan_id=updated_plan.id,
            plan_version=updated_plan.version,
            plan_status=updated_plan.status,
            item_id=updated_item.id,
            knowledge_point=updated_item.knowledge_point,
            item_status=updated_item.status,
            evidence_id=ev.id,
            diagnosis=ev.diagnosis,
            independence_verified=ev.independence_verified,
            verification_required=updated_item.verification_required,
            adapt_action=adapt_action,
            guidance_summary=guidance,
            next_item_id=next_item.id if next_item is not None else None,
            next_item_knowledge_point=next_item.knowledge_point if next_item is not None else None,
            distinct_stuck_questions=updated_item.distinct_stuck_questions,
            replan_suggested=replan_suggested,
            replan_reason=replan_reason,
        )

    def build_workspace_plan_context(
        self,
        *,
        conversation_id: str,
        course_hint: str | None = None,
        active_question_id: str | None = None,
        active_exercise_id: str | None = None,
    ) -> dict[str, Any] | None:
        """为 Agent 动态工作区提供只读冲刺计划摘要（脱敏、不含答案与私有讲义原文）。"""

        active_plans = self._repo.list_plans(status="active")
        if not active_plans:
            return None

        target_plan: StudyPlanView | None = None
        active_item = None

        # 1. 优先按本会话正在做的题目/练习精准定位
        if active_question_id:
            found = self._repo.find_active_item_for_question(
                active_question_id, conversation_id=conversation_id
            )
            if found is not None:
                target_plan, active_item = found
        if target_plan is None and active_exercise_id:
            found = self._repo.find_active_item_for_exercise(
                active_exercise_id, conversation_id=conversation_id
            )
            if found is not None:
                target_plan, active_item = found
        # 2. 按本会话最近绑定过的单元定位
        if target_plan is None:
            for p in active_plans:
                for it in p.items:
                    if it.active_conversation_id == conversation_id and it.status != "skipped":
                        target_plan = p
                        active_item = it
                        break
                if target_plan is not None:
                    break
        # 3. 按本轮明确课程定位
        if target_plan is None and course_hint:
            norm = normalize_course(course_hint) or course_hint.strip()
            for p in active_plans:
                if p.course == norm:
                    target_plan = p
                    break
        # 4. 单一活跃计划直接选中；多个活跃计划时要求先消歧
        if target_plan is None:
            if len(active_plans) == 1:
                target_plan = active_plans[0]
            else:
                return {
                    "status": "disambiguation_required",
                    "active_plan_count": len(active_plans),
                    "candidates": [
                        {
                            "plan_id": p.id,
                            "course": p.course,
                            "target_date": p.target_date,
                            "daily_minutes": p.daily_minutes,
                            "passed": p.counts.passed,
                            "total": p.counts.total,
                        }
                        for p in active_plans[:5]
                    ],
                }

        if active_item is None:
            active_item = next(
                (it for it in target_plan.items if it.status in ("in_progress", "needs_review", "pending")),
                None,
            )

        recent_evidence: list[dict[str, Any]] = []
        if active_item is not None:
            for ev in self._repo.list_item_evidence(active_item.id, limit=3):
                recent_evidence.append(
                    {
                        "source_kind": ev.source_kind,
                        "attempt_role": ev.attempt_role,
                        "diagnosis": ev.diagnosis,
                        "is_correct": ev.is_correct,
                        "answered_after_revealed": ev.answered_after_revealed,
                        "prior_hint_level": ev.prior_hint_level,
                        "independence_verified": ev.independence_verified,
                        "created_at": ev.created_at,
                    }
                )

        return {
            "status": "active",
            "plan_id": target_plan.id,
            "course": target_plan.course,
            "exam_type": target_plan.exam_type,
            "target_date": target_plan.target_date,
            "daily_minutes": target_plan.daily_minutes,
            "version": target_plan.version,
            "counts": target_plan.counts.model_dump(mode="json"),
            "current_item": (
                {
                    "id": active_item.id,
                    "knowledge_point": active_item.knowledge_point,
                    "status": active_item.status,
                    "active_source_kind": active_item.active_source_kind,
                    "verification_required": active_item.verification_required,
                    "recent_diagnosis": active_item.recent_diagnosis,
                    "distinct_stuck_questions": active_item.distinct_stuck_questions,
                    "next_action_hint": active_item.next_action_hint,
                }
                if active_item is not None
                else None
            ),
            "recent_evidence": recent_evidence,
            "replan_suggested": bool(
                active_item is not None
                and active_item.distinct_stuck_questions >= 2
                and active_item.status != "passed"
            ),
        }

    async def start_next_verification_question(
        self,
        *,
        plan_id: str,
        item_id: str,
        conversation_id: str,
        conversation_service: Any,
        reason: str | None = None,
    ) -> NextVerificationQuestionResponse:
        """为当前单元换一道不同题进行独立验证：优先未做真题 → 关联讲义题 → 生成变式（绝不回退刚失败题）。"""

        conversation_service._require_owned_conversation(conversation_id)
        plan = self._repo.get_plan(plan_id)
        if plan is None:
            raise StudyPlanNotFoundError("冲刺计划不存在。")
        if plan.status == "archived":
            raise StudyPlanConflictError("已归档的冲刺计划不能再换题验证。")
        item = next((it for it in plan.items if it.id == item_id), None)
        if item is None:
            raise StudyPlanNotFoundError("计划单元不存在。")
        if item.status == "skipped":
            raise StudyPlanConflictError("已跳过的单元无法换题验证。")

        excluded = set(self._repo.list_account_attempted_question_ids(plan.course))
        excluded.update(self._repo.list_item_attempted_question_keys(item.id))
        if item.active_question_id:
            excluded.add(item.active_question_id)

        # 1. 优先选一道未做过、且非本单元历史/刚失败题的合格真题
        pick_status, card, _pick_msg, reused_attempted = self._questions.pick_plan_question(
            plan.course,
            kp_slug=item.kp_slug,
            knowledge_point=item.knowledge_point,
            exam_type=plan.exam_type,
            exclude_question_ids=tuple(sorted(excluded)),
            conversation_id=conversation_id,
        )
        if (
            pick_status == "ok"
            and card is not None
            and not reused_attempted
            and card.question_id not in excluded
        ):
            turn_request_id, selection = conversation_service.open_plan_question_in_conversation(
                conversation_id=conversation_id,
                card=card,
                course=plan.course,
                plan_id=plan.id,
                item_id=item.id,
                knowledge_point=item.knowledge_point,
                resumed=False,
            )
            updated_plan, updated_item = self._repo.bind_item_verification_source(
                plan_id=plan.id,
                item_id=item.id,
                source_kind="real_question",
                conversation_id=conversation_id,
                question_id=card.question_id,
                build_id=card.build_id,
                content_sha256=card.content_sha256,
                selection_id=selection.id,
            )
            return NextVerificationQuestionResponse(
                plan=updated_plan,
                item=updated_item,
                status="opened_real_question",
                source_kind="real_question",
                source_label=f"历年真题 · {card.source.paper_title or card.number_label}",
                message=f"已为单元「{item.knowledge_point}」换一道不同真题（第 {card.number_label} 题），请独立完成验证。",
                question=card.model_copy(update={"selected": True}).model_dump(mode="json"),
                turn_request_id=turn_request_id,
                selection_id=selection.id,
            )

        # 2. 无未做真题：实际用 R008 search_material_pages 检索已关联且有内容的相关讲义页；
        #    仅命中真实相关页并拿到可校验 material_id/page/file_sha256 时才标 material_question，
        #    否则一律明确标 generated_variant（生成变式题，非历年真题）。
        mat_source_label: str | None = None
        mat_source_excerpt: str | None = None
        source_kind: SourceKind = "generated_variant"
        verification_material: dict[str, Any] | None = None
        try:
            mat_repo = MaterialRepository(self._store, owner_id=self._owner_id)
            mat_svc = conversation_service._material_service_instance()
            if mat_svc is None:
                from app.config import MaterialConfigState
                from app.materials.service import MaterialService

                mat_svc = MaterialService(mat_repo, config=MaterialConfigState())
            linked = mat_repo.list_conversation_materials(conversation_id)
            for entry in linked:
                mat = getattr(entry, "material", entry)
                title = str(
                    getattr(mat, "display_name", None)
                    or getattr(mat, "title", None)
                    or ""
                ).strip()
                mat_id = str(getattr(mat, "id", "") or "").strip()
                file_sha = str(getattr(mat, "file_sha256", "") or "").strip()
                if not title or not mat_id:
                    continue
                res = mat_svc.search_material_pages(
                    conversation_id=conversation_id,
                    material_id=mat_id,
                    query=item.knowledge_point,
                    limit=2,
                )
                hits = res.get("hits") if isinstance(res, dict) else None
                if (
                    isinstance(res, dict)
                    and res.get("search_status") == "matched"
                    and isinstance(hits, list)
                    and len(hits) > 0
                ):
                    top_hit = hits[0]
                    page_no = int(top_hit.get("page_no") or top_hit.get("page_number") or 0)
                    snippet = str(top_hit.get("snippet") or top_hit.get("excerpt") or "").strip()
                    if page_no >= 1 and snippet:
                        source_kind = "material_question"
                        mat_source_label = f"根据讲义生成的变式 · 《{title}》第 {page_no} 页"
                        mat_source_excerpt = snippet
                        # 公开计划 API 的 evidence 仅存可校验元数据，绝不写入私有讲义片段原文
                        verification_material = {
                            "material_id": mat_id,
                            "title": title,
                            "page_number": page_no,
                            "file_sha256": file_sha or None,
                        }
                        break
        except Exception:
            logger.warning("检索关联讲义相关页失败，回退为生成变式题", exc_info=True)

        if source_kind == "generated_variant":
            mat_source_label = "生成变式题（非历年真题）"

        prior_exercise_stmts = self._repo.list_item_and_account_exercise_statements(
            item.id, limit=30
        )
        created = await conversation_service.open_plan_variant_exercise_in_conversation(
            conversation_id=conversation_id,
            course=plan.course,
            plan_id=plan.id,
            item_id=item.id,
            knowledge_point=item.knowledge_point,
            source_kind=source_kind,
            source_label=mat_source_label or "生成变式题（非历年真题）",
            source_excerpt=mat_source_excerpt,
            avoid_question_keys=tuple(sorted(excluded)),
            avoid_statements=prior_exercise_stmts,
            reason=reason,
        )
        if created is None:
            return NextVerificationQuestionResponse(
                plan=plan,
                item=item,
                status="no_question_available",
                message=(
                    f"题库中暂无单元「{item.knowledge_point}」的未做真题，且当前练习生成服务暂不可用；"
                    "请稍后重试或结合讲义自测。"
                ),
            )
        turn_request_id, ex_view = created
        updated_plan, updated_item = self._repo.bind_item_verification_source(
            plan_id=plan.id,
            item_id=item.id,
            source_kind=source_kind,
            conversation_id=conversation_id,
            exercise_id=ex_view.id,
            verification_material=verification_material,
        )
        resp_status = (
            "opened_material_question"
            if source_kind == "material_question"
            else "opened_generated_variant"
        )
        return NextVerificationQuestionResponse(
            plan=updated_plan,
            item=updated_item,
            status=resp_status,
            source_kind=source_kind,
            source_label=mat_source_label,
            message=(
                f"题库中暂无未做真题，已为单元「{item.knowledge_point}」生成【{mat_source_label}】，请独立作答验证。"
            ),
            exercise=ex_view.model_dump(mode="json"),
            turn_request_id=turn_request_id,
        )
