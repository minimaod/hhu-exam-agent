"""R009 B：真实 HTTP/SSE 全链路四类分流、证据关口负向拦截、R008 讲义真检索与并发重排验收测试。"""

from __future__ import annotations

import asyncio
from io import BytesIO
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from app.config import DeepSeekSettings, QueryConfigState
from app.conversations import schema
from app.conversations.graph import ActionPlan, ScheduleDecision
from app.conversations.repository import ConversationRepository
from app.conversations.service import ConversationService
from app.main import app
from app.question_bank.service import QuestionBankService
from app.questions.runtime import QuestionRuntime
from app.study_plans.service import StudyPlanService
from app.tutoring.exercise_llm import AnswerEvaluation, GeneratedExercise
from app.tutoring.models import AttemptDiagnosis, Explanation, KnowledgePoint, Step
from app.tutoring.prompts import parse_explanation
from tests.f012_support import TEST_CSRF_HEADERS, create_invite
from tests.test_r009_a_exam_profile import _create_isolated_bank


def _seed_user(db_path: Path, user_id: str, username: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES (?, ?, ?, 'hash', ?)",
            (user_id, username, username.lower(), now),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_linked_material_page(
    db_path: Path,
    *,
    owner_id: str,
    conversation_id: str,
    material_id: str,
    title: str,
    page_number: int,
    text_content: str,
    file_sha256: str = "sha-mat-001",
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO personal_materials (
                id, owner_id, display_name, stored_name, file_sha256,
                size_bytes, page_count, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1024, 5, 'active', ?, ?)
            """,
            (material_id, owner_id, title, f"{material_id}.pdf", file_sha256, now, now),
        )
        conn.execute(
            """
            INSERT INTO personal_material_pages (
                material_id, page_no, extracted_text, char_count, parser_version, created_at
            ) VALUES (?, ?, ?, ?, 'v1', ?)
            """,
            (material_id, page_number, text_content, len(text_content), now),
        )
        conn.execute(
            """
            INSERT INTO conversation_materials (id, owner_id, conversation_id, material_id, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (str(uuid.uuid4()), owner_id, conversation_id, material_id, now),
        )
        conn.commit()
    finally:
        conn.close()


class _ScriptedScheduler:
    async def plan(self, text="", *args, observations=None, **kwargs):
        text = str(text or "")
        obs = observations or []
        done = [str(o.get("action") or "") for o in obs]
        if "查讲义" in text:
            if "search_material_pages" not in done:
                return ScheduleDecision(
                    actions=[
                        ActionPlan(
                            action="search_material_pages",
                            tool="search_material_pages",
                            tool_call_id="tc-mat-search",
                            parameters={"query": "极限计算 等价无穷小", "limit": 3},
                        )
                    ]
                )
            if "read_material_pages" not in done:
                return ScheduleDecision(
                    actions=[
                        ActionPlan(
                            action="read_material_pages",
                            tool="read_material_pages",
                            tool_call_id="tc-mat-read",
                            parameters={"page_numbers": [3]},
                        )
                    ]
                )
            return ScheduleDecision(
                actions=[],
                finished=True,
                assistant_reply="已查阅《高数精讲讲义》第 3 页：0/0 型极限需先确认未定式条件后再做等价无穷小替换。",
            )
        if "高数" in text:
            if "get_course_exam_profile" not in done:
                return ScheduleDecision(
                    actions=[
                        ActionPlan(
                            action="get_course_exam_profile",
                            tool="get_course_exam_profile",
                            tool_call_id="tc-prof",
                            parameters={"course": "高数", "exam_type": "final"},
                        )
                    ]
                )
            if "propose_study_plan" not in done:
                return ScheduleDecision(
                    actions=[
                        ActionPlan(
                            action="propose_study_plan",
                            tool="propose_study_plan",
                            tool_call_id="tc-prop",
                            parameters={
                                "course": "高等数学",
                                "exam_type": "final",
                                "days_until_exam": 7,
                                "daily_minutes": 120,
                                "mode": "create",
                            },
                        )
                    ]
                )
            return ScheduleDecision(actions=[], finished=True, assistant_reply="已生成冲刺计划确认卡。")
        return ScheduleDecision(actions=[], finished=True, assistant_reply="收到。")

    async def finalize_stream(self, *args, observations=None, **kwargs):
        obs = observations or []
        msg = obs[-1].get("message") if obs else "已完成。"
        yield str(msg)


class _ScriptedReply:
    async def stream(self, material, *args, **kwargs):
        yield "已查阅《高数精讲讲义》第 3 页并核对定义条件。"


class _ScriptedTutor:
    async def explain(self, *args, student_answer=None, solution_text=None, **kwargs):
        ans = str(student_answer or "")
        sol = str(solution_text or "")
        if "契约缺失" in sol:
            return Explanation(
                knowledge_points=[KnowledgePoint(name="极限计算", explanation="重要极限")],
                steps=[Step(index=1, title="核对", content="步骤略")],
                final_answer="1",
                error_analysis="旧模型未输出 diagnosis 字段",
                diagnosis=None,
            )
        if "混淆" in sol or ans == "0":
            return Explanation(
                knowledge_points=[KnowledgePoint(name="极限计算", explanation="0/0 型条件")],
                steps=[Step(index=1, title="纠偏", content="先核对 0/0 条件再等价替换")],
                final_answer="1",
                error_analysis="概念混淆：未检验 0/0 型直接代入。",
                diagnosis=AttemptDiagnosis(
                    category="concept_confusion",
                    is_correct=False,
                    needs_supplement=False,
                    concept_conflict="未检验 0/0 型直接代入",
                ),
            )
        if "计算错" in sol:
            return Explanation(
                knowledge_points=[KnowledgePoint(name="极限计算", explanation="等价无穷小")],
                steps=[Step(index=1, title="复算", content="第 2 步系数少乘 2")],
                final_answer="2",
                error_analysis="思路正确但第 2 步系数算错。",
                diagnosis=AttemptDiagnosis(
                    category="calculation_error",
                    is_correct=False,
                    needs_supplement=False,
                    first_error_step="第 2 步系数漏乘 2",
                ),
            )
        return Explanation(
            knowledge_points=[KnowledgePoint(name="极限计算", explanation="重要极限")],
            steps=[Step(index=1, title="核对", content="推导严谨，答案准确")],
            final_answer=ans or "1",
            error_analysis="答案与过程均正确。",
            diagnosis=AttemptDiagnosis(
                category="independent_pass",
                is_correct=True,
                needs_supplement=False,
            ),
        )


class _ScriptedExerciseAgent:
    def __init__(self, captured_calls: list[dict] | None = None, *, duplicate_first_n: int = 0):
        self._captured = captured_calls if captured_calls is not None else []
        self._duplicate_first_n = duplicate_first_n
        self._call_count = 0

    async def generate_exercise(
        self,
        *,
        course=None,
        topic=None,
        knowledge_points="",
        recent_statements=None,
        avoid_statements=None,
        source_excerpt=None,
        source_label=None,
        **kwargs,
    ):
        self._call_count += 1
        self._captured.append(
            {
                "course": course,
                "topic": topic,
                "knowledge_points": knowledge_points,
                "recent_statements": list(recent_statements or []),
                "avoid_statements": list(avoid_statements or []),
                "source_excerpt": source_excerpt,
                "source_label": source_label,
            }
        )
        kp = str(topic or knowledge_points or "极限计算")
        if self._call_count <= self._duplicate_first_n and recent_statements:
            # 故意返回与已有题目相同的纯题面，验证 exercise_dedup 拦截
            return GeneratedExercise(
                statement=recent_statements[0],
                knowledge_point=kp,
                reference_solution="重复题参考解答：利用等价无穷小替换求解。",
            )
        if source_excerpt:
            return GeneratedExercise(
                statement=f"求极限 $\\lim_{{x\\to 0}} \\frac{{\\sin 3x}}{{x}}$（结合讲义 0/0 型条件，考点：{kp}）",
                knowledge_point=kp,
                reference_solution="参考解答：先验证 0/0 型，再利用等价无穷小 sin 3x ~ 3x，得最终结果 3。",
            )
        if self._call_count >= 2 and self._call_count > self._duplicate_first_n:
            return GeneratedExercise(
                statement=f"计算不定积分 $\\int x e^{{2x}}\\,dx$，并说明分部积分中 $u$ 与 $dv$ 的选取依据（考点：{kp}）。",
                knowledge_point=kp,
                reference_solution="参考解答：令 u=x, dv=e^{2x}dx，分部积分得 (1/2)x e^{2x} - (1/4)e^{2x} + C。",
            )
        return GeneratedExercise(
            statement=f"求极限 $\\lim_{{x\\to 0}} \\frac{{\\tan {self._call_count + 1}x}}{{x}}$（考点：{kp}）",
            knowledge_point=kp,
            reference_solution=f"参考解答：当 x->0 时 tan {self._call_count + 1}x ~ {self._call_count + 1}x，得 {self._call_count + 1}。",
        )

    async def evaluate_answer(self, *args, student_solution=None, **kwargs):
        sol = str(student_solution or "")
        if "契约缺失" in sol:
            return AnswerEvaluation(
                is_correct=False,
                final_answer_assessment="答案有误。",
                step_by_step_analysis="",
                guidance="请核对步骤。",
                needs_supplement=False,
                independence_assessment="independent",
                diagnosis_category=None,
            )
        return AnswerEvaluation(
            is_correct=True,
            final_answer_assessment="最终答案正确。",
            step_by_step_analysis="等价替换步骤完整。",
            guidance="独立验证通过。",
            needs_supplement=False,
            independence_assessment="independent",
            diagnosis_category="independent_pass",
        )


def test_forged_naked_call_without_persisted_turn_cannot_pass(tmp_path: Path) -> None:
    """负向安全回归（复现导师场景）：裸调 record_plan_attempt_and_diagnose 且无持久轮次/problem_id 时绝不可过关。"""

    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    _seed_user(db_path, "u1", "stu_sec")
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)
    try:
        repo = ConversationRepository(db_path, owner_id="u1")
        conv1 = repo.create_conversation()
        conv2 = repo.create_conversation()
        conv_svc = ConversationService(
            repository=repo,
            make_query=None,
            query_error=None,
            question_runtime=runtime,
        )
        plan_svc = StudyPlanService(db_path, owner_id="u1", question_runtime=runtime)
        pending, _ = plan_svc.create_plan_pending_action(
            conversation_id=conv1.id,
            turn_request_id="req-init",
            course="高等数学",
            exam_type="final",
            days_until_exam=7,
            daily_minutes=120,
            mode="create",
        )
        with plan_svc.repository._open() as conn:
            conn.execute("BEGIN IMMEDIATE")
            plan_id = plan_svc.execute_pending_action_in_tx(conn, pending, {})["plan_id"]
            conn.commit()
        plan = plan_svc.repository.get_plan(plan_id)
        assert plan is not None
        started = plan_svc.start_or_resume_item(
            plan_id=plan.id,
            item_id=plan.items[0].id,
            conversation_id=conv1.id,
            conversation_service=conv_svc,
        )
        assert started.item.active_question_id

        # 伪造调用：另一会话 + 不存在的 turn_request_id + 无持久 problem_id，却宣称 independent_pass
        forged = plan_svc.record_plan_attempt_and_diagnose(
            conversation_id=conv2.id,
            turn_request_id="nonexistent-turn",
            source_kind="real_question",
            question_key=started.item.active_question_id,
            before_iso=datetime.now(timezone.utc).isoformat(),
            question_id=started.item.active_question_id,
            build_id=started.item.active_build_id,
            content_sha256=started.item.active_content_sha256,
            raw_diagnosis="independent_pass",
            is_correct=True,
            needs_supplement=False,
        )
        assert forged is not None
        assert forged.independence_verified is False
        assert forged.item_status == "in_progress"
        assert forged.diagnosis == "evaluation_failed"
        ev_list = plan_svc.repository.list_item_evidence(plan.items[0].id)
        assert len(ev_list) == 1
        assert ev_list[0].source_verified is False
        assert ev_list[0].detail.get("verify_fail_reason") == "missing_persisted_turn"
    finally:
        qsvc.close()


def test_http_sse_full_diagnose_adapt_replan_and_material_rag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 FastAPI HTTP/SSE 全链路验收：长题缺过程拦截、概念混淆+R008真实讲义查页、同题重试拦截、不同题过关、讲义源失效拦截、重排保留进度。"""

    db_path = tmp_path / "study.sqlite3"
    monkeypatch.setenv("HHU_STUDY_DB", str(db_path))
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)

    captured_gen_calls: list[dict] = []
    orig_init = ConversationService.__init__

    def _patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._make_scheduler = lambda: _ScriptedScheduler()
        self._make_reply = lambda: _ScriptedReply()
        self._make_tutor = lambda: _ScriptedTutor()
        self._make_exercise_agent = lambda: _ScriptedExerciseAgent(captured_gen_calls)
        self._make_router = None
        self._tutoring_error = None
        self._query_error = None

    monkeypatch.setattr(ConversationService, "__init__", _patched_init)

    try:
        with TestClient(app) as client:
            app.state.question_runtime = runtime
            app.state.query_config = QueryConfigState(
                settings=DeepSeekSettings(
                    api_key="sk-offline",
                    base_url="https://offline.invalid",
                    model="deepseek-chat",
                ),
                error=None,
            )
            invite = create_invite(db_path)
            r_reg = client.post(
                "/api/auth/register",
                json={"username": "http_b_stu", "password": "Password123!", "invite_code": invite},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_reg.status_code in (200, 201)
            me = client.get("/api/me").json()
            owner_id = me["id"]

            c1 = client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]
            c2 = client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]

            # 关联一份真实有内容的高数讲义页（第 3 页）到会话 c1，供 R008 讲义检索与讲义题校验使用
            _seed_linked_material_page(
                db_path,
                owner_id=owner_id,
                conversation_id=c1,
                material_id="mat-math-1",
                title="高数精讲讲义",
                page_number=3,
                text_content="极限计算核心定义：遇到 0/0 型未定式须先检验条件，再使用等价无穷小 sinx ~ x。",
                file_sha256="sha-mat-valid-001",
            )

            # 1. 真实 HTTP/SSE 创建并确认高数冲刺计划
            r_plan = client.post(
                f"/api/conversations/{c1}/turns",
                json={"request_id": str(uuid.uuid4()), "kind": "auto", "query": "高数7天，每天2小时"},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_plan.status_code == 200
            detail = client.get(f"/api/conversations/{c1}").json()
            all_pas = list(detail.get("pending_actions") or [])
            for t in detail.get("turns") or []:
                all_pas.extend(t.get("pending_actions") or [])
            assert all_pas, f"no pending_actions! sse={r_plan.text[:500]}, detail_keys={list(detail.keys())}"
            pa = next(a for a in all_pas if a["action_type"] == "study_plan_create")
            r_conf = client.post(
                f"/api/conversations/{c1}/pending-actions/{pa['id']}/confirm",
                json={"idempotency_key": str(uuid.uuid4()), "overrides": {}},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_conf.status_code == 200
            plans = client.get("/api/study-plans").json()["items"]
            plan_id = plans[0]["id"]
            item0 = plans[0]["items"][0]
            item1 = plans[0]["items"][1]

            # 2. 开始单元 0 打开真题 q1（解答题）
            r_start = client.post(
                f"/api/study-plans/{plan_id}/items/{item0['id']}/start",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_start.status_code == 200
            q1_turn = r_start.json()["turn_request_id"]
            q1_id = r_start.json()["item"]["active_question_id"]

            # 3. 解答题仅填最终答案、不填过程：即使模型说 independent_pass，服务端过程门禁绝不放行过关
            r_no_proc = client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q1_id,
                    "question_source_turn": q1_turn,
                    "student_answer": "1",
                },
                headers=TEST_CSRF_HEADERS,
            )
            assert r_no_proc.status_code == 200
            p_after_no_proc = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_after_no_proc["items"][0]["status"] == "in_progress"
            assert p_after_no_proc["items"][0]["attempt_feedback"]["action"] == "supplement_steps"
            assert "推导严谨，答案准确" not in r_no_proc.text
            assert '"answer_revealed":true' not in r_no_proc.text.replace(" ", "")

            # 4. 提交含概念混淆的答案与过程 -> 单元 0 标 needs_review；随后同一计划内走真实 R008 讲义检索
            r_confuse = client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q1_id,
                    "question_source_turn": q1_turn,
                    "student_answer": "0",
                    "solution_text": "概念混淆：直接把 0 代入分子分母",
                },
                headers=TEST_CSRF_HEADERS,
            )
            assert r_confuse.status_code == 200
            p_diag = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_diag["items"][0]["status"] == "needs_review"
            assert p_diag["items"][0]["recent_diagnosis"] == "concept_confusion"

            r_rag = client.post(
                f"/api/conversations/{c1}/turns",
                json={"request_id": str(uuid.uuid4()), "kind": "auto", "query": "帮我查讲义里的极限计算定义页"},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_rag.status_code == 200
            assert "第 3 页" in r_rag.text

            # 5. 同题重试答对（含过程）仍不可过关（因首题已暴露问题且此前已揭示答案）
            r_retry = client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q1_id,
                    "question_source_turn": q1_turn,
                    "student_answer": "1",
                    "solution_text": "先核对 0/0 条件，再用等价无穷小 sinx ~ x 得 1",
                },
                headers=TEST_CSRF_HEADERS,
            )
            assert r_retry.status_code == 200
            p_retry = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_retry["items"][0]["status"] == "needs_review"

            # 6. 在新会话 c2 点击换题验证 -> 换出不同真题 q2 -> 提交答案与过程真正独立过关
            r_next = client.post(
                f"/api/study-plans/{plan_id}/items/{item0['id']}/next-question",
                json={"conversation_id": c2},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_next.status_code == 200
            q2_id = r_next.json()["item"]["active_question_id"]
            q2_turn = r_next.json()["turn_request_id"]
            assert q2_id and q2_id != q1_id

            # 模型新契约失效（diagnosis=None）时降级待验证，绝不误过关
            r_fallback = client.post(
                f"/api/conversations/{c2}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q2_id,
                    "question_source_turn": q2_turn,
                    "student_answer": "2",
                    "solution_text": "契约缺失测试过程",
                },
                headers=TEST_CSRF_HEADERS,
            )
            assert r_fallback.status_code == 200
            assert client.get(f"/api/study-plans/{plan_id}").json()["items"][0]["status"] == "in_progress"

            # 再换一道验证题（此时极限计算两道真题 q1/q2 均已做过，回到有真实关联讲义的 c1 应命中第 3 页标“根据讲义生成的变式”！）
            r_mat_next = client.post(
                f"/api/study-plans/{plan_id}/items/{item0['id']}/next-question",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_mat_next.status_code == 200
            assert r_mat_next.json()["status"] == "opened_material_question"
            assert "根据讲义生成的变式" in (r_mat_next.json()["source_label"] or "")
            assert "第 3 页" in (r_mat_next.json()["source_label"] or "")
            # 断言生成模型替身真实收到了已授权的第 3 页片段，且题面未复制参考解答
            assert captured_gen_calls
            mat_call = captured_gen_calls[-1]
            assert mat_call["source_excerpt"] and "0/0" in mat_call["source_excerpt"] and "等价无穷小" in mat_call["source_excerpt"]
            mat_ex_stmt = r_mat_next.json()["exercise"]["statement_text"]
            assert "参考解答：" not in mat_ex_stmt and "最终结果 3" not in mat_ex_stmt
            # 断言公开计划 API 的 evidence 仅保存可校验元数据，绝不泄露讲义片段原文
            pub_plan = client.get(f"/api/study-plans/{plan_id}").json()
            vm_meta = pub_plan["items"][0]["evidence"].get("verification_material") or {}
            assert vm_meta.get("material_id") == "mat-math-1"
            assert vm_meta.get("page_number") == 3
            assert vm_meta.get("file_sha256") == "sha-mat-valid-001"
            assert "snippet" not in vm_meta
            assert "0/0 型未定式" not in json.dumps(pub_plan["items"][0]["evidence"], ensure_ascii=False)
            mat_ex_id = r_mat_next.json()["item"]["active_exercise_id"]
            assert mat_ex_id

            # 故意篡改讲义哈希模拟源失效 -> 提交正确作答也绝不能过关！
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "UPDATE personal_materials SET file_sha256 = 'sha-tampered' WHERE id = 'mat-math-1'"
                )
                conn.commit()
            finally:
                conn.close()

            r_stale_mat = client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "exercise_answer",
                    "exercise_id": mat_ex_id,
                    "student_answer": "2",
                    "solution_text": "tan 2x ~ 2x 得 2",
                },
                headers=TEST_CSRF_HEADERS,
            )
            assert r_stale_mat.status_code == 200
            assert client.get(f"/api/study-plans/{plan_id}").json()["items"][0]["status"] != "passed"

            # 在无关联讲义的 c2 换题 -> 明确降级为生成变式题，提交独立正确作答 -> 真正过关！
            r_var_next = client.post(
                f"/api/study-plans/{plan_id}/items/{item0['id']}/next-question",
                json={"conversation_id": c2},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_var_next.status_code == 200
            assert r_var_next.json()["status"] == "opened_generated_variant"
            var_ex_id = r_var_next.json()["item"]["active_exercise_id"]
            assert var_ex_id

            # 生成一张重排确认卡，随后让单元 0 通过变式独立过关 -> 旧重排卡必须 409 版本冲突
            r_stale_pa = client.post(
                f"/api/study-plans/{plan_id}/propose-update",
                json={"conversation_id": c2, "daily_minutes": 60},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_stale_pa.status_code == 200
            stale_pa_id = r_stale_pa.json()["id"]

            r_var_pass = client.post(
                f"/api/conversations/{c2}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "exercise_answer",
                    "exercise_id": var_ex_id,
                    "student_answer": "2",
                    "solution_text": "等价无穷小 tan 2x ~ 2x，极限为 2",
                },
                headers=TEST_CSRF_HEADERS,
            )
            assert r_var_pass.status_code == 200
            p_passed = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_passed["items"][0]["status"] == "passed"
            assert p_passed["items"][0]["passed_evidence_id"] is not None

            # 并发/版本过期重排确认卡返回 409
            r_conflict = client.post(
                f"/api/conversations/{c2}/pending-actions/{stale_pa_id}/confirm",
                json={"idempotency_key": str(uuid.uuid4()), "overrides": {}},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_conflict.status_code == 409

            # 刷新重排提案并确认 -> 保留单元 0 的 passed 进度
            r_fresh_pa = client.post(
                f"/api/study-plans/{plan_id}/propose-update",
                json={"conversation_id": c2, "daily_minutes": 60},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_fresh_pa.status_code == 200
            r_ok_replan = client.post(
                f"/api/conversations/{c2}/pending-actions/{r_fresh_pa.json()['id']}/confirm",
                json={"idempotency_key": str(uuid.uuid4()), "overrides": {"daily_minutes": 60}},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_ok_replan.status_code == 200
            p_final = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_final["daily_minutes"] == 60
            assert p_final["items"][0]["status"] == "passed"
            assert p_final["items"][1]["id"] == item1["id"]
    finally:
        qsvc.close()


@pytest.mark.parametrize("process", ["text", "photo", "photo_after_reveal"])
def test_plan_supplement_can_pass_same_question_and_daily_minutes_are_validated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, process: str,
) -> None:
    db_path = tmp_path / "study.sqlite3"
    monkeypatch.setenv("HHU_STUDY_DB", str(db_path))
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)
    orig_init = ConversationService.__init__
    from app import images
    monkeypatch.setattr(images, "ATTACHMENTS_ROOT", tmp_path / "attachments")
    photo_calls = []

    class PhotoTutor(_ScriptedTutor):
        async def explain(self, *args, **kwargs):
            if kwargs.get("solution_images"):
                photo_calls.append((kwargs.get("student_answer"), kwargs["solution_images"][0].mime))
                if process == "photo" and len(photo_calls) == 1:
                    raise RuntimeError("隔离验收模拟首次图片评价失败")
            return await super().explain(*args, **kwargs)

    def init_with_stubs(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._make_scheduler = _ScriptedScheduler
        self._make_reply = _ScriptedReply
        self._make_tutor = PhotoTutor
        self._make_router = None
        self._tutoring_error = None
        self._query_error = None

    monkeypatch.setattr(ConversationService, "__init__", init_with_stubs)
    try:
        with TestClient(app) as client:
            app.state.question_runtime = runtime
            app.state.query_config = QueryConfigState(
                settings=DeepSeekSettings(
                    api_key="sk-offline", base_url="https://offline.invalid", model="deepseek-chat",
                ),
                error=None,
            )

            def post(path: str, payload: dict):
                return client.post(path, json=payload, headers=TEST_CSRF_HEADERS)

            assert post("/api/auth/register", {
                "username": "r009ux_supplement", "password": "Password123!", "invite_code": create_invite(db_path),
            }).status_code in (200, 201)
            cid = post("/api/conversations", {}).json()["id"]
            turns = f"/api/conversations/{cid}/turns"
            assert post(turns, {
                "request_id": str(uuid.uuid4()), "kind": "auto", "query": "高数7天，每天2小时",
            }).status_code == 200
            actions = client.get(f"/api/conversations/{cid}").json()["pending_actions"]
            action = next(a for a in actions if a["action_type"] == "study_plan_create")
            confirm_path = f"/api/conversations/{cid}/pending-actions/{action['id']}/confirm"
            assert post(confirm_path, {
                "idempotency_key": str(uuid.uuid4()), "overrides": {"daily_minutes": 12090},
            }).status_code == 422
            assert client.get("/api/study-plans").json()["items"] == []
            saved = post(confirm_path, {
                "idempotency_key": str(uuid.uuid4()), "overrides": {"daily_minutes": 90},
            })
            assert saved.status_code == 200
            plan = client.get("/api/study-plans").json()["items"][0]
            assert plan["daily_minutes"] == 90
            plan_url = f"/api/study-plans/{plan['id']}"
            assert post(f"{plan_url}/propose-update", {"conversation_id": cid, "daily_minutes": 12090}).status_code == 422

            item_url = f"{plan_url}/items/{plan['items'][0]['id']}"
            started = post(f"{item_url}/start", {"conversation_id": cid})
            assert started.status_code == 200
            info = started.json()
            question = {
                "kind": "explain_question",
                "question_id": info["item"]["active_question_id"],
                "question_source_turn": info["turn_request_id"],
                "student_answer": "1",
            }
            initial_request = str(uuid.uuid4())
            initial = post(turns, {**question, "request_id": initial_request})
            assert initial.status_code == 200
            assert "请上传写有关键变形或中间计算的过程照片" in initial.text
            assert "推导严谨，答案准确" not in initial.text
            history = client.get(f"/api/conversations/{cid}").json()["turns"]
            assessed = next(t for t in history if t["request_id"] == initial_request)
            assert not assessed["question"]["answer_revealed"]
            assert not assessed["question"].get("answer_detail")
            assert client.get(plan_url).json()["items"][0]["attempt_feedback"]["action"] == "supplement_steps"

            other = next(item for item in plan["items"] if item["id"] != info["item"]["id"])
            switched = post(f"{plan_url}/items/{other['id']}/start", {"conversation_id": cid}).json()
            assert switched["item"]["status"] == "in_progress"
            assert switched["item"]["active_question_id"] != info["item"]["active_question_id"]
            original = client.get(plan_url).json()["items"][0]
            assert original["status"] == "in_progress"
            assert original["active_attempt_id"] == assessed["tutoring"]["problem"]["id"]
            returned = post(f"{item_url}/start", {"conversation_id": cid}).json()
            assert returned["status"] == "resumed_existing"
            assert returned["item"]["active_question_id"] == info["item"]["active_question_id"]
            assert returned["prior_attempt"]["student_answer_excerpt"] == "1"

            resumed_cid = post("/api/conversations", {}).json()["id"]
            resumed = post(f"{item_url}/start", {"conversation_id": resumed_cid}).json()
            assert resumed["item"]["active_conversation_id"] == resumed_cid
            assert resumed["prior_attempt"]["student_answer_excerpt"] == "1"
            resumed_turns = f"/api/conversations/{resumed_cid}/turns"
            submission = {**question, "request_id": str(uuid.uuid4()), "question_source_turn": resumed["turn_request_id"]}
            if process == "text":
                submission["solution_text"] = "在 x 趋近 0 时，sin x 与 x 等价，故比值趋近 1。"
            else:
                image = BytesIO()
                Image.new("RGB", (80, 80), "white").save(image, format="PNG")
                upload = client.post(f"/api/conversations/{resumed_cid}/attachments", headers=TEST_CSRF_HEADERS,
                    files={"file": ("steps.png", image.getvalue(), "image/png")})
                assert upload.is_success, upload.text
                photo = {"id": upload.json()["id"], "role": "solution"}
                submission.pop("student_answer")
                submission["attachments"] = [photo]
                assert post(turns, {**question, "request_id": str(uuid.uuid4()), "attachments": [photo]}).status_code == 404
                assert post(resumed_turns, {**submission, "request_id": str(uuid.uuid4()),
                    "attachments": [{**photo, "role": "statement"}]}).status_code == 422
                reference = {**submission, "kind": "view_question_answer", "request_id": str(uuid.uuid4())}
                assert post(resumed_turns, reference).status_code == 422
                if process == "photo_after_reveal":
                    reference.pop("attachments")
                    assert post(resumed_turns, reference).status_code == 200

            supplemented = post(resumed_turns, submission)
            assert supplemented.status_code == 200
            if process == "photo":
                assert "TUTORING_FAILED" in supplemented.text
                assert client.get(plan_url).json()["items"][0]["status"] == "in_progress"
                retry_request = str(uuid.uuid4())
                retry = post(resumed_turns, {"request_id": retry_request, "retry_of": submission["request_id"]})
                assert retry.status_code == 200
                submission["request_id"] = retry_request
            if process != "text":
                assert photo_calls == [(None, "image/png")] * (2 if process == "photo" else 1)
                latest = next(t for t in client.get(f"/api/conversations/{resumed_cid}").json()["turns"]
                    if t["request_id"] == submission["request_id"])
                saved_problem = latest["tutoring"]["problem"]
                assert not saved_problem["student_answer_text"]
                assert any(att["id"] == photo["id"] and att["role"] == "solution" for att in saved_problem["attachments"])
            unit = client.get(plan_url).json()["items"][0]
            assert unit["status"] == ("needs_review" if process == "photo_after_reveal" else "passed")
            assert unit["attempt_feedback"]["action"] == (
                "verify_with_new_question" if process == "photo_after_reveal" else "advance_next_unit"
            )
            with sqlite3.connect(db_path) as conn:
                evidence = conn.execute(
                    "SELECT answered_after_revealed, independence_verified FROM study_plan_evidence ORDER BY created_at"
                ).fetchall()
                if process == "photo_after_reveal":
                    assert evidence == [(0, 0), (1, 0)]
                else:
                    assert evidence == ([(0, 0), (0, 0), (0, 1)] if process == "photo" else [(0, 0), (0, 1)])
    finally:
        qsvc.close()


@pytest.mark.parametrize(("published_answer", "selected", "feedback", "status"), [
    ("答案：Ｂ。", "B", "所选选项正确。", "passed"),
    ("B", "A", "所选选项不正确。", "needs_review"),
    (None, "B", "暂时无法核对", "in_progress"),
    ("A、B", "B", "暂时无法核对", "in_progress"),
])
def test_plan_choice_uses_versioned_option_key_without_process_or_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    published_answer: str | None, selected: str, feedback: str, status: str,
) -> None:
    db_path = tmp_path / "study.sqlite3"
    monkeypatch.setenv("HHU_STUDY_DB", str(db_path))
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    with sqlite3.connect(next(bank_root.glob("db/builds/*/questions.sqlite3"))) as conn:
        conn.executemany("INSERT INTO options VALUES ('q3', ?, ?, ?)", [(1, "A", "选项甲"), (2, "B", "选项乙")])
        conn.execute(
            "UPDATE questions SET answer_json = ?, answer_state = ?, answer_available = ? WHERE question_id = 'q3'",
            (json.dumps({"text": published_answer}), "original" if published_answer else "missing", bool(published_answer)),
        )
    with QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json") as qsvc:
        runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)
        original_init = ConversationService.__init__

        def unexpected_tutor():
            pytest.fail("冲刺选择题的核对不应调用辅导模型")

        def init_with_stubs(self, *args, **kwargs):
            original_init(self, *args, **kwargs)
            self._make_scheduler = _ScriptedScheduler
            self._make_reply = _ScriptedReply
            self._make_tutor = unexpected_tutor

        monkeypatch.setattr(ConversationService, "__init__", init_with_stubs)
        with TestClient(app) as client:
            app.state.question_runtime = runtime
            app.state.query_config = QueryConfigState(settings=DeepSeekSettings(
                api_key="sk-offline", base_url="https://offline.invalid", model="deepseek-chat",
            ), error=None)

            def post(path: str, payload: dict):
                response = client.post(path, json=payload, headers=TEST_CSRF_HEADERS)
                assert response.is_success, response.text
                return response

            post("/api/auth/register", {
                "username": "r009_choice", "password": "Password123!", "invite_code": create_invite(db_path),
            })
            cid = post("/api/conversations", {}).json()["id"]
            conversation = f"/api/conversations/{cid}"
            post(f"{conversation}/turns", {
                "request_id": str(uuid.uuid4()), "kind": "auto", "query": "高数7天，每天2小时",
            })
            actions = client.get(conversation).json()["pending_actions"]
            proposal = next(action for action in actions if action["action_type"] == "study_plan_create")
            post(f"{conversation}/pending-actions/{proposal['id']}/confirm", {"idempotency_key": str(uuid.uuid4())})
            plan = client.get("/api/study-plans").json()["items"][0]
            plan_url = f"/api/study-plans/{plan['id']}"
            integral = next(item for item in plan["items"] if item["knowledge_point"] == "不定积分")
            opening = post(f"{plan_url}/items/{integral['id']}/start", {"conversation_id": cid}).json()
            assert opening["item"]["active_question_id"] == "q3"
            answer = {"kind": "explain_question", "question_id": "q3", "question_source_turn": opening["turn_request_id"]}
            request_id = str(uuid.uuid4())
            post(f"{conversation}/turns", {**answer, "request_id": request_id, "student_answer": selected})
            turn = next(turn for turn in client.get(conversation).json()["turns"] if turn["request_id"] == request_id)
            assert turn["status"] == "completed"
            assert feedback in turn["tutoring"]["error_analysis"]
            assert turn["tutoring"]["steps"] == []
            assert not turn["question"]["answer_revealed"]
            assert not turn["question"].get("answer_detail")

            def current_unit():
                return next(item for item in client.get(plan_url).json()["items"] if item["id"] == integral["id"])

            unit = current_unit()
            assert unit["status"] == status
            assert unit["attempt_feedback"]["action"] == (
                "advance_next_unit" if status == "passed" else "verify_with_new_question"
            )
            if status == "needs_review":
                retry = str(uuid.uuid4())
                post(f"{conversation}/turns", {**answer, "request_id": retry, "student_answer": "B"})
                unit = current_unit()
                assert unit["status"] == "needs_review"
                assert unit["attempt_feedback"]["is_correct"]
                assert unit["attempt_feedback"]["action"] == "verify_with_new_question"


def test_tutor_parses_numeric_first_error_step() -> None:
    original = Explanation(
        knowledge_points=[KnowledgePoint(name="极限", explanation="复核条件")],
        steps=[Step(index=1, title="复核", content="比较两个量")],
        final_answer="1",
        diagnosis=AttemptDiagnosis(category="calculation_error", first_error_step="第 5 步"),
    ).model_dump(mode="json")
    original["diagnosis"]["first_error_step"] = 5
    assert parse_explanation(json.dumps(original)).diagnosis.first_error_step == "第 5 步"


def test_http_sse_variant_exercise_restart_and_cross_session_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 API/SSE 验证生成变式题创建、同会话续做、FastAPI 重启（重跑 lifespan）与跨会话续做作答过关及防洗白。"""

    db_path = tmp_path / "study.sqlite3"
    monkeypatch.setenv("HHU_STUDY_DB", str(db_path))
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)

    captured_gen_calls: list[dict] = []
    orig_init = ConversationService.__init__

    def _patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._make_scheduler = lambda: _ScriptedScheduler()
        self._make_reply = lambda: _ScriptedReply()
        self._make_tutor = lambda: _ScriptedTutor()
        self._make_exercise_agent = lambda: _ScriptedExerciseAgent(captured_gen_calls)
        self._make_router = None
        self._tutoring_error = None
        self._query_error = None

    monkeypatch.setattr(ConversationService, "__init__", _patched_init)

    try:
        # --- 进程周期 1：建计划 -> 耗尽单元 1 的唯一真题并生成变式 -> 同会话续做 ---
        with TestClient(app) as client1:
            app.state.question_runtime = runtime
            app.state.query_config = QueryConfigState(
                settings=DeepSeekSettings(
                    api_key="sk-offline",
                    base_url="https://offline.invalid",
                    model="deepseek-chat",
                ),
                error=None,
            )
            invite = create_invite(db_path)
            assert client1.post(
                "/api/auth/register",
                json={"username": "var_resume_u", "password": "Password123!", "invite_code": invite},
                headers=TEST_CSRF_HEADERS,
            ).status_code in (200, 201)
            c1 = client1.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]
            r_plan = client1.post(
                f"/api/conversations/{c1}/turns",
                json={"request_id": str(uuid.uuid4()), "kind": "auto", "query": "高数7天，每天2小时"},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_plan.status_code == 200
            detail = client1.get(f"/api/conversations/{c1}").json()
            all_pas = list(detail.get("pending_actions") or [])
            for t in detail.get("turns") or []:
                all_pas.extend(t.get("pending_actions") or [])
            pa = next(a for a in all_pas if a["action_type"] == "study_plan_create")
            assert client1.post(
                f"/api/conversations/{c1}/pending-actions/{pa['id']}/confirm",
                json={"idempotency_key": str(uuid.uuid4()), "overrides": {}},
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            plan = client1.get("/api/study-plans").json()["items"][0]
            plan_id = plan["id"]
            item1_id = plan["items"][1]["id"]

            # 打开单元 1 的唯一真题，再调用 next-question 触发生成变式
            assert client1.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/start",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            r_var = client1.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/next-question",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_var.status_code == 200
            assert r_var.json()["status"] == "opened_generated_variant"
            ex1_id = r_var.json()["item"]["active_exercise_id"]
            assert ex1_id

            # 同会话再次 start 续做：激活原练习且不重复写轮次
            turns_before = len(client1.get(f"/api/conversations/{c1}").json()["turns"])
            r_same = client1.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/start",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_same.status_code == 200
            assert r_same.json()["status"] == "resumed_existing"
            assert r_same.json()["exercise"]["id"] == ex1_id
            assert len(client1.get(f"/api/conversations/{c1}").json()["turns"]) == turns_before

        # --- 进程周期 2：真实退出并重启 TestClient（重跑 lifespan，同一 SQLite）-> 新会话 c2 跨会话续做并作答过关 ---
        qsvc2 = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
        runtime2 = QuestionRuntime(qsvc2, bank_root=bank_root, papers_root=papers_root)
        try:
            with TestClient(app) as client2:
                app.state.question_runtime = runtime2
                app.state.query_config = QueryConfigState(
                    settings=DeepSeekSettings(
                        api_key="sk-offline",
                        base_url="https://offline.invalid",
                        model="deepseek-chat",
                    ),
                    error=None,
                )
                assert client2.post(
                    "/api/auth/login",
                    json={"username": "var_resume_u", "password": "Password123!"},
                    headers=TEST_CSRF_HEADERS,
                ).status_code == 200
                c2 = client2.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]
                r_cross = client2.post(
                    f"/api/study-plans/{plan_id}/items/{item1_id}/start",
                    json={"conversation_id": c2},
                    headers=TEST_CSRF_HEADERS,
                )
                assert r_cross.status_code == 200
                assert r_cross.json()["status"] == "resumed_existing"
                ex2_id = r_cross.json()["exercise"]["id"]
                assert ex2_id and ex2_id != ex1_id
                assert r_cross.json()["item"]["active_exercise_id"] == ex2_id

                # 在新会话 c2 直接对续做的生成变式提交独立作答并评价 -> 真正过关
                r_ans = client2.post(
                    f"/api/conversations/{c2}/turns",
                    json={
                        "request_id": str(uuid.uuid4()),
                        "kind": "exercise_answer",
                        "exercise_id": ex2_id,
                        "student_answer": "2",
                        "solution_text": "跨会话续做后独立应用等价无穷小得 2",
                    },
                    headers=TEST_CSRF_HEADERS,
                )
                assert r_ans.status_code == 200
                p_after = client2.get(f"/api/study-plans/{plan_id}").json()
                it1 = next(it for it in p_after["items"] if it["id"] == item1_id)
                assert it1["status"] == "passed"
                assert it1["passed_evidence_id"] is not None
        finally:
            qsvc2.close()
    finally:
        qsvc.close()


def test_variant_generation_deduplicates_by_statement_and_rejects_same_stem(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """生成不同题必须复用 exercise_dedup 按纯题面去重，不能用不同 exercise_id 或标题前缀冒充不同题。"""

    db_path = tmp_path / "study.sqlite3"
    monkeypatch.setenv("HHU_STUDY_DB", str(db_path))
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)

    captured: list[dict] = []
    # 共享一个替身实例：第 2 次换题时前 2 次尝试故意返回与第 1 题相同的纯题面，第 3 次返回不同题
    shared_agent = _ScriptedExerciseAgent(captured, duplicate_first_n=0)
    orig_init = ConversationService.__init__

    def _patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._make_scheduler = lambda: _ScriptedScheduler()
        self._make_reply = lambda: _ScriptedReply()
        self._make_tutor = lambda: _ScriptedTutor()
        self._make_exercise_agent = lambda: shared_agent
        self._make_router = None
        self._tutoring_error = None
        self._query_error = None

    monkeypatch.setattr(ConversationService, "__init__", _patched_init)

    try:
        with TestClient(app) as client:
            app.state.question_runtime = runtime
            app.state.query_config = QueryConfigState(
                settings=DeepSeekSettings(
                    api_key="sk-offline",
                    base_url="https://offline.invalid",
                    model="deepseek-chat",
                ),
                error=None,
            )
            invite = create_invite(db_path)
            assert client.post(
                "/api/auth/register",
                json={"username": "dedup_stu", "password": "Password123!", "invite_code": invite},
                headers=TEST_CSRF_HEADERS,
            ).status_code in (200, 201)
            c1 = client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]
            assert client.post(
                f"/api/conversations/{c1}/turns",
                json={"request_id": str(uuid.uuid4()), "kind": "auto", "query": "高数7天，每天2小时"},
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            detail = client.get(f"/api/conversations/{c1}").json()
            all_pas = list(detail.get("pending_actions") or [])
            for t in detail.get("turns") or []:
                all_pas.extend(t.get("pending_actions") or [])
            pa = next(a for a in all_pas if a["action_type"] == "study_plan_create")
            assert client.post(
                f"/api/conversations/{c1}/pending-actions/{pa['id']}/confirm",
                json={"idempotency_key": str(uuid.uuid4()), "overrides": {}},
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            plan = client.get("/api/study-plans").json()["items"][0]
            plan_id = plan["id"]
            item1_id = plan["items"][1]["id"]

            # 耗尽单元 1 唯一真题并生成第 1 道变式
            assert client.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/start",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            r_v1 = client.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/next-question",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_v1.status_code == 200
            stmt1 = r_v1.json()["exercise"]["statement_text"]

            # 再次换题：设置替身第 1 次返回重复纯题面，第 2 次返回实质不同新题面 -> 去重循环拦截第 1 次并透传 avoid_statements
            shared_agent._call_count = 0
            shared_agent._duplicate_first_n = 1
            captured.clear()
            r_v2 = client.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/next-question",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_v2.status_code == 200
            assert r_v2.json()["status"] == "opened_generated_variant"
            assert len(captured) == 2
            assert len(captured[1]["avoid_statements"]) == 1
            assert r_v2.json()["exercise"]["statement_text"] != stmt1

            # 若全部 MAX_GENERATION_ATTEMPTS 次均重复 -> 诚实返回 no_question_available，绝不放行重复题
            shared_agent._call_count = 0
            shared_agent._duplicate_first_n = 10
            r_v3 = client.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/next-question",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_v3.status_code == 200
            assert r_v3.json()["status"] == "no_question_available"

            # 跨会话去重校验：切换到全新会话 c2 调用 next-question，替身若仍返回与 c1 相同的纯题面必须被拦截，绝不能换会话拿新 ID 蒙混过关
            c2 = client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]
            shared_agent._call_count = 0
            shared_agent._duplicate_first_n = 10
            captured.clear()
            r_cross_dup = client.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/next-question",
                json={"conversation_id": c2},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_cross_dup.status_code == 200
            assert r_cross_dup.json()["status"] == "no_question_available"
            assert captured and len(captured[0]["recent_statements"]) >= 2
    finally:
        qsvc.close()


def test_http_sse_calc_error_two_distinct_stuck_reveal_cancel_and_other_account_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """真实 HTTP/SSE 核对：计算失误、同题不累计与两道不同题卡点、提前揭示阻断、取消重排确认卡与他账号隔离。"""

    from app.auth.dependencies import require_user

    app.dependency_overrides.pop(require_user, None)
    db_path = tmp_path / "study.sqlite3"
    monkeypatch.setenv("HHU_STUDY_DB", str(db_path))
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    qsvc = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
    runtime = QuestionRuntime(qsvc, bank_root=bank_root, papers_root=papers_root)

    orig_init = ConversationService.__init__

    def _patched_init(self, *args, **kwargs):
        orig_init(self, *args, **kwargs)
        self._make_scheduler = lambda: _ScriptedScheduler()
        self._make_reply = lambda: _ScriptedReply()
        self._make_tutor = lambda: _ScriptedTutor()
        self._make_exercise_agent = lambda: _ScriptedExerciseAgent()
        self._make_router = None
        self._tutoring_error = None
        self._query_error = None

    monkeypatch.setattr(ConversationService, "__init__", _patched_init)

    try:
        with TestClient(app) as client:
            app.state.question_runtime = runtime
            app.state.query_config = QueryConfigState(
                settings=DeepSeekSettings(
                    api_key="sk-offline",
                    base_url="https://offline.invalid",
                    model="deepseek-chat",
                ),
                error=None,
            )
            inv1 = create_invite(db_path)
            assert client.post(
                "/api/auth/register",
                json={"username": "branch_u1", "password": "Password123!", "invite_code": inv1},
                headers=TEST_CSRF_HEADERS,
            ).status_code in (200, 201)
            c1 = client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]
            assert client.post(
                f"/api/conversations/{c1}/turns",
                json={"request_id": str(uuid.uuid4()), "kind": "auto", "query": "高数7天，每天2小时"},
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            detail = client.get(f"/api/conversations/{c1}").json()
            all_pas = list(detail.get("pending_actions") or [])
            for t in detail.get("turns") or []:
                all_pas.extend(t.get("pending_actions") or [])
            pa = next(a for a in all_pas if a["action_type"] == "study_plan_create")
            assert client.post(
                f"/api/conversations/{c1}/pending-actions/{pa['id']}/confirm",
                json={"idempotency_key": str(uuid.uuid4()), "overrides": {}},
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            plan = client.get("/api/study-plans").json()["items"][0]
            plan_id = plan["id"]
            item0_id = plan["items"][0]["id"]
            item1_id = plan["items"][1]["id"]

            # 1) 单元 0 打开 q1 -> 提交计算失误（calculation_error）
            r_s0 = client.post(
                f"/api/study-plans/{plan_id}/items/{item0_id}/start",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_s0.status_code == 200
            q1_id = r_s0.json()["item"]["active_question_id"]
            q1_turn = r_s0.json()["turn_request_id"]
            assert client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q1_id,
                    "question_source_turn": q1_turn,
                    "student_answer": "3",
                    "solution_text": "计算错：第 2 步系数算错",
                },
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            p1 = client.get(f"/api/study-plans/{plan_id}").json()
            assert p1["items"][0]["status"] == "needs_review"
            assert p1["items"][0]["recent_diagnosis"] == "calculation_error"
            assert p1["items"][0]["distinct_stuck_questions"] == 1

            # 2) 同题 q1 再次算错 -> distinct_stuck_questions 仍为 1（同题不累计）
            assert client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q1_id,
                    "question_source_turn": q1_turn,
                    "student_answer": "4",
                    "solution_text": "计算错：同题第二次算错",
                },
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            assert client.get(f"/api/study-plans/{plan_id}").json()["items"][0]["distinct_stuck_questions"] == 1

            # 3) 换不同题 q2 再出独立概念混淆 -> 两道不同题有效独立卡点（distinct_stuck_questions == 2）
            r_n2 = client.post(
                f"/api/study-plans/{plan_id}/items/{item0_id}/next-question",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_n2.status_code == 200
            q2_id = r_n2.json()["item"]["active_question_id"]
            q2_turn = r_n2.json()["turn_request_id"]
            assert q2_id and q2_id != q1_id
            assert client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q2_id,
                    "question_source_turn": q2_turn,
                    "student_answer": "0",
                    "solution_text": "概念混淆：未检验条件直接代入",
                },
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            p_stuck2 = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_stuck2["items"][0]["distinct_stuck_questions"] == 2

            # 4) 提前揭示答案阻断过关：打开 item1 真题 -> 先 view_question_answer -> 再交正确答案与过程不得过关
            r_s1 = client.post(
                f"/api/study-plans/{plan_id}/items/{item1_id}/start",
                json={"conversation_id": c1},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_s1.status_code == 200
            q3_id = r_s1.json()["item"]["active_question_id"]
            q3_turn = r_s1.json()["turn_request_id"]
            assert client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "view_question_answer",
                    "question_id": q3_id,
                    "question_source_turn": q3_turn,
                },
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            assert client.post(
                f"/api/conversations/{c1}/turns",
                json={
                    "request_id": str(uuid.uuid4()),
                    "kind": "explain_question",
                    "question_id": q3_id,
                    "question_source_turn": q3_turn,
                    "student_answer": "2x",
                    "solution_text": "先看了答案再写出求导步骤 2x",
                },
                headers=TEST_CSRF_HEADERS,
            ).status_code == 200
            p_rev = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_rev["items"][1]["status"] == "needs_review"
            feedback = p_rev["items"][1]["attempt_feedback"]
            assert feedback["action"] == "verify_with_new_question"
            assert "作答前已展示参考答案" in feedback["message"]

            # 5) 取消重排确认卡：计划版本与 daily_minutes 不变
            ver_before_cancel = p_rev["version"]
            r_pa_cancel = client.post(
                f"/api/study-plans/{plan_id}/propose-update",
                json={"conversation_id": c1, "daily_minutes": 45},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_pa_cancel.status_code == 200
            cancel_pa_id = r_pa_cancel.json()["id"]
            r_canceled = client.post(
                f"/api/conversations/{c1}/pending-actions/{cancel_pa_id}/cancel",
                json={},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_canceled.status_code == 200
            assert r_canceled.json()["action"]["status"] == "cancelled"
            p_after_cancel = client.get(f"/api/study-plans/{plan_id}").json()
            assert p_after_cancel["version"] == ver_before_cancel
            assert p_after_cancel["daily_minutes"] == 120

        # 6) 他账号隔离：独立第二账号无法读取、开始或换题 u1 的计划（全部 404）
        qsvc_other = QuestionBankService(bank_root, catalog_path=papers_root / "catalog.json")
        runtime_other = QuestionRuntime(qsvc_other, bank_root=bank_root, papers_root=papers_root)
        try:
            with TestClient(app) as client_other:
                app.state.question_runtime = runtime_other
                inv2 = create_invite(db_path)
                assert client_other.post(
                    "/api/auth/register",
                    json={"username": "branch_u2", "password": "Password123!", "invite_code": inv2},
                    headers=TEST_CSRF_HEADERS,
                ).status_code in (200, 201)
                assert client_other.get("/api/me").json()["username"] == "branch_u2"
                c_other = client_other.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()["id"]
                assert client_other.get(f"/api/study-plans/{plan_id}").status_code == 404
                assert client_other.post(
                    f"/api/study-plans/{plan_id}/items/{item0_id}/start",
                    json={"conversation_id": c_other},
                    headers=TEST_CSRF_HEADERS,
                ).status_code == 404
                assert client_other.post(
                    f"/api/study-plans/{plan_id}/items/{item0_id}/next-question",
                    json={"conversation_id": c_other},
                    headers=TEST_CSRF_HEADERS,
                ).status_code == 404
        finally:
            qsvc_other.close()
    finally:
        qsvc.close()
