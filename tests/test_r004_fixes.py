"""R004 登录与做题体验返修：后端回归测试（项 2、项 3、项 7、项 9）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from app.conversations.repository import ConversationRepository, NewProblem
from app.conversations.review_loop import ReviewLoopMixin
from app.materials.models import ArtifactCoverage
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService
from app.mistakes.service import MistakeRecordService
from app.tutoring.models import Source


class _DummyPapers:
    def get_paper(self, paper_id: str):
        return None


def test_r004_item2_basis_unverified_write_does_not_pollute_successful_search() -> None:
    """项 2：只过滤本轮未请求的误调用；学生明确要求保存但被拒时不得隐藏。"""

    unrequested_write = {
        "action": "record_mistake",
        "status": "failed",
        "message": "依据里的原话在本轮学生消息中找不到，请重新引用。",
        "details": {
            "rejected": True,
            "unrequested": True,
            "error_code": "BASIS_UNVERIFIED",
            "needs_user": False,
        },
    }
    search_ok = {
        "action": "search_questions",
        "status": "success",
        "message": "已为你找到 1 道微分中值定理真题。",
        "details": {"count": 1},
    }
    items = ReviewLoopMixin._dynamic_composite_results(
        {"observations": [unrequested_write, search_ok]}
    )
    assert len(items) == 1
    assert items[0].action == "search_questions"
    assert items[0].status == "success"

    # 学生本轮明确要求保存但保存被拒（unrequested 不为 True）：即使查题成功，也绝不能隐藏保存失败
    explicit_requested_save_rejected = {
        "action": "record_mistake",
        "status": "failed",
        "message": "依据里的原话在本轮学生消息中找不到，请重新引用。",
        "details": {
            "rejected": True,
            "error_code": "BASIS_UNVERIFIED",
            "needs_user": False,
        },
    }
    explicit_items = ReviewLoopMixin._dynamic_composite_results(
        {"observations": [explicit_requested_save_rejected, search_ok]}
    )
    assert [(it.action, it.status) for it in explicit_items] == [
        ("record_mistake", "failed"),
        ("search_questions", "success"),
    ]

    # 若整轮没有任何成功动作（或发生真实失败），仍需保留失败提示
    only_items = ReviewLoopMixin._dynamic_composite_results(
        {"observations": [unrequested_write]}
    )
    assert len(only_items) == 1
    assert only_items[0].status == "failed"

    real_failure_state = {
        "observations": [
            search_ok,
            {
                "action": "record_mistake",
                "status": "failed",
                "message": "本地学习数据暂时不可用，请稍后再试。",
                "details": {"error_code": "STORAGE_UNAVAILABLE"},
            },
        ]
    }
    real_items = ReviewLoopMixin._dynamic_composite_results(real_failure_state)
    assert [it.status for it in real_items] == ["success", "failed"]

    # 二次复核反例 1：“找一道高数真题，然后记录这题”必须识别为明确保存请求，不误判为 unrequested
    from app.conversations.authorization import authorize_action

    assert authorize_action("record_mistake", "找一道高数真题，然后记录这题", transcript=[]) is None
    assert authorize_action("record_mistake", "来一道微分中值定理真题", transcript=[]) is not None
    assert authorize_action("record_mistake", "查看我的学习记录", transcript=[]) is not None

    # 第四轮复核：被拦截的未请求保存误调用必须从终局回复模型输入中滤掉；
    # 明确要求保存但被拒的调用仍需保留在终局回复依据中。
    from app.conversations.graph import SchedulerAgent

    unrequested_with_id = {
        "call_id": "call-save-unreq",
        **unrequested_write,
    }
    search_with_id = {
        "call_id": "call-search-ok",
        **search_ok,
    }
    ignored_ids = ReviewLoopMixin._unrequested_rejected_call_ids(
        {"observations": [unrequested_with_id, search_with_id]}
    )
    assert ignored_ids == {"call-save-unreq"}

    explicit_with_id = {
        "call_id": "call-save-explicit",
        **explicit_requested_save_rejected,
    }
    assert (
        ReviewLoopMixin._unrequested_rejected_call_ids(
            {"observations": [explicit_with_id, search_with_id]}
        )
        == set()
    )

    scheduler = SchedulerAgent.__new__(SchedulerAgent)
    scheduler._ignored_finalize_call_ids = set()
    scheduler._messages = [
        {"role": "user", "content": "来一道微分中值定理真题"},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {"id": "call-search-ok", "type": "function", "function": {"name": "search_questions", "arguments": "{}"}},
                {"id": "call-save-unreq", "type": "function", "function": {"name": "record_mistake", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call-search-ok", "content": '{"status":"success"}'},
        {"role": "tool", "tool_call_id": "call-save-unreq", "content": '{"status":"failed","error_code":"BASIS_UNVERIFIED"}'},
    ]
    import asyncio
    from app.conversations.graph import ActionOutcome, ActionPlan, DynamicReviewGraph, ExecutionResult

    scheduler._observed = {"call-save-unreq", "call-search-ok"}

    async def execute(action, _state):
        if action.action == "record_mistake":
            outcome = ActionOutcome(
                action.action, "failed", "旧保存指令被拦截",
                details=unrequested_write["details"], error_code="BASIS_UNVERIFIED",
            )
        else:
            outcome = ActionOutcome(action.action, "success", "已找到真题")
        return ExecutionResult(outcome, {})

    async def execute_both():
        graph = DynamicReviewGraph(scheduler, execute)
        state = await graph._execute({"pending": [
            ActionPlan(action="record_mistake", tool_call_id="call-save-unreq"),
            ActionPlan(action="search_questions", tool_call_id="call-search-ok"),
        ]})
        return await graph._execute(state)

    scheduler.ignore_tool_calls_for_finalize(
        ReviewLoopMixin._unrequested_rejected_call_ids(asyncio.run(execute_both()))
    )
    final_msgs = scheduler._finalize_messages()
    tool_msg_ids = [m["tool_call_id"] for m in final_msgs if m.get("role") == "tool"]
    assert tool_msg_ids == ["call-search-ok"]
    assistant_call_ids = [
        tc["id"]
        for m in final_msgs
        if m.get("role") == "assistant"
        for tc in (m.get("tool_calls") or [])
    ]
    assert assistant_call_ids == ["call-search-ok"]


def test_r004_item3_save_selected_question_before_explanation_and_dedup(tmp_path: Path) -> None:
    """项 3：已选真题允许未讲解时直接保存到错题本，explanation 为空，重复保存返回同一条记录。"""

    db_path = tmp_path / "r004_mistakes.sqlite3"
    repo = ConversationRepository(db_path)
    repo.initialize()
    conv = repo.create_conversation()

    # 模拟已选真题尚未讲解时建立的题目锚点
    problem = repo.create_problem_version(
        conversation_id=conv.id,
        problem=NewProblem(
            statement_text="证明存在 ξ ∈ (a, b) 使得 f'(ξ) = (f(b)-f(a))/(b-a)。",
            status="awaiting_supplement",
            clarity="clear",
            unclear_points=[],
            uncertainties=[],
            source=Source(
                type="registered_paper",
                paper_id="paper-math-1",
                paper_title="2024 高等数学期末",
            ),
            student_answer_text=None,
            solution_text=None,
            explanation=None,
        ),
    )

    records = MistakeRecordService(
        repo,
        _DummyPapers(),  # type: ignore[arg-type]
        make_tutor=None,
        tutoring_error=None,
        attachments_root=tmp_path / "att",
    )

    detail1, created1, needs_update1 = records.create_from_problem(
        conversation_id=conv.id,
        problem_id=problem.id,
        request_id="req-save-1",
        allow_unexplained=True,
    )
    assert created1 is True
    assert needs_update1 is False
    assert detail1.explanation is None
    assert detail1.source.paper_id == "paper-math-1"
    assert "证明存在" in detail1.statement_text

    # 重复保存返回同一条记录
    detail2, created2, _ = records.create_from_problem(
        conversation_id=conv.id,
        problem_id=problem.id,
        request_id="req-save-2",
        allow_unexplained=True,
    )
    assert created2 is False
    assert detail2.id == detail1.id

    # 非真题且模糊未讲解的题目仍被拦截
    unclear = repo.create_problem_version(
        conversation_id=conv.id,
        problem=NewProblem(
            statement_text="看不清的图片",
            status="awaiting_supplement",
            clarity="unclear",
            unclear_points=["题干模糊"],
            uncertainties=[],
            source=Source(type="none"),
            student_answer_text=None,
            solution_text=None,
            explanation=None,
        ),
    )
    with pytest.raises(Exception):
        records.create_from_problem(
            conversation_id=conv.id,
            problem_id=unclear.id,
            request_id="req-save-3",
        )

    # 第四轮复核：首次保存未讲解已选真题后，当前选题与单题来源快照不得丢失；
    # 查出多道新题且未选定其中一题时，说“记录这题”必须识别为多题指代不清，不误存旧题。
    from types import SimpleNamespace
    from app.conversations.practice import PracticeMixin

    conv2 = repo.create_conversation()
    snapshot_payload = {
        "question_id": "q-mvt-1",
        "build_id": "build-1",
        "content_sha256": "sha-mvt-1",
        "number_label": "3",
        "question_type": "solve",
        "statement": "证明拉格朗日中值定理。",
        "pages": {"statement": [2], "answer": [5]},
        "source": {
            "paper_id": "paper-math-1",
            "paper_title": "2024 高等数学期末",
            "academic_year": "2024-2025",
            "question_number": "3",
            "may_show_answer": False,
            "download_url": "/api/papers/paper-math-1/download",
        },
        "source_url": "/api/questions/source?q=1",
        "answer": {"state": "none", "available": False},
        "review": {"status": "approved", "approved": True, "stale": False},
        "knowledge_points": [],
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO question_selections (
                id, conversation_id, request_id, source_request_id,
                question_id, paper_id, build_id, source_version, content_sha256,
                question_type, number_label, snapshot_json, problem_id,
                active, created_at, updated_at
            ) VALUES (
                'sel-r004-1', ?, 'req-q1', 'req-q1',
                'q-mvt-1', 'paper-math-1', 'build-1', 'v1', 'sha-mvt-1',
                'solve', '3', ?, NULL,
                1, '2026-11-26T00:00:00+00:00', '2026-11-26T00:00:00+00:00'
            )
            """,
            (conv2.id, json.dumps(snapshot_payload, ensure_ascii=False)),
        )
        conn.commit()
    sel = repo.get_active_question(conv2.id)
    assert sel is not None

    class _DummyQuestions:
        def card_for_selection(self, selection, *, selected: bool = True):
            return SimpleNamespace(
                question_id=selection.question_id,
                selected=selected,
                statement="证明拉格朗日中值定理。",
                number_label="3",
                question_type="solve",
                options=[],
                formulas=[],
                code_lines=[],
                blank_marks=[],
                content_issues=[],
                assets=[],
                source=SimpleNamespace(
                    paper_id="paper-math-1",
                    paper_title="2024 高等数学期末",
                    academic_year="2024-2025",
                    question_number="3",
                ),
            )

    class _PracticeHarness(PracticeMixin):
        def __init__(self) -> None:
            self._repository = repo
            self.questions = _DummyQuestions()

    harness = _PracticeHarness()
    ctx = SimpleNamespace(
        question_selection=sel,
        problem_id=None,
        question_card=None,
    )
    prepared = SimpleNamespace(conversation_id=conv2.id)
    ensured = harness._ensure_selected_question_problem(prepared, ctx)  # type: ignore[arg-type]
    assert ensured is not None
    active_sel = repo.get_active_question(conv2.id)
    assert active_sel is not None
    assert active_sel.id == sel.id
    assert active_sel.problem_id == ensured.id
    assert ctx.question_card is not None
    assert ctx.question_card.question_id == "q-mvt-1"
    assert ctx.question_card.selected is True
    assert ctx.question_selection.problem_id == ensured.id

    # 模拟随后又查出 2 道新题且未选定单题：必须判为多题指代不清
    multi_turn = SimpleNamespace(
        id="t-multi",
        request_id="req-multi",
        status="completed",
        user_message="给我找两道高数真题",
        assistant_message="找到两道题",
        question=None,
        question_results=[
            SimpleNamespace(question_id="q-new-1", number_label="1"),
            SimpleNamespace(question_id="q-new-2", number_label="2"),
        ],
    )
    ambiguous_ctx = SimpleNamespace(
        conversation_id=conv2.id,
        question_card=None,
        question_selection=active_sel,
        question_results=[],
        exercise=None,
        transcript=[],
    )
    review_harness = SimpleNamespace(
        _repository=SimpleNamespace(list_turns=lambda _cid: [multi_turn]),
        _question_operation_problem=lambda _ctx: ensured,
    )
    assert ReviewLoopMixin._is_multi_question_ambiguous(review_harness, ambiguous_ctx) is True  # type: ignore[arg-type]


def test_r004_item7_and_item9_artifact_reuse_and_quiz_isolation(tmp_path: Path) -> None:
    """项 7：跨 course_hint 复用已有笔记/运行中任务/补缺项，OCR 更新后可生成新版；项 9：单题提交不串题。"""

    db_path = tmp_path / "r004_materials.sqlite3"
    conv_repo = ConversationRepository(db_path, owner_id="u-r004")
    conv_repo.initialize()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO users (id, username, username_normalized, password_hash, created_at)
            VALUES ('u-r004', 'r004user', 'r004user', 'hash', '2026-11-26T00:00:00+00:00')
            """
        )
        conn.commit()
    conv = conv_repo.create_conversation()
    mat_repo = MaterialRepository(db_path, owner_id="u-r004")

    pdf_bytes = b"%PDF-1.4 physics lecture 1-36"
    sha = hashlib.sha256(pdf_bytes).hexdigest()
    mat = mat_repo.create_material(
        material_id="mat-phys-1",
        display_name="大学物理II期中讲座(1).pdf",
        stored_name="phys.pdf",
        file_sha256=sha,
        size_bytes=len(pdf_bytes),
        page_count=36,
        max_per_user=20,
    )
    coverage = None

    # 1. 会话资料卡（course_hint=None）首次获取并生成 notes
    acq1 = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=1,
        end_page=36,
        rule_version="exampass-v1:hashA",
        coverage=coverage,
        course_hint=None,
        default_title="大学物理II期中讲座(1)",
        outputs=("notes",),
        conversation_id=conv.id,
    )
    assert acq1.reused is False
    assert acq1.generation_token is not None

    # 2. 正在生成期间，自然语言入口带 course_hint="大学物理" 请求 notes -> 复用同一运行中任务
    acq_running = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=1,
        end_page=36,
        rule_version="exampass-v1:hashA",
        coverage=coverage,
        course_hint="大学物理",
        default_title="大学物理II期中讲座(1)",
        outputs=("notes",),
        conversation_id=conv.id,
    )
    assert acq_running.reused is True
    assert acq_running.status == "generating"
    assert acq_running.artifact_id == acq1.artifact_id

    # 完成骨架、笔记并写入两道测试题用于验证项 9
    skeleton = {
        "title": "静电场",
        "modules": [
            {
                "name": "静电场",
                "knowledge_points": [
                    {"id": "kc.1", "name": "电场强度", "pages": [3]},
                    {"id": "kc.2", "name": "高斯定理", "pages": [5]},
                ],
            }
        ],
    }
    assert mat_repo.save_artifact_step_skeleton(
        artifact_id=acq1.artifact_id,
        generation_token=acq1.generation_token,
        title="静电场",
        skeleton=skeleton,
        graph_tree={"nodes": [], "edges": []},
        mark_graph_ready=False,
        next_step="notes",
    )
    assert mat_repo.save_artifact_step_notes(
        artifact_id=acq1.artifact_id,
        generation_token=acq1.generation_token,
        notes_html="<h3 data-kc='kc.1'>电场强度</h3><p>内容</p>",
        next_step="completed",
    )
    mat_repo.complete_artifact_generation(
        artifact_id=acq1.artifact_id,
        generation_token=acq1.generation_token,
        coverage_warnings=[],
        mark_outputs_ready=("notes",),
    )

    # 3. 笔记就绪后，自然语言入口（course_hint="大学物理"）再次请求 notes -> 零模型调用直接复用
    acq_reused = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=1,
        end_page=36,
        rule_version="exampass-v1:hashA",
        coverage=coverage,
        course_hint="大学物理",
        default_title="大学物理II期中讲座(1)",
        outputs=("notes",),
        conversation_id=conv.id,
    )
    assert acq_reused.reused is True
    assert acq_reused.status == "ready"
    assert acq_reused.artifact_id == acq1.artifact_id

    # 4. 即使同 material_id 存在一条带精确 course_hint 但 notes 失败的旧记录，
    #    同时请求 ["notes", "quiz"] 仍优先选中已有 ready 笔记的兼容记录，只补 quiz 不重跑笔记
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                created_at, updated_at
            ) VALUES (
                'art-failed-phys', 'u-r004', ?, ?, 1, 36,
                'exampass-v1:hashA', '大学物理', '失败记录', 0, 'failed', 'notes',
                '["notes"]', 'failed', 'none', 'none',
                '2026-11-26T00:00:00+00:00', '2026-11-26T23:59:59+00:00'
            )
            """,
            (mat.id, sha),
        )
        conn.commit()

    acq_fill = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=1,
        end_page=36,
        rule_version="exampass-v1:hashA",
        coverage=coverage,
        course_hint="大学物理",
        default_title="大学物理II期中讲座(1)",
        outputs=("notes", "quiz"),
        conversation_id=conv.id,
    )
    assert acq_fill.reused is False
    assert acq_fill.output_sources["notes"].artifact_id == acq1.artifact_id
    assert acq_fill.quiz_status == "generating"
    assert acq_fill.generation_outputs == ("quiz",)
    assert acq_fill.generation_token is not None

    # 显式指定不同课程（化学 vs 物理）时，不跨课程复用已有物理成果
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                notes_html, created_at, updated_at
            ) VALUES (
                'art-phys-only', 'u-r004', ?, ?, 2, 10,
                'exampass-v1:hashP', '物理', '物理笔记', 0, 'ready', 'completed',
                '["notes"]', 'ready', 'none', 'none',
                '<h3>物理</h3>', '2026-11-26T00:00:00+00:00', '2026-11-26T00:00:00+00:00'
            )
            """,
            (mat.id, sha),
        )
        conn.commit()

    # 先把 acq_fill 完成再测显式化学，避免 active_rows 冲突
    questions = [
        {
            "sort_order": 1,
            "kc_id": "kc.1",
            "q_type": "choice",
            "stem": "题1",
            "options": ["A1", "B1"],
            "answer": 0,
            "explanation": "解析1",
            "pitfall": "",
            "cognitive": "understand",
            "difficulty": "easy",
            "points": 2.0,
            "source_pages": [3],
        },
        {
            "sort_order": 2,
            "kc_id": "kc.2",
            "q_type": "choice",
            "stem": "题2",
            "options": ["A2", "B2"],
            "answer": 1,
            "explanation": "解析2",
            "pitfall": "",
            "cognitive": "apply",
            "difficulty": "medium",
            "points": 2.0,
            "source_pages": [5],
        },
    ]
    mat_repo.save_artifact_step_quiz(
        artifact_id=acq_fill.artifact_id,
        generation_token=acq_fill.generation_token,
        questions=questions,
    )
    mat_repo.complete_artifact_generation(
        artifact_id=acq_fill.artifact_id,
        generation_token=acq_fill.generation_token,
        coverage_warnings=[],
        mark_outputs_ready=("notes", "quiz"),
    )

    # 显式指定“化学”不复用“物理”成果
    acq_chem = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=2,
        end_page=10,
        rule_version="exampass-v1:hashP",
        coverage=coverage,
        course_hint="化学",
        default_title="化学笔记",
        outputs=("notes",),
        conversation_id=conv.id,
    )
    assert acq_chem.reused is False
    assert acq_chem.artifact_id != "art-phys-only"
    mat_repo.complete_artifact_generation(
        artifact_id=acq_chem.artifact_id,
        generation_token=acq_chem.generation_token or "",
        coverage_warnings=[],
        mark_outputs_ready=("notes",),
    )

    # 5. OCR 更新后 rule_version 变化 -> 仍可生成新版，不误复用旧版
    acq_new_ocr = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=1,
        end_page=36,
        rule_version="exampass-v1:hashB_after_ocr",
        coverage=coverage,
        course_hint="大学物理",
        default_title="大学物理II期中讲座(1)",
        outputs=("notes",),
        conversation_id=conv.id,
    )
    assert acq_new_ocr.reused is False
    assert acq_new_ocr.artifact_id != acq_fill.artifact_id
    mat_repo.complete_artifact_generation(
        artifact_id=acq_new_ocr.artifact_id,
        generation_token=acq_new_ocr.generation_token or "",
        coverage_warnings=[],
        mark_outputs_ready=("notes",),
    )

    # 6. 项 9 后端核查：仅提交题 1，题 2 不受任何影响，重新读取保持一致
    from app.config import MaterialConfigState

    svc = MaterialService(
        mat_repo,
        config=MaterialConfigState(),
        materials_root=tmp_path / "storage",
    )
    detail_before = svc.get_artifact(acq_fill.artifact_id)
    q1_id = detail_before.questions[0].id
    q2_id = detail_before.questions[1].id

    detail_after = svc.submit_quiz_attempt(
        artifact_id=acq_fill.artifact_id,
        question_id=q1_id,
        user_answer=0,
    )
    by_id = {q.id: q for q in detail_after.questions}
    assert by_id[q1_id].attempt is not None
    assert by_id[q1_id].attempt.is_correct is True
    assert by_id[q2_id].attempt is None

    reloaded = svc.get_artifact(acq_fill.artifact_id)
    reloaded_by_id = {q.id: q for q in reloaded.questions}
    assert reloaded_by_id[q1_id].attempt is not None
    assert reloaded_by_id[q1_id].attempt.user_answer == 0
    assert reloaded_by_id[q2_id].attempt is None

    # 7. 二次复核反例 3：空 course_hint 补生成“物理”测试后，写回 course_hint='物理'，随后请求“化学”测试不复用
    acq_empty_base = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=11,
        end_page=15,
        rule_version="exampass-v1:hashC",
        coverage=None,
        course_hint="",
        default_title="第11-15页",
        outputs=("notes",),
        conversation_id=conv.id,
    )
    assert mat_repo.save_artifact_step_skeleton(
        artifact_id=acq_empty_base.artifact_id,
        generation_token=acq_empty_base.generation_token or "",
        title="第11-15页",
        skeleton=skeleton,
        graph_tree={"nodes": [], "edges": []},
        mark_graph_ready=False,
        next_step="notes",
    )
    assert mat_repo.save_artifact_step_notes(
        artifact_id=acq_empty_base.artifact_id,
        generation_token=acq_empty_base.generation_token or "",
        notes_html="<h3>空提示笔记</h3>",
        next_step="completed",
    )
    mat_repo.complete_artifact_generation(
        artifact_id=acq_empty_base.artifact_id,
        generation_token=acq_empty_base.generation_token or "",
        coverage_warnings=[],
        mark_outputs_ready=("notes",),
    )
    acq_phys_fill = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=11,
        end_page=15,
        rule_version="exampass-v1:hashC",
        coverage=None,
        course_hint="物理",
        default_title="第11-15页",
        outputs=("quiz",),
        conversation_id=conv.id,
    )
    assert acq_phys_fill.artifact_id == acq_empty_base.artifact_id
    mat_repo.save_artifact_step_quiz(
        artifact_id=acq_phys_fill.artifact_id,
        generation_token=acq_phys_fill.generation_token or "",
        questions=questions,
    )
    mat_repo.complete_artifact_generation(
        artifact_id=acq_phys_fill.artifact_id,
        generation_token=acq_phys_fill.generation_token or "",
        coverage_warnings=[],
        mark_outputs_ready=("quiz",),
    )
    acq_chem_quiz = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=11,
        end_page=15,
        rule_version="exampass-v1:hashC",
        coverage=None,
        course_hint="化学",
        default_title="第11-15页",
        outputs=("quiz",),
        conversation_id=conv.id,
    )
    assert acq_chem_quiz.reused is False
    assert acq_chem_quiz.artifact_id != acq_phys_fill.artifact_id
    mat_repo.complete_artifact_generation(
        artifact_id=acq_chem_quiz.artifact_id,
        generation_token=acq_chem_quiz.generation_token or "",
        coverage_warnings=[],
        mark_outputs_ready=("quiz",),
    )

    # 8. 第四轮收敛：分散在不同记录里的笔记与测试各自按原记录零重跑独立复用，不跨记录复制合并
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, notes_html, created_at, updated_at
            ) VALUES (
                'art-split-notes', 'u-r004', ?, ?, 21, 25,
                'exampass-v1:hashSplit', '', '分散笔记', 0, 'ready', 'completed',
                '["notes"]', 'ready', 'none', 'none',
                ?, '<h3 data-kc="kc.1">分散笔记</h3><p>内容</p>',
                '2026-11-26T00:00:00+00:00', '2026-11-26T00:00:00+00:00'
            )
            """,
            (mat.id, sha, json.dumps(skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, created_at, updated_at
            ) VALUES (
                'art-split-quiz', 'u-r004', ?, ?, 21, 25,
                'exampass-v1:hashSplit', '物理', '分散测试', 0, 'ready', 'completed',
                '["quiz"]', 'none', 'ready', 'none',
                ?, '2026-11-26T00:00:01+00:00', '2026-11-26T00:00:01+00:00'
            )
            """,
            (mat.id, sha, json.dumps(skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_quiz_questions (
                id, artifact_id, owner_id, sort_order, kc_id, q_type, stem,
                options_json, answer_json, explanation, pitfall, cognitive,
                difficulty, points, source_pages_json, created_at
            ) VALUES (
                'q-split-1', 'art-split-quiz', 'u-r004', 1, 'kc.1', 'choice', '分散测试题',
                '["A","B"]', '0', '解析', '', 'understand', 'easy', 2.0, '[21]',
                '2026-11-26T00:00:01+00:00'
            )
            """
        )
        conn.commit()

    # 分别请求 notes 和 quiz 时，各自零模型调用直接返回原记录，保留原 artifact_id 与题目
    acq_notes_only = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=21,
        end_page=25,
        rule_version="exampass-v1:hashSplit",
        coverage=None,
        course_hint="物理",
        default_title="第21-25页",
        outputs=("notes",),
        conversation_id=conv.id,
    )
    assert acq_notes_only.reused is True
    assert acq_notes_only.artifact_id == "art-split-notes"

    acq_quiz_only = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=21,
        end_page=25,
        rule_version="exampass-v1:hashSplit",
        coverage=None,
        course_hint="物理",
        default_title="第21-25页",
        outputs=("quiz",),
        conversation_id=conv.id,
    )
    assert acq_quiz_only.reused is True
    assert acq_quiz_only.artifact_id == "art-split-quiz"
    split_with_graph = mat_repo.acquire_artifact_generation(
        material_id=mat.id, file_sha256=sha, start_page=21, end_page=25,
        rule_version="exampass-v1:hashSplit", course_hint="物理", default_title="第21-25页",
        outputs=("notes", "quiz", "graph"), conversation_id=conv.id,
    )
    assert split_with_graph.generation_outputs == ("graph",)
    pending = mat_repo.acquire_artifact_generation(
        material_id=mat.id, file_sha256=sha, start_page=21, end_page=25,
        rule_version="exampass-v1:hashSplit", course_hint="物理", default_title="第21-25页",
        outputs=("notes", "quiz", "graph"), conversation_id=conv.id,
    )
    assert pending.reused and pending.generation_token is None
    assert pending.output_sources["graph"].status == "generating"
    assert pending.output_sources["notes"].artifact_id == "art-split-notes"
    mat_repo.complete_artifact_generation(
        artifact_id=split_with_graph.artifact_id, generation_token=split_with_graph.generation_token,
        coverage_warnings=[], mark_outputs_ready=("graph",),
    )

    # 9. 二次/第四轮复核（后端）：OCR 更新导致页文本变化后，会话资料卡与个人资料页列表均标记 matches_current_input=False
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO personal_material_pages (
                material_id, page_no, extracted_text, char_count,
                scanned_suspect, garbled_ratio, formula_warning,
                parser_version, created_at
            ) VALUES (
                ?, 1, 'OCR 更新后的全新文字内容，足够长以被判为可用页。', 24,
                0, 0.0, 0, 'ocr-v1', '2026-11-26T00:00:00+00:00'
            )
            """,
            (mat.id,),
        )
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                notes_html, created_at, updated_at
            ) VALUES (
                'art-stale-ocr', 'u-r004', ?, ?, 1, 1,
                'exampass-v4:input:stale_digest', '', '旧版笔记', 0, 'ready', 'completed',
                '["notes"]', 'ready', 'none', 'none',
                '<h3>旧版</h3>', '2026-11-26T00:00:00+00:00', '2026-11-26T00:00:00+00:00'
            )
            """,
            (mat.id, sha),
        )
        conn.commit()
    conv_mats = mat_repo.list_conversation_materials(conv.id)
    stale_art = next(
        a for item in conv_mats for a in item.artifacts if a.id == "art-stale-ocr"
    )
    assert stale_art.matches_current_input is False
    personal_arts = mat_repo.list_artifacts_for_material(mat.id)
    personal_stale = next(a for a in personal_arts if a.id == "art-stale-ocr")
    assert personal_stale.matches_current_input is False

    # 10. 第四轮收敛：单记录补缺绝不删除旧成果/原题/5分作答/批注，旧记录完整保留
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, notes_html, created_at, updated_at
            ) VALUES (
                'art-keep-notes', 'u-r004', ?, ?, 26, 28,
                'exampass-v1:hashKeep', '', '保留笔记', 0, 'ready', 'completed',
                '["notes"]', 'ready', 'none', 'none',
                ?, '<h3 data-kc="kc.1">保留笔记</h3>',
                '2026-11-26T00:00:00+00:00', '2026-11-26T00:00:00+00:00'
            )
            """,
            (mat.id, sha, json.dumps(skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, created_at, updated_at
            ) VALUES (
                'art-keep-quiz', 'u-r004', ?, ?, 26, 28,
                'exampass-v1:hashKeep', '物理', '保留测试', 0, 'ready', 'completed',
                '["quiz"]', 'none', 'ready', 'none',
                ?, '2026-11-26T00:00:01+00:00', '2026-11-26T00:00:01+00:00'
            )
            """,
            (mat.id, sha, json.dumps(skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_quiz_questions (
                id, artifact_id, owner_id, sort_order, kc_id, q_type, stem,
                options_json, answer_json, explanation, pitfall, cognitive,
                difficulty, points, source_pages_json, created_at
            ) VALUES (
                'q-keep-5pt', 'art-keep-quiz', 'u-r004', 1, 'kc.1', 'choice', '5分原题',
                '["A","B"]', '0', '解析', '', 'understand', 'easy', 5.0, '[26]',
                '2026-11-26T00:00:01+00:00'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO material_quiz_attempts (
                id, question_id, artifact_id, owner_id, user_answer_json,
                is_correct, score, max_points, grading_status, evaluation_json,
                revealed_solution_at, answered_after_revealed, created_at, updated_at
            ) VALUES (
                'att-keep-5pt', 'q-keep-5pt', 'art-keep-quiz', 'u-r004', '0',
                1, 5.0, 5.0, 'auto_graded', '{"feedback":"答对"}',
                '2026-11-26T00:00:02+00:00', 0,
                '2026-11-26T00:00:02+00:00', '2026-11-26T00:00:02+00:00'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO material_graph_notes (
                id, owner_id, material_id, artifact_id, node_id, note_text, updated_at
            ) VALUES (
                'note-keep-1', 'u-r004', ?, 'art-keep-quiz', 'kc.1', '我的重要批注',
                '2026-11-26T00:00:02+00:00'
            )
            """,
            (mat.id,),
        )
        conn.commit()

    acq_keep = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=26,
        end_page=28,
        rule_version="exampass-v1:hashKeep",
        coverage=None,
        course_hint="物理",
        default_title="第26-28页",
        outputs=("notes", "quiz"),
        conversation_id=conv.id,
    )
    assert acq_keep.reused is True
    assert acq_keep.generation_token is None
    assert acq_keep.output_sources["notes"].artifact_id == "art-keep-notes"
    assert acq_keep.output_sources["quiz"].artifact_id == "art-keep-quiz"
    assert acq_keep.output_sources["quiz"].question_count == 1
    old_quiz_detail = mat_repo.get_artifact_detail("art-keep-quiz")
    assert old_quiz_detail.questions[0].id == "q-keep-5pt"
    assert old_quiz_detail.questions[0].attempt is not None
    assert old_quiz_detail.questions[0].attempt.score == 5.0
    assert (old_quiz_detail.kc_notes.get("kc.1") or old_quiz_detail.graph_notes.get("kc.1")) == "我的重要批注"
    old_notes_detail = mat_repo.get_artifact_detail("art-keep-notes")
    assert "保留笔记" in old_notes_detail.notes_html

    # 11. 第三/第四轮复核：未指定课程请求绝不把“化学”测试合进“物理”成果，且无课程记录不跨课吸收物理与化学
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, notes_html, created_at, updated_at
            ) VALUES (
                'art-mix-phys', 'u-r004', ?, ?, 29, 30,
                'exampass-v1:hashMix', '物理', '物理笔记', 0, 'ready', 'completed',
                '["notes"]', 'ready', 'none', 'none',
                ?, '<h3 data-kc="kc.1">物理</h3>',
                '2026-11-26T00:00:05+00:00', '2026-11-26T00:00:05+00:00'
            )
            """,
            (mat.id, sha, json.dumps(skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, created_at, updated_at
            ) VALUES (
                'art-mix-chem', 'u-r004', ?, ?, 29, 30,
                'exampass-v1:hashMix', '化学', '化学测试', 0, 'ready', 'completed',
                '["quiz"]', 'none', 'ready', 'none',
                ?, '2026-11-26T00:00:01+00:00', '2026-11-26T00:00:01+00:00'
            )
            """,
            (mat.id, sha, json.dumps(skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_quiz_questions (
                id, artifact_id, owner_id, sort_order, kc_id, q_type, stem,
                options_json, answer_json, explanation, pitfall, cognitive,
                difficulty, points, source_pages_json, created_at
            ) VALUES (
                'q-mix-chem', 'art-mix-chem', 'u-r004', 1, 'kc.1', 'choice', '化学反应速率题',
                '["A","B"]', '0', '解析', '', 'understand', 'easy', 2.0, '[29]',
                '2026-11-26T00:00:01+00:00'
            )
            """
        )
        conn.commit()

    acq_unspec = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=29,
        end_page=30,
        rule_version="exampass-v1:hashMix",
        coverage=None,
        course_hint="",
        default_title="第29-30页",
        outputs=("notes", "quiz"),
        conversation_id=conv.id,
    )
    assert acq_unspec.reused is False
    assert acq_unspec.artifact_id not in ("art-mix-phys", "art-mix-chem")
    assert not acq_unspec.output_sources
    assert acq_unspec.quiz_status == "generating"
    assert acq_unspec.existing_questions == []
    mat_repo.complete_artifact_generation(
        artifact_id=acq_unspec.artifact_id,
        generation_token=acq_unspec.generation_token or "",
        coverage_warnings=[],
        mark_outputs_ready=("notes",),
    )

    # 12. 第三轮复核反例 3：不同知识骨架的测试题（kc_id 不在目标骨架中）绝不强行合入
    other_skeleton = {
        "title": "另一套骨架",
        "modules": [
            {
                "name": "模块B",
                "knowledge_points": [
                    {"id": "kc.other.99", "name": "完全不同的知识点", "pages": [31]},
                ],
            }
        ],
    }
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, notes_html, created_at, updated_at
            ) VALUES (
                'art-skel-notes', 'u-r004', ?, ?, 31, 32,
                'exampass-v1:hashSkel', '', '骨架A笔记', 0, 'ready', 'completed',
                '["notes"]', 'ready', 'none', 'none',
                ?, '<h3 data-kc="kc.1">骨架A</h3>',
                '2026-11-26T00:00:05+00:00', '2026-11-26T00:00:05+00:00'
            )
            """,
            (mat.id, sha, json.dumps(skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, is_sample, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                skeleton_json, created_at, updated_at
            ) VALUES (
                'art-skel-quiz', 'u-r004', ?, ?, 31, 32,
                'exampass-v1:hashSkel', '物理', '骨架B测试', 0, 'ready', 'completed',
                '["quiz"]', 'none', 'ready', 'none',
                ?, '2026-11-26T00:00:01+00:00', '2026-11-26T00:00:01+00:00'
            )
            """,
            (mat.id, sha, json.dumps(other_skeleton, ensure_ascii=False)),
        )
        conn.execute(
            """
            INSERT INTO material_quiz_questions (
                id, artifact_id, owner_id, sort_order, kc_id, q_type, stem,
                options_json, answer_json, explanation, pitfall, cognitive,
                difficulty, points, source_pages_json, created_at
            ) VALUES (
                'q-skel-other', 'art-skel-quiz', 'u-r004', 1, 'kc.other.99', 'choice', '不同骨架题',
                '["A","B"]', '0', '解析', '', 'understand', 'easy', 2.0, '[31]',
                '2026-11-26T00:00:01+00:00'
            )
            """
        )
        conn.commit()

    acq_skel = mat_repo.acquire_artifact_generation(
        material_id=mat.id,
        file_sha256=sha,
        start_page=31,
        end_page=32,
        rule_version="exampass-v1:hashSkel",
        coverage=None,
        course_hint="",
        default_title="第31-32页",
        outputs=("notes", "quiz"),
        conversation_id=conv.id,
    )
    assert acq_skel.reused is True
    assert acq_skel.generation_token is None
    assert acq_skel.output_sources["notes"].artifact_id == "art-skel-notes"
    assert acq_skel.output_sources["quiz"].artifact_id == "art-skel-quiz"


def test_r004_records_original_question_source_on_first_save_and_repairs_existing(tmp_path: Path) -> None:
    from types import SimpleNamespace

    from app.conversations.context import DynamicContextMixin
    from app.conversations.practice import PracticeMixin
    from tests.question_fakes import FakeQuestionRuntime, SOURCE_VERSION, sample_card

    class Service(DynamicContextMixin, ReviewLoopMixin, PracticeMixin):
        pass

    repo = ConversationRepository(tmp_path / "study.sqlite3")
    repo.initialize()
    service = Service()
    service._repository = repo
    card = sample_card()
    service.questions = FakeQuestionRuntime([card])
    service._records = MistakeRecordService(repo, _DummyPapers(), make_tutor=None, tutoring_error=None,
                                            attachments_root=tmp_path / "attachments")
    conv = repo.create_conversation()
    selection = repo.create_question_selection(
        conversation_id=conv.id, request_id="search", source_request_id="search",
        card=card, build_id=card.build_id, source_version=SOURCE_VERSION,
    )

    def save(request_id: str) -> str:
        turn = repo.start_turn(conv.id, request_id, "记录这题", kind="dynamic")
        prepared = SimpleNamespace(
            conversation_id=conv.id, request_id=request_id, input=SimpleNamespace(text="记录这题"), turn=turn,
        )
        ctx = service._load_dynamic_context(conv.id)
        result = service._dynamic_record_mistake(prepared, ctx, lambda *_: None)
        assert result.status == "success"
        repo.complete_dynamic_turn(
            conversation_id=conv.id, request_id=request_id, kind="dynamic", tutoring=ctx.tutoring,
        )
        return result.details["record_id"]

    record_id = save("first")
    assert repo.get_active_question(conv.id).id == selection.id
    assert repo.get_record_question_source(record_id).question_id == card.question_id
    with sqlite3.connect(repo.db_path) as conn:
        conn.execute("DELETE FROM record_question_sources WHERE record_id = ?", (record_id,))
    assert save("second") == record_id
    assert repo.get_record_question_source(record_id).question_id == card.question_id


@pytest.mark.anyio
async def test_r004_service_reuses_split_outputs_with_no_new_content_calls(tmp_path: Path) -> None:
    from datetime import datetime, timezone

    from tests.test_r003_online_fixes import _CountingGenerator, _make_pdf_bytes, _make_service, _setup_user_and_conv

    db = tmp_path / "study.db"
    root = tmp_path / "materials"
    conversation = _setup_user_and_conv(db, "owner", "owner")
    generator = _CountingGenerator()
    service = _make_service(db, root, owner_id="owner", generator=generator)
    material = await service.upload_pdf(filename="物理讲义.pdf", data=_make_pdf_bytes("Electrostatics overview"))
    notes = await service.generate_or_get_artifact(material.id, start_page=1, end_page=2, outputs=["notes"])
    tally = (generator.skeleton_calls, len(generator.notes_batch_calls))
    stamp = datetime.now(timezone.utc).isoformat()
    with sqlite3.connect(db) as conn:
        conn.execute("""
            INSERT INTO material_artifacts (
                id, owner_id, material_id, file_sha256, start_page, end_page,
                rule_version, course_hint, title, status, current_step,
                requested_outputs_json, notes_status, quiz_status, graph_status,
                created_at, updated_at
            ) VALUES ('old-quiz', 'owner', ?, ?, 1, 2, ?, '物理', '旧测试',
                      'ready', 'completed', '["quiz"]', 'none', 'ready', 'none', ?, ?)
        """, (material.id, material.file_sha256, notes.rule_version, stamp, stamp))
    result = await service.generate_or_get_artifact(
        material.id, start_page=1, end_page=2, outputs=["notes", "quiz"],
        course_hint="物理", conversation_id=conversation,
    )
    assert result.reused and result.status == "ready"
    assert result.output_sources["notes"].artifact_id == notes.id
    assert result.output_sources["quiz"].artifact_id == "old-quiz"
    assert (generator.skeleton_calls, len(generator.notes_batch_calls)) == tally
    assert service.get_artifact(notes.id).quiz_status == "none"
    assert service.get_artifact("old-quiz").notes_status == "none"
    assert service.list_material_progress(material.id) == []
