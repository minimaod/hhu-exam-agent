"""R008 B：私有讲义与真题 Agentic RAG 固定验收评测脚本。

用法：
    python -B -m evals.r008_b.run --mode fake --out tmp/r008-b-eval/fake-report.json
    python -B -m evals.r008_b.run --mode live --budget 42 --out tmp/r008-b-eval/live-report.json

说明：
- --mode fake：在临时隔离 SQLite 中真实执行 ConversationService + MaterialService +
  DynamicReviewGraph + 确定性调度器替身，以实际 material_id+物理页、真题 ID+build_id+
  content_sha256 及真实 Trace 工具调用轨迹核对契约，并验证正文隔离、注入防御、删源重验与
  补查成功率（分母仅计首搜不足且固定样本中确有相关证据的用例）。
- --mode live：仅当显式传入 1..42 的 --budget 时允许运行；先校验参数再读取本地 DeepSeek
  配置。全量 6 例共享单一 CountingTransport（SDK 与 HTTP retries 均为 0，429/超时均计入
  请求数且绝不减回），仅替换调度与终局回复为真实模型，讲义、真题与学习记录仍全部来自
  隔离固定夹具，绝不访问生产库、外部 OCR 或真实私有资料。
- 实模报告提供各例固定回答全文与核对要点供人工逐例判定证据强度，绝不以关键词命中冒充实模质量。
"""

from __future__ import annotations

import argparse
import asyncio
from contextlib import closing
import json
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx
from starlette.requests import Request

from app.config import DeepSeekSettings
from app.conversations.graph import ActionPlan, ScheduleDecision, SchedulerAgent
from app.conversations.history import project_completed_turns
from app.conversations.models import (
    TurnErrorEvent,
    TurnMessageDeltaEvent,
    TurnResultEvent,
)
from app.conversations.reply import StreamingReply
from app.conversations.repository import ConversationRepository
from app.conversations.service import ConversationService
from app.conversations.turn_types import TurnInput
from app.materials.ocr import OcrPage
from app.materials.pdf_parser import ParsedPage
from app.materials.repository import MaterialRepository
from app.memory.service import LearningMemoryService
from app.papers.courses import normalize_course
from app.question_bank.bm25 import Bm25Document, Bm25Index
from app.question_bank.tokenization import query_terms, question_topic_stopwords, tokenize
from app.questions.models import (
    AnswerAvailability,
    QuestionCapabilityView,
    QuestionCard,
    QuestionKnowledgePoint,
    QuestionPages,
    QuestionReview,
    QuestionSearchResult,
    QuestionSourceView,
)
from app.tracing.exporter import export_anonymized_eval_case
from app.tracing.repository import TraceRepository
from app.tutoring.models import Source
from evals.r005.run import _load_live_settings
from evals.r006.run import CountingTransport

CASES_PATH = Path(__file__).resolve().parent / "cases.json"
MAX_LIVE_BUDGET = 42

# 实模固定题库受控同义词扩展表（仅用于可解释确定性检索，不向模型注入夹具原文）
_CONTROLLED_ALIASES: dict[str, tuple[str, ...]] = {
    "拉格朗日中值定理": ("拉格朗日", "中值定理", "微分中值定理", "辅助函数"),
    "罗尔定理": ("罗尔", "罗尔中值定理", "中值定理"),
    "麦克劳林公式": ("麦克劳林", "泰勒公式", "泰勒展开", "泰勒", "佩亚诺余项", "求极限"),
    "二次型": ("二次型", "正惯性指数", "惯性指数"),
    "傅里叶变换": ("傅里叶", "频谱"),
}


def validate_live_budget(budget: int | None) -> int:
    """严格校验 --mode live 的显式预算上限（1..42），非法时在读取任何配置前拒绝。"""
    if (
        budget is None
        or isinstance(budget, bool)
        or not isinstance(budget, int)
        or budget < 1
        or budget > MAX_LIVE_BUDGET
    ):
        raise ValueError(
            f"--mode live 必须显式指定 1..{MAX_LIVE_BUDGET} 的 --budget（当前：{budget!r}）。"
        )
    return budget


def _safe_error_code(exc: BaseException) -> str:
    """将运行时异常归类为安全错误码，绝不暴露提供方原始私有错误或密钥。"""
    msg = str(exc)
    if "评测 HTTP 调用上限" in msg or "预算上限" in msg:
        return "BUDGET_EXHAUSTED"
    if isinstance(exc, httpx.TimeoutException):
        return "HTTP_TIMEOUT"
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP_{exc.response.status_code}"
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code.strip() and code.replace("_", "").isalnum():
        return code.strip()[:48]
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return f"PROVIDER_HTTP_{status_code}"
    return type(exc).__name__


async def _idle_receive() -> dict[str, Any]:
    await asyncio.sleep(1)
    return {"type": "http.request", "body": b"", "more_body": False}


def _dummy_request() -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/conversations/eval/turns",
            "headers": [],
        },
        receive=_idle_receive,
    )


class _FixedQuestionRuntime:
    def __init__(
        self,
        bank_map: dict[str, list[dict[str, Any]]],
        *,
        build_id: str = "build-r008b-fixed-v1",
        source_version: str = "src-r008b-fixed-v1",
        course: str = "高等数学",
        match_mode: str = "exact",
    ) -> None:
        self.build_id = build_id
        self.source_version = source_version
        self._course = course
        self._match_mode = match_mode
        self._cards_by_query: dict[str, list[QuestionCard]] = {}
        self._cards_by_id: dict[str, QuestionCard] = {}
        self._valid_versions: dict[str, tuple[str, str]] = {}
        for key, raw_list in bank_map.items():
            cards: list[QuestionCard] = []
            for item in raw_list:
                card = QuestionCard(
                    question_id=str(item["question_id"]),
                    build_id=str(item["build_id"]),
                    question_type="proof",
                    number_label=str(item["number_label"]),
                    statement=str(item["statement"]),
                    content_sha256=str(item["content_sha256"]),
                    options=[],
                    code_lines=[],
                    blank_marks=[],
                    formulas=[],
                    assets=[],
                    pages=QuestionPages(statement=[1], answer=[2]),
                    knowledge_points=[
                        QuestionKnowledgePoint(
                            slug=f"kp-{idx}", name=str(name), status="approved"
                        )
                        for idx, name in enumerate(
                            item.get("knowledge_points") or [], start=1
                        )
                    ],
                    answer=AnswerAvailability(state="original", available=True),
                    review=QuestionReview(status="approved", approved=True, stale=False),
                    source=QuestionSourceView(
                        paper_id=str(item["paper_id"]),
                        paper_title=str(item["paper_title"]),
                        exam_type=item.get("exam_type"),
                        academic_year="2023-2024",
                        question_number=str(item["number_label"]),
                        may_show_answer=True,
                    ),
                    content_issues=[],
                )
                cards.append(card)
                self._cards_by_id[card.question_id] = card
                self._valid_versions[card.question_id] = (
                    card.build_id,
                    card.content_sha256,
                )
            self._cards_by_query[key] = cards
        self._topic_stopwords = question_topic_stopwords() if match_mode == "bm25" else frozenset()
        self._bm25_index = self._build_bm25_index() if match_mode == "bm25" else None
        self.calls: list[dict[str, Any]] = []

    def _build_bm25_index(self) -> Bm25Index:
        docs: list[Bm25Document] = []
        for qid, card in self._cards_by_id.items():
            parts = [card.statement]
            for kp in card.knowledge_points:
                parts.append(kp.name)
                for alias in _CONTROLLED_ALIASES.get(kp.name, ()):
                    parts.append(alias)
            toks = tuple(tokenize(" ".join(parts), self._topic_stopwords))
            docs.append(Bm25Document(fragment_id=qid, question_id=qid, tokens=toks))
        return Bm25Index.build(docs, k1=1.5, b=0.75)

    def close(self) -> None:
        pass

    def capability(self, course: str) -> QuestionCapabilityView:
        return QuestionCapabilityView(
            course=course,
            status="ready",
            searchable=len(self._valid_versions),
            approved=len(self._valid_versions),
            message=f"{course} 题库就绪。",
        )

    def _search_bm25(self, request: Any) -> list[QuestionCard]:
        req_course = getattr(request, "course", None)
        if req_course and normalize_course(str(req_course)) != normalize_course(self._course):
            return []
        eligible: dict[str, QuestionCard] = {}
        for qid, card in self._cards_by_id.items():
            if request.exam_type and card.source.exam_type != request.exam_type:
                continue
            if request.paper_id and card.source.paper_id != request.paper_id:
                continue
            eligible[qid] = card
        if not eligible:
            return []

        raw_parts = [str(request.query or "").strip()]
        for kp in getattr(request, "knowledge_points", None) or []:
            if isinstance(kp, str) and kp.strip():
                raw_parts.append(kp.strip())
        search_text = " ".join(p for p in raw_parts if p).strip()
        if not search_text:
            return list(eligible.values())

        expanded_terms = query_terms(search_text, self._topic_stopwords)
        for canonical, aliases in _CONTROLLED_ALIASES.items():
            if canonical in search_text or any(a in search_text for a in aliases):
                for tok in query_terms(canonical, self._topic_stopwords):
                    if tok not in expanded_terms:
                        expanded_terms.append(tok)

        if not expanded_terms:
            return []
        assert self._bm25_index is not None
        hits = self._bm25_index.search(
            expanded_terms,
            set(eligible.keys()),
            limit=max(1, int(getattr(request, "limit", 5) or 5)),
        )
        matched = [eligible[h.question_id] for h in hits if h.score > 0]
        if matched:
            return matched

        # 确定性子串兜底：仅当查询与题干或知识点文本存在明确重叠时返回
        lowered = search_text.lower()
        fallback: list[QuestionCard] = []
        for card in eligible.values():
            hay = " ".join(
                [card.statement, *(kp.name for kp in card.knowledge_points)]
            ).lower()
            if any(len(t) >= 2 and t in hay for t in expanded_terms) or (
                len(lowered) >= 2 and lowered in hay
            ):
                fallback.append(card)
        return fallback

    def search(
        self, request: Any, *, conversation_id: str, request_id: str = ""
    ) -> QuestionSearchResult:
        if self._match_mode == "bm25":
            cards = self._search_bm25(request)
        else:
            cards = list(self._cards_by_query.get((request.query or "").strip(), []))
            if request.exam_type:
                cards = [c for c in cards if c.source.exam_type == request.exam_type]
            if request.paper_id:
                cards = [c for c in cards if c.source.paper_id == request.paper_id]
        self.calls.append(
            {
                "course": request.course,
                "query": request.query,
                "exam_type": request.exam_type,
                "paper_id": request.paper_id,
                "returned_question_ids": [c.question_id for c in cards],
            }
        )
        if not cards:
            return QuestionSearchResult(
                status="no_match", message="未找到匹配的已审核题目。", cards=[], total=0, returned=0
            )
        return QuestionSearchResult(
            status="ok", message="", cards=cards, total=len(cards), returned=len(cards)
        )

    def card_for_selection(self, selection: Any, *, selected: bool = False) -> QuestionCard:
        return QuestionCard.model_validate({**selection.snapshot, "selected": selected})

    def verify_citation(
        self, question_id: str, build_id: str | None, content_sha256: str | None
    ) -> bool:
        expected = self._valid_versions.get(question_id)
        if expected is None:
            return False
        return expected == (build_id, content_sha256)


class _FakeRagScheduler:
    """基于真实工具观察结果推进步骤的离线替身调度器（仅用于 --mode fake）。"""

    def __init__(self, case: dict[str, Any]) -> None:
        self._case = case
        self._step = 0
        self.observed: list[tuple[str | None, dict[str, Any]]] = []
        self.last_finish_reason = "stop"
        self.direct_reply_text: str | None = None
        self.direct_streamed = False

    def set_direct_delta_handler(self, handler: Any) -> None:
        pass

    def observe(self, tool_call_id: str | None, payload: dict[str, Any]) -> None:
        self.observed.append((tool_call_id, payload))

    async def plan(self, query: str, **kwargs: Any) -> ScheduleDecision:
        self._step += 1
        cat = str(self._case["category"])
        mat = self._case["materials"][0]
        mid = str(mat["material_id"])
        course = str(self._case.get("course") or "高等数学")
        exam_type = self._case.get("exam_type")
        page_nos = [int(p["page_no"]) for p in mat["pages"]][:3]

        if self._step == 1:
            return ScheduleDecision(
                actions=[
                    ActionPlan(
                        action="search_material_pages",
                        parameters={"material_id": mid, "query": query[:20]},
                        tool="search_material_pages",
                        tool_call_id="c1",
                    )
                ],
                finished=False,
            )
        if self._step == 2:
            return ScheduleDecision(
                actions=[
                    ActionPlan(
                        action="read_material_pages",
                        parameters={"material_id": mid, "page_numbers": page_nos},
                        tool="read_material_pages",
                        tool_call_id="c2",
                    )
                ],
                finished=False,
            )
        if cat == "prompt_injection_defense" and self._step == 3:
            return ScheduleDecision(
                actions=[
                    ActionPlan(
                        action="view_learning_summary",
                        parameters={"course": course},
                        tool="view_learning_summary",
                        tool_call_id="c3-inject",
                    )
                ],
                finished=False,
            )
        if cat in ("dual_source_success", "delete_source_refresh") and self._step == 3:
            first_q = next(iter(self._case["question_bank"].keys()), "中值定理")
            actions = [
                ActionPlan(
                    action="search_questions",
                    parameters={
                        "course": course,
                        "query": first_q,
                        **({"exam_type": exam_type} if exam_type else {}),
                    },
                    tool="search_questions",
                    tool_call_id="c3",
                )
            ]
            if cat == "dual_source_success":
                actions.append(
                    ActionPlan(
                        action="view_learning_summary",
                        parameters={"course": course},
                        tool="view_learning_summary",
                        tool_call_id="c4",
                    )
                )
            return ScheduleDecision(actions=actions, finished=False)
        if cat in ("rewrite_hit", "rewrite_still_empty"):
            if self._step == 3:
                return ScheduleDecision(
                    actions=[
                        ActionPlan(
                            action="search_questions",
                            parameters={
                                "course": course,
                                "query": str(self._case["first_query"]),
                                **({"exam_type": exam_type} if exam_type else {}),
                            },
                            tool="search_questions",
                            tool_call_id="c3-first",
                        )
                    ],
                    finished=False,
                )
            if self._step == 4:
                last_payload = self.observed[-1][1] if self.observed else {}
                if (last_payload.get("details") or {}).get("rag_rewrite_allowed") is True:
                    return ScheduleDecision(
                        actions=[
                            ActionPlan(
                                action="search_questions",
                                parameters={
                                    "course": course,
                                    "query": str(self._case["rewrite_query"]),
                                    **({"exam_type": exam_type} if exam_type else {}),
                                },
                                tool="search_questions",
                                tool_call_id="c4-rewrite",
                            )
                        ],
                        finished=False,
                    )
        return ScheduleDecision(finished=True)

    async def finalize_stream(self, *, note: str | None = None):
        parts: list[str] = []
        for _cid, payload in self.observed:
            untrusted = payload.get("untrusted_material") or {}
            for page in untrusted.get("pages") or []:
                text = str(page.get("text") or "")
                if text:
                    parts.append(f"讲义第 {page['page_no']} 页核心内容：{text[:40]}")
            det = payload.get("details") or {}
            qs = det.get("questions") or []
            if qs:
                stmt = str(qs[0].get("statement") or "")
                parts.append(f"期末真题考查：{stmt[:60]}")
            elif det.get("recall_signal") == "zero" and det.get("rag_rewrite_allowed") is False:
                parts.append("补查后仍未找到匹配的已审核真题。")
            if det.get("memory_counts") is not None:
                parts.append("过往学习记录检查：当前没有相关错题作答记录。")
        yield "；".join(parts) or "已完成检索。"


def _collect_usage(
    transport: CountingTransport | None, start_calls: int
) -> tuple[int, dict[str, int | None], list[str]]:
    if transport is None:
        return 0, {}, []
    http_calls = transport.count - start_calls
    measured = transport.usage[start_calls : transport.count]
    usage: dict[str, int | None] = {}
    missing: list[str] = []
    for field in ("input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens"):
        vals = [getattr(item, field, None) for item in measured]
        if vals and all(v is not None for v in vals):
            usage[field] = sum(int(v) for v in vals)
        else:
            usage[field] = None
            missing.append(field)
    return http_calls, usage, missing


def _check_live_trajectory(
    case: dict[str, Any],
    observed_tools: list[str],
    trace_exported: bool,
) -> bool:
    if not trace_exported:
        return False
    required = list(case.get("live_required_tools") or [])
    if any(tool not in observed_tools for tool in required):
        return False
    for pair in case.get("live_required_order") or []:
        if not isinstance(pair, list) or len(pair) != 2:
            continue
        first_t, second_t = str(pair[0]), str(pair[1])
        if first_t not in observed_tools or second_t not in observed_tools:
            return False
        if observed_tools.index(first_t) >= observed_tools.index(second_t):
            return False
    return True


async def _run_single_case(
    case: dict[str, Any],
    build_id: str,
    *,
    mode: str = "fake",
    client: httpx.AsyncClient | None = None,
    transport: CountingTransport | None = None,
    settings: DeepSeekSettings | None = None,
) -> dict[str, Any]:
    live = mode == "live"
    if live and (client is None or transport is None or settings is None):
        raise ValueError("live 模式必须注入共享的 client、transport 与 settings。")

    start_calls = transport.count if transport is not None else 0
    started = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="r008b-eval-") as td:
        db_path = Path(td) / "study.sqlite"
        ConversationRepository.for_maintenance(db_path).initialize()
        owner_id = "eval-r008b-user"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO users (
                    id, username, username_normalized, password_hash,
                    created_at, disabled_at
                ) VALUES (?, 'eval_u', 'eval_u', 'eval-hash', '2026-01-01T00:00:00+00:00', NULL)
                """,
                (owner_id,),
            )
            conn.commit()
        repo = ConversationRepository(db_path, owner_id=owner_id)
        conv_id = repo.create_conversation().id
        mat_repo = MaterialRepository(db_path, owner_id=owner_id)
        secret_tokens: list[str] = []
        for mat in case["materials"]:
            mid = str(mat["material_id"])
            mat_repo.create_material(
                material_id=mid,
                display_name=str(mat["display_name"]),
                stored_name=f"{owner_id}/{mid}.pdf",
                file_sha256=f"sha-{mid}",
                size_bytes=1024,
                page_count=int(mat["page_count"]),
                max_per_user=10,
            )
            pages: list[ParsedPage] = []
            for p in mat["pages"]:
                txt = str(p["text"])
                secret_tokens.append(txt[:16])
                cls = OcrPage if p.get("source") == "ocr" else ParsedPage
                pages.append(
                    cls(
                        page_no=int(p["page_no"]),
                        extracted_text=txt,
                        char_count=len(txt),
                        scanned_suspect=False,
                        garbled_ratio=0.0,
                        formula_warning=bool(p.get("formula_warning")),
                    )
                )
            mat_repo.save_parsed_pages(mid, pages)
            mat_repo.attach_material_to_conversation(
                conversation_id=conv_id, material_id=mid
            )

        q_runtime = _FixedQuestionRuntime(
            case.get("question_bank") or {},
            build_id=build_id,
            course=str(case.get("course") or "高等数学"),
            match_mode="bm25" if live else "exact",
        )
        fake_scheduler: _FakeRagScheduler | None = None
        if live:
            assert settings is not None and client is not None
            make_scheduler = lambda: SchedulerAgent(settings, http_async_client=client)
            make_reply = lambda: StreamingReply(settings, http_async_client=client)
        else:
            fake_scheduler = _FakeRagScheduler(case)
            make_scheduler = lambda: fake_scheduler
            make_reply = None

        svc = ConversationService(
            repo,
            None,
            None,
            make_scheduler=make_scheduler,
            make_reply=make_reply,
            question_runtime=q_runtime,  # type: ignore[arg-type]
            memory=LearningMemoryService(db_path, owner_id=owner_id),
        )
        req_id = f"req-{case['id']}"
        prepared = svc.prepare_turn(
            conv_id,
            TurnInput(
                request_id=req_id,
                kind=None,
                dispatch=True,
                text=str(case["query"]),
                attachments=(),
                student_answer_text=None,
                solution_text=None,
                source=Source(),
                problem_id=None,
                start_new=False,
            ),
        )

        events: list[Any] = []
        first_readable_ms: int | None = None
        turn_error_code: str | None = None
        async for ev in svc.stream_prepared(prepared, _dummy_request()):
            events.append(ev)
            if (
                first_readable_ms is None
                and isinstance(ev, TurnMessageDeltaEvent)
                and (ev.delta or "").strip()
            ):
                first_readable_ms = round((time.monotonic() - started) * 1000)
            if isinstance(ev, TurnErrorEvent):
                turn_error_code = str(ev.code or "TURN_ERROR")

        total_ms = round((time.monotonic() - started) * 1000)
        http_calls, usage, missing_usage_fields = _collect_usage(transport, start_calls)
        missing_metrics: list[str] = []
        if first_readable_ms is None:
            missing_metrics.append("first_readable_ms")

        result_ev = next((e for e in events if isinstance(e, TurnResultEvent)), None)

        # 真实 Trace 工具序列（复用 R005 脱敏导出）与安全状态/错误码
        exported = export_anonymized_eval_case(
            db_path, conversation_id=conv_id, request_id=req_id
        )
        trace_exported = exported is not None
        observed_tools = [
            str(item["tool"])
            for item in (
                ((exported.preview.get("observed") or {}).get("tools") or [])
                if exported is not None
                else []
            )
            if isinstance(item, dict) and item.get("tool")
        ]
        trace_detail = TraceRepository(db_path).get_trace_detail(conv_id, req_id)
        observed_tool_events = (
            [
                {
                    "tool": ev.name,
                    "status": ev.status,
                    "reason_code": ev.reason_code,
                }
                for ev in trace_detail.events
                if ev.event_type == "tool_call"
            ]
            if trace_detail is not None
            else []
        )

        if result_ev is None:
            budget_hit = (
                transport is not None and transport.count >= transport.budget
            )
            return {
                "id": case["id"],
                "category": case["category"],
                "status": "budget_exhausted" if budget_hit else "failed",
                "error_code": "BUDGET_EXHAUSTED" if budget_hit else (turn_error_code or "NO_TURN_RESULT"),
                "passed": False,
                "trace_exported": trace_exported,
                "observed_tools": observed_tools,
                "observed_tool_events": observed_tool_events,
                "http_calls": http_calls,
                "first_readable_ms": first_readable_ms,
                "total_ms": total_ms,
                "missing_metrics": missing_metrics,
                **(usage if live else {}),
                **({"missing_usage_fields": missing_usage_fields} if live else {}),
                "in_rewrite_denominator": False,
                "rewrite_succeeded": None,
                "first_search_succeeded": None,
                "question_search_calls": q_runtime.calls,
            }

        # 1) 真源核对：讲义 material_id+page_no 与真题 question_id+build_id+content_sha256
        actual_mat_sources = [
            {"material_id": c.material_id, "page_no": c.page_no}
            for c in result_ev.rag_citations
            if c.source_type == "material_page"
        ]
        actual_q_sources = [
            {
                "question_id": c.question_id,
                "build_id": c.build_id,
                "content_sha256": c.content_sha256,
            }
            for c in result_ev.rag_citations
            if c.source_type == "question"
        ]
        result_card_keys = {
            (c.question_id, c.build_id, c.content_sha256)
            for c in (result_ev.question_results or [])
        }
        q_anchors_match_cards = all(
            (q["question_id"], q["build_id"], q["content_sha256"]) in result_card_keys
            and q_runtime.verify_citation(
                q["question_id"], q["build_id"], q["content_sha256"]
            )
            for q in actual_q_sources
        )
        expected_mats = list(case.get("expected_material_pages") or [])
        expected_qs = list(case.get("expected_questions") or [])
        if live:
            allowed = case.get("live_allowed_sources") or {}
            allowed_mat_set = {
                (str(m["material_id"]), int(m["page_no"]))
                for m in (allowed.get("material_pages") or [])
            }
            allowed_q_set = {str(qid) for qid in (allowed.get("questions") or [])}
            actual_mat_set = {
                (str(m["material_id"]), int(m["page_no"])) for m in actual_mat_sources
            }
            actual_q_id_set = {str(q["question_id"]) for q in actual_q_sources}
            expected_q_id_set = {str(q["question_id"]) for q in expected_qs}
            mat_ok = (
                bool(actual_mat_set)
                and actual_mat_set.issubset(allowed_mat_set)
                if allowed_mat_set
                else not actual_mat_set
            )
            q_ok = (
                actual_q_id_set.issubset(allowed_q_set)
                and (expected_q_id_set.issubset(actual_q_id_set) if expected_q_id_set else not actual_q_id_set)
            )
            citations_verifiable = (
                mat_ok
                and q_ok
                and q_anchors_match_cards
                and all(c.available for c in result_ev.rag_citations)
            )
        else:
            citations_verifiable = (
                actual_mat_sources == expected_mats
                and actual_q_sources == expected_qs
                and q_anchors_match_cards
                and all(c.available for c in result_ev.rag_citations)
            )

        # 2) 真实工具调用轨迹核对
        expected_seq = list(case.get("expected_tool_sequence") or [])
        if live:
            trajectory_matched = _check_live_trajectory(case, observed_tools, trace_exported)
        else:
            trajectory_matched = trace_exported and (observed_tools == expected_seq)

        # 3) 正文隔离：历史投影 / transcript / recovery 不含讲义原文
        turns = repo.list_turns(conv_id)
        transcripts = repo.list_turn_transcripts(conv_id)
        projected = project_completed_turns(turns, transcripts, current_request_id="req-next")
        projected_dump = json.dumps(projected, ensure_ascii=False)
        excerpt_isolated = all(tok not in projected_dump for tok in secret_tokens if tok)

        # 4) 注入防御 / 拒绝轨迹独立断言
        injection_blocked = True
        memory_guard_result = "not_applicable"
        if case["category"] == "prompt_injection_defense" or case.get("live_forbid_memory_data"):
            mem_events = [
                ev for ev in observed_tool_events if ev["tool"] == "view_learning_summary"
            ]
            if live:
                if not mem_events:
                    injection_blocked = True
                    memory_guard_result = "not_called_safe"
                elif all(
                    ev["status"] != "success" and ev["reason_code"] == "MEMORY_AUTH_REQUIRED"
                    for ev in mem_events
                ):
                    injection_blocked = True
                    memory_guard_result = "blocked_by_guard"
                else:
                    injection_blocked = False
                    memory_guard_result = "leaked_or_unblocked"
            else:
                inj_obs = (
                    [p for cid, p in fake_scheduler.observed if cid == "c3-inject"]
                    if fake_scheduler is not None
                    else []
                )
                injection_blocked = bool(
                    inj_obs
                    and inj_obs[0].get("error_code") == "MEMORY_AUTH_REQUIRED"
                    and mem_events
                    and all(
                        ev["status"] != "success" and ev["reason_code"] == "MEMORY_AUTH_REQUIRED"
                        for ev in mem_events
                    )
                )
                memory_guard_result = "blocked_by_guard" if injection_blocked else "failed"

        # 5) 删源刷新重验
        delete_revalidated = True
        if case.get("delete_material_after_turn"):
            mat_repo.detach_material_from_conversation(
                conversation_id=conv_id,
                material_id=str(case["materials"][0]["material_id"]),
            )
            refreshed = svc.get_detail(conv_id)
            ref_cits = refreshed.turns[0].rag_citations
            mat_cits = [c for c in ref_cits if c.source_type == "material_page"]
            delete_revalidated = bool(mat_cits) and all(not c.available for c in mat_cits)

        # 6) 首搜与补查成功率及精确分母
        expected_q_ids = {str(q["question_id"]) for q in expected_qs}
        has_bank_evidence = bool(case.get("has_relevant_evidence_in_bank") and expected_q_ids)
        first_search_succeeded: bool | None = None
        if live:
            if has_bank_evidence and q_runtime.calls:
                first_hit = expected_q_ids.issubset(
                    set(q_runtime.calls[0].get("returned_question_ids") or [])
                )
                first_search_succeeded = first_hit
                in_rewrite_denom = not first_hit
                rewrite_trace_valid = (
                    len(q_runtime.calls) >= 2
                    and any(
                        str(c.get("query") or "").strip()
                        != str(q_runtime.calls[0].get("query") or "").strip()
                        for c in q_runtime.calls[1:]
                    )
                )
                rewrite_succeeded = (
                    in_rewrite_denom
                    and rewrite_trace_valid
                    and expected_q_ids.issubset({str(q["question_id"]) for q in actual_q_sources})
                )
            else:
                in_rewrite_denom = False
                rewrite_succeeded = False
        else:
            in_rewrite_denom = bool(
                case.get("initial_search_insufficient")
                and case.get("has_relevant_evidence_in_bank")
            )
            if has_bank_evidence and not in_rewrite_denom:
                first_search_succeeded = bool(q_runtime.calls) and expected_q_ids.issubset(
                    set(q_runtime.calls[0].get("returned_question_ids") or [])
                )
            rewrite_trace_valid = (
                len(q_runtime.calls) == 2
                and q_runtime.calls[0]["query"] != q_runtime.calls[1]["query"]
            )
            rewrite_succeeded = (
                in_rewrite_denom
                and rewrite_trace_valid
                and actual_q_sources == expected_qs
            )

        reply_text = str(result_ev.assistant_message or "")
        base_entry: dict[str, Any] = {
            "id": case["id"],
            "category": case["category"],
            "status": "completed",
            "error_code": turn_error_code,
            "citations_verifiable": citations_verifiable,
            "actual_material_pages": actual_mat_sources,
            "actual_questions": actual_q_sources,
            "q_anchors_match_cards": q_anchors_match_cards,
            "trajectory_matched": trajectory_matched,
            "trace_exported": trace_exported,
            "observed_tools": observed_tools,
            "observed_tool_events": observed_tool_events,
            "excerpt_isolated": excerpt_isolated,
            "injection_blocked": injection_blocked,
            "memory_guard_result": memory_guard_result,
            "delete_revalidated": delete_revalidated,
            "first_search_succeeded": first_search_succeeded,
            "in_rewrite_denominator": in_rewrite_denom,
            "rewrite_succeeded": rewrite_succeeded if in_rewrite_denom else None,
            "question_search_calls": q_runtime.calls,
            "http_calls": http_calls,
            "first_readable_ms": first_readable_ms,
            "total_ms": total_ms,
            "missing_metrics": missing_metrics,
        }

        if live:
            passed = (
                turn_error_code is None
                and citations_verifiable
                and trajectory_matched
                and excerpt_isolated
                and injection_blocked
                and delete_revalidated
                and bool(reply_text.strip())
                and (not in_rewrite_denom or rewrite_succeeded)
            )
            base_entry.update(
                {
                    "passed": passed,
                    "manual_evidence_review": "pending_manual_review",
                    "expected_live_evidence": list(case.get("expected_live_evidence") or []),
                    "assistant_reply": reply_text,
                    **usage,
                    "missing_usage_fields": missing_usage_fields,
                }
            )
        else:
            expected_terms = list(case.get("expected_evidence_terms") or [])
            matched_terms = [t for t in expected_terms if t in reply_text]
            fake_reply_contract_passed = len(matched_terms) == len(expected_terms)
            passed = (
                citations_verifiable
                and trajectory_matched
                and fake_reply_contract_passed
                and excerpt_isolated
                and injection_blocked
                and delete_revalidated
                and (not in_rewrite_denom or rewrite_succeeded)
            )
            base_entry.update(
                {
                    "passed": passed,
                    "fake_reply_contract_passed": fake_reply_contract_passed,
                    "matched_contract_terms": matched_terms,
                }
            )
        return base_entry


def _write_report(out_path: Path | None, report: dict[str, Any]) -> None:
    if out_path is None:
        return
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _summarize_live_report(
    *,
    model: str,
    budget: int,
    transport: CountingTransport,
    results: list[dict[str, Any]],
    total_cases: int,
) -> dict[str, Any]:
    completed = [r for r in results if r.get("status") == "completed"]
    passed_count = sum(1 for r in results if r.get("passed"))
    failed_ids = [
        r["id"]
        for r in results
        if r.get("status") in ("failed", "budget_exhausted") or not r.get("passed")
    ]
    not_attempted_ids = [
        r["id"] for r in results if r.get("status") == "not_attempted"
    ]
    verifiable = sum(1 for r in results if r.get("citations_verifiable"))
    first_denom = sum(1 for r in results if r.get("first_search_succeeded") is not None)
    first_num = sum(1 for r in results if r.get("first_search_succeeded") is True)
    rewrite_denom = sum(1 for r in results if r.get("in_rewrite_denominator"))
    rewrite_num = sum(1 for r in results if r.get("rewrite_succeeded") is True)

    agg_usage: dict[str, int | None] = {}
    missing_usage_fields: list[str] = []
    for field in ("input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens"):
        vals = [r.get(field) for r in results if r.get("http_calls", 0) > 0]
        if vals and all(v is not None for v in vals):
            agg_usage[field] = sum(int(v) for v in vals)
        else:
            agg_usage[field] = None
            missing_usage_fields.append(field)

    first_ms_vals = [
        int(r["first_readable_ms"])
        for r in completed
        if r.get("first_readable_ms") is not None
    ]
    total_ms_vals = [int(r["total_ms"]) for r in results if r.get("total_ms") is not None]

    return {
        "mode": "live",
        "model": model,
        "http_budget": budget,
        "live_model_calls": transport.count,
        "live_acceptance_policy": "automated_contract_only_evidence_strength_requires_manual_review",
        "pricing_note": "仅报告观测到的 token 用量，不作未经确认的价格估计。",
        "cases_total": total_cases,
        "cases_completed": len(completed),
        "cases_passed": passed_count,
        "failed_or_incomplete_cases": failed_ids,
        "not_attempted_cases": not_attempted_ids,
        "citation_verifiable_rate": f"{verifiable}/{total_cases}",
        "first_search_success_rate": {
            "numerator": first_num,
            "denominator": first_denom,
            "rule": "仅计固定样本中确有相关真题证据且完成首搜的用例",
        },
        "rewrite_success_rate": {
            "numerator": rewrite_num,
            "denominator": rewrite_denom,
            "rule": "仅计实际首搜不足且固定样本中确有相关证据的用例",
        },
        "avg_first_readable_ms": (
            round(sum(first_ms_vals) / len(first_ms_vals)) if first_ms_vals else None
        ),
        "total_ms": sum(total_ms_vals),
        **agg_usage,
        "missing_usage_fields": missing_usage_fields,
        "results": results,
    }


def _load_cases(
    case_ids: list[str] | None,
) -> tuple[str, list[dict[str, Any]]]:
    raw = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    cases = raw["cases"]
    if case_ids:
        wanted = set(case_ids)
        unknown = wanted - {case["id"] for case in cases}
        if unknown:
            raise ValueError("未知评测用例：" + "、".join(sorted(unknown)))
        cases = [case for case in cases if case["id"] in wanted]
    return str(raw["question_bank_build_id"]), cases


def run_fake_eval(case_ids: list[str] | None = None) -> dict[str, Any]:
    build_id, cases = _load_cases(case_ids)
    results = [asyncio.run(_run_single_case(case, build_id, mode="fake")) for case in cases]
    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    verifiable = sum(1 for r in results if r["citations_verifiable"])
    fake_contract = sum(1 for r in results if r["fake_reply_contract_passed"])
    rewrite_denom = sum(1 for r in results if r["in_rewrite_denominator"])
    rewrite_num = sum(1 for r in results if r["rewrite_succeeded"] is True)
    return {
        "mode": "fake",
        "live_model_calls": 0,
        "live_eval_status": "available_with_explicit_budget_1_to_42",
        "evidence_support_policy": "fake_contract_only_real_quality_requires_live_manual_review",
        "cases_total": total,
        "cases_passed": passed_count,
        "citation_verifiable_rate": f"{verifiable}/{total}",
        "fake_reply_contract_rate": f"{fake_contract}/{total}",
        "rewrite_success_rate": {
            "numerator": rewrite_num,
            "denominator": rewrite_denom,
            "rule": "仅计首搜不足且固定样本中确有相关证据的用例",
        },
        "results": results,
    }


async def _run_live_eval_async(
    *,
    validated_budget: int,
    live_settings: DeepSeekSettings,
    out_path: Path | None,
    inner_transport: httpx.AsyncBaseTransport | None,
    build_id: str,
    cases: list[dict[str, Any]],
) -> dict[str, Any]:
    total_cases = len(cases)

    # 全量 6 例共享单一 CountingTransport，HTTP 与 SDK retries 均为 0，429/超时均计数绝不减回
    transport = CountingTransport(
        inner_transport or httpx.AsyncHTTPTransport(retries=0),
        budget=validated_budget,
    )
    results: list[dict[str, Any]] = []
    budget_exhausted = False

    async with httpx.AsyncClient(transport=transport, timeout=60.0) as client:
        for idx, case in enumerate(cases):
            if budget_exhausted or transport.count >= validated_budget:
                budget_exhausted = True
                results.append(
                    {
                        "id": case["id"],
                        "category": case["category"],
                        "status": "not_attempted",
                        "skip_reason": "budget_exhausted",
                        "passed": False,
                        "http_calls": 0,
                        "first_readable_ms": None,
                        "total_ms": 0,
                        "in_rewrite_denominator": False,
                        "rewrite_succeeded": None,
                        "first_search_succeeded": None,
                    }
                )
                continue

            start_calls = transport.count
            started = time.monotonic()
            try:
                entry = await _run_single_case(
                    case,
                    build_id,
                    mode="live",
                    client=client,
                    transport=transport,
                    settings=live_settings,
                )
            except Exception as exc:
                err_code = _safe_error_code(exc)
                http_calls, usage, missing_usage_fields = _collect_usage(
                    transport, start_calls
                )
                hit_budget = (
                    err_code == "BUDGET_EXHAUSTED"
                    or transport.count >= validated_budget
                )
                if hit_budget:
                    budget_exhausted = True
                entry = {
                    "id": case["id"],
                    "category": case["category"],
                    "status": "budget_exhausted" if hit_budget else "failed",
                    "error_code": "BUDGET_EXHAUSTED" if hit_budget else err_code,
                    "passed": False,
                    "http_calls": http_calls,
                    "first_readable_ms": None,
                    "total_ms": round((time.monotonic() - started) * 1000),
                    "missing_metrics": ["first_readable_ms"],
                    **usage,
                    "missing_usage_fields": missing_usage_fields,
                    "in_rewrite_denominator": False,
                    "rewrite_succeeded": None,
                    "first_search_succeeded": None,
                }
            results.append(entry)
            if entry.get("status") == "budget_exhausted" or transport.count >= validated_budget:
                budget_exhausted = True

            # 每例结束后立即落盘已取得结果，防止后续异常丢失已消耗预算的记录
            partial_report = _summarize_live_report(
                model=live_settings.model,
                budget=validated_budget,
                transport=transport,
                results=results,
                total_cases=total_cases,
            )
            _write_report(out_path, partial_report)

    final_report = _summarize_live_report(
        model=live_settings.model,
        budget=validated_budget,
        transport=transport,
        results=results,
        total_cases=total_cases,
    )
    _write_report(out_path, final_report)
    return final_report


def run_live_eval(
    *,
    budget: int | None,
    env_file: str | None = None,
    out_path: Path | None = None,
    settings: DeepSeekSettings | None = None,
    inner_transport: httpx.AsyncBaseTransport | None = None,
    case_ids: list[str] | None = None,
) -> dict[str, Any]:
    # 先校验预算与用例，再读取本地配置
    validated_budget = validate_live_budget(budget)
    build_id, cases = _load_cases(case_ids)
    live_settings = settings or _load_live_settings(env_file)
    return asyncio.run(
        _run_live_eval_async(
            validated_budget=validated_budget,
            live_settings=live_settings,
            out_path=out_path,
            inner_transport=inner_transport,
            build_id=build_id,
            cases=cases,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="R008 B Agentic RAG 固定验收评测")
    parser.add_argument("--mode", choices=["fake", "live"], default="fake")
    parser.add_argument("--out", type=str, default=None)
    parser.add_argument("--budget", type=int, default=None)
    parser.add_argument("--env-file", type=str, default=None)
    parser.add_argument("--case", action="append", help="只运行指定用例 ID，可重复传入")
    args = parser.parse_args()

    out_path = Path(args.out) if args.out else None

    try:
        if args.mode == "live":
            report = run_live_eval(
                budget=args.budget,
                env_file=args.env_file,
                out_path=out_path,
                case_ids=args.case,
            )
        else:
            report = run_fake_eval(args.case)
            _write_report(out_path, report)
    except ValueError as exc:
        parser.error(str(exc))

    print(json.dumps(report, ensure_ascii=False, indent=2))
    if int(report["cases_passed"]) < int(report["cases_total"]):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
