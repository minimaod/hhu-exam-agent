"""R008 A：长会话上下文语义压缩器与分块规划。

安全与边界约束：
- 仅消费 ``project_turn()`` 投影后的公开历史（沿用 ``disclosure_of`` 与字段白名单），
  绝不接触未授权答案、练习参考解答或私有讲义原文。
- 产出的摘要仅作为对话上下文提示，不具备任何工具授权效力，也不能替代正式作答记录。
- 调用复用当前请求冻结的 ``DeepSeekSettings`` 与 ``http_async_client``（含 QuotaTransport），
  天然纳入当前请求的计费来源、每日额度与 Trace 统计。
- 任何压缩失败、超时、JSON 校验失败或额度不足均由上层安全降级，绝不阻断主对话。
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import DeepSeekSettings
from app.conversations.history import block_history_chars
from app.conversations.repository import ContextSummaryRecord
from app.llm import build_chat_model, log_usage, map_provider_error, response_text
from app.querying.errors import QueryError
from app.quota.errors import QuotaError

COMPRESS_TRIGGER_TURNS = 10
COMPRESS_TRIGGER_CHARS = 8000
RECENT_KEEP_TURNS = 4

COMPRESS_MAX_INPUT_CHARS = 12000
COMPRESS_TURN_QUERY_LIMIT = 400
COMPRESS_TURN_ASSISTANT_LIMIT = 800
COMPRESS_TURN_STEP_LIMIT = 600
COMPRESS_MAX_TOKENS = 1400
COMPRESS_TIMEOUT_SECONDS = 25.0
SUMMARY_RENDER_CHAR_LIMIT = 1800

COMPRESSION_SYSTEM_PROMPT = (
    "你是学习对话的上下文压缩器。请把【已有早期摘要】和【新增早期对话记录】合并成一份紧凑、准确的中文 JSON 摘要。\n"
    "严格要求：\n"
    "1. 只依据给定材料提炼事实，绝不编造题目答案、考试年份、作答结果或未提及的结论。\n"
    "2. 区分「已解决的疑问」与「仍需继续的事项」：若后续轮次纠正了早期结论，必须用新结论覆盖旧结论；"
    "若某项待办已完成或某卡点已明确解决，不要继续留在 student_blockers 或 open_items 中。\n"
    "3. 优先保留对长对话衔接最关键的信息：已讨论知识点、学生卡点/易错点、明确达成的结论、尚未完成的待办、可核对来源指针。\n"
    "4. 保持高度精炼：每个列表最多 6 条，单条不超过 50 字，整份 JSON 控制在 600 字以内，避免冗长复述。\n"
    "5. 绝不写入任何未授权题目答案正文或参考解答。\n"
    "6. 仅输出合法 JSON 对象，字段必须严格为：\n"
    '{"discussed_topics": ["..."], "student_blockers": ["..."], "conclusions": ["..."], '
    '"open_items": ["..."], "source_pointers": [{"type": "turn|question|paper|material", '
    '"seq": 1, "request_id": "req-1", "id": null, "label": "..."}]}'
)


def _clip(text: Any, limit: int) -> str:
    raw = " ".join(str(text or "").split())
    if len(raw) <= limit:
        return raw
    return raw[: max(1, limit - 1)] + "…"


def _dedup_clipped(items: Any, *, max_items: int, max_chars: int) -> list[str]:
    if not isinstance(items, list):
        return []
    result: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = _clip(item, max_chars)
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
        if len(result) >= max_items:
            break
    return result


class SummarySourcePointer(BaseModel):
    model_config = ConfigDict(extra="ignore")

    type: Literal["turn", "question", "paper", "material"] = "turn"
    seq: int | None = None
    request_id: str | None = None
    id: str | None = None
    label: str = ""

    @field_validator("type", mode="before")
    @classmethod
    def _clean_type(cls, value: Any) -> str:
        raw = str(value or "").strip().lower()
        return raw if raw in {"turn", "question", "paper", "material"} else "turn"

    @field_validator("seq", mode="before")
    @classmethod
    def _clean_seq(cls, value: Any) -> int | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @field_validator("request_id", "id", mode="before")
    @classmethod
    def _clean_opt_id(cls, value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text[:80] if text else None

    @field_validator("label", mode="before")
    @classmethod
    def _clean_label(cls, value: Any) -> str:
        return _clip(value, 80)


class ContextSummaryPayload(BaseModel):
    """结构化语义压缩摘要。"""

    model_config = ConfigDict(extra="ignore")

    discussed_topics: list[str] = Field(default_factory=list)
    student_blockers: list[str] = Field(default_factory=list)
    conclusions: list[str] = Field(default_factory=list)
    open_items: list[str] = Field(default_factory=list)
    source_pointers: list[SummarySourcePointer] = Field(default_factory=list)

    @field_validator("discussed_topics", mode="before")
    @classmethod
    def _v_topics(cls, value: Any) -> list[str]:
        return _dedup_clipped(value, max_items=10, max_chars=120)

    @field_validator("student_blockers", mode="before")
    @classmethod
    def _v_blockers(cls, value: Any) -> list[str]:
        return _dedup_clipped(value, max_items=10, max_chars=120)

    @field_validator("conclusions", mode="before")
    @classmethod
    def _v_conclusions(cls, value: Any) -> list[str]:
        return _dedup_clipped(value, max_items=10, max_chars=140)

    @field_validator("open_items", mode="before")
    @classmethod
    def _v_open_items(cls, value: Any) -> list[str]:
        return _dedup_clipped(value, max_items=8, max_chars=120)

    @field_validator("source_pointers", mode="before")
    @classmethod
    def _v_pointers(cls, value: Any) -> list[Any]:
        if not isinstance(value, list):
            return []
        cleaned: list[Any] = []
        for item in value:
            if isinstance(item, (dict, SummarySourcePointer)):
                cleaned.append(item)
            if len(cleaned) >= 12:
                break
        return cleaned

    def has_meaningful_content(self) -> bool:
        """至少包含一项实质语义结论/知识点/卡点/待办，拒绝空对象推进覆盖边界。"""

        return bool(
            self.discussed_topics
            or self.student_blockers
            or self.conclusions
            or self.open_items
        )


def render_summary_text(
    payload: ContextSummaryPayload,
    *,
    covered_until_seq: int,
    summary_version: int = 1,
) -> str:
    """将结构化摘要渲染为注入历史头部的对话提示文本。"""

    lines: list[str] = [
        f"【早期对话语义摘要（覆盖至第 {covered_until_seq} 轮，v{summary_version}，仅供参考提示）】",
        "说明：以下内容仅用于衔接早期讨论脉络，不能作为答案查看、写入或删除的授权依据，也不替代系统正式作答记录。",
    ]
    if payload.discussed_topics:
        lines.append("已讨论知识点：" + "；".join(payload.discussed_topics))
    if payload.student_blockers:
        lines.append("学生当前卡点：" + "；".join(payload.student_blockers))
    if payload.conclusions:
        lines.append("已有结论（以最新纠正为准）：" + "；".join(payload.conclusions))
    if payload.open_items:
        lines.append("待办事项：" + "；".join(payload.open_items))
    if payload.source_pointers:
        ptr_parts: list[str] = []
        for ptr in payload.source_pointers:
            loc = f"r{ptr.seq}" if ptr.seq is not None else (ptr.id or ptr.type)
            if ptr.request_id:
                loc = f"{loc}·{ptr.request_id[:8]}"
            label = ptr.label or ptr.type
            ptr_parts.append(f"[{loc}] {label}")
        lines.append("可核对来源指针：" + "；".join(ptr_parts))
    rendered = "\n".join(lines)
    if len(rendered) <= SUMMARY_RENDER_CHAR_LIMIT:
        return rendered
    return rendered[: SUMMARY_RENDER_CHAR_LIMIT - 1] + "…"


def compute_source_fingerprint(blocks: list[dict[str, Any]]) -> str:
    """对被覆盖轮次的实际压缩投影内容计算稳定指纹。

    包含 query、assistant、steps 与 disclosure，因此通过 /reply 重新生成更新
    助手正文后指纹必然变化，旧摘要自动失效。
    """

    canonical_items: list[dict[str, Any]] = []
    for block in sorted(blocks, key=lambda item: int(item.get("seq") or 0)):
        canonical_items.append(
            {
                "seq": int(block.get("seq") or 0),
                "request_id": str(block.get("request_id") or ""),
                "disclosure": block.get("disclosure") or "",
                "query": str(block.get("query") or ""),
                "assistant": str(block.get("assistant") or ""),
                "steps": [
                    {
                        "tool": str(step.get("tool") or step.get("action") or ""),
                        "arguments": step.get("arguments") or {},
                        "payload": step.get("payload") or {},
                    }
                    for step in (block.get("steps") or [])[:4]
                ],
            }
        )
    raw = json.dumps(
        canonical_items, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def block_projected_chars(block: dict[str, Any]) -> int:
    """复用历史构建的规范化块字符度量，确保压缩水位与历史预算一致。"""

    return block_history_chars(block)


def _format_header(previous_summary_json: str | None) -> str:
    sections: list[str] = []
    if previous_summary_json:
        sections.append(
            "【已有早期摘要 JSON】：\n" + _clip(previous_summary_json, 2200)
        )
    else:
        sections.append("【已有早期摘要 JSON】：无（首次压缩）")
    return "\n\n".join(sections) + "\n\n【新增早期对话记录】：\n"


def _format_single_block(block: dict[str, Any]) -> str:
    seq = block.get("seq")
    req = str(block.get("request_id") or "")[:8]
    entry_parts = [
        f"[r{seq}·{req}] 学生：{_clip(block.get('query'), COMPRESS_TURN_QUERY_LIMIT)}",
    ]
    if block.get("assistant"):
        entry_parts.append(
            f"助手：{_clip(block.get('assistant'), COMPRESS_TURN_ASSISTANT_LIMIT)}"
        )
    steps = block.get("steps") or []
    if steps:
        step_notes: list[str] = []
        for step in steps[:4]:
            tool = str(step.get("tool") or step.get("action") or "")
            payload = step.get("payload") or {}
            status = str(payload.get("status") or "")
            msg = _clip(payload.get("message"), 120)
            step_notes.append(f"{tool}({status}): {msg}")
        entry_parts.append(
            "工具：" + _clip(" | ".join(step_notes), COMPRESS_TURN_STEP_LIMIT)
        )
    return "\n".join(entry_parts)


def select_blocks_for_budget(
    previous_summary_json: str | None,
    blocks: list[dict[str, Any]],
    *,
    max_chars: int = COMPRESS_MAX_INPUT_CHARS,
) -> tuple[list[dict[str, Any]], str]:
    """按输入字符预算选定完整轮次，确保覆盖范围绝不超过实际送入模型的轮次。"""

    header = _format_header(previous_summary_json)
    budget = max(800, max_chars - len(header))
    sep = "\n---\n"

    selected: list[dict[str, Any]] = []
    formatted_entries: list[str] = []
    used = 0

    for block in blocks:
        entry = _format_single_block(block)
        added = len(entry) + (len(sep) if formatted_entries else 0)
        if not formatted_entries:
            if len(entry) > budget:
                entry = entry[: max(1, budget - 1)] + "…"
            selected.append(block)
            formatted_entries.append(entry)
            used = len(entry)
            if used >= budget:
                break
            continue
        if used + added > budget:
            break
        selected.append(block)
        formatted_entries.append(entry)
        used += added

    return selected, header + sep.join(formatted_entries)


@dataclass(frozen=True)
class CompressionPlan:
    valid_summary: ContextSummaryRecord | None
    stale_summary: ContextSummaryRecord | None
    should_compress: bool
    trigger_reason: str | None
    blocks_to_compress: list[dict[str, Any]]
    covered_blocks_total: list[dict[str, Any]]
    uncovered_blocks: list[dict[str, Any]]
    uncovered_chars: int


def plan_compression(
    projected_blocks: list[dict[str, Any]],
    existing: ContextSummaryRecord | None,
    *,
    trigger_turns: int = COMPRESS_TRIGGER_TURNS,
    trigger_chars: int = COMPRESS_TRIGGER_CHARS,
    recent_keep_turns: int = RECENT_KEEP_TURNS,
    max_input_chars: int = COMPRESS_MAX_INPUT_CHARS,
) -> CompressionPlan:
    """核对已有摘要有效性，并按预算选定实际待压缩的完整轮次。"""

    ordered = sorted(projected_blocks, key=lambda item: int(item.get("seq") or 0))
    valid_summary: ContextSummaryRecord | None = None
    stale_summary: ContextSummaryRecord | None = None

    if existing is not None:
        covered_prefix = [
            block
            for block in ordered
            if int(block.get("seq") or 0) <= existing.covered_until_seq
        ]
        if (
            covered_prefix
            and int(covered_prefix[-1].get("seq") or 0) == existing.covered_until_seq
            and str(covered_prefix[-1].get("request_id") or "")
            == existing.covered_until_request_id
            and compute_source_fingerprint(covered_prefix) == existing.source_fingerprint
        ):
            valid_summary = existing
        else:
            stale_summary = existing

    covered_seq = valid_summary.covered_until_seq if valid_summary is not None else 0
    uncovered = [
        block for block in ordered if int(block.get("seq") or 0) > covered_seq
    ]
    uncovered_chars = sum(block_projected_chars(block) for block in uncovered)

    turns_hit = len(uncovered) >= trigger_turns
    chars_hit = uncovered_chars >= trigger_chars
    can_split = len(uncovered) > recent_keep_turns

    if (turns_hit or chars_hit) and can_split:
        reason = (
            "turns+chars"
            if (turns_hit and chars_hit)
            else ("turns" if turns_hit else "chars")
        )
        candidate = uncovered[:-recent_keep_turns]
        prev_json = valid_summary.summary_json if valid_summary is not None else None
        selected, _ = select_blocks_for_budget(
            prev_json, candidate, max_chars=max_input_chars
        )
        if selected:
            new_covered_seq = int(selected[-1]["seq"])
            covered_total = [
                block
                for block in ordered
                if int(block.get("seq") or 0) <= new_covered_seq
            ]
            return CompressionPlan(
                valid_summary=valid_summary,
                stale_summary=stale_summary,
                should_compress=True,
                trigger_reason=reason,
                blocks_to_compress=selected,
                covered_blocks_total=covered_total,
                uncovered_blocks=uncovered,
                uncovered_chars=uncovered_chars,
            )

    return CompressionPlan(
        valid_summary=valid_summary,
        stale_summary=stale_summary,
        should_compress=False,
        trigger_reason=None,
        blocks_to_compress=[],
        covered_blocks_total=[],
        uncovered_blocks=uncovered,
        uncovered_chars=uncovered_chars,
    )


def format_compression_input(
    previous_summary_json: str | None,
    blocks: list[dict[str, Any]],
    *,
    max_chars: int = COMPRESS_MAX_INPUT_CHARS,
) -> str:
    """将已有摘要与已按预算选定的待压缩公开历史块格式化为受限输入文本。"""

    _, formatted = select_blocks_for_budget(
        previous_summary_json, blocks, max_chars=max_chars
    )
    return formatted


_SUCCESS_STEP_STATUSES = frozenset({"ok", "success"})


def _extract_verified_object_turns(
    blocks: list[dict[str, Any]],
    *,
    covered_until_seq: int,
) -> dict[tuple[str, str], set[int]]:
    """仅从成功工具的明确核验结果提取对象 ID，并绑定到实际返回该对象的轮次 seq。

    绝不读取模型入参 arguments，也不接受失败/待澄清步骤的 details。
    """

    verified: dict[tuple[str, str], set[int]] = {}

    def _add(obj_type: str, raw_id: Any, seq: int) -> None:
        if not isinstance(raw_id, str):
            return
        cleaned = raw_id.strip()
        if cleaned:
            verified.setdefault((obj_type, cleaned), set()).add(seq)

    for block in blocks:
        seq = int(block.get("seq") or 0)
        if seq <= 0 or seq > covered_until_seq:
            continue
        for step in block.get("steps") or []:
            if not isinstance(step, dict):
                continue
            payload = step.get("payload")
            if not isinstance(payload, dict):
                continue
            status = str(payload.get("status") or "").strip().lower()
            if status not in _SUCCESS_STEP_STATUSES:
                continue
            details = payload.get("details")
            if not isinstance(details, dict):
                continue

            # 1. question：直返 question_id、question.question_id、questions/shown 列表
            _add("question", details.get("question_id"), seq)
            q_obj = details.get("question")
            if isinstance(q_obj, dict):
                _add("question", q_obj.get("question_id"), seq)
            for list_key in ("questions", "shown"):
                for item in details.get(list_key) or []:
                    if not isinstance(item, dict):
                        continue
                    _add("question", item.get("question_id"), seq)
                    src = item.get("source")
                    if isinstance(src, dict):
                        _add("paper", src.get("paper_id"), seq)

            # 2. paper：直返 paper_id、source.paper_id、query_papers.papers[*]
            _add("paper", details.get("paper_id"), seq)
            top_src = details.get("source")
            if isinstance(top_src, dict):
                _add("paper", top_src.get("paper_id"), seq)
            for p_item in details.get("papers") or []:
                if isinstance(p_item, dict):
                    _add("paper", p_item.get("paper_id") or p_item.get("id"), seq)

            # 3. material：仅当成功工具结果明确返回 material_id
            _add("material", details.get("material_id"), seq)
    return verified


def sanitize_source_pointers(
    raw_pointers: list[SummarySourcePointer],
    *,
    valid_blocks: list[dict[str, Any]],
    covered_until_seq: int,
) -> list[SummarySourcePointer]:
    """严格依据真实覆盖轮次与成功工具结果校验来源指针，剔除失败入参、不存在轮次与跨轮错绑。"""

    turns_by_seq: dict[int, str] = {
        int(block["seq"]): str(block["request_id"])
        for block in valid_blocks
        if int(block.get("seq") or 0) <= covered_until_seq
    }
    verified_obj_turns = _extract_verified_object_turns(
        valid_blocks, covered_until_seq=covered_until_seq
    )

    cleaned: list[SummarySourcePointer] = []
    seen_keys: set[tuple[Any, ...]] = set()
    for ptr in raw_pointers:
        if ptr.type == "turn":
            if ptr.seq is None or ptr.seq not in turns_by_seq:
                continue
            real_req = turns_by_seq[ptr.seq]
            if ptr.request_id and not real_req.startswith(ptr.request_id) and ptr.request_id != real_req:
                continue
            key = ("turn", ptr.seq)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            cleaned.append(
                ptr.model_copy(
                    update={"request_id": real_req, "id": None}
                )
            )
        else:
            if not ptr.id:
                continue
            allowed_seqs = verified_obj_turns.get((ptr.type, ptr.id))
            if not allowed_seqs:
                continue
            if ptr.seq is not None:
                if ptr.seq not in allowed_seqs or ptr.seq not in turns_by_seq:
                    continue
                target_seq = ptr.seq
                real_req = turns_by_seq[target_seq]
                if ptr.request_id and not real_req.startswith(ptr.request_id) and ptr.request_id != real_req:
                    continue
            else:
                valid_allowed = sorted(
                    (s for s in allowed_seqs if s in turns_by_seq), reverse=True
                )
                if not valid_allowed:
                    continue
                if ptr.request_id:
                    matched = [
                        s
                        for s in valid_allowed
                        if turns_by_seq[s].startswith(ptr.request_id)
                        or ptr.request_id == turns_by_seq[s]
                    ]
                    if not matched:
                        continue
                    target_seq = matched[0]
                else:
                    target_seq = valid_allowed[0]
                real_req = turns_by_seq[target_seq]
            key = (ptr.type, ptr.id, target_seq)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            cleaned.append(
                ptr.model_copy(update={"seq": target_seq, "request_id": real_req})
            )
        if len(cleaned) >= 12:
            break

    if not cleaned and valid_blocks:
        ordered = sorted(
            [b for b in valid_blocks if int(b.get("seq") or 0) <= covered_until_seq],
            key=lambda item: int(item.get("seq") or 0),
        )
        if ordered:
            first_b, last_b = ordered[0], ordered[-1]
            cleaned.append(
                SummarySourcePointer(
                    type="turn",
                    seq=int(first_b["seq"]),
                    request_id=str(first_b["request_id"]),
                    label="压缩区间起始轮次",
                )
            )
            if int(last_b["seq"]) != int(first_b["seq"]):
                cleaned.append(
                    SummarySourcePointer(
                        type="turn",
                        seq=int(last_b["seq"]),
                        request_id=str(last_b["request_id"]),
                        label="压缩区间结束轮次",
                    )
                )
    return cleaned


class ContextCompressor:
    """调用 DeepSeek JSON 模式生成结构化会话语义摘要。"""

    def __init__(
        self,
        settings: DeepSeekSettings | None = None,
        *,
        model: Any | None = None,
        http_async_client: Any | None = None,
    ) -> None:
        self._settings = settings
        self._model = model
        self._http_async_client = http_async_client

    async def compress(
        self,
        *,
        previous_summary_json: str | None,
        blocks: list[dict[str, Any]],
        covered_until_seq: int,
        next_version: int,
        covered_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[ContextSummaryPayload, str, int]:
        """执行压缩，返回 (payload, rendered_text, input_chars)。"""

        user_input = format_compression_input(previous_summary_json, blocks)
        messages = [
            {"role": "system", "content": COMPRESSION_SYSTEM_PROMPT},
            {"role": "user", "content": user_input},
        ]
        model = self._model
        if model is None:
            if self._settings is None:
                raise QueryError("MODEL_UNAVAILABLE", "上下文压缩器尚未配置模型。")
            model = build_chat_model(
                self._settings,
                max_tokens=COMPRESS_MAX_TOKENS,
                timeout=COMPRESS_TIMEOUT_SECONDS,
                json_mode=True,
                http_async_client=self._http_async_client,
            )

        started_mono = time.monotonic()
        try:
            response = await model.ainvoke(messages)
        except (QuotaError, QueryError):
            raise
        except Exception as exc:
            if isinstance(exc.__cause__, QuotaError):
                raise exc.__cause__
            mapped = map_provider_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise QueryError("MODEL_UNAVAILABLE", "上下文压缩调用失败。") from exc

        latency_ms = int((time.monotonic() - started_mono) * 1000)
        log_usage("context_compress", response, latency_ms=latency_ms)

        raw_text = response_text(response)
        try:
            parsed = json.loads(raw_text)
            if not isinstance(parsed, dict):
                raise ValueError("摘要输出不是 JSON 对象")
            payload = ContextSummaryPayload.model_validate(parsed)
        except Exception as exc:
            raise QueryError("MODEL_RESPONSE_INVALID", "语义摘要格式不符合约定。") from exc

        if not payload.has_meaningful_content():
            raise QueryError("MODEL_RESPONSE_INVALID", "语义摘要内容为空，沿用现有有效摘要。")

        # 严格校验来源指针，剔除指向不存在轮次或虚构对象的引用。
        valid_pool = covered_blocks if covered_blocks is not None else blocks
        verified_pointers = sanitize_source_pointers(
            payload.source_pointers,
            valid_blocks=valid_pool,
            covered_until_seq=covered_until_seq,
        )
        payload = payload.model_copy(update={"source_pointers": verified_pointers})

        rendered = render_summary_text(
            payload,
            covered_until_seq=covered_until_seq,
            summary_version=next_version,
        )
        return payload, rendered, len(user_input)
