"""R009 A：冲刺计划提案、真实 F009 记忆、确认卡生命周期、进程退出恢复、真题卡提交与跨会话恢复隔离测试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.conversations import schema
from app.conversations.pending_actions import PendingActionService
from app.main import app
from app.memory.models import LearningMemoryView, MemoryAttemptView, MemoryEntryView
from app.question_bank.service import QuestionBankService
from app.questions.runtime import QuestionRuntime
from app.study_plans.models import CourseExamProfileView
from app.study_plans.planner import (
    build_study_plan_proposal,
    extract_repeated_error_points,
    resolve_target_date,
)
from app.study_plans.service import StudyPlanService
from app.tutoring.models import Explanation, KnowledgePoint, Step
from tests.f012_support import (
    TEST_CSRF_HEADERS,
    create_conversation,
    create_invite,
    register,
)
from tests.test_r009_a_exam_profile import _create_isolated_bank


def _beijing_clock() -> datetime:
    # 固定为 2026-12-03 10:00:00+08:00
    return datetime(2026, 12, 3, 2, 0, 0, tzinfo=timezone.utc)


def test_planner_priority_with_real_f009_memory_contract(tmp_path: Path) -> None:
    """使用真实 F009 LearningMemoryView/MemoryEntryView/MemoryAttemptView 验证重复独立失误、去重、排除与有效性过滤。"""

    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    try:
        runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)
        profile_raw = runtime.course_exam_profile("高等数学", exam_type="final")
        profile = CourseExamProfileView.model_validate(profile_raw)
        now = _beijing_clock()

        # 真实 F009 模型：
        # - 不定积分：2 道不同独立题错答（wrong_independent）-> 进入 repeated_error
        # - 极限计算：同一道题（exercise_id=ex-same）2 次独立错答尝试 -> 去重为 1，不标长期薄弱
        # - 无穷级数：1 条已排除 + 1 条旧版本 superseded -> 均不计入
        memory_view = LearningMemoryView(
            status="ok",
            course="高等数学",
            entries=[
                MemoryEntryView(
                    entry_id=f"exercise:{uuid.uuid4()}",
                    kind="exercise",
                    course="高等数学",
                    knowledge_points=["不定积分"],
                    knowledge_point_slugs=["integral"],
                    verdict="wrong_independent",
                    first_verdict="wrong_independent",
                    recorded_at=now,
                    validity="ok",
                    source={"exercise_id": "ex-int-1"},
                    attempts=[
                        MemoryAttemptView(
                            attempt_id=str(uuid.uuid4()),
                            attempt_no=1,
                            kind="initial",
                            verdict="wrong_independent",
                            label="独立作答被判错",
                            is_correct=False,
                            recorded_at=now,
                        )
                    ],
                ),
                MemoryEntryView(
                    entry_id=f"exercise:{uuid.uuid4()}",
                    kind="exercise",
                    course="高等数学",
                    knowledge_points=["不定积分"],
                    knowledge_point_slugs=["integral"],
                    verdict="correct_independent",
                    first_verdict="wrong_independent",
                    recorded_at=now,
                    validity="ok",
                    source={"exercise_id": "ex-int-2"},
                    attempts=[
                        MemoryAttemptView(
                            attempt_id=str(uuid.uuid4()),
                            attempt_no=1,
                            kind="initial",
                            verdict="wrong_independent",
                            label="独立作答被判错",
                            is_correct=False,
                            recorded_at=now,
                        ),
                        MemoryAttemptView(
                            attempt_id=str(uuid.uuid4()),
                            attempt_no=2,
                            kind="correction",
                            verdict="correct_independent",
                            label="独立作答正确",
                            is_correct=True,
                            recorded_at=now,
                        ),
                    ],
                ),
                MemoryEntryView(
                    entry_id=f"exercise:{uuid.uuid4()}",
                    kind="exercise",
                    course="高等数学",
                    knowledge_points=["极限计算"],
                    knowledge_point_slugs=["limit"],
                    verdict="wrong_independent",
                    first_verdict="wrong_independent",
                    recorded_at=now,
                    validity="ok",
                    source={"exercise_id": "ex-same"},
                    attempts=[
                        MemoryAttemptView(
                            attempt_id=str(uuid.uuid4()),
                            attempt_no=1,
                            kind="initial",
                            verdict="wrong_independent",
                            label="独立作答被判错",
                            is_correct=False,
                            recorded_at=now,
                        ),
                        MemoryAttemptView(
                            attempt_id=str(uuid.uuid4()),
                            attempt_no=2,
                            kind="correction",
                            verdict="wrong_independent",
                            label="独立作答被判错",
                            is_correct=False,
                            recorded_at=now,
                        ),
                    ],
                ),
                MemoryEntryView(
                    entry_id=f"exercise:{uuid.uuid4()}",
                    kind="exercise",
                    course="高等数学",
                    knowledge_points=["无穷级数"],
                    verdict="wrong_independent",
                    recorded_at=now,
                    validity="ok",
                    excluded=True,
                    source={"exercise_id": "ex-series-1"},
                ),
                MemoryEntryView(
                    entry_id=f"exercise:{uuid.uuid4()}",
                    kind="exercise",
                    course="高等数学",
                    knowledge_points=["无穷级数"],
                    verdict="wrong_independent",
                    recorded_at=now,
                    validity="superseded",
                    source={"exercise_id": "ex-series-2"},
                ),
            ],
        )

        repeated = extract_repeated_error_points(memory_view)
        assert "不定积分" in repeated
        assert repeated["不定积分"]["independent_error_count"] == 2
        assert "极限计算" not in repeated
        assert "无穷级数" not in repeated

        target_date, days_rem = resolve_target_date(days_until_exam=7, now=now)
        assert target_date == "2026-12-10"
        assert days_rem == 7

        proposal = build_study_plan_proposal(
            course="高等数学",
            exam_type="final",
            target_date=target_date,
            days_remaining=days_rem,
            daily_minutes=120,
            exam_profile=profile,
            must_cover=["多元微积分"],
            memory_view=memory_view,
        )
        assert [it.knowledge_point for it in proposal.items] == [
            "多元微积分",
            "不定积分",
            "极限计算",
        ]
        assert proposal.items[0].priority_tier == "must_cover"
        assert proposal.items[1].priority_tier == "repeated_error"
        assert proposal.items[2].priority_tier == "exam_frequency"

        # 超预算（1 天 × 1 分钟）：所有单元均进入待补清单，不硬塞进主计划
        tiny = build_study_plan_proposal(
            course="高等数学",
            exam_type="final",
            target_date="2026-12-04",
            days_remaining=1,
            daily_minutes=1,
            exam_profile=profile,
            must_cover=["多元微积分"],
            memory_view=memory_view,
        )
        assert tiny.items == []
        assert len(tiny.deferred_items) == 3

        # 显式考试类型 other 无样本时，pick_plan_question 绝不偷偷放宽成期末/期中
        st_other, card_other, _, _ = runtime.pick_plan_question(
            "高等数学",
            kp_slug="limit",
            knowledge_point="极限计算",
            exam_type="other",
            conversation_id="c-other",
        )
        assert st_other == "no_samples_for_exam_type"
        assert card_other is None
    finally:
        qsvc.close()


def test_end_to_end_plan_real_submit_answer_gate_stable_id_and_multi_session_resume(
    anon_client: TestClient, tmp_path: Path, monkeypatch
) -> None:
    """完整真实链路：提案 -> 编辑白名单 -> 确认 -> 打开真题 -> 真实 turns 提交作答并评价 -> 答案门禁 -> 连续换 2/3 个会话取回原答案 -> 稳定单元 ID 调整 -> 仅目录课程。"""

    from app.api import conversations as conv_api
    from app.conversations.service import ConversationService

    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    test_runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)
    db = anon_client.app.state.conversation_store.db_path
    assert db is not None

    # 离线辅导替身：对真题作答返回真实 Explanation 模型，走真实 explain_question 落盘与评价路径
    class _StubTutor:
        async def explain(self, *args, **kwargs):
            return Explanation(
                knowledge_points=[KnowledgePoint(name="极限计算", explanation="重要极限")],
                steps=[Step(index=1, title="第一步", content="应用等价无穷小 sinx ~ x，代入得 1")],
                final_answer="1",
                error_analysis="你的作答结果为 1，思路与最终结果正确。",
            )

    orig_init = ConversationService.__init__

    def _patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._make_tutor = lambda: _StubTutor()
        self._tutoring_error = None
        self._query_error = None
        self._make_scheduler = None

    monkeypatch.setattr(ConversationService, "__init__", _patched_init)

    try:
        with TestClient(app) as client_a, TestClient(app) as client_b:
            from app.config import DeepSeekSettings, QueryConfigState

            app.state.question_runtime = test_runtime
            app.state.query_config = QueryConfigState(
                settings=DeepSeekSettings(
                    api_key="sk-offline-test-stub",
                    base_url="https://offline.invalid",
                    model="deepseek-chat",
                ),
                error=None,
            )
            user_a = register(client_a, "student_a", invite_code=create_invite(db))
            register(client_b, "student_b", invite_code=create_invite(db))
            conv_1 = create_conversation(client_a)
            conv_2 = create_conversation(client_a)
            conv_3 = create_conversation(client_a)

            # 1. 创建高数 7 天、每天 2 小时冲刺提案
            plan_svc = StudyPlanService(
                db, owner_id=user_a["id"], question_runtime=test_runtime, clock=_beijing_clock
            )
            action, proposal = plan_svc.create_plan_pending_action(
                conversation_id=conv_1,
                turn_request_id=str(uuid.uuid4()),
                course="高数",
                exam_type="final",
                days_until_exam=7,
                daily_minutes=120,
            )
            assert proposal.target_date == "2026-12-10"

            # 2. 非白名单字段编辑 422 拒绝
            assert (
                client_a.post(
                    f"/api/conversations/{conv_1}/pending-actions/{action.id}/confirm",
                    json={"idempotency_key": "k-bad", "overrides": {"course": "大学物理"}},
                    headers=TEST_CSRF_HEADERS,
                ).status_code
                == 422
            )

            # 3. 合法编辑并确认，验证双击幂等与跨账号 404
            confirm_1 = client_a.post(
                f"/api/conversations/{conv_1}/pending-actions/{action.id}/confirm",
                json={"idempotency_key": "k-c1", "overrides": {"daily_minutes": 90}},
                headers=TEST_CSRF_HEADERS,
            )
            assert confirm_1.status_code == 200, confirm_1.text
            plan_id = confirm_1.json()["action"]["result"]["plan_id"]
            assert (
                client_a.post(
                    f"/api/conversations/{conv_1}/pending-actions/{action.id}/confirm",
                    json={"idempotency_key": "k-c1", "overrides": {"daily_minutes": 90}},
                    headers=TEST_CSRF_HEADERS,
                ).json()["replayed"]
                is True
            )
            assert client_b.get(f"/api/study-plans/{plan_id}").status_code == 404

            # 记录初始单元 ID，供后续验证手动调整时保持稳定 ID
            plan_detail = client_a.get(f"/api/study-plans/{plan_id}").json()
            first_item = plan_detail["items"][0]
            second_item = plan_detail["items"][1]

            # 4. 点击第一单元「开始」打开真题卡
            start_1 = client_a.post(
                f"/api/study-plans/{plan_id}/items/{first_item['id']}/start",
                json={"conversation_id": conv_1},
                headers=TEST_CSRF_HEADERS,
            )
            assert start_1.status_code == 200, start_1.text
            s1 = start_1.json()
            assert s1["status"] == "opened_new"
            qid = s1["question"]["question_id"]

            # 5. 验证真实答案门禁：未揭示前访问 /answer 被 409 拦截
            assert (
                client_a.get(
                    f"/api/conversations/{conv_1}/questions/{qid}/answer",
                    params={"build": s1["question"]["build_id"]},
                ).status_code
                == 409
            )

            # 6. 走真实 turns 接口提交真题作答（kind="explain_question"）并核验会话详情 200
            submit_resp = client_a.post(
                f"/api/conversations/{conv_1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": qid,
                    "question_source_turn": s1["turn_request_id"],
                    "student_answer": "我的真实作答：利用等价无穷小得到 1",
                },
                headers=TEST_CSRF_HEADERS,
            )
            assert submit_resp.status_code == 200, submit_resp.text
            assert '"type":"result"' in submit_resp.text or '"type": "result"' in submit_resp.text

            detail_after_submit = client_a.get(f"/api/conversations/{conv_1}")
            assert detail_after_submit.status_code == 200, detail_after_submit.text
            turns_count_1 = len(detail_after_submit.json()["turns"])
            assert turns_count_1 >= 2

            # 7. 同会话重复点击「继续」不刷屏新增轮次
            resume_same = client_a.post(
                f"/api/study-plans/{plan_id}/items/{first_item['id']}/start",
                json={"conversation_id": conv_1},
                headers=TEST_CSRF_HEADERS,
            )
            assert resume_same.status_code == 200
            assert resume_same.json()["status"] == "resumed_existing"
            assert len(client_a.get(f"/api/conversations/{conv_1}").json()["turns"]) == turns_count_1

            # 8. 连续切换第 2、第 3 个会话点击「继续」：均恢复同一真题并取回原答案
            for target_conv in (conv_2, conv_3):
                resumed = client_a.post(
                    f"/api/study-plans/{plan_id}/items/{first_item['id']}/start",
                    json={"conversation_id": target_conv},
                    headers=TEST_CSRF_HEADERS,
                )
                assert resumed.status_code == 200, resumed.text
                body = resumed.json()
                assert body["status"] == "resumed_existing"
                assert body["question"]["question_id"] == qid
                assert body["prior_attempt"] is not None
                assert "等价无穷小得到 1" in body["prior_attempt"]["student_answer_excerpt"]
                assert client_a.get(f"/api/conversations/{target_conv}").status_code == 200

            # 9. 手动调整计划（面板 propose-update + 确认）：保持已存在仍保留单元的稳定 ID
            upd_pa = client_a.post(
                f"/api/study-plans/{plan_id}/propose-update",
                json={"conversation_id": conv_1, "daily_minutes": 150},
                headers=TEST_CSRF_HEADERS,
            )
            assert upd_pa.status_code == 200, upd_pa.text
            upd_conf = client_a.post(
                f"/api/conversations/{conv_1}/pending-actions/{upd_pa.json()['id']}/confirm",
                json={"idempotency_key": "k-upd-1", "overrides": {"daily_minutes": 150}},
                headers=TEST_CSRF_HEADERS,
            )
            assert upd_conf.status_code == 200, upd_conf.text
            updated_plan = client_a.get(f"/api/study-plans/{plan_id}").json()
            # 初始 v1 -> 首次开始第一单元进度变更递增至 v2 -> 调整计划后递增至 v3
            assert updated_plan["version"] == 3
            assert updated_plan["daily_minutes"] == 150
            # 第一单元（in_progress）与第二单元（pending）的 ID 均保持不变！
            assert {it["id"] for it in updated_plan["items"]} == {
                first_item["id"],
                second_item["id"],
            }

            # 10. 仅目录课程（线代）：先验证仅关联讲义、无自报重点可建计划，再验证自报重点与更新保留自报单元
            mat_id = str(uuid.uuid4())
            conn_mat = sqlite3.connect(db)
            try:
                now_iso = "2026-12-03T02:00:00+00:00"
                conn_mat.execute(
                    """
                    INSERT INTO personal_materials (
                        id, owner_id, display_name, stored_name, file_sha256,
                        size_bytes, page_count, status, created_at, updated_at
                    ) VALUES (?, ?, '线性代数核心讲义.pdf', ?, ?, 1024, 24, 'active', ?, ?)
                    """,
                    (mat_id, user_a["id"], f"{mat_id}.pdf", "a" * 64, now_iso, now_iso),
                )
                conn_mat.execute(
                    """
                    INSERT INTO conversation_materials (id, owner_id, conversation_id, material_id, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (str(uuid.uuid4()), user_a["id"], conv_1, mat_id, now_iso),
                )
                conn_mat.commit()
            finally:
                conn_mat.close()

            mat_only_act, mat_only_prop = plan_svc.create_plan_pending_action(
                conversation_id=conv_1,
                turn_request_id=str(uuid.uuid4()),
                course="线代",
                days_until_exam=5,
                daily_minutes=60,
                must_cover=None,
            )
            assert any(it.knowledge_point == "线性代数核心讲义" for it in mat_only_prop.items)
            assert (
                client_a.post(
                    f"/api/conversations/{conv_1}/pending-actions/{mat_only_act.id}/confirm",
                    json={"idempotency_key": "k-mat-only", "overrides": {}},
                    headers=TEST_CSRF_HEADERS,
                ).status_code
                == 200
            )

            # 再用自报重点替换线代计划，并验证手动调整后仍保留用户自报单元
            cat_act, _ = plan_svc.create_plan_pending_action(
                conversation_id=conv_1,
                turn_request_id=str(uuid.uuid4()),
                course="线代",
                days_until_exam=5,
                daily_minutes=60,
                must_cover=["矩阵特征值与特征向量"],
            )
            cat_conf = client_a.post(
                f"/api/conversations/{conv_1}/pending-actions/{cat_act.id}/confirm",
                json={"idempotency_key": "k-cat", "overrides": {}},
                headers=TEST_CSRF_HEADERS,
            )
            assert cat_conf.status_code == 200
            cat_plan_id = cat_conf.json()["action"]["result"]["plan_id"]
            # 调整该计划每日分钟，验证自报单元“矩阵特征值与特征向量”仍保留
            cat_upd_pa = client_a.post(
                f"/api/study-plans/{cat_plan_id}/propose-update",
                json={"conversation_id": conv_1, "daily_minutes": 90},
                headers=TEST_CSRF_HEADERS,
            )
            assert cat_upd_pa.status_code == 200
            assert (
                client_a.post(
                    f"/api/conversations/{conv_1}/pending-actions/{cat_upd_pa.json()['id']}/confirm",
                    json={"idempotency_key": "k-cat-upd", "overrides": {"daily_minutes": 90}},
                    headers=TEST_CSRF_HEADERS,
                ).status_code
                == 200
            )
            cat_after_upd = client_a.get(f"/api/study-plans/{cat_plan_id}").json()
            assert any(
                it["knowledge_point"] == "矩阵特征值与特征向量"
                for it in cat_after_upd["items"]
            )
            cat_item_id = cat_after_upd["items"][0]["id"]
            cat_start = client_a.post(
                f"/api/study-plans/{cat_plan_id}/items/{cat_item_id}/start",
                json={"conversation_id": conv_1},
                headers=TEST_CSRF_HEADERS,
            )
            assert cat_start.status_code == 200
            assert cat_start.json()["status"] == "no_question_available"
            assert cat_start.json()["reason_code"] == "catalog_only"

            # 跳过全部单元后自动完成计划并准确统计过关/跳过数
            for idx, it in enumerate(cat_after_upd["items"]):
                skip_pa = client_a.post(
                    f"/api/study-plans/{cat_plan_id}/items/{it['id']}/propose-skip",
                    json={"conversation_id": conv_1},
                    headers=TEST_CSRF_HEADERS,
                )
                assert skip_pa.status_code == 200
                assert (
                    client_a.post(
                        f"/api/conversations/{conv_1}/pending-actions/{skip_pa.json()['id']}/confirm",
                        json={"idempotency_key": f"k-skip-cat-{idx}", "overrides": {"reason": "已复习"}},
                        headers=TEST_CSRF_HEADERS,
                    ).status_code
                    == 200
                )
            done = client_a.get(f"/api/study-plans/{cat_plan_id}").json()
            assert done["status"] == "completed"
            assert done["counts"]["passed"] == 0
            assert done["counts"]["skipped"] == len(cat_after_upd["items"])
    finally:
        qsvc.close()


def test_process_exit_recovery_windows_and_multi_connection_concurrency(
    tmp_path: Path,
) -> None:
    """专测：两处进程退出窗口（已抢占未写计划 / 已写计划未存回执）及多连接并发确认。"""

    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)

    try:
        owner_id = "u-recover"
        conv_id = "c-recover"
        now = "2026-12-03T02:00:00+00:00"
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
                "VALUES (?, 'rec', 'rec', 'hash', ?, 'invited')",
                (owner_id, now),
            )
            conn.execute(
                "INSERT INTO conversations (id, title, created_at, updated_at, owner_id) "
                "VALUES (?, '恢复测试', ?, ?, ?)",
                (conv_id, now, now, owner_id),
            )
            conn.commit()
        finally:
            conn.close()

        plan_svc = StudyPlanService(
            db_path, owner_id=owner_id, question_runtime=runtime, clock=_beijing_clock
        )
        pa_svc = PendingActionService(db_path)

        # 窗口 ①：已抢占 idempotency_key 但尚未写计划就进程退出
        act1, _ = plan_svc.create_plan_pending_action(
            conversation_id=conv_id,
            turn_request_id="req-w1",
            course="高等数学",
            days_until_exam=7,
            daily_minutes=120,
        )
        conn = sqlite3.connect(db_path)
        try:
            conn.execute(
                "UPDATE pending_actions SET idempotency_key = 'crashed-before-write' WHERE id = ?",
                (act1.id,),
            )
            conn.commit()
        finally:
            conn.close()

        schema.initialize_database(db_path)
        res1 = asyncio.run(
            pa_svc.confirm(
                owner_id=owner_id,
                conversation_id=conv_id,
                action_id=act1.id,
                idempotency_key="retry-after-crash-1",
                overrides={},
                version_checker=plan_svc.check_pending_action_version,
                transactional_executor=plan_svc.execute_pending_action_in_tx,
                recovery_checker=plan_svc.check_recovered_receipt,
            )
        )
        assert res1.action.status == "confirmed"
        assert res1.replayed is False
        assert len(plan_svc.repository.list_plans(status="active")) == 1

        # 窗口 ②：计划已写库（带 source_action_id）但尚未更新 pending_actions 回执就进程退出
        act2, _ = plan_svc.create_plan_pending_action(
            conversation_id=conv_id,
            turn_request_id="req-w2",
            course="线代",
            days_until_exam=4,
            daily_minutes=60,
            must_cover=["特征值"],
        )
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "UPDATE pending_actions SET idempotency_key = 'crashed-after-write' WHERE id = ?",
                (act2.id,),
            )
            first_exec = plan_svc.execute_pending_action_in_tx(
                conn, act2, dict(act2.defaults)
            )
            conn.commit()
        finally:
            conn.close()

        res2 = asyncio.run(
            pa_svc.confirm(
                owner_id=owner_id,
                conversation_id=conv_id,
                action_id=act2.id,
                idempotency_key="retry-after-crash-2",
                overrides={},
                version_checker=plan_svc.check_pending_action_version,
                transactional_executor=plan_svc.execute_pending_action_in_tx,
                recovery_checker=plan_svc.check_recovered_receipt,
            )
        )
        assert res2.action.status == "confirmed"
        assert res2.replayed is True
        assert res2.action.result["plan_id"] == first_exec["plan_id"]
        assert len(plan_svc.repository.list_plans(course="几何与线性代数")) == 1

        # 多连接并发确认：4 个独立线程/连接同时确认同一卡片，仅产生 1 次业务效果
        act3, _ = plan_svc.create_plan_pending_action(
            conversation_id=conv_id,
            turn_request_id="req-concurrent",
            course="大学物理",
            days_until_exam=5,
            daily_minutes=80,
            must_cover=["高斯定理"],
        )

        def _worker(idx: int):
            local_pa = PendingActionService(db_path)
            local_plan = StudyPlanService(
                db_path, owner_id=owner_id, question_runtime=runtime, clock=_beijing_clock
            )
            return asyncio.run(
                local_pa.confirm(
                    owner_id=owner_id,
                    conversation_id=conv_id,
                    action_id=act3.id,
                    idempotency_key=f"concurrent-key-{idx}",
                    overrides={},
                    version_checker=local_plan.check_pending_action_version,
                    transactional_executor=local_plan.execute_pending_action_in_tx,
                    recovery_checker=local_plan.check_recovered_receipt,
                )
            )

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(_worker, range(4)))
        plan_ids = {r.action.result["plan_id"] for r in results}
        assert len(plan_ids) == 1
        assert sum(1 for r in results if not r.replayed) == 1
        assert sum(1 for r in results if r.replayed) == 3
        assert len(plan_svc.repository.list_plans(course="大学物理")) == 1
    finally:
        qsvc.close()
