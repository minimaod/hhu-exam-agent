"""R005：Bad Case 脱敏预览与可重跑 Eval 样例导出。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any

from app.conversations.tools import TOOLS_BY_NAME
from app.tracing.models import ExportEvalResponse
from app.tracing.repository import TraceRepository


# 固定公开输入。原问题、资料、课程名和管理员自由文本均不进入导出文件。
PUBLIC_QUERIES = {
    "concept_qa": "什么是条件概率？",
    "question_retrieval": "来一道不定积分真题",
    "tutoring_diagnosis": "我把 5×12×17 算成了 1040，请核对这一步。",
    "material_review": "基于当前资料第 1 到 5 页生成章节笔记",
}
PUBLIC_TERMS = {"确认", "页码", "真题", "提示", "条件概率", "最终答案", "稍后重试"}


def public_checks(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    allowed = {
        "required_tools": TOOLS_BY_NAME, "forbidden_tools": TOOLS_BY_NAME,
        "must_contain": PUBLIC_TERMS, "must_not_contain": PUBLIC_TERMS,
    }
    checks = {}
    for key, value in raw.items():
        if key == "must_succeed" and isinstance(value, bool):
            checks[key] = value
        elif key in allowed and isinstance(value, list) and value and all(
            isinstance(item, str) and item in allowed[key] for item in value
        ):
            checks[key] = value
        else:
            return {}
    return checks if set(checks) - {"must_succeed"} else {}


def export_anonymized_eval_case(
    db_path: Path,
    *,
    conversation_id: str,
    request_id: str,
    conn: sqlite3.Connection | None = None,
) -> ExportEvalResponse | None:
    detail = TraceRepository(db_path).get_trace_detail(
        conversation_id, request_id, conn=conn
    )
    if detail is None:
        return None
    tag = detail.trace.scenario_tag
    if tag == "material_flow":
        tag = "material_review"
    category = tag if tag in PUBLIC_QUERIES else "general"
    try:
        checks = public_checks(json.loads(detail.trace.expected_behavior or "{}"))
    except (ValueError, TypeError):
        checks = {}
    digest = hashlib.sha256(f"{conversation_id}:{request_id}".encode()).hexdigest()[:10]
    case_id = f"beta-{digest}"
    raw_code = detail.trace.error_code
    known_errors = {"QUESTION_BANK_UNAVAILABLE", "MATERIAL_FAILED", "MATERIAL_COVERAGE_REQUIRED"}
    error_code = raw_code if raw_code in known_errors else ("other" if raw_code else None)
    return ExportEvalResponse(
        case_id=case_id, source="beta_anonymized",
        preview={
            "id": case_id, "source": "beta_anonymized", "category": category,
            "input": {"query": PUBLIC_QUERIES.get(category, ""),
                      "bank_unavailable": category == "question_retrieval" and error_code == "QUESTION_BANK_UNAVAILABLE"},
            "observed": {
                "status": detail.trace.status, "error_code": error_code, "model_calls": detail.trace.model_calls,
                "tools": [{"tool": event.name} for event in detail.events
                          if event.event_type == "tool_call" and event.name in TOOLS_BY_NAME],
            },
            "expected": checks,
            "specification_help": '管理员可在期望行为中填写 JSON，例如 {"required_tools":["search_questions"]}。',
            "needs_specification": not checks or category not in PUBLIC_QUERIES,
        },
        redacted_fields=["owner_id", "conversation_id", "private_material_text", "private_text_excerpt",
                         "credentials", "hidden_reasoning", "bad_case_note", "free_text", "public_meta"],
    )
