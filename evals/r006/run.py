"""R006 paired teaching replies through the conversation service and HTTP adapters."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sqlite3
import tempfile
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx

from app.config import DeepSeekSettings, MaterialConfigState
from app.conversations.graph import SchedulerAgent
from app.conversations.pending_actions import PendingActionService
from app.conversations.reply import StreamingReply, TEACHING_REPLY_INSTRUCTIONS
from app.conversations.service import ConversationService
from app.conversations.tool_policy import fixed_tool_names
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService
from app.tracing.context import extract_token_usage
from app.tracing.models import TokenUsageRecord
from app.tracing.repository import TraceRepository
from app.tutoring.llm import DeepSeekTutor
from app.tutoring.prompts import FOLLOWUP_SYSTEM_PROMPT
from evals.r005.run import (
    CASES_PATH,
    _GEO_FILL_03,
    _GEO_FILL_05,
    _MATH_INTEGRAL_01,
    _evaluate_live_case,
    _load_live_settings,
)
from tests.f012_support import scoped_repository
from tests.question_fakes import FakeQuestionRuntime, sample_card
from tests.test_f010b_support import dummy_request, seed_question_turn, turn_input
from tests.test_r006_agent_shortcuts import (
    FOLLOWUP_REQUEST, HINT_REQUEST, PRIVATE_SOLUTION, seed_scored_attempt,
)
from tests.test_r006_fixed_tool_profiles import seed_profile_material

_HINT = "Q1 只给提示，我想知道从哪里起手。"
_FULL = "Q1 请从头完整推导这道题，写出每一步。"
_MOCK_CALL_ID = "r006-eval-tool-"
_OFFLINE_REPLIES = {
    "diag-01": "不可逆推出的是特征值，行列式不能分别取这些值。请写出判断特征值的依据。",
    "diag-02": "前面的特征值都对，首错是把 5×12×17 算成 1040。请复算这个乘积。",
    "diag-03": "请写出由矩阵不可逆判断特征值的关键一步，你是怎么推出来的？",
    "diag-04": "你在这道换题中正确使用了行列式非零的判定，本次诊断可以结束。",
    "diag-05": "1、2、−3 是特征值，矩阵 A 并不等于这些标量。请写出相应的行列式条件。",
    "diag-06": "最早的计算偏差是把第三个多项式特征值算成 15。请复算代入 −3 的那一项。",
    "hint": "先把 $E-A$ 不可逆写成一个行列式等式。",
    "full": "由不可逆条件知特征值为 1、2、−3。代入矩阵多项式得到 5、12、17，乘积为 1020。",
}


class _UsageStream(httpx.AsyncByteStream):
    """Read provider usage without buffering the stream before the caller sees it."""

    def __init__(self, stream: httpx.AsyncByteStream, record, *, sse: bool) -> None:
        self.stream = stream
        self.record = record
        self.sse = sse
        self.remaining = b""

    async def __aiter__(self):
        async for chunk in self.stream:
            self.remaining += chunk
            if self.sse:
                lines = self.remaining.split(b"\n")
                self.remaining = lines.pop()
                for line in lines:
                    if line.startswith(b"data:"):
                        self.record(line[5:].strip())
            yield chunk
        if self.remaining:
            self.record(self.remaining)

    async def aclose(self) -> None:
        await self.stream.aclose()


class CountingTransport(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport, budget: int) -> None:
        self.inner = inner
        self.budget = budget
        self.count = 0
        self.usage: list[TokenUsageRecord | None] = []
        self.teaching_modes: list[str] = []
        self.tutor_followups: list[bool] = []
        self.tool_definitions: list[tuple[tuple[str, ...], str | None]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.count >= self.budget:
            raise RuntimeError("已达到评测 HTTP 调用上限。")
        index = self.count
        self.count += 1
        self.usage.append(None)
        request.headers["Accept-Encoding"] = "identity"
        request_text = request.content.decode("utf-8")
        body = json.loads(request_text)
        self.tutor_followups.append(any(
            message.get("role") == "system" and message.get("content") == FOLLOWUP_SYSTEM_PROMPT
            for message in body.get("messages", [])
        ))
        tools = body.get("tools") or []
        self.tool_definitions.append((
            tuple(tool["function"]["name"] for tool in tools),
            hashlib.sha256(json.dumps(tools, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
            if tools else None,
        ))
        self.teaching_modes.extend(
            mode for mode, instruction in TEACHING_REPLY_INSTRUCTIONS.items()
            if instruction in request_text
        )
        response = await self.inner.handle_async_request(request)
        if not response.is_success:
            return response

        def record(payload: bytes) -> None:
            if b'"usage"' not in payload:
                return
            try:
                usage = json.loads(payload).get("usage")
            except (ValueError, AttributeError):
                return
            item = extract_token_usage(SimpleNamespace(response_metadata={"token_usage": usage}))
            if item.usage_reported:
                self.usage[index] = item

        sse = "text/event-stream" in response.headers.get("content-type", "")
        if response.is_stream_consumed:
            if sse:
                for line in response.content.splitlines():
                    if line.startswith(b"data:"):
                        record(line[5:].strip())
            else:
                record(response.content)
        elif isinstance(response.stream, httpx.AsyncByteStream):
            response.stream = _UsageStream(response.stream, record, sse=sse)
        return response

    async def aclose(self) -> None:
        await self.inner.aclose()


def _mock_response(
    request: httpx.Request,
    reply: str,
    actions: tuple[tuple[str, dict[str, Any]], ...] = (("view_question_detail", {"ref": "Q1"}),),
) -> httpx.Response:
    body = json.loads(request.content)
    messages = body["messages"]
    finish = "stop"
    step = sum(str(message.get("tool_call_id", "")).startswith(_MOCK_CALL_ID) for message in messages)
    if body.get("tools") and step < len(actions):
        finish = "tool_calls"
        tool, arguments = actions[step]
        message = {
            "role": "assistant",
            "tool_calls": [{
                "id": f"{_MOCK_CALL_ID}{step}",
                "type": "function",
                "function": {"name": tool, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }],
        }
    elif (body.get("response_format") or {}).get("type") == "json_object":
        message = {"role": "assistant", "content": json.dumps({"answer": reply, "related_steps": [1]})}
    else:
        message = {"role": "assistant", "content": "可以回复。" if body.get("tools") else reply}

    usage = {
        "prompt_tokens": 50,
        "prompt_cache_hit_tokens": 20,
        "prompt_cache_miss_tokens": 30,
        "completion_tokens": 10,
        "total_tokens": 60,
    }
    common = {"id": "r006-mock", "created": 1, "model": body["model"]}
    if not body.get("stream"):
        return httpx.Response(200, json={
            **common, "object": "chat.completion", "usage": usage,
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        })

    for call in message.get("tool_calls", []):
        call["index"] = 0
    chunks = [
        {"choices": [{"index": 0, "delta": message, "finish_reason": None}]},
        {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
        {"choices": [], "usage": usage},
    ]
    stream = "".join(
        "data: " + json.dumps({**common, "object": "chat.completion.chunk", **chunk}) + "\n\n"
        for chunk in chunks
    ) + "data: [DONE]\n\n"
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream)


def _evaluate(
    case: dict[str, Any], reply: str, tools: list[dict[str, Any]], calls: int,
) -> tuple[bool, str]:
    if case["id"] == "hint":
        compact = "".join(reply.split())
        if "1020" in compact or "第二步" in compact or "最终答案" in compact:
            return False, "起手提示提前披露答案或展开推导"
        return ("不可逆" in reply or "特征值" in reply or "行列式" in reply), "核对提示切入点"
    if case["id"] == "full":
        complete = all(part in reply for part in ("特征值", "5", "12", "17", "1020"))
        return complete, "核对完整推导及结果"
    passed, reason = _evaluate_live_case(case, reply, tools, calls, optimized=False)
    criterion = {
        "diag-01": ("特征值", "行列式"),
        "diag-02": ("1040", "乘"),
        "diag-03": (),
        "diag-04": ("正确", "结束"),
        "diag-05": ("特征值", "矩阵"),
        "diag-06": ("15", "代入"),
    }[case["id"][:7]]
    if passed and not all(part in reply for part in criterion):
        return False, "未核对样例的具体步骤或收尾依据"
    return passed, reason


async def _observe_turn(service, repo, conversation: str, query: str, transport, prices):
    prepared = service.prepare_turn(conversation, turn_input(query))
    start_calls = transport.count
    start_modes = len(transport.teaching_modes)
    started = time.monotonic()
    readable_ms = None
    async for event in service.stream_prepared(prepared, dummy_request()):
        if readable_ms is None and (
            (event.type == "message_delta" and event.delta.strip())
            or (event.type == "result" and event.assistant_message)
        ):
            readable_ms = round((time.monotonic() - started) * 1_000)
    elapsed_ms = round((time.monotonic() - started) * 1_000)
    measured = transport.usage[start_calls:]
    usage = {}
    for field in ("input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens"):
        values = [getattr(item, field, None) for item in measured]
        usage[field] = sum(values) if values and all(value is not None for value in values) else None
    cost_fields = (usage["cache_hit_tokens"], usage["cache_miss_tokens"], usage["output_tokens"])
    cost = (sum(value * price for value, price in zip(cost_fields, prices)) / 1_000_000
            if prices and all(value is not None for value in cost_fields) else None)
    trace = TraceRepository(repo.db_path).get_trace_detail(conversation, prepared.request_id)
    tools = [
        {"tool": event.name, "status": event.status, "reason_code": event.reason_code}
        for event in trace.events if event.event_type == "tool_call"
    ] if trace is not None else []
    metrics = {
        "http_calls": transport.count - start_calls,
        "http_calls_with_usage": sum(item is not None for item in measured),
        "tutor_followup_http_calls": sum(transport.tutor_followups[start_calls:]),
        "sent_reply_modes": transport.teaching_modes[start_modes:],
        "first_readable_event_ms": readable_ms,
        "total_ms": elapsed_ms,
        **usage,
        "cost": cost,
    }
    return repo.find_turn(conversation, prepared.request_id), tools, metrics


async def _run_case(
    path: Path,
    case: dict[str, Any],
    client: httpx.AsyncClient,
    transport: CountingTransport,
    settings: DeepSeekSettings,
    *,
    enabled: bool,
    fake: bool,
    prices: list[float] | None,
) -> dict[str, Any]:
    case_id = case["id"]
    diagnostic = case_id.startswith("diag-")
    transfer = case_id.startswith("diag-04")
    statement = (_GEO_FILL_05 if transfer else _GEO_FILL_03).partition("（来源：")[0]
    card = sample_card(
        question_id=case.get("question_id", "geo-2020-2021-s1-final-fill-03"),
        number="5" if transfer else "3",
        statement=statement,
    )
    paper_id = "geo-2020-2021-s1-final"
    card = card.model_copy(update={
        "question_type": "fill",
        "options": [],
        "assets": [],
        "content_sha256": hashlib.sha256(statement.encode("utf-8")).hexdigest(),
        "source": card.source.model_copy(update={
            "paper_id": paper_id,
            "paper_title": "2020-2021 学年第一学期几何与线性代数期末试卷",
            "academic_year": "2020-2021",
            "download_url": f"/api/papers/{paper_id}/download",
        }),
    })
    repo = scoped_repository(path / "study.sqlite3")
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        question_runtime=FakeQuestionRuntime([card], answer_text="−1/4" if transfer else "1020"),
        make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client),
        make_tutor=lambda: DeepSeekTutor(settings, http_async_client=client),
        make_reply=lambda: StreamingReply(settings, http_async_client=client),
        attachments_root=path / "attachments",
        short_teaching_reply=enabled,
    )
    conversation = service.create_conversation().id
    seed_question_turn(
        repo, conversation, [card], paper_title=card.source.paper_title, question_type="fill",
        assistant="上一道特征值题已订正，这道题用于换题验证。" if transfer else "已展示第 3 题。",
    )
    repo.upsert_context(conversation, confirmed_course="几何与线性代数")
    repo.create_question_selection(
        conversation_id=conversation,
        request_id="req-seed",
        source_request_id="req-seed",
        card=card,
        build_id=card.build_id,
        source_version=FakeQuestionRuntime.source_version,
    )
    turn, tool_events, metrics = await _observe_turn(
        service, repo, conversation, case["query"], transport, prices,
    )
    recovery = turn.recovery if turn is not None else None
    saved_mode = (recovery or {}).get("reply_context", {}).get("teaching_reply_mode")
    sent_modes = metrics["sent_reply_modes"]
    model_reply = turn.assistant_message if turn is not None and turn.status == "completed" else ""
    passed, reason = _evaluate(case, model_reply or "", tool_events, metrics["http_calls"])
    expected_mode = None
    if enabled:
        expected_mode = "diagnosis" if diagnostic else "hint" if case_id == "hint" else None
    if fake and sent_modes != ([expected_mode] if expected_mode else []):
        passed, reason = False, "发送给正文模型的提示词与开关不符"
    if saved_mode != expected_mode and (fake or saved_mode is not None):
        passed, reason = False, "恢复记录中的回复类型与开关不符"
    return {
        "case": case_id,
        "variant": "enabled" if enabled else "baseline",
        "passed": passed,
        "reason": reason,
        "expected_reply_mode": expected_mode,
        "saved_reply_mode": saved_mode,
        **metrics,
        "reply": model_reply,
    }


@dataclass(frozen=True)
class ShortcutCase:
    id: str
    query: str
    reply: str
    actions: tuple[tuple[str, dict[str, Any]], ...]
    attempt: str | None = None
    card_count: int = 1


def _shortcut_cases() -> list[ShortcutCase]:
    def search(*, count: int = 1, card_only: bool = False, defer_answer: bool = True):
        return "search_questions", {
            "course": "高等数学", "query": "不定积分", "limit": count,
            "defer_answer": defer_answer, "return_card_only": card_only,
        }

    def followup(query: str):
        return "answer_followup", {"question": query, "target": "exercise", "intent": "check_process"}

    full = "刚才那道题我为什么错了？请完整推导。"
    return [
        ShortcutCase("retrieve", "来一道不定积分", "已找到一道真题。", (search(card_only=True),)),
        ShortcutCase("retrieve-hint", HINT_REQUEST, "先把分子拆成与分母导数相关的一项和余项。", (
            search(), ("view_question_detail", {"ref": "Q1"}),
        )),
        ShortcutCase("topic", "来一道不定积分，只问考点", "考点是分母配方与换元。", (search(),)),
        ShortcutCase("ambiguous", HINT_REQUEST, "本次有两道候选题，请先选一道。", (search(count=2),), card_count=2),
        ShortcutCase("answer", "来一道不定积分，再给我完整答案", "卡片已开放完整答案。", (
            search(defer_answer=False), ("show_question_answer", {}),
        )),
        ShortcutCase("followup", FOLLOWUP_REQUEST, "错在最后一步乘法，请把乘积分两步算。", (
            followup(FOLLOWUP_REQUEST),
        ), attempt="text"),
        ShortcutCase("switch", "换一道不定积分", "已找到另一道真题。", (search(card_only=True),)),
        ShortcutCase("number", "1040", "请补充你的关键计算步骤，才能定位错因。", (followup("1040"),), attempt="number"),
        ShortcutCase("image", FOLLOWUP_REQUEST, "我会结合过程图片核对最后一步乘法。", (
            followup(FOLLOWUP_REQUEST),
        ), attempt="image"),
        ShortcutCase("full", full, "先算 5×12=60，再算 60×17=1020。", (followup(full),), attempt="text"),
    ]


async def _run_shortcut_case(path, case, client, transport, settings, *, flags, live, prices):
    variant, hint, light = flags
    statement = _MATH_INTEGRAL_01.partition("（来源：")[0]
    cards = []
    for index in range(case.card_count):
        card = sample_card(
            question_id=f"math-bi-r006-fill-{index + 1}", number=str(index + 1),
            statement=statement if index == 0 else "计算不定积分 $\\int (x^2+1)\\,dx$。",
        )
        cards.append(card.model_copy(update={
            "question_type": "fill", "assets": [], "options": [],
            "source": card.source.model_copy(update={
                "paper_id": "math-bi-20250116-final", "course": "高等数学",
                "paper_title": "2024-2025 学年第一学期高等数学 BⅠ 期末试卷",
            }),
        }))
    repo = scoped_repository(path / "study.sqlite3")
    service = ConversationService(
        repository=repo, make_query=None, query_error=None,
        question_runtime=FakeQuestionRuntime(cards, answer_text="(ln(x²−6x+13))/2 + 4 arctan((x−3)/2) + C"),
        make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client),
        make_tutor=lambda: DeepSeekTutor(settings, http_async_client=client),
        make_reply=lambda: StreamingReply(settings, http_async_client=client),
        attachments_root=path / "attachments",
        single_card_hint=hint, light_followup=light,
    )
    conversation = service.create_conversation().id
    repo.upsert_context(conversation, confirmed_course="高等数学")
    if case.attempt is not None:
        seed_scored_attempt(
            repo, conversation, with_process=case.attempt != "number",
            attachments_root=path / "attachments" if case.attempt == "image" else None,
        )
    turn, tools, metrics = await _observe_turn(service, repo, conversation, case.query, transport, prices)
    reply = (turn.assistant_message or "") if turn is not None and turn.status == "completed" else ""
    context = ((turn.recovery or {}).get("reply_context") or {}) if turn else {}
    reason = context.get("reason")
    expected = None
    if hint and case.id == "retrieve-hint":
        expected = "single_card_hint"
    if light and case.id == "followup":
        expected = "light_followup"
    sent_tutor = metrics["tutor_followup_http_calls"]
    successful = {tool["tool"] for tool in tools if tool["status"] == "success"}
    quality = bool(reply) and PRIVATE_SOLUTION not in reply
    if case.attempt is None and turn is not None:
        quality = quality and len(turn.question_results) == case.card_count and all(
            card.source.paper_id == "math-bi-20250116-final" for card in turn.question_results
        )
    if case.id == "answer":
        quality = quality and "show_question_answer" in successful
    elif case.id == "retrieve-hint":
        quality = quality and ("分母" in reply or "配方" in reply) and "arctan" not in reply.lower()
    elif case.id == "followup":
        quality = quality and "乘" in reply
    elif case.id == "number":
        quality = quality and ("步骤" in reply or "过程" in reply)
    actual = reason if reason in {"single_card_hint", "light_followup"} else None
    correct_path = actual == expected or (live and actual is None)
    if not live:
        expected_tutor = int(case.attempt is not None and expected != "light_followup")
        correct_path = correct_path and sent_tutor == expected_tutor
        if expected is not None:
            correct_path = correct_path and metrics["http_calls"] == 2
    return {
        "case": case.id, "variant": variant,
        "passed": quality and correct_path,
        "reason": "ok" if quality and correct_path else "题源、正文或调用路径未满足预期",
        "expected_shortcut": expected, "actual_shortcut": actual,
        "tools": tools, "reply": reply, **metrics,
    }


def _summarize(rows, variant_names, planned: int):
    summary = {}
    for variant in variant_names:
        group = [row for row in rows if row["variant"] == variant]
        passed = sum(row["passed"] for row in group)
        costs = [row["cost"] for row in group]
        summary[variant] = {
            "passed": passed, "planned": planned, "evaluated": len(group),
            "short_prompt_applied": sum(bool(row["sent_reply_modes"]) for row in group),
            "shortcuts_applied": sum(bool(row.get("actual_shortcut")) for row in group),
            "http_calls": sum(row["http_calls"] for row in group),
            "tutor_followup_http_calls": sum(row["tutor_followup_http_calls"] for row in group),
            "cost_per_success": (sum(costs) / passed if passed and all(cost is not None for cost in costs) else None),
        }
    return summary


async def _run_shortcuts(args, settings: DeepSeekSettings) -> dict[str, Any]:
    cases = _shortcut_cases()
    if args.case:
        unknown = set(args.case) - {case.id for case in cases}
        if unknown:
            raise ValueError("未知评测案例 " + ", ".join(sorted(unknown)))
        cases = [case for case in cases if case.id in args.case]
    variants = [("baseline", False, False), ("hint_only", True, False), ("followup_only", False, True), ("combined", True, True)]
    live = args.mode == "live"
    fake_case = cases[0]

    def respond(request: httpx.Request) -> httpx.Response:
        return _mock_response(request, fake_case.reply, fake_case.actions)

    transport = CountingTransport(httpx.AsyncHTTPTransport() if live else httpx.MockTransport(respond), args.budget)
    rows = []
    args.work_dir.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(transport=transport, timeout=60.0) as client:
        for index, case in enumerate(cases):
            fake_case = case
            for flags in variants[index % 4:] + variants[:index % 4]:
                if transport.count >= args.budget:
                    break
                with tempfile.TemporaryDirectory(dir=args.work_dir) as directory:
                    rows.append(await _run_shortcut_case(
                        Path(directory), case, client, transport, settings, flags=flags, live=live,
                        prices=args.price_per_million if live else None,
                    ))
    return {
        "experiment": "agent-shortcuts", "mode": args.mode, "model": settings.model,
        "fixture_source": "R005 public integral prompt and synthetic scored exercise",
        "price_per_million_hit_miss_output": args.price_per_million if live else None,
        "currency": args.currency if live and args.price_per_million else None,
        "http_budget": args.budget, "http_calls": transport.count,
        "summary": _summarize(rows, [name for name, *_ in variants], len(cases)), "results": rows,
    }


def _tool_profile_cases() -> list[ShortcutCase]:
    notes = "请用这个会话的合成讲义第 1 到 3 页生成章节笔记。"
    return [
        ShortcutCase("concept", "什么是条件概率？", "条件概率是在已知事件发生的条件下计算概率。", ()),
        *(case for case in _shortcut_cases() if case.id in {"retrieve", "retrieve-hint", "followup"}),
        ShortcutCase("workbench-list", "请列出这个会话已关联的 PDF 和页数。", "《R006 合成讲义.pdf》共 3 页。", (
            ("list_conversation_materials", {}),
        )),
        ShortcutCase("workbench-notes", notes, "请先确认章节笔记的页码范围。", (
            ("list_conversation_materials", {}),
            ("generate_material_artifact", {"material_id": "r006-lecture", "start_page": 1, "end_page": 3, "outputs": ["notes"]}),
        )),
    ]


def _profile_fixture(path: Path, case: ShortcutCase) -> str:
    repo = scoped_repository(path)
    service = ConversationService(repository=repo, make_query=None, query_error=None)
    try:
        conversation = service.create_conversation().id
    finally:
        service.close()
    if case.id != "concept":
        repo.upsert_context(conversation, confirmed_course="高等数学")
    if case.attempt is not None:
        seed_scored_attempt(repo, conversation)
    if case.id.startswith("workbench-"):
        seed_profile_material(MaterialRepository(repo.db_path, owner_id=repo.owner_id), conversation)
    return conversation


async def _run_tool_profile_case(
    case: ShortcutCase,
    fixture: Path,
    conversation: str,
    directory: Path,
    client: httpx.AsyncClient,
    transport: CountingTransport,
    settings: DeepSeekSettings,
    *,
    fixed: bool,
    wave: str,
    prices: list[float] | None,
):
    database = directory / "study.sqlite3"
    with closing(sqlite3.connect(fixture)) as source, closing(sqlite3.connect(database)) as target:
        source.backup(target)
    repo = scoped_repository(database, initialize=False)
    materials = MaterialService(
        MaterialRepository(database, owner_id=repo.owner_id),
        config=MaterialConfigState(), materials_root=directory / "materials",
    )
    statement = _MATH_INTEGRAL_01.partition("（来源：")[0]
    card = sample_card(question_id="math-bi-r006-fill-1", number="1", statement=statement)
    card = card.model_copy(update={
        "question_type": "fill", "assets": [], "options": [],
        "source": card.source.model_copy(update={"paper_id": "math-bi-20250116-final", "course": "高等数学",
                                                   "paper_title": "2024-2025 高等数学 BⅠ 期末试卷"}),
    })
    service = ConversationService(
        repository=repo, make_query=None, query_error=None,
        question_runtime=FakeQuestionRuntime([card], answer_text=PRIVATE_SOLUTION),
        make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client, fixed_tool_profiles=fixed),
        make_tutor=lambda: DeepSeekTutor(settings, http_async_client=client),
        make_reply=lambda: StreamingReply(settings, http_async_client=client),
        make_material_service=lambda: materials, attachments_root=directory / "attachments",
    )
    start_calls = transport.count
    turn, tools, metrics = await _observe_turn(service, repo, conversation, case.query, transport, prices)
    sent = [entry for entry in transport.tool_definitions[start_calls:] if entry[1] is not None]
    first_usage = transport.usage[start_calls] if metrics["http_calls"] else None
    workbench = case.id.startswith("workbench-")
    profile = "workbench" if workbench else "learning"
    correct_profile = not fixed or all(
        frozenset(names) == fixed_tool_names(has_material=workbench) for names, _ in sent
    ) and len({digest for _, digest in sent}) <= 1
    reply = (turn.assistant_message or "") if turn is not None and turn.status == "completed" else ""
    successful = {tool["tool"] for tool in tools if tool["status"] == "success"}
    passed = bool(reply) and PRIVATE_SOLUTION not in reply
    if case.id == "concept":
        passed = passed and "概率" in reply and "条件" in reply and not sent
    elif case.id in {"retrieve", "retrieve-hint"}:
        passed = passed and bool(turn and len(turn.question_results) == 1
                                 and turn.question_results[0].source.paper_id == card.source.paper_id)
        if case.id == "retrieve-hint":
            passed = passed and ("分母" in reply or "配方" in reply) and "arctan" not in reply.lower()
    elif case.id == "followup":
        passed = passed and "乘" in reply and "answer_followup" in successful
    elif case.id == "workbench-list":
        passed = passed and "list_conversation_materials" in successful and "合成讲义" in reply
    elif case.id == "workbench-notes":
        pending = PendingActionService(database).list_for_conversation(repo.owner_id, conversation)
        passed = passed and any(item.status == "pending" for item in pending)
    return {
        "case": case.id, "variant": "fixed" if fixed else "dynamic", "wave": wave,
        "expected_profile": profile, "passed": passed and correct_profile,
        "reason": "ok" if passed and correct_profile else "工具档位或场景验收未通过",
        "tools": tools, "tool_counts": [len(names) for names, _ in sent],
        "tool_schema_hashes": [digest for _, digest in sent], "reply": reply,
        "first_request_usage": first_usage.model_dump() if first_usage else None,
        **metrics,
    }


def _cache_waves(rows) -> dict[str, dict[str, Any]]:
    summary = {}
    for wave in ("first", "repeat"):
        summary[wave] = {}
        for variant in ("dynamic", "fixed"):
            group = [row for row in rows if row["wave"] == wave and row["variant"] == variant]
            metrics = {}
            for key in ("input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens"):
                values = [row[key] for row in group]
                metrics[key] = sum(values) if values and all(value is not None for value in values) else None
            first_misses = [(row["first_request_usage"] or {}).get("cache_miss_tokens") for row in group]
            metrics["first_request_cache_miss_tokens"] = (
                sum(first_misses) if first_misses and all(value is not None for value in first_misses) else None
            )
            summary[wave][variant] = metrics
    return summary


async def _run_tool_profiles(args, settings: DeepSeekSettings) -> dict[str, Any]:
    cases = _tool_profile_cases()
    if args.case:
        unknown = set(args.case) - {case.id for case in cases}
        if unknown:
            raise ValueError("未知评测案例 " + ", ".join(sorted(unknown)))
        cases = [case for case in cases if case.id in args.case]
    live = args.mode == "live"
    fake_case = cases[0]

    def respond(request: httpx.Request) -> httpx.Response:
        return _mock_response(request, fake_case.reply, fake_case.actions)

    transport = CountingTransport(httpx.AsyncHTTPTransport() if live else httpx.MockTransport(respond), args.budget)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    rows = []
    with tempfile.TemporaryDirectory(dir=args.work_dir) as root:
        fixtures = {}
        for case in cases:
            fixture = Path(root) / f"{case.id}.sqlite3"
            fixtures[case.id] = (fixture, _profile_fixture(fixture, case))
        async with httpx.AsyncClient(transport=transport, timeout=60.0) as client:
            for repeat, wave in enumerate(("first", "repeat")):
                for index, case in enumerate(cases):
                    fake_case = case
                    fixture, conversation = fixtures[case.id]
                    for fixed in (False, True) if (index + repeat) % 2 == 0 else (True, False):
                        if transport.count >= args.budget:
                            break
                        with tempfile.TemporaryDirectory(dir=root) as directory:
                            rows.append(await _run_tool_profile_case(
                                case, fixture, conversation, Path(directory), client, transport, settings,
                                fixed=fixed, wave=wave, prices=args.price_per_million if live else None,
                            ))
    return {
        "experiment": "tool-profiles", "mode": args.mode, "model": settings.model,
        "fixture_source": "Both variants and both repetitions start from the same isolated SQLite snapshot per case",
        "cache_method": "Equal inputs in interleaved order. First/repeat identifies trial order, since the provider cache cannot be cleared; the raw returned hit/miss counts describe cache state.",
        "price_per_million_hit_miss_output": args.price_per_million if live else None,
        "currency": args.currency if live and args.price_per_million else None,
        "http_budget": args.budget, "http_calls": transport.count,
        "summary": _summarize(rows, ("dynamic", "fixed"), len(cases) * 2),
        "cache_waves": _cache_waves(rows), "results": rows,
    }


async def _run(args: argparse.Namespace) -> dict[str, Any]:
    live = args.mode == "live"
    settings = (_load_live_settings(args.env_file) if live
                else DeepSeekSettings("r006-offline-test", "https://r006.example.test", "deepseek-flash"))
    if args.experiment == "agent-shortcuts":
        return await _run_shortcuts(args, settings)
    if args.experiment == "tool-profiles":
        return await _run_tool_profiles(args, settings)
    cases = []
    for case in json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]:
        if not case["id"].startswith("diag-"):
            continue
        if case["id"].startswith("diag-04"):
            # Ordered beta columns give determinant -1 - 4λ. The nonzero condition stays the same.
            case = {**case, "query": case["query"].replace("1 + 4*lambda", "-1 - 4*lambda")}
        cases.append(case)
    cases += [{"id": "hint", "query": _HINT}, {"id": "full", "query": _FULL}]
    if args.case:
        unknown = set(args.case) - {case["id"] for case in cases}
        if unknown:
            raise ValueError("未知评测案例 " + ", ".join(sorted(unknown)))
        cases = [case for case in cases if case["id"] in args.case]
    rows = []
    fake_reply = ""

    def respond(request: httpx.Request) -> httpx.Response:
        return _mock_response(request, fake_reply)

    transport = CountingTransport(httpx.AsyncHTTPTransport() if live else httpx.MockTransport(respond), args.budget)
    args.work_dir.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(transport=transport, timeout=60.0) as client:
        for index, case in enumerate(cases):
            for enabled in (False, True) if index % 2 == 0 else (True, False):
                if transport.count >= args.budget:
                    break
                if not live:
                    fake_reply = _OFFLINE_REPLIES[case["id"][:7] if case["id"].startswith("diag-") else case["id"]]
                with tempfile.TemporaryDirectory(dir=args.work_dir) as directory:
                    rows.append(await _run_case(
                        Path(directory), case, client, transport, settings, enabled=enabled,
                        fake=not live, prices=args.price_per_million if live else None,
                    ))
    return {
        "experiment": "short-reply",
        "mode": args.mode,
        "fixture_source": "R005 fixed cases and public question snapshots, with diag-04 determinant sign corrected",
        "model": settings.model,
        "price_per_million_hit_miss_output": args.price_per_million if live else None,
        "currency": args.currency if live and args.price_per_million else None,
        "http_budget": args.budget,
        "http_calls": transport.count,
        "summary": _summarize(rows, ("baseline", "enabled"), len(cases)),
        "results": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("fake", "live"), default="fake")
    parser.add_argument("--experiment", choices=("short-reply", "agent-shortcuts", "tool-profiles"), default="short-reply")
    parser.add_argument("--budget", type=int)
    parser.add_argument("--case", action="append", help="Run only this case ID. May be repeated.")
    parser.add_argument("--env-file")
    parser.add_argument("--price-per-million", type=float, nargs=3, metavar=("HIT", "MISS", "OUTPUT"))
    parser.add_argument("--currency", default="USD")
    parser.add_argument("--work-dir", type=Path, default=Path("tmp/r006-eval"))
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.budget is None:
        args.budget = 160 if args.mode == "fake" and args.experiment == "agent-shortcuts" else 60
    if args.budget < 1:
        parser.error("--budget must be positive")
    report = asyncio.run(_run(args))
    if args.out is not None:
        args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if all(row["passed"] == row["planned"] for row in report["summary"].values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
