"""R009 A：考情画像与冲刺计划的 Pydantic 数据契约。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

MAX_DAILY_MINUTES = 24 * 60

ExamType = Literal["midterm", "final", "other"]
PlanStatus = Literal["active", "paused", "completed", "archived"]
PlanItemStatus = Literal["pending", "in_progress", "needs_review", "passed", "skipped"]
DiagnosisCategory = Literal[
    "concept_confusion",
    "calculation_error",
    "insufficient_steps",
    "independent_pass",
    "evaluation_failed",
]
HintLevel = Literal["none", "light", "substantive"]
SourceKind = Literal["real_question", "material_question", "generated_variant"]
AttemptRole = Literal["initial_question", "same_question_retry", "verification_question"]
AdaptAction = Literal[
    "check_material_and_retest",
    "retry_calculation",
    "supplement_steps",
    "verify_with_new_question",
    "advance_next_unit",
    "plan_completed",
]


class StudyPlanAttemptFeedback(BaseModel):
    action: AdaptAction
    message: str | None = None
    is_correct: bool | None = None


def feedback_for_attempt(
    diagnosis: str,
    *,
    is_correct: bool | None,
    needs_supplement: bool,
    gate_reason: str | None,
) -> StudyPlanAttemptFeedback:
    if diagnosis == "independent_pass":
        return StudyPlanAttemptFeedback(action="advance_next_unit", is_correct=True)
    if diagnosis == "concept_confusion":
        return StudyPlanAttemptFeedback(
            action="check_material_and_retest",
            message="先核对这题的概念，再做一道同类题验证。",
            is_correct=is_correct,
        )
    if diagnosis == "calculation_error":
        return StudyPlanAttemptFeedback(
            action="retry_calculation",
            message="先按评价指出的位置复算。订正后再用一道同类题验证。",
            is_correct=False,
        )
    if diagnosis == "evaluation_failed":
        return StudyPlanAttemptFeedback(
            action="verify_with_new_question", message="这次核对没有完成，可以重试或先练另一道题。",
        )
    if gate_reason == "choice_incorrect":
        return StudyPlanAttemptFeedback(action="verify_with_new_question", is_correct=False)
    if gate_reason == "choice_unverified":
        return StudyPlanAttemptFeedback(action="verify_with_new_question")
    if not needs_supplement and is_correct is True:
        reasons = {
            "answer_revealed_before_attempt": "作答前已展示参考答案，请换一道同类题独立验证。",
            "substantive_hint_before_attempt": "作答前已获得解题提示，请换一道同类题独立验证。",
            "same_question_retry_requires_new_question": "本题订正已完成，请换一道同类题独立验证。",
        }
        if isinstance(gate_reason, str) and gate_reason in reasons:
            return StudyPlanAttemptFeedback(
                action="verify_with_new_question", message=reasons[gate_reason], is_correct=True,
            )
    return StudyPlanAttemptFeedback(action="supplement_steps")

BankProfileStatus = Literal[
    "ready",
    "catalog_only",
    "unreviewed",
    "no_samples_for_exam_type",
    "unavailable",
    "unknown",
]


class ExamProfileKnowledgePoint(BaseModel):
    slug: str
    name: str
    paper_count: int
    question_count: int
    statement: str


class CourseExamProfileView(BaseModel):
    course: str
    exam_type: ExamType | None = None
    bank_status: BankProfileStatus
    build_id: str | None = None
    source_version: str | None = None
    catalog_paper_count: int = 0
    paper_count: int = 0
    question_count: int = 0
    known_years: list[str] = Field(default_factory=list)
    missing_year_paper_count: int = 0
    question_type_distribution: dict[str, int] = Field(default_factory=dict)
    verified_kp_question_count: int = 0
    verified_kp_coverage_ratio: float = 0.0
    low_kp_coverage: bool = False
    knowledge_points: list[ExamProfileKnowledgePoint] = Field(default_factory=list)
    message: str = ""


class PlanDraftItem(BaseModel):
    item_key: str
    knowledge_point: str
    kp_slug: str | None = None
    estimated_minutes: int = Field(ge=1)
    priority_tier: Literal["must_cover", "repeated_error", "exam_frequency", "material_or_self"]
    priority_reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)


class ExistingActivePlanImpact(BaseModel):
    plan_id: str
    course: str
    target_date: str
    daily_minutes: int
    version: int
    total_items: int
    passed_count: int
    in_progress_count: int
    skipped_count: int


class StudyPlanProposal(BaseModel):
    course: str
    exam_type: ExamType | None = None
    target_date: str
    days_remaining: int
    daily_minutes: int
    total_budget_minutes: int
    scheduled_minutes: int
    items: list[PlanDraftItem] = Field(default_factory=list)
    deferred_items: list[PlanDraftItem] = Field(default_factory=list)
    exam_profile: CourseExamProfileView
    existing_active_plan: ExistingActivePlanImpact | None = None
    basis_summary: str = ""


class StudyPlanItemView(BaseModel):
    id: str
    plan_id: str
    sort_order: int
    knowledge_point: str
    kp_slug: str | None = None
    estimated_minutes: int
    status: PlanItemStatus
    priority_reason: str
    evidence: dict[str, Any] = Field(default_factory=dict)
    active_question_id: str | None = None
    active_build_id: str | None = None
    active_content_sha256: str | None = None
    active_selection_id: str | None = None
    active_conversation_id: str | None = None
    active_attempt_id: str | None = None
    active_source_kind: SourceKind = "real_question"
    active_exercise_id: str | None = None
    verification_required: bool = False
    passed_evidence_id: str | None = None
    recent_diagnosis: DiagnosisCategory | None = None
    attempt_feedback: StudyPlanAttemptFeedback | None = None
    distinct_stuck_questions: int = 0
    next_action_hint: str | None = None
    created_at: str
    updated_at: str


class StudyPlanCounts(BaseModel):
    total: int = 0
    pending: int = 0
    in_progress: int = 0
    needs_review: int = 0
    passed: int = 0
    skipped: int = 0


class StudyPlanView(BaseModel):
    id: str
    course: str
    exam_type: ExamType | None = None
    target_date: str
    daily_minutes: int
    status: PlanStatus
    version: int
    counts: StudyPlanCounts
    items: list[StudyPlanItemView] = Field(default_factory=list)
    deferred_items: list[PlanDraftItem] = Field(default_factory=list)
    profile_snapshot: dict[str, Any] = Field(default_factory=dict)
    created_at: str
    updated_at: str


class StudyPlanListResponse(BaseModel):
    items: list[StudyPlanView] = Field(default_factory=list)


class ProposePlanUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=80)
    target_date: str | None = Field(default=None, max_length=20)
    days_until_exam: int | None = Field(default=None, ge=0)
    daily_minutes: int | None = Field(default=None, strict=True, ge=1, le=MAX_DAILY_MINUTES)
    exam_type: ExamType | None = None
    must_cover: list[str] | None = Field(default=None, max_length=12)


class ProposePlanSkipRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=80)
    reason: str | None = Field(default=None, max_length=120)


class StartPlanItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=80)


class UpdatePlanStatusRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["active", "paused"]
    expected_version: int = Field(ge=1)


class PlanPriorAttemptSummary(BaseModel):
    source_conversation_id: str
    has_answer: bool = False
    student_answer_excerpt: str | None = None
    evaluation_summary: str | None = None
    updated_at: str | None = None


class StartPlanItemResponse(BaseModel):
    plan: StudyPlanView
    item: StudyPlanItemView
    status: Literal[
        "opened_new",
        "resumed_existing",
        "no_question_available",
    ]
    reason_code: str | None = None
    message: str
    question: dict[str, Any] | None = None
    exercise: dict[str, Any] | None = None
    turn_request_id: str | None = None
    selection_id: str | None = None
    reused_attempted_question: bool = False
    prior_attempt: PlanPriorAttemptSummary | None = None


class PlanEvidenceView(BaseModel):
    id: str
    plan_id: str
    item_id: str
    conversation_id: str
    turn_request_id: str
    source_kind: SourceKind
    question_key: str
    build_id: str | None = None
    content_sha256: str | None = None
    problem_id: str | None = None
    exercise_id: str | None = None
    attempt_id: str | None = None
    attempt_role: AttemptRole
    answered_after_revealed: bool = False
    prior_hint_level: HintLevel = "none"
    had_prior_issue: bool = False
    source_verified: bool = True
    diagnosis: DiagnosisCategory
    is_correct: bool | None = None
    needs_supplement: bool = False
    independence_verified: bool = False
    detail: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class UnitDiagnosisOutcome(BaseModel):
    plan_id: str
    plan_version: int
    plan_status: PlanStatus
    item_id: str
    knowledge_point: str
    item_status: PlanItemStatus
    evidence_id: str
    diagnosis: DiagnosisCategory
    independence_verified: bool = False
    verification_required: bool = False
    adapt_action: AdaptAction
    guidance_summary: str
    next_item_id: str | None = None
    next_item_knowledge_point: str | None = None
    distinct_stuck_questions: int = 0
    replan_suggested: bool = False
    replan_reason: str | None = None


class NextVerificationQuestionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1, max_length=80)
    reason: str | None = Field(default=None, max_length=160)


class NextVerificationQuestionResponse(BaseModel):
    plan: StudyPlanView
    item: StudyPlanItemView
    status: Literal[
        "opened_real_question",
        "opened_material_question",
        "opened_generated_variant",
        "no_question_available",
    ]
    source_kind: SourceKind | None = None
    source_label: str | None = None
    message: str
    question: dict[str, Any] | None = None
    exercise: dict[str, Any] | None = None
    turn_request_id: str | None = None
    selection_id: str | None = None
