"""R005 交付 C：Pending Action（确认、改参、取消、刷新恢复、双击、跨账号、版本过期、断流重试）测试。"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest

from app.conversations import schema
from app.conversations.pending_actions import PendingActionError, PendingActionService


def _init_db(tmp_path: Path) -> tuple[Path, PendingActionService]:
    db_path = tmp_path / "pa.sqlite3"
    schema.initialize_database(db_path)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u-1', 'alice', 'alice', 'h', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u-2', 'bob', 'bob', 'h', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES ('c-1', 'u-1', '高数复习', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')"
        )
        conn.commit()
    return db_path, PendingActionService(db_path)


def test_confirm_with_overrides_idempotent_double_click_and_refresh_recovery(tmp_path: Path) -> None:
    _, svc = _init_db(tmp_path)
    created = svc.create(
        owner_id="u-1",
        conversation_id="c-1",
        turn_request_id="req-1",
        action_type="material_generate",
        title="确认生成复习资料",
        consequence="将用《物理讲义》第 1–10 页生成章节笔记与测试。",
        target_ref="mat-1",
        target_version="mat-1:36",
        defaults={"material_id": "mat-1", "start_page": 1, "end_page": 10, "outputs": ["notes", "quiz"]},
        editable_fields=["start_page", "end_page", "outputs"],
        extra_payload={"page_count": 36},
    )

    # 刷新后从原会话恢复待确认卡
    listed = svc.list_for_conversation("u-1", "c-1")
    assert len(listed) == 1
    assert listed[0].id == created.id
    assert listed[0].status == "pending"

    # 跨账号访问被拒绝（404）
    with pytest.raises(PendingActionError) as cross:
        svc.get_for_owner("u-2", "c-1", created.id)
    assert cross.value.status_code == 404

    # 非白名单字段修改被拒绝（422）
    async def _never_exec(v, p):
        raise AssertionError("非法字段不应触发执行器")

    with pytest.raises(PendingActionError) as bad_field:
        asyncio.run(
            svc.confirm(
                owner_id="u-1",
                conversation_id="c-1",
                action_id=created.id,
                idempotency_key="k-bad",
                overrides={"material_id": "mat-other"},
                executor=_never_exec,
            )
        )
    assert bad_field.value.status_code == 422

    # 改参确认 + 双击/断流重试幂等：执行器只被调用 1 次
    exec_count = 0

    async def _exec(v, params):
        nonlocal exec_count
        exec_count += 1
        assert params["start_page"] == 5
        assert params["end_page"] == 12
        assert params["outputs"] == ["notes"]
        return {"artifact_id": "art-99", "message": "已生成第 5–12 页章节笔记。"}

    first = asyncio.run(
        svc.confirm(
            owner_id="u-1",
            conversation_id="c-1",
            action_id=created.id,
            idempotency_key="k-1",
            overrides={"start_page": 5, "end_page": 12, "outputs": ["notes"]},
            executor=_exec,
        )
    )
    assert first.replayed is False
    assert first.action.status == "confirmed"
    assert first.action.result == {"artifact_id": "art-99", "message": "已生成第 5–12 页章节笔记。"}
    assert exec_count == 1

    # 双击或成功后断流重试：直接返回同一结果，不重复执行
    replay = asyncio.run(
        svc.confirm(
            owner_id="u-1",
            conversation_id="c-1",
            action_id=created.id,
            idempotency_key="k-2",
            overrides={"start_page": 5, "end_page": 12, "outputs": ["notes"]},
            executor=_exec,
        )
    )
    assert replay.replayed is True
    assert replay.action.result == first.action.result
    assert exec_count == 1


def test_cancel_blocks_later_confirm_and_version_mismatch_expires(tmp_path: Path) -> None:
    _, svc = _init_db(tmp_path)

    # 场景 1：取消后提交旧卡不能执行
    pa_cancel = svc.create(
        owner_id="u-1",
        conversation_id="c-1",
        turn_request_id="req-2",
        action_type="memory_mutate",
        title="选择要移除的学习记忆",
        consequence="从学习记忆和复习建议中移除所选条目，原会话记录保留。",
        options=[
            {"id": "exercise:e1", "label": "特征值计算错题"},
            {"id": "exercise:e2", "label": "行列式展开错题"},
        ],
        editable_fields=["entry_id", "reason"],
    )
    cancelled = svc.cancel(owner_id="u-1", conversation_id="c-1", action_id=pa_cancel.id)
    assert cancelled.action.status == "cancelled"

    async def _noop(v, p):
        raise AssertionError("已取消的动作绝不能执行")

    with pytest.raises(PendingActionError) as exc_cancel:
        asyncio.run(
            svc.confirm(
                owner_id="u-1",
                conversation_id="c-1",
                action_id=pa_cancel.id,
                idempotency_key="k-c1",
                overrides={"entry_id": "exercise:e1"},
                executor=_noop,
            )
        )
    assert exc_cancel.value.status_code == 409
    assert exc_cancel.value.code == "PENDING_ACTION_CANCELLED"

    # 场景 2：目标版本已变化，拒绝执行并置为 expired
    pa_stale = svc.create(
        owner_id="u-1",
        conversation_id="c-1",
        turn_request_id="req-3",
        action_type="select_question",
        title="选择具体题目",
        consequence="选中所选真题继续讲解或作答。",
        target_version="iv-old-build",
        options=[
            {"id": "q-1", "label": "选择题第 5 题"},
            {"id": "q-2", "label": "填空题第 5 题"},
        ],
        editable_fields=["question_id"],
    )
    with pytest.raises(PendingActionError) as exc_ver:
        asyncio.run(
            svc.confirm(
                owner_id="u-1",
                conversation_id="c-1",
                action_id=pa_stale.id,
                idempotency_key="k-v1",
                overrides={"question_id": "q-1"},
                version_checker=lambda _v, _p: False,
                executor=_noop,
            )
        )
    assert exc_ver.value.status_code == 409
    assert exc_ver.value.code == "TARGET_VERSION_CHANGED"
    assert svc.get_for_owner("u-1", "c-1", pa_stale.id).status == "expired"


def test_concurrent_same_key_executes_once_and_cancel_during_inflight_blocked(tmp_path: Path) -> None:
    """复现并回归：同一 idempotency_key 并发只执行一次；执行进行中取消返回 409 不产生冲突。"""

    _, svc = _init_db(tmp_path)
    pa = svc.create(
        owner_id="u-1",
        conversation_id="c-1",
        turn_request_id="req-race",
        action_type="select_question",
        title="选择具体题目",
        consequence="确认后选中所选题目。",
        options=[{"id": "q-1", "label": "第 1 题"}],
        editable_fields=["question_id"],
    )

    async def _run() -> None:
        exec_count = 0
        started_ev = asyncio.Event()
        release_ev = asyncio.Event()

        async def _slow_exec(_v, _p):
            nonlocal exec_count
            exec_count += 1
            started_ev.set()
            await release_ev.wait()
            return {"question_id": "q-1", "message": "已选中第 1 题"}

        t1 = asyncio.create_task(
            svc.confirm(
                owner_id="u-1",
                conversation_id="c-1",
                action_id=pa.id,
                idempotency_key="same-key-1",
                overrides={"question_id": "q-1"},
                executor=_slow_exec,
            )
        )
        await started_ev.wait()

        # 竞态 1：执行进行中尝试取消，必须被 409 拒绝，绝不与随后写入冲突
        with pytest.raises(PendingActionError) as cancel_exc:
            svc.cancel(owner_id="u-1", conversation_id="c-1", action_id=pa.id)
        assert cancel_exc.value.status_code == 409
        assert cancel_exc.value.code == "PENDING_ACTION_IN_PROGRESS"

        # 竞态 2：同一 idempotency_key 并发提交，必须复用同一执行结果，不二次调用执行器
        t2 = asyncio.create_task(
            svc.confirm(
                version_checker=lambda *_: False,
                owner_id="u-1",
                conversation_id="c-1",
                action_id=pa.id,
                idempotency_key="same-key-1",
                overrides={"question_id": "q-1"},
                executor=_slow_exec,
            )
        )
        await asyncio.sleep(0.02)
        release_ev.set()
        r1, r2 = await asyncio.gather(t1, t2)
        assert exec_count == 1
        assert r1.action.status == "confirmed"
        assert r2.action.status == "confirmed"
        assert r2.replayed is True
        assert r1.action.result == r2.action.result

    asyncio.run(_run())


def _seed_user_and_conv(db_path: Path, owner_id: str, conv_id: str) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES (?, ?, ?, 'h', '2026-11-28T00:00:00Z')",
            (owner_id, owner_id, owner_id.lower()),
        )
        conn.execute(
            "INSERT OR IGNORE INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES (?, ?, '测试会话', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (conv_id, owner_id),
        )
        conn.commit()


def test_confirm_cancelled_mid_execution_still_persists_once(tmp_path: Path) -> None:
    """复现并回归：确认执行中请求被 CancelledError 中断后，卡片落盘 confirmed 且重试不重复执行。"""

    db_path = tmp_path / "pa_cancel_mid.sqlite3"
    schema.initialize_database(db_path)
    _seed_user_and_conv(db_path, "u-mid", "c-mid")
    pa_svc = PendingActionService(db_path)
    created = pa_svc.create(
        owner_id="u-mid",
        conversation_id="c-mid",
        turn_request_id="req-mid",
        action_type="memory_mutate",
        title="确认删除",
        consequence="确认后移除学习记忆。",
        target_version="v1",
        options=[{"id": "exercise:11111111-1111-1111-1111-111111111111", "label": "条目 1"}],
        defaults={"entry_id": "exercise:11111111-1111-1111-1111-111111111111", "operation": "delete"},
        editable_fields=["entry_id"],
    )

    started = asyncio.Event()
    release = asyncio.Event()
    write_count = 0

    async def _slow_write(_view, _params):
        nonlocal write_count
        write_count += 1
        started.set()
        await release.wait()
        return {"ok": True, "message": "已完成一次性写入"}

    async def _run() -> None:
        caller = asyncio.create_task(
            pa_svc.confirm(
                owner_id="u-mid",
                conversation_id="c-mid",
                action_id=created.id,
                idempotency_key="idem-mid-1",
                overrides={},
                executor=_slow_write,
            )
        )
        await started.wait()
        # 模拟 HTTP 客户端断连导致外层请求协程被取消
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        # 放行业务写入完成
        release.set()
        await asyncio.sleep(0.05)

        # 卡片已落盘为 confirmed，同键与换键重试均直接返回已保存结果，不二次写入
        latest = pa_svc.get_for_owner("u-mid", "c-mid", created.id)
        assert latest.status == "confirmed"
        assert latest.result is not None
        assert latest.result["ok"] is True

        same_key = await pa_svc.confirm(
            owner_id="u-mid",
            conversation_id="c-mid",
            action_id=created.id,
            idempotency_key="idem-mid-1",
            overrides={},
            executor=_slow_write,
        )
        assert same_key.replayed is True
        assert same_key.action.status == "confirmed"

        other_key = await pa_svc.confirm(
            owner_id="u-mid",
            conversation_id="c-mid",
            action_id=created.id,
            idempotency_key="idem-mid-2",
            overrides={},
            executor=_slow_write,
        )
        assert other_key.replayed is True
        assert other_key.action.status == "confirmed"
        assert write_count == 1

    asyncio.run(_run())


def test_real_memory_question_and_pdf_pending_action_flows(tmp_path: Path) -> None:
    """用真实数据模型与 SQLite 验证三类确认卡创建（字段匹配）与 PDF 确认先于生成/多资料消歧。"""

    import uuid
    from types import SimpleNamespace
    from app.conversations.graph import ActionOutcome, ActionPlan
    from app.conversations.review_loop import ReviewLoopMixin, _DynamicContext
    from app.memory.models import MemoryCorrectionRequest, parse_entry_id
    from app.memory.service import LearningMemoryService
    from app.questions.models import (
        AnswerAvailability,
        QuestionCard,
        QuestionPages,
        QuestionReview,
        QuestionSourceView,
    )

    db_path = tmp_path / "pa_real_models.sqlite3"
    schema.initialize_database(db_path)
    owner_id = "u-real"
    conv_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    selfreport_id = str(uuid.uuid4())
    _seed_user_and_conv(db_path, owner_id, conv_id)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO conversation_contexts (conversation_id, confirmed_course, updated_at)
            VALUES (?, '高等数学', '2026-11-28T00:00:00Z')
            """,
            (conv_id,),
        )
        conn.execute(
            """
            INSERT INTO problems
                (id, conversation_id, root_problem_id, version, statement_text, status,
                 clarity, source_type, self_reported_understood, created_at, updated_at)
            VALUES (?, ?, ?, 1, '求不定积分 ∫ 1/(1+x^2) dx', 'explained',
                    'clear', 'student_text', 1, '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')
            """,
            (selfreport_id, conv_id, selfreport_id),
        )
        conn.commit()

    # 1. 学习记忆确认卡创建 + 真实 correct/delete 签名校验
    mat_calls: list[dict] = []

    class _FakeMatSvc:
        def list_conversation_materials(self, _cid: str):
            return [
                SimpleNamespace(
                    material=SimpleNamespace(id="mat-1", display_name="高数第一章讲义.pdf", page_count=12, file_sha256="a" * 64)
                ),
                SimpleNamespace(
                    material=SimpleNamespace(id="mat-2", display_name="线代第二章讲义.pdf", page_count=20, file_sha256="b" * 64)
                ),
            ]

        async def generate_or_get_artifact(self, material_id: str, **kwargs):
            mat_calls.append({"material_id": material_id, **kwargs})
            return SimpleNamespace(
                id="art-direct-1",
                material_id=material_id,
                title="线代第二章讲义",
                start_page=int(kwargs.get("start_page") or 1),
                end_page=int(kwargs.get("end_page") or 1),
                status="ready",
                notes_status="none",
                quiz_status="ready",
                quiz_partial_ready=False,
                graph_status="none",
                questions=[{"id": "q1"}],
                output_sources={},
                reused=False,
                coverage=None,
                output_coverage={},
                coverage_warnings=[],
                error_message=None,
            )

    class _Harness(ReviewLoopMixin):
        def __init__(self) -> None:
            self._repository = SimpleNamespace(owner_id=owner_id, db_path=db_path)

        def _material_service_instance(self):
            return _FakeMatSvc()

    harness = _Harness()
    prepared = SimpleNamespace(conversation_id=conv_id, request_id=req_id)
    ctx = _DynamicContext(conversation_id=conv_id, confirmed_course="高等数学")

    # 1a. 记忆删除消歧创建确认卡
    mem_outcome = ActionOutcome(
        "delete_memory", "clarification", "请指定要删除的记忆", error_code="MEMORY_ENTRY_UNAVAILABLE", needs_user=True
    )
    harness._maybe_create_pending_action(
        prepared, ActionPlan(action="delete_memory", parameters={"course": "高等数学"}), mem_outcome, ctx
    )
    assert "pending_action_id" in mem_outcome.details
    pa_svc = PendingActionService(db_path)
    mem_card = pa_svc.get_for_owner(owner_id, conv_id, mem_outcome.details["pending_action_id"])
    assert mem_card.action_type == "memory_mutate"
    assert mem_card.options[0].id == f"selfreport:{selfreport_id}"

    # 1b. 验证真实 LearningMemoryService.correct / delete 签名能走通
    mem_svc = LearningMemoryService(db_path, owner_id=owner_id)
    kind, src_id = parse_entry_id(mem_card.options[0].id)  # type: ignore[misc]
    corrected = mem_svc.correct(kind, src_id, MemoryCorrectionRequest(note="已复核纠正"))
    assert corrected.note == "已复核纠正"
    from fastapi import HTTPException
    from app.api.conversations import confirm_pending_action
    from app.conversations.pending_actions import PendingActionConfirmRequest
    def confirm(action_id, overrides):
        return asyncio.run(confirm_pending_action(
            uuid.UUID(conv_id), uuid.UUID(action_id), PendingActionConfirmRequest(idempotency_key="test-key", overrides=overrides),
            SimpleNamespace(), SimpleNamespace(id=owner_id), SimpleNamespace(service=harness),
        ))
    with pytest.raises(HTTPException) as stale:
        confirm(mem_card.id, {"entry_id": mem_card.options[0].id})
    assert stale.value.status_code == 409
    assert pa_svc.get_for_owner(owner_id, conv_id, mem_card.id).status == "expired"

    assert mem_svc.delete(kind, src_id, reason="学生确认移除") is True

    # 2. 真实 QuestionCard 多题消歧创建确认卡（使用 card.source.paper_title）
    card1 = QuestionCard(
        question_id="geo-2020-2021-s1-final-fill-03",
        build_id="iv-test",
        content_sha256="a" * 64,
        question_type="fill",
        number_label="3",
        statement="已知矩阵 A，求行列式值。",
        pages=QuestionPages(statement=[1], answer=[4]),
        answer=AnswerAvailability(state="original", available=True),
        review=QuestionReview(status="approved", approved=True),
        source=QuestionSourceView(
            paper_id="paper-1",
            paper_title="2020-2021学年线代期末卷",
            course="几何与线性代数",
            question_number="3",
        ),
    )
    from app.conversations.selection import SelectionMixin
    card2 = card1.model_copy(update={"question_id": "q-other", "question_type": "choice"})
    ctx.question_results = []
    options = SelectionMixin._candidate_options([card1, card2], req_id)
    sel_outcome = ActionOutcome("select_question", "clarification", "请选择具体题目", {"candidate_options": options}, needs_user=True)
    harness._maybe_create_pending_action(
        prepared, ActionPlan(action="select_question", parameters={}), sel_outcome, ctx
    )
    assert "pending_action_id" in sel_outcome.details
    sel_card = pa_svc.get_for_owner(owner_id, conv_id, sel_outcome.details["pending_action_id"])
    assert "2020-2021学年线代期末卷" in sel_card.options[0].label

    # 通过确认端点读取真实历史轮次，检验题库版本，重复请求复用持久回执。
    import json
    from app.conversations.legacy import LegacyFlowMixin
    from app.conversations.repository import ConversationRepository
    conv_repo = ConversationRepository(db_path, owner_id=owner_id)
    harness._repository = conv_repo
    harness.questions = SimpleNamespace(build_id="iv-test", source_version="sv-test",
                                        is_approved=lambda qid: True, verify_card=lambda card: True)
    harness._resolve_question_card = LegacyFlowMixin._resolve_question_card.__get__(harness)
    harness._select_question_card = LegacyFlowMixin._select_question_card.__get__(harness)
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id,request_id,seq,kind,query,status,started_at,finished_at,output_json) "
            "VALUES (?,?,1,'dynamic','选第3题','completed','2026-11-28T00:00:00Z','2026-11-28T00:00:01Z',?)",
            (conv_id, req_id, json.dumps({"question_results": [c.model_dump(mode="json") for c in (card1, card2)]})),
        )
    selected = confirm(sel_card.id, {"question_id": card2.question_id})
    assert selected.action.result["question_id"] == card2.question_id
    assert confirm(sel_card.id, {"question_id": card2.question_id}).replayed
    assert conv_repo.get_active_question(conv_id).source_request_id == req_id
    stale_card = pa_svc.create(owner_id=owner_id, conversation_id=conv_id, turn_request_id=req_id,
                               action_type="select_question", title="选题", consequence="选中",
                               options=options, editable_fields=["question_id"])
    harness.questions.build_id = "updated-bank"
    with pytest.raises(HTTPException) as changed:
        confirm(stale_card.id, {"question_id": card1.question_id})
    assert changed.value.status_code == 409
    assert conv_repo.get_active_question(conv_id).question_id == card2.question_id

    # 3. PDF 生成早于确认拦截 + 多份资料带全部资料候选项
    pdf_outcome = asyncio.run(
        harness._generate_material_artifact_outcome(
            prepared,
            ActionPlan(
                action="generate_material_artifact",
                parameters={"start_page": 1, "end_page": 5, "outputs": ["notes"]},
            ),
            ctx,
            lambda _s, _m: None,
        )
    )
    assert pdf_outcome.status == "clarification"
    assert pdf_outcome.needs_user is True
    assert mat_calls == []  # 绝不早于确认调用生成器
    harness._maybe_create_pending_action(
        prepared,
        ActionPlan(
            action="generate_material_artifact",
            parameters={"start_page": 1, "end_page": 5, "outputs": ["notes"]},
        ),
        pdf_outcome,
        ctx,
    )
    assert "pending_action_id" in pdf_outcome.details
    pdf_card = pa_svc.get_for_owner(owner_id, conv_id, pdf_outcome.details["pending_action_id"])
    assert [opt.id for opt in pdf_card.options] == ["mat-1", "mat-2"]
    assert "material_id" in pdf_card.editable_fields

    # 明确指定资料与合法页码范围时直接执行生成，不再弹确认卡阻断
    pdf_single = asyncio.run(
        harness._generate_material_artifact_outcome(
            prepared,
            ActionPlan(
                action="generate_material_artifact",
                parameters={"material_id": "mat-2", "start_page": 2, "end_page": 6, "outputs": ["quiz"]},
            ),
            ctx,
            lambda _s, _m: None,
        )
    )
    assert pdf_single.status == "success"
    assert len(mat_calls) == 1
