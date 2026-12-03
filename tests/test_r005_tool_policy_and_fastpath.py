"""R005 交付 B：动态工具能力表、稳定前缀、纯概念单跳直出与单题快路径测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

from app.conversations.graph import (
    ActionOutcome,
    DynamicReviewGraph,
    ExecutionResult,
    SchedulerAgent,
)
from app.conversations.review_loop import (
    _has_extra_question_request,
    _single_question_card_reply,
)
from app.conversations.models import ActionResultItem
from app.conversations.tool_policy import (
    CAPABILITIES_BY_NAME,
    TOOL_CAPABILITIES,
    available_tool_names,
)
from app.conversations.tools import TOOL_SPECS, openai_tools


def test_tool_policy_covers_all_26_tools_and_keeps_stable_order() -> None:
    spec_names = [spec.name for spec in TOOL_SPECS]
    cap_names = [cap.name for cap in TOOL_CAPABILITIES]
    assert len(spec_names) == 26
    assert cap_names == spec_names
    assert set(CAPABILITIES_BY_NAME) == set(spec_names)
    assert CAPABILITIES_BY_NAME["search_material_pages"].group == "material_flow"
    assert CAPABILITIES_BY_NAME["search_material_pages"].always_available is False
    assert CAPABILITIES_BY_NAME["read_material_pages"].group == "material_flow"
    assert CAPABILITIES_BY_NAME["read_material_pages"].always_available is False

    # 动态裁剪输出严格按 TOOL_SPECS 固定顺序排列，利于前缀缓存
    subset = frozenset({"view_workspace", "confirm_course", "search_questions"})
    defs = openai_tools(allowed_names=subset)
    assert [d["function"]["name"] for d in defs] == [
        "confirm_course",
        "search_questions",
        "view_workspace",
    ]


def test_dynamic_tool_gating_opens_tools_after_state_changes() -> None:
    empty_state: dict[str, Any] = {
        "query": "我刚才传的资料有哪些页？",
        "observations": [],
    }
    initial = available_tool_names(empty_state)
    # 常驻发现入口保留
    assert "list_conversation_materials" in initial
    assert "search_questions" in initial
    assert "query_papers" in initial
    # 依赖特定对象的操作在空状态下不暴露
    assert "generate_material_artifact" not in initial
    assert "solve_uploaded_exam" not in initial
    assert "search_material_pages" not in initial
    assert "read_material_pages" not in initial
    assert "evaluate_exercise" not in initial
    assert "reveal_solution" not in initial
    assert "delete_learning_memory" not in initial

    # 同一轮先调用 list_conversation_materials 发现资料后，下一轮自动开放资料读取/生成工具
    after_discover = {
        **empty_state,
        "observations": [
            {
                "action": "list_conversation_materials",
                "status": "success",
                "details": {"count": 1},
            }
        ],
    }
    updated = available_tool_names(after_discover)
    assert "generate_material_artifact" in updated
    assert "solve_uploaded_exam" in updated
    assert "search_material_pages" in updated
    assert "read_material_pages" in updated


def test_single_hop_concept_qa_uses_one_model_call() -> None:
    calls = 0

    class _FakeModel:
        def bind_tools(self, tools: list[dict[str, Any]]) -> "_FakeModel":
            return self

        async def ainvoke(self, messages: list[Any]) -> Any:
            nonlocal calls
            calls += 1
            return SimpleNamespace(
                content="条件概率 $P(A|B)=\\frac{P(AB)}{P(B)}$ 表示在事件 $B$ 已发生的前提下事件 $A$ 发生的概率。",
                tool_calls=[],
                response_metadata={"model_name": "deepseek-chat"},
                usage_metadata={"input_tokens": 300, "output_tokens": 45},
            )

    scheduler = SchedulerAgent(model=_FakeModel(), dynamic_tools=True)

    async def _run() -> dict[str, Any]:
        async def _exec(action: Any, state: dict[str, Any]) -> ExecutionResult:
            raise AssertionError("纯概念答疑不应调用任何工具")

        graph = DynamicReviewGraph(scheduler, _exec)
        return await graph.run({"query": "什么是条件概率？", "rounds": 0, "observations": []})

    final_state = asyncio.run(_run())
    assert calls == 1
    assert scheduler.direct_reply_text is not None
    assert "条件概率" in scheduler.direct_reply_text
    assert final_state["terminal_reason"] == "model_finished"


def test_single_question_fastpath_one_call_vs_hint_pair() -> None:
    calls = 0

    class _FastSingleCardModel:
        def bind_tools(self, tools: list[dict[str, Any]]) -> "_FastSingleCardModel":
            return self

        async def ainvoke(self, messages: list[Any]) -> Any:
            nonlocal calls
            calls += 1
            return SimpleNamespace(
                content="",
                tool_calls=[
                    {
                        "id": "call-1",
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

    scheduler = SchedulerAgent(model=_FastSingleCardModel(), dynamic_tools=True)

    async def _run() -> dict[str, Any]:
        async def _exec(action: Any, state: dict[str, Any]) -> ExecutionResult:
            assert action.action == "search_questions"
            return ExecutionResult(
                ActionOutcome(
                    action="search_questions",
                    status="success",
                    message="找到 1 道真题",
                    details={"count": 1, "single_card_fastpath": True},
                )
            )

        graph = DynamicReviewGraph(scheduler, _exec)
        return await graph.run({"query": "来一道不定积分", "rounds": 0, "observations": []})

    asyncio.run(_run())
    # 1 次模型调用即可出卡，跳过第二次调度！
    assert calls == 1

    # 成对回归：纯取题触发确定性回执；带“再给我一个提示”绝不触发纯取卡短路
    fake_card = SimpleNamespace(
        paper_title="2024-2025学年第一学期高等数学BⅠ期末试卷",
        course="高等数学",
        number_label="1",
    )
    fake_ctx = SimpleNamespace(question_results=[fake_card], question_card=None)
    comp = [ActionResultItem(action="search_questions", status="success", message="找到 1 道真题")]
    assert _has_extra_question_request("来一道不定积分") is False
    receipt = _single_question_card_reply(fake_ctx, "来一道不定积分", comp, True)
    assert receipt is not None
    assert "第 1 题" in receipt

    assert _has_extra_question_request("来一道不定积分，再给我一个提示") is True
    assert _single_question_card_reply(fake_ctx, "来一道不定积分，再给我一个提示", comp, True) is None


def test_stream_with_text_then_tool_call_leaks_zero_delta() -> None:
    """复现并回归：模型先输出正文、流尾再发 tool_call_chunks 时，绝不向前端泄露正文。"""

    emitted: list[str] = []

    class _Chunk:
        def __init__(self, content: str = "", tool_call_chunks: list[Any] | None = None) -> None:
            self.content = content
            self.tool_call_chunks = tool_call_chunks or []
            self.tool_calls = []

        def __add__(self, other: "_Chunk") -> "_Chunk":
            merged = _Chunk(
                content=self.content + other.content,
                tool_call_chunks=[*self.tool_call_chunks, *other.tool_call_chunks],
            )
            if merged.tool_call_chunks:
                merged.tool_calls = [
                    {"id": "call-late", "name": "search_questions", "args": {"course": "高等数学"}}
                ]
            return merged

    class _BoundStreamModel:
        async def astream(self, _messages: Any):
            yield _Chunk(content="让我先帮你查一道高数真题，稍等一下……")
            yield _Chunk(content="马上就好")
            yield _Chunk(tool_call_chunks=[{"id": "call-late", "name": "search_questions", "args": "{}"}])

    sched = SchedulerAgent(on_direct_delta=emitted.append, dynamic_tools=True)
    sched._messages = [{"role": "user", "content": "来一道题"}]
    _resp, streamed = asyncio.run(sched._invoke_or_stream_direct(_BoundStreamModel()))
    assert streamed is False
    assert emitted == []


def test_pure_concept_streams_first_chunk_before_stream_ends() -> None:
    """复现并回归：纯概念答疑首段发出后立即推送给前端，不等整段流结束，且仅 1 次调用。"""

    emitted: list[str] = []
    first_emitted = asyncio.Event()
    allow_second = asyncio.Event()
    calls = 0

    class _Chunk:
        def __init__(self, content: str = "") -> None:
            self.content = content
            self.tool_call_chunks = []
            self.tool_calls = []

        def __add__(self, other: "_Chunk") -> "_Chunk":
            return _Chunk(content=self.content + other.content)

    class _PausingConceptModel:
        def bind_tools(self, _tools: Any) -> "_PausingConceptModel":
            raise AssertionError("纯概念免工具直出不应绑定工具")

        async def astream(self, _messages: Any):
            nonlocal calls
            calls += 1
            yield _Chunk("条件概率是指")
            await allow_second.wait()
            yield _Chunk("在事件 B 发生的条件下事件 A 发生的概率。")

    def _on_delta(piece: str) -> None:
        emitted.append(piece)
        first_emitted.set()

    async def _run() -> None:
        sched = SchedulerAgent(
            model=_PausingConceptModel(),
            on_direct_delta=_on_delta,
            dynamic_tools=True,
        )
        task = asyncio.create_task(
            sched.plan(
                query="什么是条件概率？",
                confirmed_course="概率论",
                history=[],
                observations=[],
                iteration=1,
            )
        )
        # 在模型流尚未结束（allow_second 未触发）前，前端回调已立即收到第一段正文
        await asyncio.wait_for(first_emitted.wait(), timeout=2.0)
        assert emitted == ["条件概率是指"]
        assert not task.done()

        allow_second.set()
        decision = await task
        assert decision.finished is True
        assert sched.direct_streamed is True
        assert calls == 1
        assert "".join(emitted) == "条件概率是指在事件 B 发生的条件下事件 A 发生的概率。"

    asyncio.run(_run())


def test_history_and_mixed_requests_keep_tool_routing() -> None:
    for query in ("解释一下我上次提交的推导为什么错了", "查找公式", "什么是那个定义", "根据附件解释一下公式"):
        assert not SchedulerAgent._is_pure_concept_query(query)
