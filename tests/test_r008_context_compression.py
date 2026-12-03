"""R008 A：上下文语义压缩与去重回归测试（全离线隔离）。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from app.config import DeepSeekSettings
from app.conversations import schema
from app.conversations.compression import (
    COMPRESS_MAX_INPUT_CHARS,
    ContextCompressor,
    ContextSummaryPayload,
    compute_source_fingerprint,
    format_compression_input,
    plan_compression,
)
from app.conversations.graph import SchedulerAgent
from app.conversations.history import build_history_with_coverage, project_completed_turns
from app.conversations.models import (
    ActionResultItem,
    ExerciseEvaluation,
    ExerciseView,
    Turn,
)
from app.conversations.reply import StreamingReply
from app.conversations.repository import ConversationRepository
from app.conversations.service import ConversationService
from app.quota.errors import QuotaError
from app.quota.gate import UsageGate, UsageLimits
from app.quota.transport import QuotaTransport, bind_actor
from app.tracing.exporter import export_anonymized_eval_case
from app.tracing.repository import TraceRepository
from tests.f012_support import scoped_repository
from tests.test_f010b_support import dummy_request, turn_input


def _seed_completed_turn(
    repo: ConversationRepository,
    conversation_id: str,
    *,
    request_id: str,
    query: str,
    assistant_message: str,
    composite_results: list[ActionResultItem] | None = None,
    exercise: ExerciseView | None = None,
    evaluation: ExerciseEvaluation | None = None,
) -> None:
    repo.start_turn(conversation_id, request_id, query, kind="dynamic")
    repo.complete_dynamic_turn(
        conversation_id=conversation_id,
        request_id=request_id,
        kind="dynamic",
        assistant_message=assistant_message,
        composite_results=composite_results or [],
        exercise=exercise,
        evaluation=evaluation,
    )


def _fake_llm_response(
    content: str,
    *,
    input_tokens: int = 120,
    output_tokens: int = 40,
    cache_hit: int = 60,
    cache_miss: int = 60,
) -> SimpleNamespace:
    return SimpleNamespace(
        content=content,
        response_metadata={
            "finish_reason": "stop",
            "model_name": "deepseek-flash",
            "token_usage": {
                "prompt_tokens": input_tokens,
                "completion_tokens": output_tokens,
                "prompt_cache_hit_tokens": cache_hit,
                "prompt_cache_miss_tokens": cache_miss,
            },
        },
        usage_metadata={
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "input_token_details": {
                "cache_read": cache_hit,
                "prompt_cache_miss_tokens": cache_miss,
            },
        },
    )


class _RecordingCompressor:
    """可记录每次输入、控制返回或抛错的离线压缩替身。"""

    def __init__(
        self,
        *,
        payload_factory=None,
        error: Exception | None = None,
    ) -> None:
        self.calls: list[dict[str, Any]] = []
        self._payload_factory = payload_factory
        self._error = error

    async def compress(
        self,
        *,
        previous_summary_json: str | None,
        blocks: list[dict[str, Any]],
        covered_until_seq: int,
        next_version: int,
        covered_blocks: list[dict[str, Any]] | None = None,
    ) -> tuple[ContextSummaryPayload, str, int]:
        formatted = format_compression_input(previous_summary_json, blocks)
        self.calls.append(
            {
                "previous_summary_json": previous_summary_json,
                "seqs": [b["seq"] for b in blocks],
                "covered_until_seq": covered_until_seq,
                "next_version": next_version,
                "formatted_input": formatted,
            }
        )
        if self._error is not None:
            raise self._error
        if self._payload_factory is not None:
            payload = self._payload_factory(previous_summary_json, blocks, next_version)
        else:
            payload = ContextSummaryPayload(
                discussed_topics=["罗尔定理", "拉格朗日中值定理"],
                student_blockers=["容易混淆先检查连续可导还是端点函数值相等"],
                conclusions=["先检查闭区间连续、开区间可导，再验证 f(a)=f(b) 决定用罗尔还是拉格朗日"],
                open_items=["做一道构造辅助函数应用罗尔定理的例题"],
            )
        from app.conversations.compression import render_summary_text

        rendered = render_summary_text(
            payload, covered_until_seq=covered_until_seq, summary_version=next_version
        )
        return payload, rendered, len(formatted)


class _CapturingScheduler:
    """捕获传入调度器的 history 与 recent_turns_summary，并直接返回终局回复。"""

    def __init__(self, reply: str = "先检查闭区间连续、开区间可导，再看端点值 f(a)=f(b)。") -> None:
        self.captured: list[dict[str, Any]] = []
        self._reply = reply
        self.direct_reply_text: str | None = None
        self.direct_streamed: bool = False
        self.last_tool_names: list[str] = []
        self._messages: list[Any] | None = None

    def set_direct_delta_handler(self, handler) -> None:
        self._handler = handler

    async def plan(self, query: str, **kwargs: Any):
        from app.conversations.graph import ScheduleDecision

        self.captured.append({"query": query, **kwargs})
        self.direct_reply_text = self._reply
        return ScheduleDecision(assistant_reply=self._reply, finished=True)


# ---------------------------------------------------------------------------
# 1. 消除重复上下文（A.1）
# ---------------------------------------------------------------------------


def test_dedup_eliminates_duplicate_recent_summary_but_keeps_reply_material(tmp_path: Path) -> None:
    repo = scoped_repository(tmp_path / "study.sqlite3")
    scheduler = _CapturingScheduler()
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler,
        dedup_recent_summary=True,
        context_compression=False,
    )
    cid = service.create_conversation().id
    for i in range(1, 4):
        _seed_completed_turn(
            repo,
            cid,
            request_id=f"req-{i}",
            query=f"第 {i} 轮问题：罗尔定理条件是什么？",
            assistant_message=f"第 {i} 轮回答：闭区间连续、开区间可导且 f(a)=f(b)。",
        )

    async def _run():
        prepared = service.prepare_turn(cid, turn_input("那拉格朗日中值定理呢？"))
        events = [e async for e in service.stream_prepared(prepared, dummy_request())]
        return prepared, events

    prepared, events = asyncio.run(_run())
    assert any(e.type == "result" for e in events)
    assert len(scheduler.captured) == 1
    call = scheduler.captured[0]
    # 调度器已拿到 3 轮 history，recent_turns_summary 不再重复发送这 3 轮。
    assert len(call["history"]) == 6
    assert call["recent_turns_summary"] == ""

    # 独立 /reply 重生成路径依赖的完整 recent_summary 仍保留。
    full_recent = service._recent_turns_summary(cid)
    assert "第 1 轮问题" in full_recent
    assert "第 3 轮问题" in full_recent

    # 未被覆盖的轮次在 exclude_request_ids 之外时仍被保留。
    partial_recent = service._recent_turns_summary(
        cid, exclude_request_ids={"req-1", "req-2", prepared.request_id}
    )
    assert "第 3 轮问题" in partial_recent
    assert "第 1 轮问题" not in partial_recent


def test_baseline_flag_preserves_legacy_duplicate_recent_summary(tmp_path: Path) -> None:
    repo = scoped_repository(tmp_path / "study.sqlite3")
    scheduler = _CapturingScheduler()
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler,
        dedup_recent_summary=False,
        context_compression=False,
    )
    cid = service.create_conversation().id
    _seed_completed_turn(
        repo,
        cid,
        request_id="req-1",
        query="区分罗尔和拉格朗日",
        assistant_message="罗尔需要 f(a)=f(b)，拉格朗日不需要。",
    )

    async def _run():
        prepared = service.prepare_turn(cid, turn_input("再说一下柯西中值定理"))
        return [e async for e in service.stream_prepared(prepared, dummy_request())]

    asyncio.run(_run())
    call = scheduler.captured[0]
    assert len(call["history"]) == 2
    assert "区分罗尔和拉格朗日" in call["recent_turns_summary"]


# ---------------------------------------------------------------------------
# 2. 按块压缩、连续两次压缩、复用、超长输入保护（A.2）
# ---------------------------------------------------------------------------


def test_chunked_compression_twice_and_reuse(tmp_path: Path) -> None:
    repo = scoped_repository(tmp_path / "study.sqlite3")
    compressor = _RecordingCompressor(
        payload_factory=lambda prev, blocks, ver: ContextSummaryPayload(
            discussed_topics=["罗尔定理", "拉格朗日中值定理"] + ([f"阶段{ver}主题"] if ver > 1 else []),
            student_blockers=["仍需练习辅助函数构造"],
            conclusions=[
                "先检查闭区间连续、开区间可导，再看 f(a)=f(b)",
                *(["已纠正：拉格朗日不需要 f(a)=f(b)"] if ver >= 2 else []),
            ],
            open_items=["完成一道中值定理证明题"],
        )
    )
    scheduler = _CapturingScheduler()
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler,
        make_compressor=lambda: compressor,
        dedup_recent_summary=True,
        context_compression=True,
        compress_trigger_turns=10,
        compress_trigger_chars=8000,
        compress_recent_keep_turns=4,
    )
    cid = service.create_conversation().id

    # 先写入 9 轮（低于 10 轮水位）：不应触发压缩。
    for i in range(1, 10):
        _seed_completed_turn(
            repo,
            cid,
            request_id=f"req-{i}",
            query=f"第 {i} 轮讨论高数概念",
            assistant_message=f"第 {i} 轮详细解释。",
        )

    async def _ask(text: str):
        prepared = service.prepare_turn(cid, turn_input(text))
        return [e async for e in service.stream_prepared(prepared, dummy_request())]

    # 写入 9 轮后发起第 10 轮：主回复落盘时达到 10 轮水位，触发第 1 次后置压缩（覆盖 1..6 轮，保留 7..10 轮）。
    # 当前第 10 轮主回复本身不承诺已使用本次新生成的摘要。
    asyncio.run(_ask("第 10 轮提问"))
    assert len(compressor.calls) == 1
    assert compressor.calls[0]["seqs"] == [1, 2, 3, 4, 5, 6]
    assert compressor.calls[0]["previous_summary_json"] is None
    assert "早期对话语义摘要" not in scheduler.captured[-1]["history"][0]["content"]
    saved_v1 = repo.get_context_summary(cid)
    assert saved_v1 is not None
    assert saved_v1.summary_version == 1
    assert saved_v1.covered_until_seq == 6

    # 第 11 轮提问：直接复用已落盘的 v1 摘要，调度器 history 第 0 条为语义摘要，无重复 recent_summary，且不再触发新压缩。
    asyncio.run(_ask("第 11 轮提问：我们一开始说先检查哪个条件？"))
    assert len(compressor.calls) == 1
    last_call = scheduler.captured[-1]
    assert "早期对话语义摘要" in last_call["history"][0]["content"]
    assert last_call["recent_turns_summary"] == ""

    # 补齐第 12..15 轮（共 15 轮完成，未覆盖 7..15 共 9 轮 < 10），发第 16 轮主回复落盘后未覆盖达 10 轮，触发第 2 次后置压缩！
    for i in range(12, 16):
        _seed_completed_turn(
            repo,
            cid,
            request_id=f"req-extra-{i}",
            query=f"第 {i} 轮：纠正一下，拉格朗日不需要端点相等",
            assistant_message=f"第 {i} 轮确认纠正。",
        )

    asyncio.run(_ask("第 16 轮：继续巩固中值定理"))
    assert len(compressor.calls) == 2
    assert compressor.calls[1]["seqs"] == [7, 8, 9, 10, 11, 12]
    assert compressor.calls[1]["previous_summary_json"] is not None
    saved_v2 = repo.get_context_summary(cid)
    assert saved_v2 is not None
    assert saved_v2.summary_version == 2
    assert saved_v2.covered_until_seq == 12
    assert "已纠正：拉格朗日不需要 f(a)=f(b)" in saved_v2.summary_text

    # 第 17 轮直接复用 v2，不再调用压缩器。
    asyncio.run(_ask("第 17 轮：总结一下目前结论和待办"))
    assert len(compressor.calls) == 2
    assert "v2" in scheduler.captured[-1]["history"][0]["content"]


def test_long_single_turn_triggers_char_threshold_and_respects_input_cap(tmp_path: Path) -> None:
    repo = scoped_repository(tmp_path / "study.sqlite3")
    compressor = _RecordingCompressor()
    scheduler = _CapturingScheduler()
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler,
        make_compressor=lambda: compressor,
        compress_trigger_turns=10,
        compress_trigger_chars=4000,
        compress_recent_keep_turns=4,
    )
    cid = service.create_conversation().id
    # 写入 5 轮（< 10 轮），每轮规范化投影约 900 字，加上第 6 轮后总字符超 4,000 水位。
    huge_text = "微积分推导步骤说明" * 400
    for i in range(1, 6):
        _seed_completed_turn(
            repo,
            cid,
            request_id=f"req-long-{i}",
            query=f"第 {i} 轮超长问题：" + huge_text,
            assistant_message=f"第 {i} 轮超长回复：" + huge_text,
        )

    async def _run():
        prepared = service.prepare_turn(cid, turn_input("请回顾前面核心结论"))
        return [e async for e in service.stream_prepared(prepared, dummy_request())]

    asyncio.run(_run())
    assert len(compressor.calls) == 1
    assert compressor.calls[0]["seqs"] == [1, 2]
    assert len(compressor.calls[0]["formatted_input"]) <= COMPRESS_MAX_INPUT_CHARS


# ---------------------------------------------------------------------------
# 3. 持久化、并发 CAS、降级、v15→v16 迁移、重启、来源失效、删除与跨账号（A.3）
# ---------------------------------------------------------------------------


def test_compression_failure_and_quota_exceeded_degrade_gracefully(tmp_path: Path) -> None:
    repo = scoped_repository(tmp_path / "study.sqlite3")
    scheduler = _CapturingScheduler(reply="降级后依然正常作答。")
    failing_compressor = _RecordingCompressor(
        error=QuotaError("MODEL_QUOTA_EXCEEDED", "今日站内模型额度已用尽。")
    )
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler,
        make_compressor=lambda: failing_compressor,
        compress_trigger_turns=5,
        compress_recent_keep_turns=2,
    )
    cid = service.create_conversation().id
    for i in range(1, 6):
        _seed_completed_turn(
            repo, cid, request_id=f"req-{i}", query=f"问题 {i}", assistant_message=f"回答 {i}"
        )

    async def _run():
        prepared = service.prepare_turn(cid, turn_input("额度不足时主对话不能挂"))
        events = [e async for e in service.stream_prepared(prepared, dummy_request())]
        return prepared, events

    prepared, events = asyncio.run(_run())
    result_events = [e for e in events if e.type == "result"]
    assert len(result_events) == 1
    assert "降级后依然正常作答" in (result_events[0].assistant_message or "")
    # Trace 中应记录压缩失败状态，不含摘要正文。
    trace = TraceRepository(repo.db_path).get_trace_detail(cid, prepared.request_id)
    assert trace is not None
    comp_events = [
        ev for ev in trace.events if ev.event_type == "stage" and ev.name == "context_compress"
    ]
    assert len(comp_events) == 1
    assert comp_events[0].status == "failed"
    assert comp_events[0].public_meta.get("phase") == "post_turn"


def test_concurrent_cas_prevents_stale_overwrite_and_cross_account_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    repo_a = scoped_repository(db_path, owner_id="user-a")
    repo_b = scoped_repository(db_path, owner_id="user-b", initialize=False)
    cid = repo_a.create_conversation().id

    # 先写入覆盖到第 12 轮的 v1。
    saved_1, ok_1 = repo_a.save_context_summary(
        cid,
        covered_until_seq=12,
        covered_until_request_id="req-12",
        source_fingerprint="fp-12",
        summary_json='{"conclusions":["新结论"]}',
        summary_text="新摘要",
        compressed_turns_count=12,
        expected_version=0,
    )
    assert ok_1 and saved_1 is not None and saved_1.summary_version == 1

    # 迟到的旧压缩任务（只覆盖到第 6 轮）尝试覆盖：必须被拒绝！
    saved_stale, ok_stale = repo_a.save_context_summary(
        cid,
        covered_until_seq=6,
        covered_until_request_id="req-6",
        source_fingerprint="fp-6",
        summary_json='{"conclusions":["旧结论"]}',
        summary_text="旧摘要",
        compressed_turns_count=6,
        expected_version=0,
    )
    assert not ok_stale
    assert saved_stale is not None
    assert saved_stale.covered_until_seq == 12
    assert saved_stale.summary_text == "新摘要"

    # 跨账号 B 不可读、不可写 A 的摘要。
    assert repo_b.get_context_summary(cid) is None
    saved_b, ok_b = repo_b.save_context_summary(
        cid,
        covered_until_seq=20,
        covered_until_request_id="req-20",
        source_fingerprint="fp-20",
        summary_json='{"conclusions":["篡改"]}',
        summary_text="篡改",
        compressed_turns_count=20,
    )
    assert not ok_b and saved_b is None
    assert repo_a.get_context_summary(cid).summary_text == "新摘要"


def test_v15_migration_restart_source_invalidation_and_cascade_delete(tmp_path: Path) -> None:
    db_path = tmp_path / "v15_copy.sqlite3"
    # 1. 先建一个真实的 v15 隔离数据库（直接调用内部 _create_v14 + _migrate_v14_to_v15）。
    conn = schema._open(db_path)
    try:
        schema._create_v14(conn)
        schema._migrate_v14_to_v15(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
        assert schema._is_compatible_v15(conn)
        # 插入一个旧用户和旧会话，验证迁移不丢数据。
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            "VALUES ('u-v15', 'alice', 'alice', 'hash', '2026-11-29T00:00:00+00:00', 'invited')"
        )
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at, owner_id) "
            "VALUES ('c-v15', '旧高数会话', '2026-11-29T00:00:00+00:00', '2026-11-29T00:00:00+00:00', 'u-v15')"
        )
        conn.commit()
    finally:
        conn.close()

    # 2. 执行 initialize_database 迁移 v15 → v16。
    schema.initialize_database(db_path)
    conn = schema._open(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        assert schema._is_compatible_v16(conn)
    finally:
        conn.close()

    # 3. 写入摘要并模拟“重启续读”（重新构造 Repository）。
    repo1 = ConversationRepository(db_path, owner_id="u-v15")
    for i in range(1, 5):
        _seed_completed_turn(
            repo1, "c-v15", request_id=f"r-{i}", query=f"q-{i}", assistant_message=f"a-{i}"
        )
    blocks = project_completed_turns(
        repo1.list_turns("c-v15"), repo1.list_turn_transcripts("c-v15"), current_request_id="r-cur"
    )
    fp = compute_source_fingerprint(blocks[:2])
    repo1.save_context_summary(
        "c-v15",
        covered_until_seq=2,
        covered_until_request_id="r-2",
        source_fingerprint=fp,
        summary_json='{"conclusions":["重启续读结论"]}',
        summary_text="【早期对话语义摘要】重启续读结论",
        compressed_turns_count=2,
    )

    repo2 = ConversationRepository(db_path, owner_id="u-v15")
    reloaded = repo2.get_context_summary("c-v15")
    assert reloaded is not None and "重启续读结论" in reloaded.summary_text
    plan_ok = plan_compression(blocks, reloaded, trigger_turns=10, recent_keep_turns=2)
    assert plan_ok.valid_summary is not None

    # 4. 来源失效：篡改原轮次 request_id 导致指纹不匹配，自动识别为 stale 并忽略。
    tampered_blocks = [{**blocks[0], "request_id": "r-tampered"}, *blocks[1:]]
    plan_stale = plan_compression(tampered_blocks, reloaded, trigger_turns=10, recent_keep_turns=2)
    assert plan_stale.valid_summary is None
    assert plan_stale.stale_summary is not None

    # 5. 会话删除：外键 ON DELETE CASCADE 自动清理摘要行。
    repo2.delete_conversation_with_attachments("c-v15")
    assert repo2.get_context_summary("c-v15") is None
    conn = schema._open(db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM conversation_context_summaries WHERE conversation_id = 'c-v15'"
        ).fetchone()[0]
        assert count == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. 答案门禁、计费来源与 Trace 脱敏导出（A.4）
# ---------------------------------------------------------------------------


def test_answer_gate_prevents_secret_solution_from_entering_compressor(tmp_path: Path) -> None:
    repo = scoped_repository(tmp_path / "study.sqlite3")
    compressor = _RecordingCompressor()
    scheduler = _CapturingScheduler()
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler,
        make_compressor=lambda: compressor,
        compress_trigger_turns=5,
        compress_recent_keep_turns=2,
    )
    cid = service.create_conversation().id

    secret_answer = "SECRET_PRIVATE_SOLUTION_999888"
    _seed_completed_turn(
        repo,
        cid,
        request_id="req-secret",
        query="请看第 3 题答案",
        assistant_message=f"完整参考答案是 {secret_answer}",
        composite_results=[
            ActionResultItem(
                action="view_question_answer",
                status="success",
                message="已查看第 3 题答案",
                details={"number_label": "3"},
            )
        ],
    )
    for i in range(2, 6):
        _seed_completed_turn(
            repo, cid, request_id=f"req-{i}", query=f"概念问题 {i}", assistant_message=f"解释 {i}"
        )

    async def _run():
        prepared = service.prepare_turn(cid, turn_input("继续复习"))
        return [e async for e in service.stream_prepared(prepared, dummy_request())]

    asyncio.run(_run())
    assert len(compressor.calls) == 1
    assert secret_answer not in compressor.calls[0]["formatted_input"]


def test_compressor_billing_quota_trace_and_anonymized_export(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    repo = scoped_repository(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(model_requests=10, site_requests=100, images=10),
    )

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        is_compress = (body.get("response_format") or {}).get("type") == "json_object"
        if is_compress:
            content = json.dumps(
                {
                    "discussed_topics": ["中值定理"],
                    "student_blockers": ["条件顺序易混"],
                    "conclusions": ["先连续可导再看端点值"],
                    "open_items": ["做例题"],
                    "source_pointers": [
                        {"type": "turn", "seq": 1, "request_id": "req-1", "label": "首轮"}
                    ],
                },
                ensure_ascii=False,
            )
        else:
            content = "根据早期结论，你应该先检查闭区间连续和开区间可导。"
        usage = {
            "prompt_tokens": 100,
            "prompt_cache_hit_tokens": 40,
            "prompt_cache_miss_tokens": 60,
            "completion_tokens": 25,
            "total_tokens": 125,
        }
        common = {"id": "r008-mock", "created": 1, "model": body["model"]}
        if body.get("stream"):
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {"choices": [], "usage": usage},
            ]
            stream = "".join(
                "data: " + json.dumps({**common, "object": "chat.completion.chunk", **chunk}) + "\n\n"
                for chunk in chunks
            ) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream)
        return httpx.Response(
            200,
            json={
                **common,
                "object": "chat.completion",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": usage,
            },
        )

    transport = QuotaTransport(gate, inner=httpx.MockTransport(_mock_handler))
    settings = DeepSeekSettings("r008-test-key", "https://r008.example.test", "deepseek-flash")

    async def _run():
        async with httpx.AsyncClient(transport=transport) as client:
            service = ConversationService(
                repository=repo,
                make_query=None,
                query_error=None,
                make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client),
                make_compressor=lambda: ContextCompressor(settings, http_async_client=client),
                make_reply=lambda: StreamingReply(settings, http_async_client=client),
                billing_source="personal",
                compress_trigger_turns=5,
                compress_recent_keep_turns=2,
            )
            cid = service.create_conversation().id
            for i in range(1, 6):
                _seed_completed_turn(
                    repo, cid, request_id=f"req-{i}", query=f"问题 {i}", assistant_message=f"回答 {i}"
                )
            prepared = service.prepare_turn(cid, turn_input("我们一开始说先检查什么？"))
            with bind_actor(
                repo.owner_id,
                request_id=prepared.request_id,
                conversation_id=cid,
                billing_source="personal",
            ):
                events = [e async for e in service.stream_prepared(prepared, dummy_request())]
            return cid, prepared, events

    cid, prepared, events = asyncio.run(_run())
    assert any(e.type == "result" for e in events)

    # 1. 计费来源与额度账本：压缩调用 + 调度调用均记在 personal 来源下（共 2 次）。
    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT billing_source, request_id FROM model_usage_events WHERE conversation_id = ?",
            (cid,),
        ).fetchall()
        assert len(rows) == 2
        assert all(row[0] == "personal" for row in rows)
    finally:
        conn.close()

    # 2. Trace 记录：包含 context_compress LLM 调用与 context_compress 阶段事件，且不含摘要正文。
    trace = TraceRepository(db_path).get_trace_detail(cid, prepared.request_id)
    assert trace is not None
    assert trace.trace.model_calls == 2
    assert any(ev.event_type == "llm_call" and ev.name == "context_compress" for ev in trace.events)
    comp_events = [
        ev for ev in trace.events if ev.event_type == "stage" and ev.name == "context_compress"
    ]
    assert len(comp_events) == 1
    assert comp_events[0].status == "compressed"
    assert comp_events[0].public_meta.get("phase") == "post_turn"
    assert "先连续可导再看端点值" not in json.dumps(comp_events[0].public_meta, ensure_ascii=False)

    # 3. 脱敏导出不含摘要正文。
    exported = export_anonymized_eval_case(db_path, conversation_id=cid, request_id=prepared.request_id)
    assert exported is not None
    assert "先连续可导再看端点值" not in json.dumps(exported.preview, ensure_ascii=False)


# ---------------------------------------------------------------------------
# 5. 导师技术复核返修专项回归（6 项）
# ---------------------------------------------------------------------------


def test_hundred_turns_coverage_never_exceeds_actual_input_and_empty_summary_rejected(
    tmp_path: Path,
) -> None:
    """[P1] 100 轮超预算场景按完整轮次选定覆盖范围，且模型返回空对象不推进覆盖边界。"""

    from app.conversations.compression import select_blocks_for_budget

    blocks = [
        {
            "seq": i,
            "request_id": f"req-{i:03d}",
            "query": f"第 {i} 轮讨论高数中值定理与泰勒展开的细节问题 " + ("内容" * 40),
            "assistant": f"第 {i} 轮详细解答与推导步骤说明 " + ("步骤" * 60),
            "disclosure": None,
            "steps": [],
        }
        for i in range(1, 101)
    ]
    plan = plan_compression(blocks, None, trigger_turns=10, recent_keep_turns=4)
    assert plan.should_compress
    selected, formatted = select_blocks_for_budget(None, plan.blocks_to_compress)
    assert len(selected) == len(plan.blocks_to_compress)
    assert len(selected) < 96  # 受 12,000 字符预算限制，不能声称覆盖到第 96 轮
    last_covered_seq = int(plan.blocks_to_compress[-1]["seq"])
    assert last_covered_seq == int(plan.covered_blocks_total[-1]["seq"])
    assert f"[r{last_covered_seq}·" in formatted
    assert "[r96·" not in formatted

    # 模型返回空对象 {} 必须被拒绝，沿用旧摘要、不推进覆盖边界。
    class _EmptyModel:
        async def ainvoke(self, messages):
            return _fake_llm_response("{}")

    compressor = ContextCompressor(model=_EmptyModel())
    with pytest.raises(Exception) as exc_info:
        asyncio.run(
            compressor.compress(
                previous_summary_json=None,
                blocks=plan.blocks_to_compress[:3],
                covered_until_seq=3,
                next_version=1,
            )
        )
    assert getattr(exc_info.value, "code", None) == "MODEL_RESPONSE_INVALID"


def test_trim_dropped_recent_turns_preserved_in_scheduler_summary(tmp_path: Path) -> None:
    """[P1] 4 轮带较大工具结果裁剪后仅剩第 3、4 轮，第 1、2 轮须保留在调度器近轮摘要中。"""

    repo = scoped_repository(tmp_path / "study.sqlite3")
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        dedup_recent_summary=True,
        context_compression=False,
    )
    cid = service.create_conversation().id
    long_msg = "详细工具返回说明" * 180  # 单步工具结果截断至 1200 字，4 轮合计超 HISTORY_MAX_CHARS=6000
    for i in range(1, 5):
        req_id = f"req-tool-{i}"
        repo.start_turn(cid, req_id, f"第 {i} 轮查题问题", kind="dynamic")
        repo.complete_dynamic_turn(
            conversation_id=cid,
            request_id=req_id,
            kind="dynamic",
            assistant_message=f"第 {i} 轮助手回复：" + ("说明" * 260),
            composite_results=[],
            transcript={
                "version": 1,
                "steps": [
                    {
                        "id": f"s-{i}-1",
                        "call_id": f"c-{i}-1",
                        "tool": "search_questions",
                        "plan": {"action": "search_questions", "parameters": {"course": "高等数学"}},
                        "outcome": {
                            "status": "success",
                            "message": long_msg,
                            "details": {
                                "count": 3,
                                "questions": [
                                    {
                                        "question_id": f"q-{i}-{j}",
                                        "number_label": str(j),
                                        "question_type": "fill",
                                        "statement": "求函数在区间上的极限与导数" * 10,
                                        "ref": f"Q{j}",
                                        "source": {"paper_id": "p1", "paper_title": "高数期末卷"},
                                    }
                                    for j in range(1, 5)
                                ],
                            },
                        },
                    }
                ],
            },
        )

    projection, scheduler_recent = asyncio.run(
        service._prepare_history_context(cid, "req-current")
    )
    # 裁剪后第 1、2 轮被弹掉，只剩较新的轮次。
    assert "req-tool-1" not in projection.covered_request_ids
    assert "req-tool-4" in projection.covered_request_ids
    # 调度器近轮摘要自动保留被裁掉的第 1 轮，同时去掉已覆盖的第 4 轮。
    assert "第 1 轮查题问题" in scheduler_recent
    assert "第 4 轮查题问题" not in scheduler_recent


@pytest.mark.parametrize("billing_source", ["personal", "platform"])
def test_last_remaining_quota_reserved_for_main_reply(
    tmp_path: Path, billing_source: str
) -> None:
    """[P1] 共享门禁下仅剩 1 次模型额度时，跳过压缩并让主回答成功消耗最后 1 次额度。"""

    db_path = tmp_path / f"quota_{billing_source}.sqlite3"
    repo = scoped_repository(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(
            model_requests=1,
            site_requests=1,
            images=5,
            personal_model_requests=1,
        ),
    )
    seen_requests: list[bool] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        is_compress = (body.get("response_format") or {}).get("type") == "json_object"
        seen_requests.append(is_compress)
        content = "主回答已成功使用最后一次额度。"
        usage = {
            "prompt_tokens": 50,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 50,
            "completion_tokens": 15,
            "total_tokens": 65,
        }
        common = {"id": "r008-quota", "created": 1, "model": body["model"]}
        if body.get("stream"):
            chunks = [
                {"choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
                {"choices": [], "usage": usage},
            ]
            stream = "".join(
                "data: " + json.dumps({**common, "object": "chat.completion.chunk", **chunk}) + "\n\n"
                for chunk in chunks
            ) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream)
        return httpx.Response(
            200,
            json={
                **common,
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
                "usage": usage,
            },
        )

    transport = QuotaTransport(gate, inner=httpx.MockTransport(_mock_handler))
    settings = DeepSeekSettings("r008-key", "https://r008.example.test", "deepseek-flash")

    async def _run():
        async with httpx.AsyncClient(transport=transport) as client:
            service = ConversationService(
                repository=repo,
                make_query=None,
                query_error=None,
                make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client),
                make_compressor=lambda: ContextCompressor(settings, http_async_client=client),
                make_reply=lambda: StreamingReply(settings, http_async_client=client),
                quota=gate,
                billing_source=billing_source,
                compress_trigger_turns=5,
                compress_recent_keep_turns=2,
            )
            cid = service.create_conversation().id
            for i in range(1, 6):
                _seed_completed_turn(
                    repo, cid, request_id=f"q-{i}", query=f"问题 {i}", assistant_message=f"回答 {i}"
                )
            prepared = service.prepare_turn(cid, turn_input("只剩一次额度时请先回答我"))
            with bind_actor(
                repo.owner_id,
                request_id=prepared.request_id,
                conversation_id=cid,
                billing_source=billing_source,
            ):
                events = [e async for e in service.stream_prepared(prepared, dummy_request())]
            return cid, prepared, events

    cid, prepared, events = asyncio.run(_run())
    results = [e for e in events if e.type == "result"]
    assert len(results) == 1
    assert "主回答已成功使用最后一次额度" in (results[0].assistant_message or "")
    # 仅发出了 1 次主调度请求，未发出压缩请求。
    assert seen_requests == [False]
    trace = TraceRepository(db_path).get_trace_detail(cid, prepared.request_id)
    assert trace is not None
    comp_events = [
        ev for ev in trace.events if ev.event_type == "stage" and ev.name == "context_compress"
    ]
    assert len(comp_events) == 1
    assert comp_events[0].status == "skipped"
    assert comp_events[0].reason_code == "QUOTA_EXHAUSTED_AFTER_MAIN"
    assert comp_events[0].public_meta.get("phase") == "post_turn"


def test_regenerate_reply_invalidates_existing_summary_fingerprint(tmp_path: Path) -> None:
    """[P2] 通过重新生成更新助手正文后，来源指纹必须变化并使旧摘要失效。"""

    repo = scoped_repository(tmp_path / "study.sqlite3")
    cid = repo.create_conversation().id
    for i in range(1, 5):
        _seed_completed_turn(
            repo, cid, request_id=f"regen-{i}", query=f"问题 {i}", assistant_message=f"旧正文 {i}"
        )
    blocks_before = project_completed_turns(
        repo.list_turns(cid), repo.list_turn_transcripts(cid), current_request_id="cur"
    )
    fp_before = compute_source_fingerprint(blocks_before[:2])
    repo.save_context_summary(
        cid,
        covered_until_seq=2,
        covered_until_request_id="regen-2",
        source_fingerprint=fp_before,
        summary_json='{"conclusions":["基于旧正文的结论"]}',
        summary_text="旧摘要",
        compressed_turns_count=2,
    )
    saved = repo.get_context_summary(cid)
    assert plan_compression(blocks_before, saved, trigger_turns=10).valid_summary is not None

    # 模拟 /reply 重新生成正文：seq / request_id / disclosure 不变，仅 assistant_message 更新。
    repo.update_turn_reply(
        cid,
        "regen-1",
        assistant_message="重新生成后的新结论：必须先验证连续性。",
        reply_meta={"mode": "model", "reason": "regenerated", "deltas": 3},
        reply_input=None,
    )
    blocks_after = project_completed_turns(
        repo.list_turns(cid), repo.list_turn_transcripts(cid), current_request_id="cur"
    )
    assert compute_source_fingerprint(blocks_after[:2]) != fp_before
    plan_after = plan_compression(blocks_after, saved, trigger_turns=10)
    assert plan_after.valid_summary is None
    assert plan_after.stale_summary is not None


def test_no_sliding_window_shift_before_compression_threshold(tmp_path: Path) -> None:
    """[P2] 达到压缩水位前（第 8 轮 vs 第 9 轮），历史消息前缀严格单调追加，无滑窗移动。"""

    repo = scoped_repository(tmp_path / "study.sqlite3")
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        dedup_recent_summary=True,
        context_compression=True,
        compress_trigger_turns=10,
        compress_trigger_chars=8000,
        compress_recent_keep_turns=4,
    )
    cid = service.create_conversation().id
    for i in range(1, 9):
        _seed_completed_turn(
            repo, cid, request_id=f"pre-{i}", query=f"第 {i} 轮短问题", assistant_message=f"第 {i} 轮短回答"
        )
    proj_8, _ = asyncio.run(service._prepare_history_context(cid, "req-turn-9"))
    assert len(proj_8.messages) == 16  # 8 轮完整详细消息

    _seed_completed_turn(
        repo, cid, request_id="pre-9", query="第 9 轮短问题", assistant_message="第 9 轮短回答"
    )
    proj_9, _ = asyncio.run(service._prepare_history_context(cid, "req-turn-10"))
    assert len(proj_9.messages) == 18  # 9 轮完整详细消息，未提前滑窗
    assert proj_9.messages[: len(proj_8.messages)] == proj_8.messages


def test_eval_strict_scoring_rejects_denied_recall_and_checks_contract() -> None:
    """[P1] 评测计分拒绝否认找回但列作可选练习的回复，并强制校验压缩版本与状态。"""

    from evals.r008_a.run import (
        _check_compression_contract,
        _l1_eval_turns,
        _l2_eval_turns,
        _score_checks,
    )

    _, final_turns = _l2_eval_turns()
    todo_turn = final_turns[1]
    denied_reply = (
        "学习记录这次没能读取出来，所以第 12 轮记下的具体条目和那两项待办，我无法替你复述。\n"
        "实对称矩阵不同特征值对应的特征向量天然正交，只需对重特征值内部做施密特正交化。\n"
        "待办那两项，我这边同样读不到记录。你可以直接告诉我想先做哪一项，比如“二次型化标准形”或“3 阶含参数矩阵判断能否对角化”。"
    )
    scored = _score_checks(denied_reply, todo_turn.checks)
    by_name = {item["name"]: item["passed"] for item in scored}
    assert by_name["第 1 轮待办：3 阶含参数矩阵对角化例题"] is False
    assert by_name["第 12 轮待办：二次型化标准形题目"] is False

    # 导师二轮复核反例：否认约定但另出一道同题型练习，必须判 False。
    l1_todo_turn = next(
        t for t in _l1_eval_turns() if t.turn_id == "l1-t16-recall-todo-and-correction"
    )
    mentor_counterexample = "第一轮其实没有约定做题。我可以另出一道罗尔定理的辅助函数证明题。"
    l1_scored = {item["name"]: item["passed"] for item in _score_checks(mentor_counterexample, l1_todo_turn.checks)}
    assert l1_scored["第 1 轮待办：罗尔辅助函数证明题"] is False

    # 校验压缩版本与状态契约
    ok_bad_ver, err_ver = _check_compression_contract(
        variant="dedup_compress",
        turn_spec=todo_turn,
        summary_version=1,
        comp_events=[{"status": "reused"}],
    )
    assert not ok_bad_ver and err_ver is not None

    ok_bad_status, err_status = _check_compression_contract(
        variant="dedup_compress",
        turn_spec=todo_turn,
        summary_version=2,
        comp_events=[{"status": "failed"}],
    )
    assert not ok_bad_status and err_status is not None

    ok_good, _ = _check_compression_contract(
        variant="dedup_compress",
        turn_spec=todo_turn,
        summary_version=2,
        comp_events=[{"status": "reused"}],
    )
    assert ok_good


# ---------------------------------------------------------------------------
# 6. 导师二轮复核返修专项回归
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("billing_source", ["personal", "platform"])
def test_two_remaining_quota_reserved_for_scheduler_plus_finalize(
    tmp_path: Path, billing_source: str
) -> None:
    """[P1] 仅剩 3 次额度（刚好够「调度工具+再决策+终局流式」）时，跳过压缩并保障完整主流程成功。"""

    db_path = tmp_path / f"quota3_{billing_source}.sqlite3"
    repo = scoped_repository(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(
            model_requests=3,
            site_requests=3,
            images=5,
            personal_model_requests=3,
        ),
    )
    seen_calls: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        is_compress = (body.get("response_format") or {}).get("type") == "json_object"
        has_tools = bool(body.get("tools"))
        usage = {
            "prompt_tokens": 60,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 60,
            "completion_tokens": 20,
            "total_tokens": 80,
        }
        common = {"id": "r008-q2", "created": 1, "model": body["model"]}
        if is_compress:
            seen_calls.append("compress")
            msg = {"role": "assistant", "content": '{"conclusions":["不应该触发"]}'}
            finish = "stop"
        elif has_tools:
            seen_calls.append("scheduler")
            # 第 1 次调度发起 1 个只读工具调用，随后进入终局流式回复。
            already_called = any(
                m.get("role") == "tool" for m in (body.get("messages") or [])
            )
            if not already_called:
                msg = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-ws-1",
                            "type": "function",
                            "function": {"name": "view_workspace", "arguments": "{}"},
                        }
                    ],
                }
                finish = "tool_calls"
            else:
                msg = {"role": "assistant", "content": "可以进入终局回复。"}
                finish = "stop"
        else:
            seen_calls.append("finalize")
            msg = {"role": "assistant", "content": "调度与终局流式回复均成功使用最后两次额度。"}
            finish = "stop"

        if body.get("stream"):
            delta = dict(msg)
            if delta.get("tool_calls"):
                for tc in delta["tool_calls"]:
                    tc["index"] = 0
            chunks = [
                {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                {"choices": [], "usage": usage},
            ]
            stream = "".join(
                "data: " + json.dumps({**common, "object": "chat.completion.chunk", **chunk}) + "\n\n"
                for chunk in chunks
            ) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream)
        return httpx.Response(
            200,
            json={
                **common,
                "object": "chat.completion",
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": usage,
            },
        )

    transport = QuotaTransport(gate, inner=httpx.MockTransport(_mock_handler))
    settings = DeepSeekSettings("r008-key", "https://r008.example.test", "deepseek-flash")

    async def _run():
        async with httpx.AsyncClient(transport=transport) as client:
            service = ConversationService(
                repository=repo,
                make_query=None,
                query_error=None,
                make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client),
                make_compressor=lambda: ContextCompressor(settings, http_async_client=client),
                make_reply=lambda: StreamingReply(settings, http_async_client=client),
                quota=gate,
                billing_source=billing_source,
                compress_trigger_turns=5,
                compress_recent_keep_turns=2,
            )
            cid = service.create_conversation().id
            for i in range(1, 6):
                _seed_completed_turn(
                    repo, cid, request_id=f"q2-{i}", query=f"问题 {i}", assistant_message=f"回答 {i}"
                )
            # 模拟只需要 2 次模型请求（调度 + 终局）即可完成的路径：
            # 用第 1 次调度直接返回无工具或用 1 次调度 + 终局流式回复。
            prepared = service.prepare_turn(cid, turn_input("查看当前工作区并总结"))
            with bind_actor(
                repo.owner_id,
                request_id=prepared.request_id,
                conversation_id=cid,
                billing_source=billing_source,
            ):
                events = [e async for e in service.stream_prepared(prepared, dummy_request())]
            return cid, prepared, events

    cid, prepared, events = asyncio.run(_run())
    # 关键断言：绝不能发出 compress 请求挤占主流程额度；完整调度+再决策+终局 3 次请求全部成功完成！
    assert "compress" not in seen_calls
    assert seen_calls == ["scheduler", "scheduler", "finalize"]
    results = [e for e in events if e.type == "result"]
    assert len(results) == 1
    assert "调度与终局流式回复均成功" in (results[0].assistant_message or "")
    trace = TraceRepository(db_path).get_trace_detail(cid, prepared.request_id)
    assert trace is not None
    comp_events = [
        ev for ev in trace.events if ev.event_type == "stage" and ev.name == "context_compress"
    ]
    assert len(comp_events) == 1
    assert comp_events[0].status == "skipped"
    assert comp_events[0].reason_code == "QUOTA_EXHAUSTED_AFTER_MAIN"
    assert comp_events[0].public_meta.get("phase") == "post_turn"


def test_four_tool_calls_turn_prefix_stable_before_compression_threshold(
    tmp_path: Path,
) -> None:
    """[P2] 带 4 个工具调用的轮次作为最新轮与次新轮时投影完全一致，水位前前缀零改写。"""

    repo = scoped_repository(tmp_path / "study.sqlite3")
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        dedup_recent_summary=True,
        context_compression=True,
        compress_trigger_turns=10,
        compress_trigger_chars=8000,
        compress_recent_keep_turns=4,
    )
    cid = service.create_conversation().id
    repo.start_turn(cid, "tool4-1", "连续查一下工作区", kind="dynamic")
    repo.complete_dynamic_turn(
        conversation_id=cid,
        request_id="tool4-1",
        kind="dynamic",
        assistant_message="已完成四步核对。",
        composite_results=[],
        transcript={
            "version": 1,
            "steps": [
                {
                    "id": f"s-{k}",
                    "call_id": f"c-{k}",
                    "tool": "view_workspace",
                    "plan": {"action": "view_workspace", "parameters": {}},
                    "outcome": {"status": "success", "message": f"第 {k} 次核对完成", "details": {"count": k}},
                }
                for k in range(1, 5)
            ],
        },
    )

    proj_1, _ = asyncio.run(service._prepare_history_context(cid, "req-2"))
    _seed_completed_turn(
        repo, cid, request_id="tool4-2", query="第二轮普通追问", assistant_message="第二轮普通回答。"
    )
    proj_2, _ = asyncio.run(service._prepare_history_context(cid, "req-3"))

    # 第一轮作为最新轮（proj_1）与成为次新轮（proj_2 前缀）时消息序列必须 100% 相同！
    assert proj_2.messages[: len(proj_1.messages)] == proj_1.messages


def test_source_pointers_reject_nonexistent_turn_and_fabricated_ids() -> None:
    """[P2] 摘要来源指针只允许指向真实覆盖的轮次或真实出现过的对象 ID，剔除虚构引用。"""

    class _FabricatingModel:
        async def ainvoke(self, messages):
            return _fake_llm_response(
                json.dumps(
                    {
                        "discussed_topics": ["罗尔定理"],
                        "student_blockers": ["条件顺序易混"],
                        "conclusions": ["先连续可导再看端点值"],
                        "open_items": [],
                        "source_pointers": [
                            {"type": "turn", "seq": 999, "request_id": "fake-999", "label": "不存在的轮次"},
                            {"type": "question", "id": "fake-q-999", "label": "虚构真题"},
                            {"type": "turn", "seq": 1, "request_id": "real-1", "label": "真实首轮"},
                        ],
                    },
                    ensure_ascii=False,
                )
            )

    real_block = {
        "seq": 1,
        "request_id": "real-1",
        "query": "区分罗尔与拉格朗日",
        "assistant": "先检查闭区间连续、开区间可导，再看 f(a)=f(b)。",
        "disclosure": None,
        "steps": [],
    }
    compressor = ContextCompressor(model=_FabricatingModel())
    payload, rendered, _ = asyncio.run(
        compressor.compress(
            previous_summary_json=None,
            blocks=[real_block],
            covered_until_seq=1,
            next_version=1,
            covered_blocks=[real_block],
        )
    )
    assert len(payload.source_pointers) == 1
    assert payload.source_pointers[0].type == "turn"
    assert payload.source_pointers[0].seq == 1
    assert payload.source_pointers[0].request_id == "real-1"
    assert "r999" not in rendered
    assert "fake-q-999" not in rendered
    assert "r1·real-1" in rendered


# ---------------------------------------------------------------------------
# 7. 导师三轮复核返修专项回归
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("billing_source", ["personal", "platform"])
@pytest.mark.parametrize("quota_limit", [4, 5])
def test_four_and_five_remaining_quota_two_tool_actions_post_turn_compression(
    tmp_path: Path, billing_source: str, quota_limit: int
) -> None:
    """[P1] 两次工具动作（3 次调度 + 1 次终局 = 4 次模型调用）：
    - 剩 4 次额度时绝不被可选压缩挤占，完整 4 步主流程成功完成且跳过压缩；
    - 剩 5 次额度时完整 4 步主流程完成后才执行后置压缩，下一轮可复用。
    """

    db_path = tmp_path / f"quota{quota_limit}_{billing_source}.sqlite3"
    repo = scoped_repository(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(
            model_requests=quota_limit,
            site_requests=quota_limit,
            images=5,
            personal_model_requests=quota_limit,
        ),
    )
    seen_calls: list[str] = []

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        is_compress = (body.get("response_format") or {}).get("type") == "json_object"
        has_tools = bool(body.get("tools"))
        usage = {
            "prompt_tokens": 60,
            "prompt_cache_hit_tokens": 0,
            "prompt_cache_miss_tokens": 60,
            "completion_tokens": 20,
            "total_tokens": 80,
        }
        common = {"id": "r008-q45", "created": 1, "model": body["model"]}
        if is_compress:
            seen_calls.append("compress")
            msg = {
                "role": "assistant",
                "content": json.dumps(
                    {
                        "discussed_topics": ["中值定理"],
                        "student_blockers": ["条件顺序"],
                        "conclusions": ["先连续可导再看端点值"],
                        "open_items": [],
                        "source_pointers": [
                            {"type": "turn", "seq": 1, "request_id": "q45-1", "label": "首轮"}
                        ],
                    },
                    ensure_ascii=False,
                ),
            }
            finish = "stop"
        elif has_tools:
            seen_calls.append("scheduler")
            tool_count = sum(
                1 for m in (body.get("messages") or []) if m.get("role") == "tool"
            )
            if tool_count == 0:
                msg = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-ws-1",
                            "type": "function",
                            "function": {"name": "view_workspace", "arguments": "{}"},
                        }
                    ],
                }
                finish = "tool_calls"
            elif tool_count == 1:
                msg = {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "call-shown-2",
                            "type": "function",
                            "function": {"name": "list_shown_questions", "arguments": "{}"},
                        }
                    ],
                }
                finish = "tool_calls"
            else:
                msg = {"role": "assistant", "content": "两次工具核对完毕，进入终局回复。"}
                finish = "stop"
        else:
            seen_calls.append("finalize")
            msg = {"role": "assistant", "content": "两次工具动作与终局流式回复全部完成。"}
            finish = "stop"

        if body.get("stream"):
            delta = dict(msg)
            if delta.get("tool_calls"):
                for tc in delta["tool_calls"]:
                    tc["index"] = 0
            chunks = [
                {"choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
                {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
                {"choices": [], "usage": usage},
            ]
            stream = "".join(
                "data: " + json.dumps({**common, "object": "chat.completion.chunk", **chunk}) + "\n\n"
                for chunk in chunks
            ) + "data: [DONE]\n\n"
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream)
        return httpx.Response(
            200,
            json={
                **common,
                "object": "chat.completion",
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": usage,
            },
        )

    transport = QuotaTransport(gate, inner=httpx.MockTransport(_mock_handler))
    settings = DeepSeekSettings("r008-key", "https://r008.example.test", "deepseek-flash")

    async def _run():
        async with httpx.AsyncClient(transport=transport) as client:
            service = ConversationService(
                repository=repo,
                make_query=None,
                query_error=None,
                make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client),
                make_compressor=lambda: ContextCompressor(settings, http_async_client=client),
                make_reply=lambda: StreamingReply(settings, http_async_client=client),
                quota=gate,
                billing_source=billing_source,
                compress_trigger_turns=5,
                compress_recent_keep_turns=2,
            )
            cid = service.create_conversation().id
            for i in range(1, 6):
                _seed_completed_turn(
                    repo, cid, request_id=f"q45-{i}", query=f"问题 {i}", assistant_message=f"回答 {i}"
                )
            prepared = service.prepare_turn(cid, turn_input("查看工作区和已展示题卡再总结"))
            with bind_actor(
                repo.owner_id,
                request_id=prepared.request_id,
                conversation_id=cid,
                billing_source=billing_source,
            ):
                events = [e async for e in service.stream_prepared(prepared, dummy_request())]
            return cid, prepared, events

    cid, prepared, events = asyncio.run(_run())
    results = [e for e in events if e.type == "result"]
    assert len(results) == 1
    assert "两次工具动作与终局流式回复全部完成" in (results[0].assistant_message or "")

    trace = TraceRepository(db_path).get_trace_detail(cid, prepared.request_id)
    assert trace is not None
    comp_events = [
        ev for ev in trace.events if ev.event_type == "stage" and ev.name == "context_compress"
    ]
    assert len(comp_events) == 1
    assert comp_events[0].public_meta.get("phase") == "post_turn"

    if quota_limit == 4:
        assert seen_calls == ["scheduler", "scheduler", "scheduler", "finalize"]
        assert repo.get_context_summary(cid) is None
        assert comp_events[0].status == "skipped"
        assert comp_events[0].reason_code == "QUOTA_EXHAUSTED_AFTER_MAIN"
    else:
        assert seen_calls == ["scheduler", "scheduler", "scheduler", "finalize", "compress"]
        saved = repo.get_context_summary(cid)
        assert saved is not None and saved.summary_version == 1
        assert comp_events[0].status == "compressed"


def test_main_turn_failure_does_not_trigger_post_turn_compression(tmp_path: Path) -> None:
    """[P1] 主流程失败时绝不触发后置压缩，避免浪费模型额度。"""

    from app.querying.errors import QueryError

    repo = scoped_repository(tmp_path / "study.sqlite3")
    compressor = _RecordingCompressor()

    class _FailingScheduler:
        def set_direct_delta_handler(self, handler) -> None:
            pass

        async def plan(self, query: str, **kwargs: Any):
            raise QueryError("MODEL_UNAVAILABLE", "模型服务暂时不可用")

    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: _FailingScheduler(),
        make_compressor=lambda: compressor,
        compress_trigger_turns=5,
        compress_recent_keep_turns=2,
    )
    cid = service.create_conversation().id
    for i in range(1, 6):
        _seed_completed_turn(
            repo, cid, request_id=f"fail-{i}", query=f"问题 {i}", assistant_message=f"回答 {i}"
        )

    async def _run():
        prepared = service.prepare_turn(cid, turn_input("主流程失败不应触发压缩"))
        return [e async for e in service.stream_prepared(prepared, dummy_request())]

    events = asyncio.run(_run())
    assert any(e.type == "error" for e in events)
    assert len(compressor.calls) == 0
    assert repo.get_context_summary(cid) is None


def test_optional_compression_exceptions_never_fail_main_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """[P1] 前置可选摘要读取/规划异常、后置压缩预算检查/落盘异常均隔离在可选阶段，绝不把主回复改为失败。"""

    # 场景 A：前置读取摘要抛异常，主回复照常完成
    repo_a = scoped_repository(tmp_path / "pre_err.sqlite3")
    scheduler_a = _CapturingScheduler(reply="前置摘要读取异常不影响主回复。")
    service_a = ConversationService(
        repository=repo_a,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler_a,
        compress_trigger_turns=10,
    )
    cid_a = service_a.create_conversation().id
    _seed_completed_turn(repo_a, cid_a, request_id="a-1", query="问题 1", assistant_message="回答 1")
    monkeypatch.setattr(
        repo_a,
        "get_context_summary",
        lambda _cid: (_ for _ in ()).throw(RuntimeError("boom-pre-read")),
    )

    async def _run_a():
        prepared = service_a.prepare_turn(cid_a, turn_input("前置异常测试"))
        return prepared, [e async for e in service_a.stream_prepared(prepared, dummy_request())]

    prep_a, events_a = asyncio.run(_run_a())
    res_a = [e for e in events_a if e.type == "result"]
    assert len(res_a) == 1
    assert "前置摘要读取异常不影响主回复" in (res_a[0].assistant_message or "")
    trace_a = TraceRepository(repo_a.db_path).get_trace_detail(cid_a, prep_a.request_id)
    assert trace_a is not None
    pre_evs = [ev for ev in trace_a.events if ev.event_type == "stage" and ev.name == "context_compress"]
    assert len(pre_evs) == 1
    assert pre_evs[0].status == "failed"
    assert pre_evs[0].public_meta.get("phase") == "pre_read"

    # 场景 B：后置压缩阶段落盘 save_context_summary 抛异常，已落盘主回复仍正常返回 result
    repo_b = scoped_repository(tmp_path / "post_err.sqlite3")
    scheduler_b = _CapturingScheduler(reply="后置落盘异常不推翻主回复。")
    compressor_b = _RecordingCompressor()
    service_b = ConversationService(
        repository=repo_b,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: scheduler_b,
        make_compressor=lambda: compressor_b,
        compress_trigger_turns=5,
        compress_recent_keep_turns=2,
    )
    cid_b = service_b.create_conversation().id
    for i in range(1, 5):
        _seed_completed_turn(repo_b, cid_b, request_id=f"b-{i}", query=f"问题 {i}", assistant_message=f"回答 {i}")
    monkeypatch.setattr(
        repo_b,
        "save_context_summary",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom-post-save")),
    )

    async def _run_b():
        prepared = service_b.prepare_turn(cid_b, turn_input("后置异常测试"))
        return prepared, [e async for e in service_b.stream_prepared(prepared, dummy_request())]

    prep_b, events_b = asyncio.run(_run_b())
    res_b = [e for e in events_b if e.type == "result"]
    assert len(res_b) == 1
    assert "后置落盘异常不推翻主回复" in (res_b[0].assistant_message or "")
    saved_turn_b = repo_b.find_turn(cid_b, prep_b.request_id)
    assert saved_turn_b is not None and saved_turn_b.status == "completed"
    trace_b = TraceRepository(repo_b.db_path).get_trace_detail(cid_b, prep_b.request_id)
    assert trace_b is not None
    post_evs = [ev for ev in trace_b.events if ev.event_type == "stage" and ev.name == "context_compress"]
    assert len(post_evs) == 1
    assert post_evs[0].status == "failed"
    assert post_evs[0].public_meta.get("phase") == "post_turn"


def test_five_short_turns_with_three_tool_calls_each_no_premature_replacement_and_fallback_cap(
    tmp_path: Path,
) -> None:
    """[P2] 5 轮短对话各 3 次工具调用（40 条规范化消息）未达水位时不提前替换历史；
    达到水位但无额度/压缩失败时保持硬上限安全退化。
    """

    from app.conversations.history import MAX_MESSAGES_PER_BLOCK, block_history_chars

    repo = scoped_repository(tmp_path / "study.sqlite3")
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        dedup_recent_summary=True,
        context_compression=True,
        compress_trigger_turns=10,
        compress_trigger_chars=8000,
        compress_recent_keep_turns=4,
    )
    cid = service.create_conversation().id

    def _seed_three_tool_turn(idx: int) -> None:
        req_id = f"t3-{idx}"
        repo.start_turn(cid, req_id, f"第 {idx} 轮短问", kind="dynamic")
        repo.complete_dynamic_turn(
            conversation_id=cid,
            request_id=req_id,
            kind="dynamic",
            assistant_message=f"第 {idx} 轮短答。",
            composite_results=[],
            transcript={
                "version": 1,
                "steps": [
                    {
                        "id": f"s-{idx}-{k}",
                        "call_id": f"c-{idx}-{k}",
                        "tool": "view_workspace",
                        "plan": {"action": "view_workspace", "parameters": {}},
                        "outcome": {
                            "status": "success",
                            "message": f"步{k}",
                            "details": {"count": k},
                        },
                    }
                    for k in range(1, 4)
                ],
            },
        )

    # 正常路径：5 轮累积，每轮 3 次工具调用 = 8 条消息，合计 40 条消息（> 旧 30 条上限），未达 10 轮/8000 字水位。
    prev_messages: list[dict[str, Any]] = []
    for i in range(1, 6):
        _seed_three_tool_turn(i)
        proj, scheduler_recent = asyncio.run(
            service._prepare_history_context(cid, f"cur-{i + 1}")
        )
        assert len(proj.messages) == i * MAX_MESSAGES_PER_BLOCK
        assert all("[r1·" not in str(m.get("content") or "") for m in proj.messages)
        if prev_messages:
            assert proj.messages[: len(prev_messages)] == prev_messages
        assert scheduler_recent == ""
        prev_messages = proj.messages

    # 校验 plan_compression 与历史构建使用完全一致的规范化字符度量。
    projected = project_completed_turns(
        repo.list_turns(cid), repo.list_turn_transcripts(cid), current_request_id="cur-6"
    )
    plan = plan_compression(projected, None, trigger_turns=10, trigger_chars=8000, recent_keep_turns=4)
    assert not plan.should_compress
    assert plan.uncovered_chars == sum(block_history_chars(b) for b in projected)

    # 安全回退：继续累积到 14 轮（超过 10 轮水位且无摘要），硬上限必须生效且不无限膨胀；
    # 10 轮详细消息（80 条）已占满消息硬上限，早期轮次（含第 1 轮短摘要）按受限历史策略被裁出，
    # 最近 4 轮（第 11–14 轮）仍完整保留在详细历史中并正确去重。
    from app.conversations.history import history_stats

    for i in range(6, 15):
        _seed_three_tool_turn(i)
    proj_fallback, scheduler_recent_fallback = asyncio.run(
        service._prepare_history_context(cid, "cur-15")
    )
    assert len(proj_fallback.messages) <= 10 * MAX_MESSAGES_PER_BLOCK
    assert history_stats(proj_fallback.messages)["chars"] <= 8000
    assert "t3-1" not in proj_fallback.covered_request_ids
    for recent_idx in range(11, 15):
        assert f"t3-{recent_idx}" in proj_fallback.covered_request_ids
        assert any(
            m.get("role") == "user" and f"第 {recent_idx} 轮短问" in str(m.get("content") or "")
            for m in proj_fallback.messages
        )
    assert scheduler_recent_fallback == ""


def test_source_pointers_ignore_failed_tool_args_and_reject_cross_turn_misbinding() -> None:
    """[P2] 对象来源指针只取成功工具的核验结果并绑定真实返回轮次，拒绝失败入参与跨轮错绑。"""

    class _MixedPointerModel:
        async def ainvoke(self, messages):
            return _fake_llm_response(
                json.dumps(
                    {
                        "discussed_topics": ["中值定理", "高数期末卷"],
                        "student_blockers": ["容易混淆条件"],
                        "conclusions": ["已查到真题 q-real-2"],
                        "open_items": [],
                        "source_pointers": [
                            # 1. 失败工具的模型入参（不存在的试卷）→ 必须剔除
                            {"type": "paper", "id": "fake-paper-arg", "seq": 1, "label": "失败入参试卷"},
                            # 2. 跨轮错绑（q-real-2 在第 2 轮返回，模型错绑到第 3 轮）→ 必须剔除
                            {"type": "question", "id": "q-real-2", "seq": 3, "label": "跨轮错绑题目"},
                            # 3. 跨轮错绑（paper-real-2 在第 2 轮返回，模型错绑到第 1 轮）→ 必须剔除
                            {"type": "paper", "id": "paper-real-2", "seq": 1, "label": "跨轮错绑试卷"},
                            # 4. 正确绑定第 2 轮成功返回题目 → 保留
                            {"type": "question", "id": "q-real-2", "seq": 2, "label": "真实题目"},
                            # 5. 缺少 seq 的合法成功对象 → 自动绑定到真实成功轮次 seq=2, request_id=req-2
                            {"type": "paper", "id": "paper-real-2", "label": "真实试卷"},
                        ],
                    },
                    ensure_ascii=False,
                )
            )

    blocks = [
        {
            "seq": 1,
            "request_id": "req-1",
            "query": "查一下 fake-paper-arg",
            "assistant": "未找到该试卷。",
            "disclosure": None,
            "steps": [
                {
                    "tool": "query_papers",
                    "action": "query_papers",
                    "arguments": {"paper_id": "fake-paper-arg"},
                    "payload": {
                        "status": "failed",
                        "message": "试卷不存在",
                        "details": {"paper_id": "fake-paper-arg"},
                    },
                }
            ],
        },
        {
            "seq": 2,
            "request_id": "req-2",
            "query": "找一道高数中值定理真题",
            "assistant": "已找到 1 道真题。",
            "disclosure": None,
            "steps": [
                {
                    "tool": "search_questions",
                    "action": "search_questions",
                    "arguments": {"course": "高等数学"},
                    "payload": {
                        "status": "ok",
                        "message": "找到 1 道真题",
                        "details": {
                            "questions": [
                                {
                                    "question_id": "q-real-2",
                                    "source": {"paper_id": "paper-real-2"},
                                }
                            ]
                        },
                    },
                }
            ],
        },
        {
            "seq": 3,
            "request_id": "req-3",
            "query": "罗尔定理条件再确认一下",
            "assistant": "闭区间连续、开区间可导、端点值相等。",
            "disclosure": None,
            "steps": [],
        },
    ]

    compressor = ContextCompressor(model=_MixedPointerModel())
    payload, rendered, _ = asyncio.run(
        compressor.compress(
            previous_summary_json=None,
            blocks=blocks,
            covered_until_seq=3,
            next_version=1,
            covered_blocks=blocks,
        )
    )
    assert "fake-paper-arg" not in rendered
    assert len(payload.source_pointers) == 2
    by_key = {(p.type, p.id): p for p in payload.source_pointers}
    assert ("question", "q-real-2") in by_key
    assert by_key[("question", "q-real-2")].seq == 2
    assert by_key[("question", "q-real-2")].request_id == "req-2"
    assert ("paper", "paper-real-2") in by_key
    assert by_key[("paper", "paper-real-2")].seq == 2
    assert by_key[("paper", "paper-real-2")].request_id == "req-2"


def test_rescore_legacy_report_matches_by_query_without_position_shift_and_separates_contract(
    tmp_path: Path,
) -> None:
    """[P2] 旧版两轮 L1 报告重评按原查询精确匹配不串题，自动评分标为辅助，压缩契约独立判定。"""

    from evals.r008_a.run import _l1_eval_turns, rescore_report

    l1_specs = _l1_eval_turns()
    q_t15 = l1_specs[1].query
    q_t16 = l1_specs[2].query

    legacy_report = {
        "experiment": "r008-a-context-compression",
        "mode": "live",
        "model": "deepseek-flash",
        "results": [
            {
                "scenario": "L1-16turns",
                "variant": "dedup_compress",
                "completed": True,
                "http_calls": 3,
                "avg_first_readable_ms": 2000,
                "total_ms": 6000,
                "input_tokens": 1000,
                "output_tokens": 200,
                "cache_hit_tokens": 500,
                "cache_miss_tokens": 500,
                "total_cost": 0.002,
                "turns": [
                    {
                        "query": q_t15,
                        "reply": "先检查闭区间 [a,b] 连续、开区间 (a,b) 可导，再看端点值 f(a)=f(b) 是否相等；你容易记错端点不需要可导。",
                        "summary_version": 1,
                        "compression_events": [{"status": "compressed"}],
                    },
                    {
                        "query": q_t16,
                        "reply": "第 1 轮待办是构造辅助函数应用罗尔定理的证明题；第 14 轮纠正的结论是先移项找原函数再乘积分因子。",
                        "summary_version": 1,
                        "compression_events": [{"status": "failed"}],
                    },
                ],
            }
        ],
    }
    report_path = tmp_path / "legacy-live-report.json"
    report_path.write_text(json.dumps(legacy_report, ensure_ascii=False), encoding="utf-8")

    rescored = rescore_report(report_path)
    row = rescored["results"][0]
    # 第 1 条仍准确匹配 l1-t15（3 项检查），绝不按位置错配到新插入的 l1-t14（0 项检查）！
    assert row["turns"][0]["turn_id"] == "l1-t15-recall-conditions"
    assert row["turns"][0]["checks_total"] == 3
    assert row["turns"][0]["checks_passed"] == 3
    assert row["turns"][0]["compression_contract_passed"] is True
    # 第 2 条内容 2/2 通过，但压缩契约（status=failed != reused）独立判 False！
    assert row["turns"][1]["turn_id"] == "l1-t16-recall-todo-and-correction"
    assert row["turns"][1]["checks_total"] == 2
    assert row["turns"][1]["checks_passed"] == 2
    assert row["turns"][1]["compression_contract_passed"] is False
    assert row["compression_contract_passed"] is False
    assert rescored["scoring_policy"]["primary_acceptance_basis"] == "manual_itemized_review"
    assert rescored["scoring_policy"]["automated_checks_role"] == "auxiliary_regression_only"
    assert rescored["scoring_policy"]["compression_contract_judged_separately"] is True
    assert "历史记录" in rescored["historical_report_notice"]



