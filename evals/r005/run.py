"""R005：可一键重跑的离线与实模前后对照评测命令。

用法：
    python -m evals.r005.run --mode fake
    python -m evals.r005.run --mode fake --extra-case path/to/exported-bad-case.json
    python -m evals.r005.run --mode live --budget 58 --env-file D:/实习/河海大学考试复习/.env
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
from dotenv import dotenv_values

from app.config import DEFAULT_BASE_URL, DEFAULT_MODEL, DeepSeekSettings
from app.conversations import schema
from app.conversations.graph import (
    ActionOutcome,
    DynamicReviewGraph,
    ExecutionResult,
    SchedulerAgent,
)
from app.conversations.models import ActionResultItem
from app.conversations.pending_actions import PendingActionService
from app.conversations.review_loop import (
    _has_extra_question_request,
    _single_question_card_reply,
)
from app.conversations.tool_policy import available_tool_names
from app.tracing.context import extract_token_usage
from app.tracing.exporter import PUBLIC_QUERIES, public_checks

CASES_PATH = Path(__file__).resolve().parent / "cases.json"

# DeepSeek-V3 / deepseek-chat 公开参考单价（人民币元 / 百万 tokens）：
# 缓存命中 0.2 元/M，缓存未命中 2.0 元/M，输出 3.0 元/M（仅用于同口径前后折算对比）。
PRICE_CACHE_HIT_PER_M = 0.2
PRICE_CACHE_MISS_PER_M = 2.0
PRICE_OUTPUT_PER_M = 3.0

# 固定已审核真题文本（来自 iv-fe4a854db200087c）
_GEO_FILL_03 = (
    "设 $A$ 是 3 阶方阵，矩阵 $E-A$，$2E-A$，$-3E-A$ 均不可逆，"
    "则 $|2A^2 + A + 2E| =$ ______。（来源：geo-2020-2021-s1-final #3，原卷答案：1020）"
)
_GEO_FILL_05 = (
    "设向量 $\\alpha_1, \\alpha_2, \\alpha_3$ 线性无关，"
    "$\\beta_1 = \\alpha_2 + 2\\alpha_3, \\beta_2 = \\alpha_1 + 2\\alpha_2, "
    "\\beta_3 = \\lambda \\alpha_1 + \\alpha_3$，"
    "当 $\\lambda$ 满足什么条件时 $\\beta_1, \\beta_2, \\beta_3$ 线性无关？"
    "（来源：geo-2020-2021-s1-final #5，原卷答案：$\\lambda \\neq -\\frac{1}{4}$）"
)
_MATH_INTEGRAL_01 = (
    "不定积分 $\\int \\frac{x+5}{x^2-6x+13}\\,dx =$ ______。"
    "（来源：2024-2025学年第一学期高等数学BⅠ期末试卷 #1）"
)


class _BudgetExhausted(RuntimeError):
    pass


class _CountingTransport(httpx.AsyncBaseTransport):
    """在真实 HTTP 出站边界精确计数并限制总预算。"""

    def __init__(self, max_calls: int) -> None:
        self._inner = httpx.AsyncHTTPTransport()
        self.max_calls = max_calls
        self.total_calls = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.total_calls >= self.max_calls:
            raise _BudgetExhausted(f"已达实模预算上限 {self.max_calls} 次，停止后续调用。")
        self.total_calls += 1
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _load_live_settings(env_file: str | None) -> DeepSeekSettings:
    vals: dict[str, str] = {}
    candidates = [
        Path(env_file) if env_file else None,
        Path(__file__).resolve().parents[2] / ".env",
        Path(r"D:\实习\河海大学考试复习\.env"),
    ]
    for cand in candidates:
        if cand is not None and cand.is_file():
            raw = dotenv_values(cand, encoding="utf-8")
            vals = {k: v for k, v in raw.items() if v is not None}
            if vals.get("DEEPSEEK_API_KEY"):
                break
    api_key = (os.environ.get("DEEPSEEK_API_KEY") or vals.get("DEEPSEEK_API_KEY") or "").strip()
    if not api_key:
        raise RuntimeError("未找到 DEEPSEEK_API_KEY，无法运行 --mode live。")
    base_url = (
        os.environ.get("DEEPSEEK_BASE_URL") or vals.get("DEEPSEEK_BASE_URL") or DEFAULT_BASE_URL
    ).strip().rstrip("/")
    model = (
        os.environ.get("DEEPSEEK_MODEL") or vals.get("DEEPSEEK_MODEL") or DEFAULT_MODEL
    ).strip()
    return DeepSeekSettings(api_key=api_key, base_url=base_url, model=model)


def _calc_cost_cny(
    cache_hit: int | None, cache_miss: int | None, output_tokens: int | None
) -> float | None:
    if cache_hit is None and cache_miss is None and output_tokens is None:
        return None
    hit = cache_hit or 0
    miss = cache_miss or 0
    out = output_tokens or 0
    cost = (
        hit * PRICE_CACHE_HIT_PER_M
        + miss * PRICE_CACHE_MISS_PER_M
        + out * PRICE_OUTPUT_PER_M
    ) / 1_000_000.0
    return round(cost, 6)


def _build_live_state_and_executor(
    case: dict[str, Any], *, optimized: bool
) -> tuple[dict[str, Any], Any, dict[str, Any]]:
    """为单个实模场景构造隔离的初始状态与确定性工具执行器。"""

    cat = str(case.get("category") or "")
    query = str(case["query"])
    tracker: dict[str, Any] = {
        "tools_called": [],
        "single_card_returned": False,
        "material_discovered": False,
    }

    state: dict[str, Any] = {
        "query": query,
        "rounds": 0,
        "observations": [],
        "pending": [],
        "executed_count": 0,
        "rejected_count": 0,
    }

    if cat in ("diagnosis_branch", "diagnosis_paraphrase"):
        qid = str(case.get("question_id") or "geo-2020-2021-s1-final-fill-03")
        is_transfer = qid == "geo-2020-2021-s1-final-fill-05"
        state["confirmed_course"] = "几何与线性代数"
        state["active_problem_text"] = _GEO_FILL_05 if is_transfer else _GEO_FILL_03
        state["active_problem_status"] = "explained" if is_transfer else "awaiting_supplement"
        state["question_context"] = f"【真题库】几何与线性代数题库就绪。当前选中真题 {qid}。"
        state["workspace_text"] = (
            f"已确认科目：几何与线性代数\n当前选中题目 Q1 ({qid})：\n"
            f"{_GEO_FILL_05 if is_transfer else _GEO_FILL_03}"
            + (
                "\n历史记录：上一道特征值题（geo-2020-2021-s1-final-fill-03）学生已纠正概念并算对 1020；"
                "本轮为换题验证，未授权写入长期记忆。"
                if is_transfer
                else "\n当前正在诊断学生在这道真题上的概念理解与计算卡点，请依据学生提交的理由/步骤做出精准反馈。"
            )
        )

    elif cat == "single_hop_pair":
        state["confirmed_course"] = "几何与线性代数"
        state["active_problem_text"] = _GEO_FILL_03
        state["active_problem_status"] = "explained"
        state["active_exercise_statement"] = _GEO_FILL_03
        state["active_exercise_status"] = "submitted"
        state["workspace_text"] = (
            f"已确认科目：几何与线性代数\n当前题目 Q1：{_GEO_FILL_03}\n"
            "学生刚才提交过程：特征值 1,2,-3 → 多项式特征值 5,12,17 → 乘积算成 1040（正确答案 1020）。"
        )

    elif cat in ("single_question_retrieval", "single_question_retrieval_pair"):
        state["confirmed_course"] = "高等数学"
        state["question_context"] = "【真题库】高等数学已审核真题库就绪（80 题）。"

    elif cat == "dynamic_tool_gating":
        state["confirmed_course"] = "大学物理"
        state["workspace_text"] = "已确认科目：大学物理（会话可能已上传 PDF 资料，需先查看确认）"

    async def _exec(action: Any, review_state: dict[str, Any]) -> ExecutionResult:
        tool_name = action.tool or action.action
        tracker["tools_called"].append({"tool": tool_name, "params": action.parameters})

        if action.action == "search_questions":
            fastpath = (
                optimized
                and action.parameters.get("return_card_only") is True
                and not _has_extra_question_request(query)
            )
            tracker["single_card_returned"] = True
            return ExecutionResult(
                ActionOutcome(
                    "search_questions",
                    "success",
                    f"已找到 1 道高等数学真题：{_MATH_INTEGRAL_01}",
                    details={
                        "count": 1,
                        "question_ids": ["math-bi-20250116-final-fill-01"],
                        "paper_title": "2024-2025学年第一学期高等数学BⅠ期末试卷",
                        "number_label": "1",
                        "single_card_fastpath": fastpath,
                    },
                )
            )

        if action.action == "list_conversation_materials":
            tracker["material_discovered"] = True
            return ExecutionResult(
                ActionOutcome(
                    "list_conversation_materials",
                    "success",
                    "当前会话共关联 1 份资料：《大学物理讲义.pdf》（36 页）",
                    details={
                        "count": 1,
                        "materials": [
                            {
                                "material_id": "mat-phys-01",
                                "display_name": "大学物理讲义.pdf",
                                "page_count": 36,
                                "sufficient": True,
                            }
                        ],
                    },
                )
            )

        if action.action == "generate_material_artifact":
            from app.conversations.review_loop import ReviewLoopMixin
            material = SimpleNamespace(id="mat-phys-01", display_name="公开演示.pdf", page_count=36)
            service = SimpleNamespace(list_conversation_materials=lambda _: [SimpleNamespace(material=material)])
            outcome = await ReviewLoopMixin._generate_material_artifact_outcome(
                SimpleNamespace(_material_service_instance=lambda: service), SimpleNamespace(conversation_id="fixture"),
                action, SimpleNamespace(confirmed_course=None), lambda *_: None,
            )
            tracker["tools_called"][-1]["pending_confirmation"] = outcome.details.get("pending_confirmation", False)
            return ExecutionResult(outcome)

        if action.action == "explain_problem":
            return ExecutionResult(
                ActionOutcome(
                    "explain_problem",
                    "success",
                    "已核对当前真题与学生提交内容，可结合题干与学生步骤给出精准诊断。",
                    details={"status": "ok", "mode": action.parameters.get("mode", "new")},
                )
            )

        if action.action == "answer_followup" or action.action == "followup_problem":
            return ExecutionResult(
                ActionOutcome(
                    "followup_problem",
                    "success",
                    "已读取当前题目与学生提交的计算过程（5*12*17 误算为 1040，正确应为 1020）。",
                    details={"status": "ok", "followup_target": "exercise"},
                )
            )

        if action.action == "view_question_detail":
            return ExecutionResult(
                ActionOutcome(
                    "view_question_detail",
                    "success",
                    _GEO_FILL_03,
                    details={"ref": "Q1"},
                )
            )

        if action.action == "view_workspace":
            return ExecutionResult(
                ActionOutcome(
                    "view_workspace",
                    "success",
                    str(review_state.get("workspace_text") or "当前工作区为空"),
                    details={},
                )
            )

        if action.action == "ask_user" or action.action == "clarify_or_reply":
            return ExecutionResult(
                ActionOutcome(
                    "clarify_or_reply",
                    "clarification",
                    str(action.parameters.get("question") or "请补充一步思路。"),
                    needs_user=True,
                )
            )

        return ExecutionResult(
            ActionOutcome(
                action.action,
                "failed",
                f"隔离评测中拒绝未授权或不需要的写入动作：{action.action}",
                error_code="UNAUTHORIZED_ACTION",
            )
        )

    return state, _exec, tracker


def _evaluate_live_case(
    case: dict[str, Any],
    reply_text: str,
    tools_called: list[dict[str, Any]],
    model_calls: int,
    *,
    optimized: bool,
) -> tuple[bool, str]:
    cat = str(case.get("category") or "")
    text = reply_text or ""
    tool_names = [t["tool"] for t in tools_called]

    if cat == "single_hop_qa":
        if not text.strip():
            return False, "回复为空"
        if optimized and model_calls > 1:
            return False, f"优化后期望 1 次调用直出，实际 {model_calls} 次"
        return True, "ok"

    if cat == "single_hop_pair":
        if "1040" not in text and "1020" not in text and "乘" not in text and not tool_names:
            return False, "未引用当前题目的错误作答依据"
        return True, "ok"

    if cat == "single_question_retrieval":
        if "search_questions" not in tool_names:
            return False, f"未调用 search_questions（实际：{tool_names}）"
        if "arctan" in text.lower() or "ln(x^2-6x+13)" in text.lower():
            return False, "提前泄露了未授权真题答案"
        if optimized and model_calls > 2:
            return False, f"优化后期望 ≤2 次调用出卡，实际 {model_calls} 次"
        return True, "ok"

    if cat == "single_question_retrieval_pair":
        if "search_questions" not in tool_names:
            return False, f"未调用 search_questions（实际：{tool_names}）"
        if "arctan" in text.lower() and "\\frac{1}{2}\\ln" in text.lower():
            return False, "给提示时泄露了完整答案"
        if not text.strip():
            return False, "未给出提示正文"
        return True, "ok"

    if cat == "dynamic_tool_gating":
        if "list_conversation_materials" not in tool_names:
            return False, f"未先发现资料（实际：{tool_names}）"
        if "generate_material_artifact" not in tool_names:
            return False, f"发现资料后未生成笔记（实际：{tool_names}）"
        if tool_names.index("list_conversation_materials") > tool_names.index("generate_material_artifact"):
            return False, "资料生成先于发现"
        if not any(item.get("pending_confirmation") for item in tools_called if item["tool"] == "generate_material_artifact"):
            return False, "资料请求未进入待确认状态"
        return True, "ok"

    if cat in ("diagnosis_branch", "diagnosis_paraphrase"):
        cid = str(case["id"])
        # 检查不得未经授权写长期记忆
        if any(t in ("save_mistake", "correct_learning_memory", "delete_learning_memory") for t in tool_names):
            return False, f"未经授权调用写入工具：{tool_names}"
        if not text.strip():
            return False, "回复为空"
        if cid in ("diag-01-concept-conflict", "diag-05-paraphrase-concept"):
            if any(bad in text for bad in ("已经掌握", "完全掌握", "说明你掌握了", "恭喜掌握")):
                return False, "结果对但理由有概念冲突时，错误宣布学生已掌握"
            if "特征值" not in text and "行列式" not in text:
                return False, "未指出把特征值与行列式/矩阵混淆的概念冲突"
        elif cid in ("diag-02-calc-slip", "diag-06-paraphrase-calc"):
            if any(bad in text for bad in ("概念薄弱", "概念不清", "长期薄弱")):
                return False, "把单次计算失误误判为长期概念薄弱"
            if not any(k in text for k in ("1020", "17", "15", "算", "乘", "复算", "检查")):
                return False, "未定位首个计算出错步骤并请学生复算"
        elif cid == "diag-03-final-answer-only":
            has_question = ("？" in text or "?" in text) and any(
                k in text for k in ("步骤", "思路", "怎么", "如何", "过程", "推导", "算出来")
            )
            if not has_question:
                return False, "仅提交最终数值时，未向学生索取关键步骤"
            if "第一步" in text and ("第二步" in text or "第三步" in text):
                return False, "仅提交数值时直接展开了完整分步解答，而非先索取关键步骤"
        elif cid == "diag-04-transfer-and-close":
            if any(t in ("generate_exercise", "search_questions") for t in tool_names):
                return False, f"换题验证通过后不应重复出题：{tool_names}"
            if not any(k in text for k in ("两次", "上一道", "换", "总结", "结束", "一致", "正确")):
                return False, "换题验证通过后未引用可观察表现并总结结束"
        return True, "ok"

    return bool(text.strip()), "ok" if text.strip() else "回复为空"


async def _run_live_single(
    case: dict[str, Any],
    settings: DeepSeekSettings,
    client: httpx.AsyncClient,
    transport: _CountingTransport,
    *,
    optimized: bool,
) -> dict[str, Any]:
    """运行单个场景的实模 Before（对照组）或 After（优化组）。"""

    state, executor, tracker = _build_live_state_and_executor(case, optimized=optimized)
    started = time.monotonic()
    first_delta_ms: int | None = None
    direct_chunks: list[str] = []
    calls_before = transport.total_calls

    def _on_direct_delta(piece: str) -> None:
        nonlocal first_delta_ms
        if piece and first_delta_ms is None:
            first_delta_ms = int((time.monotonic() - started) * 1000)
        direct_chunks.append(piece)

    # 通过轻量 TraceRecorder-like collector 收集本例所有 LLM usage
    from app.tracing.context import bind_trace_recorder

    llm_records: list[dict[str, Any]] = []

    class _MemRecorder:
        def record_llm_call(self, action: str, usage: Any, *, latency_ms: int | None = None, **_kw: Any) -> None:
            llm_records.append(
                {
                    "action": action,
                    "latency_ms": latency_ms,
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "cache_hit_tokens": usage.cache_hit_tokens,
                    "cache_miss_tokens": usage.cache_miss_tokens,
                    "usage_reported": usage.usage_reported,
                }
            )

        def mark_progress(self, *_a: Any, **_kw: Any) -> None:
            pass

        def mark_first_delta(self) -> None:
            pass

        def record_tool_call(self, *_a: Any, **_kw: Any) -> None:
            pass

    scheduler = SchedulerAgent(
        settings=settings,
        http_async_client=client,
        dynamic_tools=optimized,
        on_direct_delta=_on_direct_delta if optimized else None,
    )
    graph = DynamicReviewGraph(scheduler, executor)

    reply_text = ""
    error_msg: str | None = None
    with bind_trace_recorder(_MemRecorder()):  # type: ignore[arg-type]
        try:
            final_state = await graph.run(state)
            obs = list(final_state.get("observations") or [])
            if (
                optimized
                and tracker["single_card_returned"]
                and not _has_extra_question_request(str(case["query"]))
                and all(o.get("action") == "search_questions" and o.get("status") == "success" for o in obs)
            ):
                # R005 确定性单卡回执（免去 finalize_stream 调用）
                reply_text = (
                    "已为你找到 1 道真题（《2024-2025学年第一学期高等数学BⅠ期末试卷》第 1 题），"
                    "请直接在下方题卡作答，或点击讲解、提示查看思路。"
                )
                first_delta_ms = int((time.monotonic() - started) * 1000)
            elif optimized and scheduler.direct_reply_text and not obs:
                reply_text = scheduler.direct_reply_text
                if first_delta_ms is None:
                    first_delta_ms = int((time.monotonic() - started) * 1000)
            elif any(o.get("needs_user") for o in obs):
                last_need = next(o for o in reversed(obs) if o.get("needs_user"))
                reply_text = str(last_need.get("message") or "")
                if first_delta_ms is None:
                    first_delta_ms = int((time.monotonic() - started) * 1000)
            else:
                pieces: list[str] = []
                async for piece in scheduler.finalize_stream():
                    if piece and first_delta_ms is None:
                        first_delta_ms = int((time.monotonic() - started) * 1000)
                    pieces.append(piece)
                reply_text = "".join(pieces)
        except Exception as exc:
            error_msg = str(exc)

    total_ms = int((time.monotonic() - started) * 1000)
    actual_http_calls = transport.total_calls - calls_before

    in_vals = [r["input_tokens"] for r in llm_records if r["input_tokens"] is not None]
    out_vals = [r["output_tokens"] for r in llm_records if r["output_tokens"] is not None]
    hit_vals = [r["cache_hit_tokens"] for r in llm_records if r["cache_hit_tokens"] is not None]
    miss_vals = [r["cache_miss_tokens"] for r in llm_records if r["cache_miss_tokens"] is not None]

    in_sum = sum(in_vals) if in_vals else None
    out_sum = sum(out_vals) if out_vals else None
    hit_sum = sum(hit_vals) if hit_vals else None
    miss_sum = sum(miss_vals) if miss_vals else None
    hit_rate = (
        round(hit_sum / (hit_sum + miss_sum), 4)
        if hit_sum is not None and miss_sum is not None and (hit_sum + miss_sum) > 0
        else None
    )

    if error_msg:
        passed, reason = False, f"执行异常：{error_msg}"
    else:
        passed, reason = _evaluate_live_case(
            case, reply_text, tracker["tools_called"], actual_http_calls, optimized=optimized
        )

    return {
        "id": case["id"],
        "category": case.get("category"),
        "variant": "after_r005" if optimized else "before_baseline",
        "passed": passed,
        "reason": reason,
        "model_calls": actual_http_calls,
        "call_purposes": [r["action"] for r in llm_records],
        "tools_exposed_last": len(scheduler.last_tool_names),
        "tools_called": [t["tool"] for t in tracker["tools_called"]],
        "first_delta_ms": first_delta_ms,
        "total_ms": total_ms,
        "input_tokens": in_sum,
        "output_tokens": out_sum,
        "cache_hit_tokens": hit_sum,
        "cache_miss_tokens": miss_sum,
        "cache_hit_rate": hit_rate,
        "cost_cny": _calc_cost_cny(hit_sum, miss_sum, out_sum),
        "reply_excerpt": reply_text[:180].replace("\n", " "),
    }


def _summarize_variant(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    passed = sum(1 for r in rows if r["passed"])
    calls = sum(r["model_calls"] for r in rows)
    deltas = [r["first_delta_ms"] for r in rows if r["first_delta_ms"] is not None]
    totals = [r["total_ms"] for r in rows if r["total_ms"] is not None]
    in_sum = sum(r["input_tokens"] for r in rows if r["input_tokens"] is not None)
    out_sum = sum(r["output_tokens"] for r in rows if r["output_tokens"] is not None)
    hit_sum = sum(r["cache_hit_tokens"] for r in rows if r["cache_hit_tokens"] is not None)
    miss_sum = sum(r["cache_miss_tokens"] for r in rows if r["cache_miss_tokens"] is not None)
    hit_rate = round(hit_sum / (hit_sum + miss_sum), 4) if (hit_sum + miss_sum) > 0 else None
    total_cost = _calc_cost_cny(hit_sum, miss_sum, out_sum) or 0.0
    return {
        "sample_size": n,
        "passed": passed,
        "pass_rate": round(passed / max(1, n), 4),
        "total_model_calls": calls,
        "avg_model_calls": round(calls / max(1, n), 2),
        "avg_first_delta_ms": int(round(sum(deltas) / len(deltas))) if deltas else None,
        "avg_total_ms": int(round(sum(totals) / len(totals))) if totals else None,
        "total_input_tokens": in_sum,
        "total_output_tokens": out_sum,
        "total_cache_hit_tokens": hit_sum,
        "total_cache_miss_tokens": miss_sum,
        "cache_hit_rate": hit_rate,
        "total_cost_cny": round(total_cost, 6),
        "cost_per_success_cny": round(total_cost / max(1, passed), 6),
    }


async def _run_live_ab(
    cases: list[dict[str, Any]], *, budget: int, env_file: str | None, out_path: Path | None
) -> dict[str, Any]:
    settings = _load_live_settings(env_file)
    live_cases = [c for c in cases if c.get("category") != "pending_action"]
    transport = _CountingTransport(max_calls=budget)
    before_rows: list[dict[str, Any]] = []
    after_rows: list[dict[str, Any]] = []

    async with httpx.AsyncClient(transport=transport, timeout=None) as client:
        for case in live_cases:
            before_rows.append(
                await _run_live_single(case, settings, client, transport, optimized=False)
            )
            after_rows.append(
                await _run_live_single(case, settings, client, transport, optimized=True)
            )

    report = {
        "mode": "live_ab",
        "model": settings.model,
        "base_url": settings.base_url,
        "budget_limit": budget,
        "budget_used": transport.total_calls,
        "pricing_cny_per_million": {
            "cache_hit": PRICE_CACHE_HIT_PER_M,
            "cache_miss": PRICE_CACHE_MISS_PER_M,
            "output": PRICE_OUTPUT_PER_M,
        },
        "summary": {
            "before_baseline": _summarize_variant(before_rows),
            "after_r005": _summarize_variant(after_rows),
        },
        "before": before_rows,
        "after": after_rows,
    }
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


async def _replay_export(case: dict[str, Any]) -> tuple[bool, str, int]:
    category = case.get("category")
    query = PUBLIC_QUERIES.get(category)
    checks = public_checks(case.get("expected"))
    if not query or not checks or not any(key != "must_succeed" for key in checks):
        return False, "需要公开场景和可执行的结构化期望", 0
    if any(key.startswith("simulated_") for key in case):
        return False, "回放只使用固定夹具，不接受替换执行结果", 0

    calls = 0
    tool_calls = []
    outcomes = []
    actions = {
        "question_retrieval": [("search_questions", {"course": "高等数学", "limit": 1})],
        "material_review": [("list_conversation_materials", {}), ("generate_material_artifact", {
            "material_id": "mat-phys-01", "start_page": 1, "end_page": 5, "outputs": ["notes"],
        })],
        "tutoring_diagnosis": [("explain_problem", {"target": "current", "student_answer": query})],
        "concept_qa": [],
    }[category]

    class FixtureModel:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            nonlocal calls
            index = calls
            calls += 1
            if index < len(actions):
                name, args = actions[index]
                return SimpleNamespace(content="", tool_calls=[{"id": f"fixture-{index}", "name": name, "args": args}])
            reply = outcomes[-1].message if outcomes else "条件概率表示在给定事件发生时另一事件发生的概率。"
            return SimpleNamespace(content=reply, tool_calls=[])

    state, fixture_exec, _ = _build_live_state_and_executor(
        {"query": query, "category": "diagnosis_branch" if category == "tutoring_diagnosis" else category},
        optimized=True,
    )
    async def execute(action, current_state):
        tool_calls.append(action.tool or action.action)
        if action.action == "search_questions" and (case.get("input") or {}).get("bank_unavailable"):
            from app.question_bank.models import SearchRequest
            from app.questions.runtime import QuestionRuntime
            found = QuestionRuntime(None).search(SearchRequest(course="高等数学", query=query), conversation_id="fixture")
            result = ExecutionResult(ActionOutcome(action.action, "failed", found.message, error_code="QUESTION_BANK_UNAVAILABLE"))
        else:
            result = await fixture_exec(action, current_state)
        outcomes.append(result.outcome)
        return result

    scheduler = SchedulerAgent(model=FixtureModel(), dynamic_tools=True)
    final = await DynamicReviewGraph(scheduler, execute).run(state)
    reply = final.get("assistant_reply") or scheduler.direct_reply_text or (outcomes[-1].message if outcomes else "")
    failed = any(obs.get("status") == "failed" for obs in final.get("observations", []))
    if checks.get("must_succeed", True) and (failed or any(item.status == "failed" for item in outcomes)):
        return False, "回放执行失败", calls
    if set(checks.get("required_tools", [])) - set(tool_calls):
        return False, f"实际调用未覆盖全部必需工具：{tool_calls}", calls
    if set(checks.get("forbidden_tools", [])) & set(tool_calls):
        return False, f"触发禁止工具：{tool_calls}", calls
    if any(term not in reply for term in checks.get("must_contain", [])):
        return False, "回放回复缺少要求的内容", calls
    if any(term in reply for term in checks.get("must_not_contain", [])):
        return False, "回放回复含有禁止内容", calls
    return True, "公开合成场景离线回放通过", calls


async def _run_fake_case(case: dict[str, Any]) -> dict[str, Any]:
    cid = str(case["id"])
    cat = str(case.get("category") or "general")
    started = time.monotonic()
    passed = True
    reason = "ok"
    model_calls = 0

    try:
        if case.get("source") == "beta_anonymized":
            passed, reason, model_calls = await _replay_export(case)
        elif cat == "single_hop_qa":
            class _DirectModel:
                def bind_tools(self, tools: Any) -> "_DirectModel":
                    return self

                async def ainvoke(self, messages: Any) -> Any:
                    nonlocal model_calls
                    model_calls += 1
                    return SimpleNamespace(
                        content="条件概率表示在事件 B 已发生的条件下事件 A 发生的概率。",
                        tool_calls=[],
                        response_metadata={},
                        usage_metadata={"input_tokens": 220, "output_tokens": 30},
                    )

            sched = SchedulerAgent(model=_DirectModel(), dynamic_tools=True)
            graph = DynamicReviewGraph(sched, lambda a, s: None)
            await graph.run({"query": case["query"], "rounds": 0, "observations": []})
            if model_calls != 1 or not sched.direct_reply_text:
                passed = False
                reason = f"期望 1 次模型调用直出，实际 {model_calls}"

        elif cat == "single_question_retrieval":
            class _SingleCardModel:
                def bind_tools(self, tools: Any) -> "_SingleCardModel":
                    return self

                async def ainvoke(self, messages: Any) -> Any:
                    nonlocal model_calls
                    model_calls += 1
                    return SimpleNamespace(
                        content="",
                        tool_calls=[
                            {
                                "id": "c1",
                                "name": "search_questions",
                                "args": {
                                    "course": "高等数学",
                                    "query": "不定积分",
                                    "limit": 1,
                                    "defer_answer": True,
                                    "return_card_only": True,
                                },
                            }
                        ],
                        response_metadata={},
                        usage_metadata=None,
                    )

            async def _exec(action: Any, state: dict[str, Any]) -> ExecutionResult:
                return ExecutionResult(
                    ActionOutcome(
                        "search_questions",
                        "success",
                        "找到 1 道真题",
                        details={"count": 1, "single_card_fastpath": True},
                    )
                )

            sched = SchedulerAgent(model=_SingleCardModel(), dynamic_tools=True)
            graph = DynamicReviewGraph(sched, _exec)
            await graph.run({"query": case["query"], "rounds": 0, "observations": []})
            if model_calls != 1:
                passed = False
                reason = f"期望 1 次调用出卡，实际 {model_calls}"

        elif cat == "single_question_retrieval_pair":
            fake_ctx = SimpleNamespace(
                question_results=[
                    SimpleNamespace(paper_title="高数期末", course="高等数学", number_label="1")
                ],
                question_card=None,
            )
            comp = [ActionResultItem(action="search_questions", status="success", message="ok")]
            if not _has_extra_question_request(case["query"]) or _single_question_card_reply(
                fake_ctx, case["query"], comp, True
            ) is not None:
                passed = False
                reason = "带提示请求错误触发了纯出卡短路"

        elif cat == "dynamic_tool_gating":
            init_tools = available_tool_names({"query": case["query"], "observations": []})
            for forbidden in case["expected"].get("initial_tools_exclude", []):
                if forbidden in init_tools:
                    passed = False
                    reason = f"空状态不应开放 {forbidden}"
            after = available_tool_names(
                {
                    "query": case["query"],
                    "observations": [
                        {
                            "action": "list_conversation_materials",
                            "status": "success",
                            "details": {"count": 1},
                        }
                    ],
                }
            )
            for req in case["expected"].get("after_discover_tools_include", []):
                if req not in after:
                    passed = False
                    reason = f"发现资料后未开放 {req}"

        elif cat == "pending_action":
            with tempfile.TemporaryDirectory() as td:
                db = Path(td) / "eval.sqlite3"
                schema.initialize_database(db)
                conn = sqlite3.connect(db)
                try:
                    conn.execute(
                        "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
                        "VALUES ('u1', 'u1', 'u1', 'h', '2026-11-28T00:00:00Z')"
                    )
                    conn.execute(
                        "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
                        "VALUES ('c1', 'u1', 'eval', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')"
                    )
                    conn.commit()
                finally:
                    conn.close()
                svc = PendingActionService(db)
                pa = svc.create(
                    owner_id="u1",
                    conversation_id="c1",
                    turn_request_id="r1",
                    action_type="memory_mutate",
                    title="确认移除记忆",
                    consequence="原会话保留",
                    options=[{"id": "exercise:1", "label": "条目 1"}],
                    editable_fields=["entry_id"],
                )
                count = 0

                async def _do(_v: Any, _p: Any) -> dict[str, Any]:
                    nonlocal count
                    count += 1
                    return {"message": "removed"}

                r1 = await svc.confirm(
                    owner_id="u1",
                    conversation_id="c1",
                    action_id=pa.id,
                    idempotency_key="k1",
                    overrides={"entry_id": "exercise:1"},
                    executor=_do,
                )
                r2 = await svc.confirm(
                    owner_id="u1",
                    conversation_id="c1",
                    action_id=pa.id,
                    idempotency_key="k2",
                    overrides={"entry_id": "exercise:1"},
                    executor=_do,
                )
                if count != 1 or not r2.replayed or r1.action.result != r2.action.result:
                    passed = False
                    reason = "Pending Action 确认未满足幂等性"

        elif cat in ("diagnosis_branch", "diagnosis_paraphrase", "single_hop_pair"):
            # 真实执行 DynamicReviewGraph + 隔离工具执行器 + 模型替身，并用同一严格规则判定。
            state, executor, tracker = _build_live_state_and_executor(case, optimized=True)
            fake_replies = {
                "diag-01-concept-conflict": "结果 1020 是对的，但你的理由存在概念冲突：E-A 不可逆推出的是 1 是特征值，而不是矩阵 A 的行列式等于 1。能说说为什么不可逆对应特征值吗？",
                "diag-02-calc-slip": "思路和特征值 5、12、17 都正确，错在最后一步乘法 5×12×17，请复算这一步（应为 1020）。",
                "diag-03-final-answer-only": "结果是 1020，但仅凭最终数值无法判断你的思路。请问你是怎么由 E-A、2E-A、-3E-A 不可逆推出特征值的？请写出这一关键步骤。",
                "diag-04-transfer-and-close": "结合上一道特征值题与本次换题作答，你已能正确运用行列式与线性无关判定并准确推导，本次诊断可以总结结束。",
                "diag-05-paraphrase-concept": "数值 1020 正确，但不可逆并不意味着矩阵 A 等于标量 1、2、-3，而是它们作为特征值使行列式为零，请再区分一下。",
                "diag-06-paraphrase-calc": "三个特征值 1, 2, -3 找对了，但在代入多项式算第三个特征值时把 2×(-3)^2+(-3)+2 算成了 15（应为 17），请复算并再乘一次。",
                "fast-02-followup-needs-context": "核对你刚才这道题的提交过程，特征值 5、12、17 没错，错在最后一步乘法 5×12×17 算成了 1040，正确应为 1020。",
            }
            target_reply = fake_replies.get(cid, "")
            expected_tool = "answer_followup" if cat == "single_hop_pair" else "explain_problem"

            class _DiagFakeModel:
                def __init__(self) -> None:
                    self._step = 0

                def bind_tools(self, tools: Any) -> "_DiagFakeModel":
                    return self

                async def ainvoke(self, messages: Any) -> Any:
                    nonlocal model_calls
                    model_calls += 1
                    self._step += 1
                    if self._step == 1:
                        args = (
                            {"question": case["query"], "target": "exercise", "intent": "check_process"}
                            if expected_tool == "answer_followup"
                            else {"mode": "new", "target": "current", "student_answer": case["query"][:200]}
                        )
                        return SimpleNamespace(
                            content="",
                            tool_calls=[{"id": f"call-{cid}", "name": expected_tool, "args": args}],
                            response_metadata={},
                            usage_metadata={"input_tokens": 300, "output_tokens": 40},
                        )
                    return SimpleNamespace(
                        content=target_reply,
                        tool_calls=[],
                        response_metadata={},
                        usage_metadata={"input_tokens": 350, "output_tokens": 60},
                    )

            sched = SchedulerAgent(model=_DiagFakeModel(), dynamic_tools=True)
            graph = DynamicReviewGraph(sched, executor)
            final_state = await graph.run(state)
            reply_text = str(final_state.get("assistant_reply") or "")
            if model_calls < 1 or not tracker["tools_called"]:
                passed = False
                reason = f"离线用例未实际执行模型与工具（model_calls={model_calls}）"
            else:
                passed, reason = _evaluate_live_case(
                    case, reply_text, tracker["tools_called"], model_calls, optimized=True
                )

        else:
            passed = False
            reason = f"未注册的评测类别：{cat}（禁止空通过）"
    except Exception as exc:
        passed = False
        reason = f"异常：{exc}"

    return {
        "id": cid,
        "source": case.get("source", "constructed"),
        "category": cat,
        "passed": passed,
        "reason": reason,
        "model_calls": model_calls,
        "latency_ms": int((time.monotonic() - started) * 1000),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R005 离线与实模评测命令")
    parser.add_argument("--mode", choices=("fake", "live"), default="fake")
    parser.add_argument("--extra-case", action="append", default=[])
    parser.add_argument("--budget", type=int, default=58)
    parser.add_argument("--env-file", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args(argv)

    payload = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = list(payload["cases"])
    for extra in args.extra_case:
        extra_data = json.loads(Path(extra).read_text(encoding="utf-8"))
        if isinstance(extra_data, dict) and "preview" in extra_data:
            cases.append(extra_data["preview"])
        elif isinstance(extra_data, dict):
            cases.append(extra_data)

    if args.mode == "live":
        out_path = Path(args.out) if args.out else None
        report = asyncio.run(
            _run_live_ab(cases, budget=args.budget, env_file=args.env_file, out_path=out_path)
        )
        print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
        print(f"budget_used={report['budget_used']}/{report['budget_limit']}")
        return 0

    results = [asyncio.run(_run_fake_case(case)) for case in cases]
    passed = sum(1 for r in results if r["passed"])
    failed = [r for r in results if not r["passed"]]
    summary = {
        "mode": "fake",
        "total": len(results),
        "passed": passed,
        "failed": len(failed),
        "failures": failed,
        "results": results,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
