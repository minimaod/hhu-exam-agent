"""R013：匿名访客埋点、管理员运营总览与 Agent 评测融合模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

ClientEventName = Literal["page_view", "papers_view", "paper_search", "auth_open"]
ServerEventName = Literal["paper_download", "register_success", "chat_turn_started"]
AnalyticsEventName = Literal[
    "page_view",
    "papers_view",
    "paper_search",
    "auth_open",
    "paper_download",
    "register_success",
    "chat_turn_started",
]
ClientType = Literal["desktop", "mobile", "wechat", "qq", "other"]
DownloadMode = Literal["attachment", "inline"]
EvalSuiteName = Literal[
    "r005_core",
    "bad_case_regression",
    "r006_short_reply",
    "r006_shortcuts",
    "r006_tool_profiles",
    "imported_live_ab",
]
RunnableEvalSuiteName = Literal[
    "r005_core",
    "bad_case_regression",
    "r006_short_reply",
    "r006_shortcuts",
    "r006_tool_profiles",
]

CLIENT_EVENT_NAMES: frozenset[str] = frozenset(
    {"page_view", "papers_view", "paper_search", "auth_open"}
)
SERVER_EVENT_NAMES: frozenset[str] = frozenset(
    {"paper_download", "register_success", "chat_turn_started"}
)
CLIENT_TYPES: frozenset[str] = frozenset({"desktop", "mobile", "wechat", "qq", "other"})
FROM_SOURCES: frozenset[str] = frozenset(
    {
        "cover_ask",
        "cover_cta",
        "papers_banner",
        "papers_empty",
        "papers_empty_material",
        "paper_download",
        "paper_analyze",
        "guest_prompt",
        "nav_auth",
    }
)
ALLOWED_RANGE_DAYS: frozenset[int] = frozenset({0, 1, 7, 30})
VISITOR_ID_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"


class AnalyticsEventInput(BaseModel):
    """公开前端静默埋点请求体（严格白名单，禁止未知字段）。"""

    model_config = ConfigDict(extra="forbid")

    visitor_id: str = Field(min_length=8, max_length=64, pattern=VISITOR_ID_PATTERN)
    event: ClientEventName
    client_type: ClientType = "other"
    from_source: str | None = Field(default=None, max_length=40)
    course: str | None = Field(default=None, max_length=60)
    query: str | None = Field(default=None, max_length=60)
    zero_hit: bool = False

    @field_validator("from_source", mode="before")
    @classmethod
    def _normalize_from_source(cls, value: Any) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("from_source 必须为字符串")
        cleaned = value.strip()
        if not cleaned:
            return None
        return cleaned if cleaned in FROM_SOURCES else None


# ---------------------------------------------------------------------------
# Tab 1：管理员运营总览响应模型
# ---------------------------------------------------------------------------


class QuotaTodaySnapshot(BaseModel):
    """今日全站共享额度与分来源请求概况（严格沿用 UsageGate 全站口径）。"""

    usage_date: str
    site_used: int
    site_limit: int
    personal_used: int = 0
    admin_exempt_used: int = 0
    standard_user_limit: int
    invited_user_limit: int


class FeatureUsageItem(BaseModel):
    key: str
    label: str
    users: int
    actions: int
    action_unit: str


class FeatureUsageSummary(BaseModel):
    active_users: int = 0
    items: list[FeatureUsageItem] = Field(default_factory=list)


class OverviewSummary(BaseModel):
    visitor_uv: int
    papers_uv: int
    download_uv: int
    download_count: int
    preview_count: int = 0
    download_and_preview_uv: int = 0
    download_and_preview_count: int = 0
    auth_open_uv: int
    registered_new: int
    registered_total: int
    registered_standard_new: int
    registered_invited_new: int
    registered_standard_total: int
    registered_invited_total: int
    new_registered_ai_users: int = 0
    ai_active_users: int
    ai_turns_total: int
    ai_turns_completed: int
    ai_turns_failed: int
    materials_uploaded_new: int
    materials_uploaded_total: int
    artifacts_ready_total: int
    feature_usage: FeatureUsageSummary = Field(default_factory=FeatureUsageSummary)
    quota_today: QuotaTodaySnapshot


class FunnelStep(BaseModel):
    key: str
    label: str
    count: int
    unit: Literal["浏览器", "人数"] = "浏览器"
    segment: Literal["visitor", "activation"] = "visitor"
    conversion_from_prev: float | None = None
    note: str | None = None


class FromSourceItem(BaseModel):
    source: str
    label: str
    clicks: int
    uv: int
    registrations: int = 0


class DailyTrendPoint(BaseModel):
    date: str
    uv: int
    downloads: int
    registrations: int
    ai_turns: int


class RankedCourseItem(BaseModel):
    course: str
    downloads: int
    uv: int


class ZeroHitQueryItem(BaseModel):
    query: str
    searches: int
    uv: int


class ClientBreakdownItem(BaseModel):
    client_type: ClientType
    label: str
    uv: int
    share: float


class SystemHealthSnapshot(BaseModel):
    disk_used_pct: float | None = None
    disk_free_gb: float | None = None
    mem_used_pct: float | None = None
    mem_available_mb: int | None = None
    uptime_seconds: int
    study_db_size_mb: float | None = None
    analytics_db_size_mb: float | None = None
    platform: str


class RecentQueryItem(BaseModel):
    user_code: str
    account_tier: str
    created_at: str
    scenario_tag: str | None = None
    status: str
    query_excerpt: str
    conversation_id: str | None = None
    request_id: str | None = None
    has_trace: bool = False


class AgentHealthBrief(BaseModel):
    """运营总览与 Agent 评测中心的桥接速览。"""

    total_turns: int
    success_rate: float | None = None
    p50_first_delta_ms: int | None = None
    cache_hit_rate: float | None = None
    estimated_cost_cny: float | None = None
    bad_cases_window: int
    bad_cases_total: int
    latest_eval_suite: str | None = None
    latest_eval_status: str | None = None
    latest_eval_passed: int | None = None
    latest_eval_total: int | None = None
    latest_eval_at: str | None = None


class AdminOverviewResponse(BaseModel):
    range_days: int
    generated_at: str
    window_start_date: str | None = None
    window_end_date: str
    analytics_since: str | None = None
    trend_note: str | None = None
    uv_definition: str = (
        "访客 UV 为成功入库的匿名浏览器 ID 去重数；下载与预览以服务端成功响应为准；"
        "新注册激活漏斗按同批新注册队列统计"
    )
    summary: OverviewSummary
    funnel: list[FunnelStep]
    from_sources: list[FromSourceItem]
    daily_trend: list[DailyTrendPoint]
    top_downloaded_courses: list[RankedCourseItem]
    top_zero_hit_queries: list[ZeroHitQueryItem]
    client_breakdown: list[ClientBreakdownItem]
    system_health: SystemHealthSnapshot
    recent_queries: list[RecentQueryItem]
    agent_health_brief: AgentHealthBrief


# ---------------------------------------------------------------------------
# Tab 2：Agent 评测中心响应模型
# ---------------------------------------------------------------------------


class OutcomeQuadrants(BaseModel):
    """四象限终局分布（四项严格互斥且总和 = total_turns）。"""

    clean_completed: int = 0
    recovered_completed: int = 0
    guarded_confirmation: int = 0
    failed_or_interrupted: int = 0


class OnlineQualitySummary(BaseModel):
    total_turns: int
    completed_turns: int
    failed_turns: int
    interrupted_turns: int
    success_rate: float | None = None
    avg_model_calls: float
    single_hop_rate: float | None = None
    outcome_quadrants: OutcomeQuadrants = Field(default_factory=OutcomeQuadrants)
    tool_total_calls: int = 0
    tool_overall_success_rate: float | None = None
    repeat_tool_call_rate: float | None = None
    error_recovery_recovered: int = 0
    error_recovery_total: int = 0
    error_recovery_rate: float | None = None
    p50_first_progress_ms: int | None = None
    p50_first_delta_ms: int | None = None
    p50_total_ms: int | None = None
    p95_total_ms: int | None = None
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_cache_hit_tokens: int | None = None
    total_cache_miss_tokens: int | None = None
    cache_hit_rate: float | None = None
    avg_tokens_per_turn: int | None = None
    avg_cost_per_turn_cny: float | None = None
    estimated_platform_cost_cny: float | None = None
    estimated_personal_cost_cny: float | None = None
    estimated_total_cost_cny: float | None = None
    pricing_note: str = "按公开参考单价估算（命中 0.2 / 未命中 2.0 / 输出 3.0 元每百万 Token），非供应商实扣账单"


class EvalScenarioMetricsItem(BaseModel):
    scenario_tag: str
    billing_source: str
    total_turns: int
    completed_turns: int
    failed_turns: int
    success_rate: float | None = None
    avg_model_calls: float
    p50_first_delta_ms: int | None = None
    p50_total_ms: int | None = None
    p95_total_ms: int | None = None
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_cache_hit_tokens: int | None = None
    total_cache_miss_tokens: int | None = None
    cache_hit_rate: float | None = None
    estimated_cost_cny: float | None = None


class ToolHealthItem(BaseModel):
    tool_name: str
    total_calls: int
    success_calls: int
    failed_calls: int
    success_rate: float
    avg_latency_ms: int | None = None
    p50_latency_ms: int | None = None
    top_reason_code: str | None = None


class FailureBreakdownItem(BaseModel):
    failed_stage: str
    error_code: str
    count: int


class PendingActionSummaryItem(BaseModel):
    action_type: str
    total: int
    confirmed: int
    cancelled: int
    expired: int
    pending: int
    confirm_rate: float | None = None


class BadCaseSummary(BaseModel):
    window_total: int
    all_time_total: int
    executable_total: int
    needs_spec_total: int


class DailyAgentTrendPoint(BaseModel):
    date: str
    total_turns: int
    success_rate: float | None = None
    p50_first_delta_ms: int | None = None
    cache_hit_rate: float | None = None
    estimated_cost_cny: float | None = None


class EvalSuiteInfo(BaseModel):
    suite: RunnableEvalSuiteName
    title: str
    description: str
    mode: Literal["fake"] = "fake"
    available: bool
    unavailable_reason: str | None = None


class EvalRunSummary(BaseModel):
    id: str
    created_at: str
    run_date: str
    suite: EvalSuiteName
    mode: Literal["fake", "live_ab"]
    trigger_source: Literal["admin_ui", "cli_import"]
    label: str | None = None
    git_commit: str | None = None
    status: Literal["passed", "failed", "error"]
    total_cases: int
    passed_cases: int
    failed_cases: int
    pass_rate: float | None = None
    duration_ms: int
    summary: dict[str, Any] = Field(default_factory=dict)


class EvalRunDetail(EvalRunSummary):
    results: list[dict[str, Any]] = Field(default_factory=list)


class EvalRunListResponse(BaseModel):
    items: list[EvalRunSummary]
    total: int


class AdminEvalSummaryResponse(BaseModel):
    range_days: int
    generated_at: str
    window_start_date: str | None = None
    window_end_date: str
    online_quality: OnlineQualitySummary
    scenario_metrics: list[EvalScenarioMetricsItem]
    tool_health: list[ToolHealthItem]
    failure_breakdown: list[FailureBreakdownItem]
    pending_actions_summary: list[PendingActionSummaryItem]
    bad_case_summary: BadCaseSummary
    daily_agent_trend: list[DailyAgentTrendPoint]
    latest_eval_runs: list[EvalRunSummary]
    available_suites: list[EvalSuiteInfo]


class TriggerEvalRunRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    suite: RunnableEvalSuiteName
    label: str | None = Field(default=None, max_length=80)


class ReplayTraceEvalResponse(BaseModel):
    """单轮 Trace 的「公开样例离线回放」结果（0 付费、隔离执行）。"""

    case_id: str
    replay_kind: Literal["public_fixture_replay"] = "public_fixture_replay"
    executed: bool
    passed: bool | None = None
    reason: str
    model_calls: int = 0
    needs_specification: bool
    preview: dict[str, Any]
    redacted_fields: list[str] = Field(default_factory=list)
