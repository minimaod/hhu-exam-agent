"""R005：当前轮次 Trace 上下文、Token 提取与脱敏过滤。"""

from __future__ import annotations

import logging
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Iterator

from app.db.runtime import StoreHandle
from app.tracing.models import TokenUsageRecord

logger = logging.getLogger(__name__)

# 严格排除私有资料正文、凭据、未授权答案与隐藏推理字段。
_FORBIDDEN_META_KEYS = frozenset(
    {
        "api_key",
        "encrypted_api_key",
        "authorization",
        "cookie",
        "password",
        "secret",
        "token",
        "raw_text",
        "material_text",
        "material_context",
        "pdf_text",
        "page_text",
        "ocr_text",
        "solution_text",
        "reference_solution_text",
        "answer_text",
        "reasoning_content",
        "thinking",
        "hidden_reasoning",
        "summary_json",
        "summary_text",
        "compressed_summary",
        # R008 B：讲义检索片段与原文页严禁写入 Trace。
        "snippet",
        "material_excerpt",
        "material_excerpts",
        "material_pages",
        "untrusted_material",
        "extracted_text",
    }
)
_SECRET_PATTERN = re.compile(r"sk-[A-Za-z0-9_-]{8,}")


def sanitize_public_meta(data: dict[str, Any] | None) -> dict[str, Any]:
    """仅保留用于定位的结构化公开字段，屏蔽凭据、私有正文与隐藏推理。"""

    if not isinstance(data, dict):
        return {}
    cleaned: dict[str, Any] = {}
    for key, value in data.items():
        key_str = str(key)
        if key_str.lower() in _FORBIDDEN_META_KEYS:
            continue
        if isinstance(value, str):
            sanitized = _SECRET_PATTERN.sub("sk-***", value)
            cleaned[key_str] = sanitized[:240]
        elif isinstance(value, (int, float, bool)) or value is None:
            cleaned[key_str] = value
        elif isinstance(value, list):
            cleaned[key_str] = [
                _SECRET_PATTERN.sub("sk-***", str(item))[:120]
                if isinstance(item, str)
                else item
                for item in value[:12]
                if isinstance(item, (str, int, float, bool)) or item is None
            ]
        elif isinstance(value, dict):
            cleaned[key_str] = {
                str(k): (
                    _SECRET_PATTERN.sub("sk-***", str(v))[:120]
                    if isinstance(v, str)
                    else v
                )
                for k, v in list(value.items())[:12]
                if str(k).lower() not in _FORBIDDEN_META_KEYS
                and (isinstance(v, (str, int, float, bool)) or v is None)
            }
    return cleaned


def _opt_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def extract_token_usage(response: Any) -> TokenUsageRecord:
    """从 LangChain 响应或流式末帧提取 token 与缓存统计。

    严格区分供应商未返回（None）与实际为零（0）。
    """

    metadata = getattr(response, "response_metadata", None) or {}
    usage = getattr(response, "usage_metadata", None)
    token_usage = metadata.get("token_usage") if isinstance(metadata, dict) else None
    model_name = None
    if isinstance(metadata, dict):
        raw_model = metadata.get("model_name") or metadata.get("model")
        if raw_model:
            model_name = str(raw_model)

    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_hit: int | None = None
    cache_miss: int | None = None

    if isinstance(usage, dict):
        input_tokens = _opt_int(usage.get("input_tokens"))
        output_tokens = _opt_int(usage.get("output_tokens"))
        input_details = usage.get("input_token_details")
        if isinstance(input_details, dict):
            cache_hit = _opt_int(input_details.get("cache_read"))
            if cache_hit is None:
                cache_hit = _opt_int(input_details.get("prompt_cache_hit_tokens"))
            cache_miss = _opt_int(input_details.get("prompt_cache_miss_tokens"))

    if isinstance(token_usage, dict):
        if input_tokens is None:
            input_tokens = _opt_int(token_usage.get("prompt_tokens"))
        if output_tokens is None:
            output_tokens = _opt_int(token_usage.get("completion_tokens"))
        if cache_hit is None:
            cache_hit = _opt_int(token_usage.get("prompt_cache_hit_tokens"))
        if cache_miss is None:
            cache_miss = _opt_int(token_usage.get("prompt_cache_miss_tokens"))
        prompt_details = token_usage.get("prompt_tokens_details")
        if cache_hit is None and isinstance(prompt_details, dict):
            cache_hit = _opt_int(prompt_details.get("cached_tokens"))

    if cache_hit is not None and cache_miss is None and input_tokens is not None:
        cache_miss = max(0, input_tokens - cache_hit)

    reported = any(
        item is not None
        for item in (input_tokens, output_tokens, cache_hit, cache_miss)
    )
    return TokenUsageRecord(
        model=model_name,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_hit_tokens=cache_hit,
        cache_miss_tokens=cache_miss,
        usage_reported=reported,
    )


class TraceRecorder:
    """绑定在单轮请求上下文上的轻量 Trace 记录器。"""

    def __init__(
        self,
        db_path: Path | StoreHandle,
        *,
        trace_id: str,
        owner_id: str,
        conversation_id: str,
        request_id: str,
        billing_source: str | None = None,
        retry_of_request_id: str | None = None,
        scenario_tag: str | None = None,
    ) -> None:
        from app.tracing.repository import TraceRepository

        self._repo = TraceRepository(db_path)
        self.trace_id = trace_id
        self.owner_id = owner_id
        self.conversation_id = conversation_id
        self.request_id = request_id
        self.billing_source = billing_source
        self.retry_of_request_id = retry_of_request_id
        self.scenario_tag = scenario_tag
        self._started_mono = time.monotonic()
        self._seq = 0
        self._model_calls = 0
        self._input_tokens: int | None = None
        self._output_tokens: int | None = None
        self._cache_hit_tokens: int | None = None
        self._cache_miss_tokens: int | None = None
        self._first_progress_ms: int | None = None
        self._first_delta_ms: int | None = None
        self._last_stage: str | None = None
        self._finished = False

    def _elapsed_ms(self) -> int:
        return max(0, int((time.monotonic() - self._started_mono) * 1000))

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def mark_progress(self, stage: str, message: str | None = None) -> None:
        elapsed = self._elapsed_ms()
        if self._first_progress_ms is None:
            self._first_progress_ms = elapsed
        self._last_stage = stage
        self._safe_append(
            event_type="stage",
            name=stage,
            status="ok",
            latency_ms=elapsed,
            public_meta={"message": message} if message else {},
        )

    def mark_first_delta(self) -> None:
        if self._first_delta_ms is None:
            self._first_delta_ms = self._elapsed_ms()

    def record_llm_call(
        self,
        action: str,
        usage: TokenUsageRecord,
        *,
        latency_ms: int | None = None,
        status: str = "ok",
        reason_code: str | None = None,
        public_meta: dict[str, Any] | None = None,
    ) -> None:
        self._model_calls += 1
        if usage.input_tokens is not None:
            self._input_tokens = (self._input_tokens or 0) + usage.input_tokens
        if usage.output_tokens is not None:
            self._output_tokens = (self._output_tokens or 0) + usage.output_tokens
        if usage.cache_hit_tokens is not None:
            self._cache_hit_tokens = (
                self._cache_hit_tokens or 0
            ) + usage.cache_hit_tokens
        if usage.cache_miss_tokens is not None:
            self._cache_miss_tokens = (
                self._cache_miss_tokens or 0
            ) + usage.cache_miss_tokens
        self._safe_append(
            event_type="llm_call",
            name=action,
            status=status,
            reason_code=reason_code,
            latency_ms=latency_ms,
            usage=usage,
            public_meta=public_meta,
        )

    def record_tool_call(
        self,
        tool_name: str,
        *,
        status: str,
        reason_code: str | None = None,
        latency_ms: int | None = None,
        public_meta: dict[str, Any] | None = None,
    ) -> None:
        self._last_stage = f"tool:{tool_name}"
        self._safe_append(
            event_type="tool_call",
            name=tool_name,
            status=status,
            reason_code=reason_code,
            latency_ms=latency_ms,
            public_meta=public_meta,
        )

    def record_pending_action(
        self,
        action_type: str,
        *,
        status: str,
        action_id: str,
        public_meta: dict[str, Any] | None = None,
    ) -> None:
        meta = {"pending_action_id": action_id, **(public_meta or {})}
        self._safe_append(
            event_type="pending_action",
            name=action_type,
            status=status,
            public_meta=meta,
        )

    def record_context_compression(
        self,
        *,
        status: str,
        phase: str | None = None,
        trigger_reason: str | None = None,
        covered_until_seq: int | None = None,
        compressed_turns: int | None = None,
        summary_version: int | None = None,
        input_chars: int | None = None,
        summary_chars: int | None = None,
        latency_ms: int | None = None,
        reason_code: str | None = None,
    ) -> None:
        """记录上下文语义压缩的轻量计数、状态、阶段与时延（绝不包含摘要或对话原文）。"""

        meta: dict[str, Any] = {}
        if phase is not None:
            meta["phase"] = phase
        if trigger_reason is not None:
            meta["trigger_reason"] = trigger_reason
        if covered_until_seq is not None:
            meta["covered_until_seq"] = covered_until_seq
        if compressed_turns is not None:
            meta["compressed_turns"] = compressed_turns
        if summary_version is not None:
            meta["summary_version"] = summary_version
        if input_chars is not None:
            meta["input_chars"] = input_chars
        if summary_chars is not None:
            meta["summary_chars"] = summary_chars
        self._safe_append(
            event_type="stage",
            name="context_compress",
            status=status,
            reason_code=reason_code,
            latency_ms=latency_ms,
            public_meta=meta,
        )

    def finish(
        self,
        *,
        status: str,
        failed_stage: str | None = None,
        error_code: str | None = None,
        scenario_tag: str | None = None,
    ) -> None:
        if self._finished:
            return
        self._finished = True
        try:
            self._repo.finish_trace(
                self.trace_id,
                status=status,
                failed_stage=failed_stage or (self._last_stage if status != "completed" else None),
                error_code=error_code,
                scenario_tag=scenario_tag or self.scenario_tag,
                model_calls=self._model_calls,
                input_tokens=self._input_tokens,
                output_tokens=self._output_tokens,
                cache_hit_tokens=self._cache_hit_tokens,
                cache_miss_tokens=self._cache_miss_tokens,
                first_progress_ms=self._first_progress_ms,
                first_delta_ms=self._first_delta_ms,
                total_ms=self._elapsed_ms(),
            )
        except Exception:
            logger.debug("保存 Trace 结束状态失败（不影响主业务）", exc_info=True)

    def _safe_append(
        self,
        *,
        event_type: str,
        name: str,
        status: str,
        reason_code: str | None = None,
        latency_ms: int | None = None,
        usage: TokenUsageRecord | None = None,
        public_meta: dict[str, Any] | None = None,
    ) -> None:
        try:
            self._repo.append_event(
                trace_id=self.trace_id,
                seq=self._next_seq(),
                event_type=event_type,
                name=name,
                status=status,
                reason_code=reason_code,
                latency_ms=latency_ms,
                usage=usage,
                public_meta=sanitize_public_meta(public_meta),
            )
        except Exception:
            logger.debug("写入 Trace 事件失败（不影响主业务）", exc_info=True)


_RECORDER: ContextVar[TraceRecorder | None] = ContextVar(
    "hhu_r005_trace_recorder", default=None
)


def current_trace_recorder() -> TraceRecorder | None:
    return _RECORDER.get()


@contextmanager
def bind_trace_recorder(recorder: TraceRecorder | None) -> Iterator[TraceRecorder | None]:
    token = _RECORDER.set(recorder)
    try:
        yield recorder
    finally:
        _RECORDER.reset(token)
