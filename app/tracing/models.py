"""R005：轻量 Trace、诊断视图与脱敏导出模型。"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class TokenUsageRecord(BaseModel):
    """单次模型调用的 token 与缓存用量。

    严格区分“供应商未返回”（None）与“实际为零”（0）。
    """

    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None
    usage_reported: bool = False


class TraceEventView(BaseModel):
    id: int
    seq: int
    event_type: Literal["stage", "llm_call", "tool_call", "pending_action"]
    name: str
    status: str
    reason_code: str | None = None
    latency_ms: int | None = None
    usage: TokenUsageRecord | None = None
    public_meta: dict[str, Any] = Field(default_factory=dict)
    created_at: str


class TurnTraceSummary(BaseModel):
    id: str
    owner_id: str
    conversation_id: str
    request_id: str
    retry_of_request_id: str | None = None
    attempt_no: int
    billing_source: Literal["platform", "personal"] | None = None
    scenario_tag: str | None = None
    status: Literal["running", "completed", "failed", "interrupted"]
    failed_stage: str | None = None
    error_code: str | None = None
    model_calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_hit_tokens: int | None = None
    cache_miss_tokens: int | None = None
    first_progress_ms: int | None = None
    first_delta_ms: int | None = None
    total_ms: int | None = None
    is_bad_case: bool = False
    bad_case_note: str | None = None
    expected_behavior: str | None = None
    started_at: str
    finished_at: str | None = None


class TurnTraceListResponse(BaseModel):
    items: list[TurnTraceSummary]
    total: int


class TurnTraceDetail(BaseModel):
    trace: TurnTraceSummary
    attempts: list[TurnTraceSummary] = Field(default_factory=list)
    events: list[TraceEventView] = Field(default_factory=list)


class ScenarioMetricsItem(BaseModel):
    scenario_tag: str
    billing_source: str
    total_turns: int
    completed_turns: int
    failed_turns: int
    avg_model_calls: float
    p50_total_ms: int | None = None
    p95_total_ms: int | None = None
    p50_first_delta_ms: int | None = None
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    total_cache_hit_tokens: int | None = None
    total_cache_miss_tokens: int | None = None
    cache_hit_rate: float | None = None


class TraceMetricsResponse(BaseModel):
    """按场景与计费来源分开统计；聊天调度与 R003 笔记审校不混算。"""

    scope: Literal["chat_scheduler"] = "chat_scheduler"
    items: list[ScenarioMetricsItem] = Field(default_factory=list)


class BadCaseUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_bad_case: bool
    note: str | None = Field(default=None, max_length=1000)
    expected_behavior: str | None = Field(default=None, max_length=1000)


class ClientMetricsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    first_progress_ms: int | None = Field(default=None, ge=0, le=600_000)
    first_delta_ms: int | None = Field(default=None, ge=0, le=600_000)


class ExportEvalResponse(BaseModel):
    case_id: str
    source: Literal["beta_anonymized"] = "beta_anonymized"
    preview: dict[str, Any]
    redacted_fields: list[str] = Field(default_factory=list)
