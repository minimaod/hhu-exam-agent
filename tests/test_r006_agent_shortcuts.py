from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from app.conversations import final_reply
from app.conversations.errors import ConversationConflictError
from app.conversations.graph import DynamicReviewGraph, SchedulerAgent
from app.conversations.models import ExerciseEvaluation
from app.tutoring.models import FollowupAnswer
from tests.f010c_doubles import StreamingToolModel
from tests.f012_support import TEST_USER_ID
from tests.question_fakes import sample_card
from tests.test_f010b_support import dummy_request, make_harness, turn_input
from tests.tool_fakes import tool_call


HINT_REQUEST = "来一道不定积分，再给我一个提示"
FOLLOWUP_REQUEST = "刚才那道题我为什么错了？"
PRIVATE_SOLUTION = "R006_UNREVEALED_REFERENCE"


async def _run(harness, conversation_id: str, query: str):
    prepared = harness.service.prepare_turn(conversation_id, turn_input(query))
    events = [
        event async for event in harness.service.stream_prepared(prepared, dummy_request())
    ]
    result = next((event for event in events if event.type == "result"), None)
    assert result is not None, events
    turn = harness.repo.find_turn(conversation_id, prepared.request_id)
    assert turn is not None and turn.recovery is not None
    return result, turn.recovery["reply_context"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enabled", "query", "card_count", "expected_reason"),
    [
        (True, HINT_REQUEST, 1, "single_card_hint"),
        (False, HINT_REQUEST, 1, "model_finished"),
        (True, HINT_REQUEST, 2, "model_finished"),
        (True, "来一道不定积分，再给我完整答案", 1, "model_finished"),
        (True, "来一道不定积分，只问考点", 1, "model_finished"),
        (True, "来一道不定积分", 1, "model_finished"),
    ],
)
async def test_single_card_hint_only_shortcuts_the_scoped_request(
    tmp_path, enabled, query, card_count, expected_reason,
):
    cards = [
        sample_card(question_id=f"q-{n}", number=str(n), statement=f"题 {n} 可尝试换元。")
        .model_copy(update={"assets": []})
        for n in range(1, card_count + 1)
    ]
    model = StreamingToolModel(
        [
            {"tool_calls": [tool_call("search_questions", {
                "course": "高等数学", "query": "不定积分", "limit": card_count,
                "defer_answer": True, "return_card_only": query == "来一道不定积分",
            })]},
            {"content": "检索已完成。"},
        ],
        ["先观察能否换元。"],
    )
    harness = make_harness(
        tmp_path, cards=cards, replies=["先观察能否换元。"], scheduler=SchedulerAgent(model=model),
    )
    harness.service._single_card_hint = enabled
    harness.questions.answer_text = PRIVATE_SOLUTION
    conversation = harness.service.create_conversation().id

    result, context = await _run(harness, conversation, query)

    assert context["reason"] == expected_reason
    assert [item.question_id for item in result.question_results] == [card.question_id for card in cards]
    if expected_reason == "single_card_hint":
        assert len(model.calls) == 1
        assert not model.streamed
        prompt = json.dumps(harness.reply.models[0].calls[0], ensure_ascii=False)
        assert "题 1 可尝试换元" in prompt
        assert "只给提示" in prompt
        assert PRIVATE_SOLUTION not in prompt
        assert context["authorized"] == []
    elif query == "来一道不定积分":
        assert len(model.calls) == 1
        assert not model.streamed and not harness.reply.models
    else:
        assert len(model.calls) == 2
        assert not harness.reply.models


def seed_scored_attempt(
    repo, conversation_id: str, *, with_process: bool = True, attachments_root: Path | None = None,
):
    problem = repo.create_problem(conversation_id=conversation_id, statement_text="母题检查多项式。")
    exercise = repo.create_exercise(
        id="r006-exercise", conversation_id=conversation_id, problem_id=problem.id,
        root_problem_id=problem.root_problem_id, statement_text="请计算特征值乘积。",
        reference_solution_text=PRIVATE_SOLUTION, knowledge_point="特征值与行列式",
    )
    attachments = ()
    if attachments_root is not None:
        attachments_root.mkdir(parents=True, exist_ok=True)
        path = attachments_root / "attempt.png"
        Image.new("RGB", (2, 2), color="white").save(path)
        repo.create_attachment(
            conversation_id=conversation_id, attachment_id="attempt-image", stored_name="attempt.png",
            mime="image/png", width=2, height=2, size_bytes=path.stat().st_size, sha256="a" * 64,
        )
        attachments = (("attempt-image", "student_solution"),)
    exercise = repo.create_exercise_attempt(
        exercise.id, kind="initial", student_answer_text="1040",
        student_solution_text="我把 5×12×17 算成了 1040。" if with_process else None,
        attachments=attachments,
    )
    return repo.save_attempt_evaluation(
        exercise.current_attempt.id,
        evaluation_json=ExerciseEvaluation(
            is_correct=False, final_answer_assessment="数值有误。",
            step_by_step_analysis="前面的特征值正确。首个错误在最后一步乘法。",
            guidance="把乘积分两步计算。",
        ).model_dump_json(),
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("enabled", "query", "with_process", "with_image", "shortcut"),
    [
        (True, FOLLOWUP_REQUEST, True, False, True),
        (False, FOLLOWUP_REQUEST, True, False, False),
        (True, FOLLOWUP_REQUEST, False, False, False),
        (True, FOLLOWUP_REQUEST, True, True, False),
        (True, "第三步为什么错了？", True, False, False),
        (True, "刚才那道题我为什么错了？请完整推导。", True, False, False),
    ],
)
async def test_light_followup_reuses_only_the_current_verified_attempt(
    tmp_path, enabled, query, with_process, with_image, shortcut,
):
    model = StreamingToolModel(
        [
            {"tool_calls": [tool_call("answer_followup", {
                "question": query, "target": "exercise", "intent": "check_process",
            })]},
            {"content": "反馈已准备。"},
        ],
        ["请复算乘积。"],
    )
    harness = make_harness(
        tmp_path, replies=["请复算乘积。"], scheduler=SchedulerAgent(model=model),
        owner_id=TEST_USER_ID,
    )
    harness.service._light_followup = enabled
    harness.tutor.push_followup(FollowupAnswer(answer="复核最后一步。"))
    conversation = harness.service.create_conversation().id
    exercise = seed_scored_attempt(
        harness.repo, conversation, with_process=with_process,
        attachments_root=tmp_path / "attachments" if with_image else None,
    )

    result, context = await _run(harness, conversation, query)

    if not shortcut:
        assert context["reason"] != "light_followup"
        assert len(harness.tutor.followup_calls) == 1
        if with_image:
            assert len(harness.tutor.followup_calls[0]["student_solution_images"]) == 1
        assert len(model.calls) == 2
        return

    assert context["reason"] == "light_followup"
    assert len(model.calls) == 1 and not model.streamed and not harness.tutor.followup_calls
    assert result.assistant_message == "请复算乘积。"
    assert context["teaching"] is None
    [reference] = context["authorized"]
    assert reference["exercise_id"] == exercise.id
    assert reference["problem_id"] == exercise.problem_id
    assert reference["attempt_id"] == exercise.current_attempt.id
    snapshot_text = json.dumps(context, ensure_ascii=False)
    assert "首个错误在最后一步乘法" not in snapshot_text
    prompt = json.dumps(harness.reply.models[0].calls[0], ensure_ascii=False)
    assert "首个错误在最后一步乘法" in prompt
    assert "5×12×17" in prompt
    assert PRIVATE_SOLUTION not in prompt
    await harness.service.regenerate_reply(conversation, result.request_id)
    assert "首个错误在最后一步乘法" in json.dumps(harness.reply.models[-1].calls, ensure_ascii=False)

    harness.repo.create_exercise_attempt(
        exercise.id, kind="correction", student_answer_text="1020", student_solution_text="重新计算乘积。",
    )
    with pytest.raises(ConversationConflictError, match="作答或反馈已变化"):
        await harness.service.regenerate_reply(conversation, result.request_id)
    assert len(harness.reply.models) == 2


def test_light_followup_drops_evaluation_needing_supplement():
    evaluation = ExerciseEvaluation(
        is_correct=False, final_answer_assessment="需要补写", step_by_step_analysis="错在第二步",
        guidance="请补写", needs_supplement=True,
    )
    exercise = SimpleNamespace(id="exercise", attachments=(), current_attempt=SimpleNamespace(
        exercise_id="exercise", attachments=(), evaluation_json=evaluation.model_dump_json(),
        student_solution_text="作答文字",
    ))
    assert final_reply.light_followup_basis(exercise) is None


@pytest.mark.parametrize("blocked", ["pending", "rejected_count", "needs_user", "waiting_user"])
def test_graph_keeps_pending_and_rejected_actions_on_the_regular_path(blocked):
    observation = {"action": "search_questions", "status": "success", "details": {"single_card_hint": True}}
    state = {"rounds": 1, "observations": [observation]}
    if blocked == "pending":
        state["pending"] = [object()]
    elif blocked == "rejected_count":
        state["rejected_count"] = 1
    elif blocked == "needs_user":
        observation["needs_user"] = True
    else:
        observation["details"]["waiting_user"] = True
    assert DynamicReviewGraph._teaching_shortcut(state) is None
