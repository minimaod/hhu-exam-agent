"""F010 B：跨轮消息历史的只读投影。

安全边界（本模块的核心）：
- **只从已持久化字段派生**，不读模型、不写库；刷新、重启、回放都得到同一份历史。
- **不跨轮复用可能含解答的正文**。真题讲解/答案、练习提交后的参考答案，
  以及无法判断授权范围的旧练习轮次，一律替换成可核对的结构化摘要；
  其余轮次保留正文（截断）。
- **工具参数与结果逐字段白名单化**：答案正文、学生私有作答、临时 URL
  不会进入历史。
- **配对不变量**：每条 ``tool`` 消息前必须有携带同一 ``tool_call_id`` 的
  ``assistant(tool_calls)``；不满足就整对丢弃。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Any, Iterable

from app.conversations.models import Turn

HISTORY_MAX_CHARS = 6000
HISTORY_MAX_MESSAGES = 24
HISTORY_TARGET_TURNS = 4
HISTORY_MAX_TURNS = 8
HISTORY_MAX_SUMMARIES = 8
ASSISTANT_CHAR_LIMIT = 600
TOOL_RESULT_CHAR_LIMIT = 1200
ARG_CHAR_LIMIT = 120
SUMMARY_CHAR_LIMIT = 120
MAX_STEPS_PER_TURN = 6
MAX_TOOL_PAIRS_PER_BLOCK = 3
# 单轮规范化后的最大消息条数：1 user + 最多 3 对 (assistant tool_calls + tool) + 1 assistant
MAX_MESSAGES_PER_BLOCK = 2 + MAX_TOOL_PAIRS_PER_BLOCK * 2

# 可跨轮复用的参数：只登记与“找什么”有关的事实，不登记学生作答、备注原文。
HISTORY_ARG_FIELDS: dict[str, set[str]] = {
    "introduce": {"course"},
    "query_papers": {
        "course", "exam_type", "academic_year", "term", "variant", "paper_id",
        "all_exam_types",
    },
    "search_questions": {
        "course",
        "exam_type",
        "question_type",
        "number_label",
        "paper_id",
        "offset",
        "limit",
        "continue_from_previous",
        "query",
        "scope",
        "exclude_question_id",
        "exclude_previous",
        "defer_answer",
    },
    "list_paper_questions": {
        "course", "paper_id", "question_type", "offset",
        "continue_from_previous", "limit",
    },
    "select_question": {
        "ref", "index", "number_label", "question_type", "paper_id",
    },
    "explain_problem": {"mode", "course", "scope", "ref", "target"},
    "followup_problem": {"target", "ref"},
    "generate_exercise": {"from_question", "ref"},
    "evaluate_exercise": set(),
    "reveal_solution": {"ref"},
    "view_question_answer": {"ref"},
    "record_mistake": set(),
    "record_feedback": {"understood"},
    "clarify_or_reply": {"question", "options"},
    "review_memory": {"course", "days", "limit"},
    "correct_memory": {"entry_id", "course", "knowledge_point"},
    "delete_memory": {"entry_id"},
    "view_workspace": set(),
    "view_question_detail": {"ref"},
    "list_shown_questions": {"question_type", "offset", "limit"},
    "view_learning_summary": {"course", "days", "limit"},
    # R008 B：不保留 search_material_pages.query，防止入参抄录讲义正文漏入历史与压缩。
    "search_material_pages": {"material_id", "start_page", "end_page", "limit"},
    "read_material_pages": {"material_id", "page_numbers"},
    "get_course_exam_profile": {"course", "exam_type"},
    "propose_study_plan": {"course", "target_date", "days_until_exam", "daily_minutes", "exam_type", "mode", "reason"},
    "start_verification_question": {"plan_id", "item_id", "reason"},
}

# 工具结果的白名单：四个只读工具由处理器深度投影后整体放行；
# 其余动作只保留与“做了什么”有关的公开事实。
HISTORY_DETAIL_FIELDS: dict[str, set[str]] = {
    "query_papers": {"total", "course", "exam_type", "papers"},
    "search_questions": {
        "count",
        "total",
        "offset",
        "returned",
        "next_offset",
        "has_more",
        "paper_id",
        "paper_title",
        "question_type",
        "number_label",
        "selected",
        # F010 C：跨轮只保留公开题面的压缩投影。
        "questions",
    },
    "list_paper_questions": {
        "count",
        "total",
        "offset",
        "returned",
        "next_offset",
        "has_more",
        "paper_id",
        "paper_title",
        "question_type",
        "questions",
    },
    "select_question": {
        "question_id",
        "number_label",
        "question_type",
        "paper_id",
        "paper_title",
        "ref",
        "question",
    },
    "explain_problem": {"question_id", "number_label", "mode", "problem_id"},
    "followup_problem": {"followup_target", "problem_id"},
    "generate_exercise": {"exercise_id", "question_type", "knowledge_point"},
    "evaluate_exercise": {"needs_supplement", "independence", "verdict"},
    "reveal_solution": {"exercise_id"},
    "view_question_answer": {"question_id", "number_label"},
    "record_mistake": {"record_id"},
    "record_feedback": {"problem_id"},
    "clarify_or_reply": set(),
    "review_memory": {
        "status",
        "memory_course",
        "memory_counts",
        "memory_suggestions",
        "memory_pending",
    },
    "correct_memory": {"memory_entry_id"},
    "delete_memory": {"memory_entry_id", "memory_removed"},
    "view_workspace": {"workspace", "count"},
    "view_question_detail": {
        "ref",
        "question_id",
        "build_id",
        "content_sha256",
        "question_type",
        "number_label",
        "statement",
        "options",
        "code_lines",
        "blank_marks",
        "formulas",
        "pages",
        "knowledge_points",
        "source",
        "answer",
        "selected",
        "from_snapshot",
        "error_code",
    },
    "list_shown_questions": {"total", "offset", "returned", "has_more", "shown"},
    "view_learning_summary": {
        "status",
        "memory_course",
        "memory_range",
        "memory_counts",
        "memory_groups",
        "memory_suggestions",
        "memory_pending",
        "memory_entries",
    },
    # R008 B：仅保留可核对的资料定位与覆盖状态，绝不留存讲义原文片段。
    "search_material_pages": {
        "material_id",
        "material_title",
        "search_status",
        "hit_pages",
        "hit_count",
        "coverage",
    },
    "read_material_pages": {
        "material_id",
        "material_title",
        "read_pages",
        "missing_pages",
        "truncated",
    },
    "get_course_exam_profile": {
        "course",
        "exam_type",
        "bank_status",
        "build_id",
        "paper_count",
        "question_count",
        "known_years",
        "missing_year_paper_count",
        "question_type_distribution",
        "verified_kp_coverage_ratio",
        "low_kp_coverage",
        "knowledge_points",
    },
    "propose_study_plan": {
        "course",
        "exam_type",
        "pending_action_id",
        "target_date",
        "days_remaining",
        "daily_minutes",
        "scheduled_minutes",
        "total_budget_minutes",
        "basis_summary",
    },
    "start_verification_question": {
        "plan_id",
        "item_id",
        "source_kind",
        "source_label",
        "status",
    },
}

_DISCLOSURE_ACTIONS = {
    "view_question_answer",
    "reveal_solution",
    "explain_problem",
    "followup_problem",
    "evaluate_exercise",
}
_MATERIAL_READ_ACTIONS = {
    "search_material_pages",
    "read_material_pages",
}
_EXERCISE_KINDS = {"exercise", "exercise_answer", "reveal_solution"}
_TUTORING_ANSWER_KINDS = {"explanation", "followup_answer"}


def disclosure_of(turn: Turn) -> str | None:
    """判断这一轮是否展示过可能含解答或私有讲义正文的内容。

    返回 ``"answer"``（真题讲解/答案）、``"exercise"``（练习解答已开放）、
    ``"material"``（本轮读取过私有讲义正文，防模型复述正文进入历史/压缩）、
    ``"unknown"``（旧练习轮次，授权范围无法核对）或 ``None``（可复用正文）。
    """

    exercise = turn.exercise
    if exercise is not None:
        status = str(getattr(exercise, "status", "pending_answer"))
        if (
            status in ("submitted", "revealed")
            or getattr(exercise, "revealed_solution_at", None)
            or getattr(exercise, "reference_solution_text", None)
            or getattr(exercise, "answered_after_revealed", False)
        ):
            return "exercise"
    if turn.evaluation is not None:
        return "exercise"
    actions = {
        item.action for item in turn.composite_results if item.status == "success"
    }
    if actions & {"evaluate_exercise", "reveal_solution"}:
        return "exercise"
    if actions & _DISCLOSURE_ACTIONS:
        return "answer"
    if actions & _MATERIAL_READ_ACTIONS or any(
        getattr(cit, "source_type", None) == "material_page"
        for cit in (getattr(turn, "rag_citations", None) or [])
    ):
        return "material"
    tutoring = turn.tutoring
    if tutoring is not None and getattr(tutoring, "kind", None) in _TUTORING_ANSWER_KINDS:
        return "answer"
    if (
        turn.kind in _EXERCISE_KINDS
        and exercise is None
        and turn.evaluation is None
    ):
        # 旧记录只有 kind，没有解答状态：无法核对授权范围，按最保守的方式处理。
        return "unknown"
    return None


_FREE_TEXT_ARG_KEYS = frozenset(
    {
        "query",
        "question",
        "focus",
        "note",
        "reason",
        "user_feedback",
        "student_answer",
        "topic",
        "options",
    }
)


def project_turn(turn: Turn, transcript: dict[str, Any] | None) -> dict[str, Any] | None:
    """把一轮投影成历史块；没有可复用内容的轮次返回 ``None``。"""

    kind = disclosure_of(turn)
    steps = _project_steps(transcript, strip_free_text=(kind == "material"))
    assistant = _assistant_text(turn, kind, steps)
    if not assistant and not steps and not turn.query:
        return None
    return {
        "request_id": turn.request_id,
        "seq": turn.seq,
        "query": (turn.query or "").strip(),
        "assistant": assistant,
        "disclosure": kind,
        "steps": steps,
    }


@dataclass(frozen=True)
class HistoryProjection:
    """R008 A：带覆盖边界的跨轮历史投影，供调度器去重近轮摘要。"""

    messages: list[dict[str, Any]]
    covered_request_ids: frozenset[str]
    covered_seqs: frozenset[int]
    used_summary: bool = False


def project_completed_turns(
    turns: Iterable[Turn],
    transcripts: dict[str, dict[str, Any]],
    *,
    current_request_id: str,
) -> list[dict[str, Any]]:
    """按 seq 升序投影全部已完成的历史轮次（排除当前轮次）。"""

    projected: list[dict[str, Any]] = []
    for turn in sorted(turns, key=lambda item: item.seq):
        if turn.status != "completed" or turn.request_id == current_request_id:
            continue
        block = project_turn(turn, transcripts.get(turn.request_id))
        if block is not None:
            projected.append(block)
    return projected


def build_history_with_coverage(
    turns: Iterable[Turn],
    transcripts: dict[str, dict[str, Any]],
    *,
    current_request_id: str,
    max_chars: int = HISTORY_MAX_CHARS,
    max_messages: int = HISTORY_MAX_MESSAGES,
    max_detail_turns: int = HISTORY_MAX_TURNS,
    summary_text: str | None = None,
    summary_covered_until_seq: int = 0,
    projected: list[dict[str, Any]] | None = None,
) -> HistoryProjection:
    """组装决策模型看到的消息序列，并按裁剪后实际保留内容计算覆盖轮次集合。"""

    all_projected = (
        list(projected)
        if projected is not None
        else project_completed_turns(
            turns, transcripts, current_request_id=current_request_id
        )
    )
    if not all_projected:
        return HistoryProjection(
            messages=[],
            covered_request_ids=frozenset(),
            covered_seqs=frozenset(),
            used_summary=False,
        )

    use_summary = bool((summary_text or "").strip() and summary_covered_until_seq > 0)
    if use_summary:
        summary_blocks = [
            b for b in all_projected if int(b["seq"]) <= summary_covered_until_seq
        ]
        active_projected = [
            b for b in all_projected if int(b["seq"]) > summary_covered_until_seq
        ]
    else:
        summary_blocks = []
        active_projected = all_projected

    # 若有语义摘要，为头部摘要消息预留 1 条消息额度。
    detail_msg_budget = max(2, max_messages - (1 if use_summary else 0))
    detail_limit = max(1, int(max_detail_turns))
    recent = active_projected[-detail_limit:]
    blocks: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
    total = 0
    for block in reversed(recent):
        # 统一对每一轮应用相同的单轮规范化预算，避免同一轮在成为次新轮时投影改变导致前缀失效。
        block_msgs = normalize_block_messages(block)
        if not block_msgs:
            continue
        if blocks and total + len(block_msgs) > detail_msg_budget:
            break
        blocks.append((block, block_msgs))
        total += len(block_msgs)
    blocks.reverse()

    kept_blocks = [b for b, _ in blocks]
    kept_count = len(kept_blocks)
    older_uncovered = active_projected[: max(0, len(active_projected) - kept_count)]

    messages: list[dict[str, Any]] = []
    owners: list[tuple[str, int] | None] = []
    if use_summary:
        messages.append({"role": "user", "content": str(summary_text).strip()})
        owners.append(("__summary__", 0))
    if older_uncovered:
        older_msgs = _summaries(older_uncovered)
        messages.extend(older_msgs)
        owners.extend([None] * len(older_msgs))
    for block, block_msgs in blocks:
        owner_tag = (str(block["request_id"]), int(block["seq"]))
        messages.extend(block_msgs)
        owners.extend([owner_tag] * len(block_msgs))

    trimmed, trimmed_owners = _trim_with_owners(
        messages,
        owners,
        max_chars=max_chars,
        max_messages=max_messages,
        preserve_first=use_summary,
    )

    # 严格依据裁剪后实际保留的消息计算覆盖集合：
    # 1. 仅当语义摘要消息在裁剪后仍保留时，才计入 summary_blocks；
    # 2. 对详细轮次，仅当该轮的 user 消息仍在最终消息列表中（未被裁掉）才计入覆盖。
    summary_kept = ("__summary__", 0) in trimmed_owners
    retained_ids: set[str] = set()
    retained_seqs: set[int] = set()
    if summary_kept:
        for b in summary_blocks:
            retained_ids.add(str(b["request_id"]))
            retained_seqs.add(int(b["seq"]))
    for msg, owner in zip(trimmed, trimmed_owners):
        if owner is None or owner[0] == "__summary__":
            continue
        if msg.get("role") == "user":
            retained_ids.add(owner[0])
            retained_seqs.add(owner[1])

    return HistoryProjection(
        messages=trimmed,
        covered_request_ids=frozenset(retained_ids),
        covered_seqs=frozenset(retained_seqs),
        used_summary=summary_kept,
    )


def build_history(
    turns: Iterable[Turn],
    transcripts: dict[str, dict[str, Any]],
    *,
    current_request_id: str,
    max_chars: int = HISTORY_MAX_CHARS,
    max_messages: int = HISTORY_MAX_MESSAGES,
) -> list[dict[str, Any]]:
    """组装决策模型看到的消息序列；只做读时投影，不产生任何写入。"""

    return build_history_with_coverage(
        turns,
        transcripts,
        current_request_id=current_request_id,
        max_chars=max_chars,
        max_messages=max_messages,
    ).messages


def history_stats(messages: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "messages": len(messages),
        "chars": sum(len(str(item.get("content") or "")) for item in messages),
        "tool_calls": sum(len(item.get("tool_calls") or []) for item in messages),
    }


# ----------------------------------------------------------------------
# 内部：步骤投影
# ----------------------------------------------------------------------
def _project_steps(
    transcript: dict[str, Any] | None, *, strip_free_text: bool = False
) -> list[dict[str, Any]]:
    if not isinstance(transcript, dict):
        return []
    raw_steps = transcript.get("steps")
    if not isinstance(raw_steps, list):
        return []
    steps: list[dict[str, Any]] = []
    for index, step in enumerate(raw_steps[-MAX_STEPS_PER_TURN:]):
        if not isinstance(step, dict):
            continue
        plan = step.get("plan") if isinstance(step.get("plan"), dict) else {}
        action = str(plan.get("action") or step.get("action") or "")
        if not action:
            continue
        outcome = step.get("outcome") if isinstance(step.get("outcome"), dict) else {}
        raw_details = outcome.get("details") if isinstance(outcome.get("details"), dict) else {}
        details = _project_details(action, raw_details)
        args = _project_arguments(action, plan.get("parameters"))
        if strip_free_text:
            args = {k: v for k, v in args.items() if k not in _FREE_TEXT_ARG_KEYS}
        status_text = _status_text(outcome.get("status"))
        message = (
            f"{action}:{status_text}"
            if strip_free_text
            else _clip(outcome.get("message"), 200)
        )
        payload = {
            "status": status_text,
            "message": message,
            "details": details,
            "error_code": outcome.get("error_code") or raw_details.get("error_code"),
            "retryable": bool(outcome.get("retryable") or raw_details.get("retryable")),
            "needs_user": bool(outcome.get("needs_user")),
        }
        steps.append(
            {
                "id": str(step.get("id") or f"step-{index + 1}"),
                "tool": str(step.get("tool") or action),
                "action": action,
                "call_id": str(step.get("call_id") or step.get("id") or f"call-{index + 1}"),
                "arguments": args,
                "payload": payload,
                "carried": bool(step.get("carried")),
            }
        )
    return steps


def _project_arguments(action: str, parameters: Any) -> dict[str, Any]:
    if not isinstance(parameters, dict):
        return {}
    allowed = HISTORY_ARG_FIELDS.get(action, set())
    result: dict[str, Any] = {}
    for key in allowed:
        if key not in parameters:
            continue
        value = parameters[key]
        if isinstance(value, str):
            value = value[:ARG_CHAR_LIMIT]
        elif isinstance(value, list):
            value = [str(item)[:ARG_CHAR_LIMIT] for item in value[:5]]
        result[key] = value
    return result


def _project_details(action: str, details: Any) -> dict[str, Any]:
    if not isinstance(details, dict):
        return {}
    allowed = HISTORY_DETAIL_FIELDS.get(action, set())
    result: dict[str, Any] = {}
    for key in allowed:
        if key not in details:
            continue
        value = details[key]
        if key in {"workspace", "shown", "options", "knowledge_points", "pages", "source", "answer"}:
            # 只读工具已在处理器里逐字段投影；这里整体保留（仍只含公开字段）。
            result[key] = value
            continue
        if key == "questions":
            # 跨轮历史只留定位与一小段题干；不保留答案可用性之外的任何正文。
            entries: list[dict[str, Any]] = []
            for item in list(value or [])[:6]:
                if not isinstance(item, dict):
                    continue
                entries.append(
                    {
                        "question_id": str(item.get("question_id") or "")[:80],
                        "number_label": str(item.get("number_label") or "")[:20],
                        "question_type": str(item.get("question_type") or "")[:20],
                        "statement": str(item.get("statement") or "")[:120],
                        "ref": str(item.get("ref") or "")[:20],
                        "source": {
                            "paper_id": str(
                                (item.get("source") or {}).get("paper_id") or ""
                            )[:80],
                            "paper_title": str(
                                (item.get("source") or {}).get("paper_title") or ""
                            )[:120],
                        },
                    }
                )
            if entries:
                result[key] = entries
            continue
        if key == "question" and isinstance(value, dict):
            result[key] = {
                "question_id": str(value.get("question_id") or "")[:80],
                "number_label": str(value.get("number_label") or "")[:20],
                "question_type": str(value.get("question_type") or "")[:20],
                "statement": str(value.get("statement") or "")[:120],
                "ref": str(value.get("ref") or "")[:20],
            }
            continue
        result[key] = value if not isinstance(value, str) else value[:ARG_CHAR_LIMIT]
    return result


def project_step(
    *,
    step_id: str,
    tool: str,
    action: str,
    call_id: str,
    parameters: Any,
    outcome: Any,
    carried: bool = False,
    from_request_id: str | None = None,
    strip_free_text: bool = False,
) -> dict[str, Any]:
    """把单个工具步骤投影成可落盘的公开形状。

    ``_transcript`` 在写入 SQLite 前就走这里；读取时的 ``_project_steps``
    仍会再投影一次，作为纵深防御，但数据库里不再保存原始参数/结果。
    """

    raw = outcome if isinstance(outcome, dict) else {}
    raw_details = raw.get("details") if isinstance(raw.get("details"), dict) else {}
    status_str = str(raw.get("status") or "failed")
    stored_outcome = {
        "status": status_str,
        "message": (
            f"{action}:{status_str}"
            if strip_free_text
            else _clip(raw.get("message"), 200)
        ),
        "details": _project_details(action, raw_details),
        "error_code": raw.get("error_code") or raw_details.get("error_code"),
        "retryable": bool(raw.get("retryable") or raw_details.get("retryable")),
        "needs_user": bool(raw.get("needs_user")),
        "executed": bool(raw.get("executed", True)),
    }
    args = _project_arguments(action, parameters)
    if strip_free_text:
        args = {k: v for k, v in args.items() if k not in _FREE_TEXT_ARG_KEYS}
    step: dict[str, Any] = {
        "id": str(step_id),
        "call_id": str(call_id),
        "tool": str(tool),
        "plan": {
            "action": str(action),
            "parameters": args,
        },
        "outcome": stored_outcome,
    }
    if carried:
        step["carried"] = True
        step["from_request_id"] = from_request_id
    return step


def _status_text(status: Any) -> str:
    return {"success": "ok", "clarification": "needs_user", "failed": "failed"}.get(
        str(status), "failed"
    )


def _clip(value: Any, limit: int) -> str:
    text = str(value or "")
    return text if len(text) <= limit else text[:limit] + "…"


# ----------------------------------------------------------------------
# 内部：历史正文
# ----------------------------------------------------------------------
def _assistant_text(
    turn: Turn, kind: str | None, steps: list[dict[str, Any]]
) -> str:
    if kind == "answer":
        return _answer_line(turn, steps)
    if kind == "exercise":
        return _exercise_line(turn)
    if kind == "material":
        return _material_line(turn, steps)
    if kind == "unknown":
        return "（旧练习轮次：正文与参考解答不跨轮复用）"
    text = (turn.assistant_message or "").strip()
    if not text and turn.result is not None:
        text = str(turn.result.message or "").strip()
    if not text and turn.tutoring is not None:
        text = str(getattr(turn.tutoring, "message", "") or "").strip()
    return _clip(text, ASSISTANT_CHAR_LIMIT)


def _material_line(turn: Turn, steps: list[dict[str, Any]]) -> str:
    """跨源资料轮次的保守摘要：不跨轮复用可能复述讲义原文的回复正文。"""
    pages: list[int] = []
    q_count = len(turn.question_results or [])
    for step in steps:
        if step.get("action") == "read_material_pages":
            det = (step.get("payload") or {}).get("details") or {}
            for p in det.get("read_pages") or []:
                if isinstance(p, int) and p not in pages:
                    pages.append(p)
    if not pages:
        for cit in getattr(turn, "rag_citations", None) or []:
            if getattr(cit, "source_type", None) == "material_page" and getattr(cit, "page_no", None):
                p = int(cit.page_no)
                if p not in pages:
                    pages.append(p)
    page_desc = f"第 {'、'.join(str(p) for p in pages[:6])} 页" if pages else "相关页"
    q_desc = f"，并检索到 {q_count} 道真题" if q_count else ""
    return f"（已查阅个人资料{page_desc}{q_desc}并作答；资料原文不跨轮复用）"


def _answer_line(turn: Turn, steps: list[dict[str, Any]]) -> str:
    number = ""
    if turn.question is not None:
        number = str(turn.question.number_label or "")
    if not number and turn.question_results:
        number = str(turn.question_results[0].number_label or "")
    if not number:
        for step in steps:
            details = step.get("payload", {}).get("details") or {}
            if details.get("number_label"):
                number = str(details["number_label"])
                break
    where = f"第 {number} 题" if number else "该题"
    return f"（已向学生展示{where}的讲解/答案；正文不跨轮复用，需要时用当前工具重新获取）"


def _exercise_line(turn: Turn) -> str:
    exercise = turn.exercise
    status = str(getattr(exercise, "status", "") or "")
    opened = bool(
        status in ("submitted", "revealed")
        or getattr(exercise, "revealed_solution_at", None)
        or getattr(exercise, "reference_solution_text", None)
    )
    verdict = ""
    evaluation = turn.evaluation or getattr(exercise, "evaluation", None)
    if evaluation is not None:
        if evaluation.is_correct is True:
            verdict = "；判定=正确"
        elif evaluation.is_correct is False:
            verdict = "；判定=错误"
        else:
            verdict = "；判定=依据不足"
        if evaluation.needs_supplement:
            verdict += "（待补充）"
    return (
        f"（练习状态={status or '未知'}；参考答案已开放={'是' if opened else '否'}"
        f"{verdict}；正文不跨轮复用）"
    )


# ----------------------------------------------------------------------
# 内部：消息与预算
# ----------------------------------------------------------------------
def _block_messages(block: dict[str, Any]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    query = block.get("query") or "（学生本轮没有文字）"
    messages.append({"role": "user", "content": _clip(query, 300)})
    for step in block.get("steps") or []:
        call_id = step["call_id"]
        messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": step["tool"],
                            "arguments": json.dumps(
                                step.get("arguments") or {}, ensure_ascii=False
                            ),
                        },
                    }
                ],
            }
        )
        body = json.dumps(step.get("payload") or {}, ensure_ascii=False)
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "content": _clip(body, TOOL_RESULT_CHAR_LIMIT),
            }
        )
    assistant = block.get("assistant") or ""
    if assistant:
        messages.append({"role": "assistant", "content": assistant})
    return messages


def _fit_newest(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """最新一轮也必须保留；超出预算时裁掉较早的工具对，绝不留下孤立 tool。"""

    if len(messages) <= 8 and sum(len(m["content"]) for m in messages) <= 2500:
        return messages
    head = messages[:1]
    tail = messages[-1:] if messages[-1].get("role") == "assistant" else []
    middle = messages[1 : len(messages) - len(tail)]
    pairs: list[list[dict[str, Any]]] = []
    for index in range(0, len(middle) - 1, 2):
        first, second = middle[index], middle[index + 1]
        if first.get("role") == "assistant" and second.get("role") == "tool":
            pairs.append([first, second])
    pairs = pairs[-MAX_TOOL_PAIRS_PER_BLOCK:]
    compact: list[dict[str, Any]] = list(head)
    for pair in pairs:
        compact.extend(pair)
    compact.extend(tail)
    return compact


def normalize_block_messages(block: dict[str, Any]) -> list[dict[str, Any]]:
    """将单轮投影块规范化为固定预算内的消息序列（历史构建与压缩规划共用）。"""

    msgs = _block_messages(block)
    if not msgs:
        return []
    return _fit_newest(msgs)


def block_history_chars(block: dict[str, Any]) -> int:
    """与历史裁剪完全一致的单轮规范化字符数度量。"""

    return _chars(normalize_block_messages(block))


def _summaries(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    lines: list[dict[str, Any]] = []
    for block in blocks[-HISTORY_MAX_SUMMARIES:]:
        tools = "、".join(
            dict.fromkeys(step["tool"] for step in block.get("steps") or [])
        )
        suffix = f" → 工具 {tools}" if tools else ""
        text = (
            f"[r{block['seq']}·{block['request_id'][:8]}] "
            f"学生「{_clip(block.get('query'), 40)}」{suffix}"
        )
        lines.append(
            {
                "role": "user",
                "content": _clip(text, SUMMARY_CHAR_LIMIT),
            }
        )
    return lines


def _drop_oldest(
    messages: list[dict[str, Any]],
    index: int,
    owners: list[tuple[str, int] | None] | None = None,
) -> None:
    """弹出指定位置的消息；若弹出带 tool_calls 的 assistant，则连带其配对 tool 一起移除。"""

    removed = messages.pop(index)
    if owners is not None:
        owners.pop(index)
    if removed.get("role") == "assistant" and removed.get("tool_calls"):
        call_ids = {
            str(tc.get("id") or "")
            for tc in (removed.get("tool_calls") or [])
            if isinstance(tc, dict)
        }
        while index < len(messages) and messages[index].get("role") == "tool":
            if not call_ids or str(messages[index].get("tool_call_id") or "") in call_ids:
                messages.pop(index)
                if owners is not None:
                    owners.pop(index)
            else:
                break
    # 兜底清理开头可能残留的孤立 tool
    while index < len(messages) and messages[index].get("role") == "tool":
        messages.pop(index)
        if owners is not None:
            owners.pop(index)


def _trim_with_owners(
    messages: list[dict[str, Any]],
    owners: list[tuple[str, int] | None],
    *,
    max_chars: int,
    max_messages: int,
    preserve_first: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[str, int] | None]]:
    messages = list(messages)
    owners = list(owners)
    while len(messages) > max_messages:
        idx = 1 if (preserve_first and len(messages) > 2) else 0
        _drop_oldest(messages, idx, owners)
    while _chars(messages) > max_chars and len(messages) > (2 if preserve_first else 1):
        idx = 1 if (preserve_first and len(messages) > 2) else 0
        _drop_oldest(messages, idx, owners)
    if _chars(messages) > max_chars and len(messages) > 1:
        _drop_oldest(messages, 0, owners)
    return messages, owners


def _trim(
    messages: list[dict[str, Any]],
    *,
    max_chars: int,
    max_messages: int,
    preserve_first: bool = False,
) -> list[dict[str, Any]]:
    trimmed, _ = _trim_with_owners(
        messages,
        [None] * len(messages),
        max_chars=max_chars,
        max_messages=max_messages,
        preserve_first=preserve_first,
    )
    return trimmed


def _chars(messages: list[dict[str, Any]]) -> int:
    return sum(len(str(item.get("content") or "")) for item in messages)