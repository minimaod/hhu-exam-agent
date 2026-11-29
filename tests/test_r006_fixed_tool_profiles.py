from __future__ import annotations

import json
from copy import deepcopy

import pytest

from app.config import MaterialConfigState, load_fixed_tool_profiles
from app.conversations.graph import ActionOutcome, DynamicReviewGraph, ExecutionResult, SchedulerAgent
from app.conversations.tool_policy import fixed_tool_names
from app.conversations.tools import openai_tools
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService
from tests.f010c_doubles import StreamingToolModel
from tests.f012_support import TEST_USER_ID, ensure_owner
from tests.question_fakes import sample_card
from tests.test_f010b_support import dummy_request, make_harness, seed_question_turn, turn_input
from tests.tool_fakes import FakeToolModel, tool_call


def test_fixed_profile_flag_is_off_unless_enabled(monkeypatch, tmp_path):
    import app.config

    monkeypatch.setattr(app.config, "ENV_FILE", tmp_path / ".env")
    monkeypatch.delenv("HHU_R006_FIXED_TOOL_PROFILES", raising=False)
    assert load_fixed_tool_profiles() is False
    monkeypatch.setenv("HHU_R006_FIXED_TOOL_PROFILES", "true")
    assert load_fixed_tool_profiles() is True


@pytest.mark.anyio
@pytest.mark.parametrize("starts_with_material", [False, True])
async def test_fixed_tool_schemas_and_order_survive_a_workbench_change(starts_with_material):
    class RecordingModel(FakeToolModel):
        def __init__(self):
            super().__init__([
                {"tool_calls": [tool_call("list_conversation_materials")]},
                {"content": "资料范围已核对。"},
            ])
            self.bindings = []

        def bind_tools(self, tools, **kwargs):
            self.bindings.append(deepcopy(tools))
            return super().bind_tools(tools, **kwargs)

    model = RecordingModel()

    async def execute(action, state):
        assert action.action == "list_conversation_materials"
        return ExecutionResult(
            ActionOutcome(action.action, "success", "资料状态已更新。", {"count": 1}),
            {"material_context": None if starts_with_material else "新发现的资料"},
        )

    scheduler = SchedulerAgent(model=model, fixed_tool_profiles=True)
    graph = DynamicReviewGraph(scheduler, execute)
    await graph.run({
        "query": "列出当前会话的 PDF 资料", "material_context": "关联讲义" if starts_with_material else None,
        "rounds": 0, "observations": [], "pending": [],
    })

    expected = fixed_tool_names(has_material=starts_with_material)
    assert model.bindings == [openai_tools(allowed_names=expected)] * 2
    assert "list_conversation_materials" in expected
    assert ("generate_material_artifact" in expected) is starts_with_material
    assert ("solve_uploaded_exam" in expected) is starts_with_material


def seed_profile_material(materials, conversation_id: str, *, name="R006 合成讲义.pdf", material_id="r006-lecture"):
    record = materials.create_material(
        material_id=material_id, display_name=name, stored_name=f"{material_id}.pdf",
        file_sha256="1" * 64, size_bytes=256, page_count=3, max_per_user=10,
    )
    materials.attach_material_to_conversation(conversation_id=conversation_id, material_id=record.id)
    return record


@pytest.mark.anyio
async def test_fixed_profile_does_not_authorize_unrequested_answers(tmp_path):
    card = sample_card()
    private_answer = "R006_UNAUTHORIZED_ANSWER"
    model = StreamingToolModel(
        [
            {"tool_calls": [tool_call("select_question", {"ref": "Q1"}), tool_call("show_question_answer")]},
            {"content": "题目已选中。"},
        ],
        ["这就开始练习。"],
    )
    scheduler = SchedulerAgent(model=model, fixed_tool_profiles=True)
    harness = make_harness(tmp_path, cards=[card], scheduler=scheduler)
    harness.questions.answer_text = private_answer
    conversation = harness.service.create_conversation().id
    seed_question_turn(harness.repo, conversation, [card])
    prepared = harness.service.prepare_turn(conversation, turn_input("继续"))
    events = [event async for event in harness.service.stream_prepared(prepared, dummy_request())]
    assert any(event.type == "result" for event in events)
    assert "show_question_answer" in scheduler.last_tool_names
    assert "ANSWER_NOT_REQUESTED" in json.dumps(model.calls, ensure_ascii=False, default=str)
    assert private_answer not in json.dumps(model.calls, ensure_ascii=False, default=str)
    assert private_answer not in json.dumps([event.model_dump(mode="json") for event in events], ensure_ascii=False)


@pytest.mark.anyio
async def test_workbench_profile_lists_only_owned_linked_materials(tmp_path):
    model = StreamingToolModel(
        [{"tool_calls": [tool_call("list_conversation_materials")]}, {"content": "资料已核对。"}],
        ["当前会话有一份讲义，共 3 页。"],
    )
    scheduler = SchedulerAgent(model=model, fixed_tool_profiles=True)
    harness = make_harness(tmp_path, scheduler=scheduler, owner_id=TEST_USER_ID)
    conversation = harness.service.create_conversation().id
    materials = MaterialRepository(harness.db, owner_id=TEST_USER_ID)
    seed_profile_material(materials, conversation)
    ensure_owner(harness.db, "other-student")
    other = MaterialRepository(harness.db, owner_id="other-student")
    other.create_material(
        material_id="other-document", display_name="R006_FOREIGN_DOCUMENT", stored_name="other.pdf",
        file_sha256="2" * 64, size_bytes=256, page_count=3, max_per_user=10,
    )
    material_service = MaterialService(materials, config=MaterialConfigState(), materials_root=tmp_path / "materials")
    harness.service._make_material_service = lambda: material_service
    prepared = harness.service.prepare_turn(conversation, turn_input("列出当前会话关联的 PDF 资料"))
    events = [event async for event in harness.service.stream_prepared(prepared, dummy_request())]
    assert any(event.type == "result" for event in events)
    assert "generate_material_artifact" in scheduler.last_tool_names
    sent = json.dumps(model.calls, ensure_ascii=False, default=str)
    assert "R006 合成讲义.pdf" in sent
    assert "R006_FOREIGN_DOCUMENT" not in sent
