from __future__ import annotations

import json
import pytest

from app import config
from app.conversations.graph import SchedulerAgent
from app.conversations.reply import (
    TEACHING_REPLY_INSTRUCTIONS,
    ReplyMaterial,
    material_from_payload,
    material_to_payload,
)
from tests.f010c_doubles import StreamingToolModel
from tests.question_fakes import sample_card
from tests.test_f010b_support import dummy_request, make_harness, seed_question_turn, turn_input
from tests.tool_fakes import tool_call


def test_flag_defaults_off_and_env_overrides_file(tmp_path, monkeypatch):
    path = tmp_path / ".env"
    monkeypatch.setattr(config, "ENV_FILE", path)
    monkeypatch.delenv("HHU_R006_SHORT_TEACHING_REPLY", raising=False)
    assert config.load_short_teaching_reply() is False
    path.write_text("HHU_R006_SHORT_TEACHING_REPLY=true\n", encoding="utf-8")
    assert config.load_short_teaching_reply() is True
    monkeypatch.setenv("HHU_R006_SHORT_TEACHING_REPLY", "false")
    assert config.load_short_teaching_reply() is False


def test_old_reply_material_loads_without_short_instruction():
    payload = material_to_payload(ReplyMaterial(user_text="旧轮次"))
    assert "teaching_reply_mode" not in payload
    material = material_from_payload(payload)
    assert material.teaching_reply_mode is None
    assert not any(text in material.describe() for text in TEACHING_REPLY_INSTRUCTIONS.values())


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enabled", "query", "mode"),
    [
        (False, "Q1 只给提示", None),
        (True, "Q1 只给提示", "hint"),
        (True, "1020", "diagnosis"),
        (True, "我算出 1020，因为这里认定 A 的行列式等于 1。", "diagnosis"),
        (True, "我算出 1020，请从头完整推导这道题", None),
        (True, "Q1 只问考点", None),
    ],
)
async def test_normal_and_regenerated_reply_prompt(tmp_path, enabled, query, mode):
    card = sample_card()
    model = StreamingToolModel(
        [
            {"tool_calls": [tool_call("view_question_detail", {"ref": "Q1"})]},
            {"content": "可以基于题干回复。"},
        ],
        ["请写出你的第一步。"],
    )
    harness = make_harness(tmp_path, cards=[card], scheduler=SchedulerAgent(model=model))
    harness.service._short_teaching_reply = enabled
    conversation = harness.service.create_conversation().id
    seed_question_turn(harness.repo, conversation, [card])
    prepared = harness.service.prepare_turn(conversation, turn_input(query))
    events = [event async for event in harness.service.stream_prepared(prepared, dummy_request())]
    assert any(event.type == "result" for event in events), events
    prompt = json.dumps(model.streamed[-1], ensure_ascii=False, default=str)
    for current_mode, instruction in TEACHING_REPLY_INSTRUCTIONS.items():
        assert (instruction in prompt) == (mode == current_mode)

    turn = harness.repo.find_turn(conversation, prepared.request_id)
    assert turn.recovery["reply_context"].get("teaching_reply_mode") == mode
    assert turn.recovery["reply_context"]["teaching"] is None

    regenerated_materials = []

    class RecordingReply:
        async def stream(self, material):
            regenerated_materials.append(material)
            yield "请写出你的第一步。"

    harness.service._make_reply = RecordingReply
    await harness.service.regenerate_reply(conversation, prepared.request_id)
    assert regenerated_materials[-1].teaching_reply_mode == mode
    if mode is not None:
        assert TEACHING_REPLY_INSTRUCTIONS[mode] in regenerated_materials[-1].describe()
        harness.service._short_teaching_reply = False
        await harness.service.regenerate_reply(conversation, prepared.request_id)
        assert regenerated_materials[-1].teaching_reply_mode is None
