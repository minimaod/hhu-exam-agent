"""R010 A2-3 全链路双库（SQLite / PostgreSQL）与 FastAPI PostgreSQL 开关集成验收测试。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import urlparse, urlunparse
import uuid

from fastapi.testclient import TestClient
import pytest

from app.auth.passwords import hash_password
from app.auth.repository import AuthRepository
from app.config import sanitize_database_url
from app.conversations import schema as sqlite_schema
from app.conversations.models import ExerciseEvaluation
from app.tutoring.models import Explanation, KnowledgePoint, Step
import json
from app.conversations.repository import ConversationRepository
from app.db.backend import DatabaseBackend
from app.db.pg_schema import initialize_pg_schema
from app.db.runtime import StoreHandle
from app.main import app
from app.materials.pdf_parser import ParsedPage
from app.materials.repository import (
    OCR_PAGE_VERSION,
    PARSER_VERSION,
    MaterialRepository,
)
from app.memory.models import MemoryCorrectionRequest
from app.memory.service import LearningMemoryService
from app.quota.errors import TurnInProgressError
from app.study_plans.models import PlanDraftItem
from app.study_plans.repository import StudyPlanRepository
from tests.f012_support import TEST_CSRF_HEADERS
from tools import r010_pg_migrate as migrate_tool


def _require_loopback_pg_dsn() -> str:
    dsn = os.environ.get("HHU_TEST_PG_URL", "").strip()
    if not dsn:
        pytest.skip("未设置 HHU_TEST_PG_URL，跳过真实 PostgreSQL 集成测试")
    parsed = urlparse(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(
            f"真实 PG 集成测试仅允许 loopback 实例（当前：{sanitize_database_url(dsn)}）。"
        )
    return dsn


def _replace_dsn_dbname(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{new_db}"))


@pytest.fixture(params=["sqlite", "postgres"])
def dual_store(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "sqlite":
        db_path = tmp_path / "full_v18.sqlite3"
        sqlite_schema.initialize_database(db_path)
        yield StoreHandle.for_sqlite(db_path)
        return

    import psycopg
    from psycopg import sql

    admin_dsn = _require_loopback_pg_dsn()
    db_name = f"r010_a2_full_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=8, timeout=10.0)
    backend.open()
    try:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
        yield StoreHandle.for_postgres(backend)
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


@pytest.fixture()
def isolated_pg_dsn() -> Any:
    import psycopg
    from psycopg import sql

    admin_dsn = _require_loopback_pg_dsn()
    db_name = f"r010_a2_app_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    try:
        yield case_dsn
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def _seed_user(store: StoreHandle, user_id: str, username: str) -> None:
    now = datetime.now(timezone.utc).isoformat()
    p = store.placeholder
    store.run_write_tx(
        lambda conn: conn.execute(
            f"INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            f"VALUES ({p}, {p}, {p}, 'fake-hash', {p}, 'invited')",
            (user_id, username, username.lower(), now),
        )
    )


def test_four_learning_repos_dual_backend_roundtrip(dual_store: StoreHandle) -> None:
    """四组学习业务仓库（Conversation/Material/Memory/StudyPlan）双库全流程与跨账号隔离。"""

    _seed_user(dual_store, "u-1", "stu_one")
    _seed_user(dual_store, "u-2", "stu_two")

    # 1. ConversationRepository：会话、附件、轮次、租约互斥、题目/练习/作答、retry_of 与删除
    conv_repo = ConversationRepository(dual_store, owner_id="u-1")
    conv_other = ConversationRepository(dual_store, owner_id="u-2")
    conv = conv_repo.create_conversation()
    assert conv_other.get_conversation(conv.id) is None

    att = conv_repo.create_attachment(
        attachment_id=str(uuid.uuid4()),
        conversation_id=conv.id,
        stored_name="p1.png",
        mime="image/png",
        width=640,
        height=480,
        size_bytes=2048,
        sha256="a" * 64,
    )
    req_1 = str(uuid.uuid4())
    turn_1 = conv_repo.start_turn(
        conv.id,
        req_1,
        "求极限 sin(x)/x",
        kind="dynamic",
        attachments=[(att.id, "statement")],
        lease_token="lease-1",
    )
    assert turn_1.seq == 1
    with pytest.raises(TurnInProgressError):
        conv_repo.acquire_reply_lease(conv.id, req_1, "lease-dup")
    assert conv_repo.release_turn_slot("lease-1") is True

    explanation = Explanation(
        knowledge_points=[KnowledgePoint(name="重要极限", explanation="sin(x)/x -> 1")],
        steps=[Step(index=1, title="等价无穷小", content="x -> 0 时 sin(x) ~ x")],
        final_answer="1",
    )
    prob = conv_repo.create_problem(
        conversation_id=conv.id,
        statement_text="求 lim_{x->0} sin(x)/x",
        status="explained",
        clarity="clear",
        explanation=explanation,
    )
    ex = conv_repo.create_exercise(
        id=str(uuid.uuid4()),
        conversation_id=conv.id,
        problem_id=prob.id,
        root_problem_id=prob.root_problem_id,
        knowledge_point="重要极限",
        statement_text="求 lim_{x->0} tan(x)/x",
        reference_solution_text="tan(x) ~ x，结果为 1",
    )
    ex_with_att = conv_repo.create_exercise_attempt(
        ex.id,
        kind="initial",
        student_answer_text="1",
        student_solution_text="利用等价无穷小 tan(x) ~ x 得 1",
        answered_after_revealed=False,
    )
    assert len(ex_with_att.attempts) == 1
    eval_obj = ExerciseEvaluation(
        is_correct=True,
        final_answer_assessment="结果正确",
        process_assessment="思路清晰",
        step_by_step_analysis="应用等价无穷小正确",
        guidance="继续保持",
        needs_supplement=False,
        summary="正确",
    )
    conv_repo.save_attempt_evaluation(
        ex_with_att.attempts[0].id,
        evaluation_json=eval_obj.model_dump_json(),
    )
    conv_repo.save_recovery(conv.id, req_1, {"actions": [], "request_id": req_1})
    conv_repo.fail_turn(
        conv.id,
        req_1,
        "TUTORING_FAILED",
        "模拟模型超时",
    )
    req_2 = str(uuid.uuid4())
    conv_repo.start_turn(
        conv.id,
        req_2,
        "求极限 sin(x)/x",
        kind="dynamic",
        input_json=json.dumps({"query": "求极限 sin(x)/x", "retry_of": req_1}, ensure_ascii=False),
    )
    turns = conv_repo.list_turns(conv.id)
    assert turns[0].retried_by_seq == 2
    assert turns[0].retryable is False

    # 2. MaterialRepository：上传去重、缓存页写入与扫描页复用、删除影响统计
    mat_repo = MaterialRepository(dual_store, owner_id="u-1")
    m1, created_1 = mat_repo.create_or_reuse_material(
        material_id=str(uuid.uuid4()),
        display_name="高数讲义.pdf",
        stored_name="m1.pdf",
        file_sha256="b" * 64,
        size_bytes=4096,
        page_count=3,
        max_per_user=10,
    )
    assert created_1 is True
    m1_dup, created_dup = mat_repo.create_or_reuse_material(
        material_id=str(uuid.uuid4()),
        display_name="高数讲义副本.pdf",
        stored_name="m1-dup.pdf",
        file_sha256="b" * 64,
        size_bytes=4096,
        page_count=3,
        max_per_user=10,
    )
    assert created_dup is False and m1_dup.id == m1.id
    mat_repo.save_parsed_pages(
        m1.id,
        [
            ParsedPage(
                page_no=1,
                extracted_text="第一章 极限与连续",
                char_count=9,
                scanned_suspect=True,
                garbled_ratio=0.0,
                formula_warning=False,
            )
        ],
    )
    assert mat_repo.reuse_visual_pages(m1.id, 1, 1) == 0
    with mat_repo._write() as conn:
        mat_repo._link_conversation_material(
            conn,
            conversation_id=conv.id,
            material_id=m1.id,
            now=datetime.now(timezone.utc).isoformat(),
        )
    impact = mat_repo.get_delete_impact(m1.id)
    assert impact.linked_conversation_count == 1
    conv_impact = mat_repo.get_conversation_delete_impact(conv.id)
    assert conv_impact.linked_material_count == 1

    # 3. LearningMemoryService：跨表投影（练习 + 纠正 + 排除），验证 PG 下单连接不死锁
    mem_svc = LearningMemoryService(dual_store, owner_id="u-1")
    summary = mem_svc.summary(course=None)
    assert summary.counts.pending_course >= 1
    mem_svc.correct(
        "exercise",
        ex.id,
        MemoryCorrectionRequest(course="高等数学", knowledge_point="极限计算", note="已复核"),
    )
    math_summary = mem_svc.summary(course="高等数学")
    assert len(math_summary.entries) == 1
    assert "极限计算" in math_summary.entries[0].knowledge_points
    assert mem_svc.delete("exercise", ex.id, reason="测试移除") is True
    assert len(mem_svc.summary(course="高等数学").entries) == 0

    # 4. StudyPlanRepository：外层事务创建计划、推进单元、记录提示与跳过单元
    plan_repo = StudyPlanRepository(dual_store, owner_id="u-1")
    with dual_store.write_tx() as conn:
        plan, archived = plan_repo.create_or_replace_in_tx(
            conn,
            course="高等数学",
            exam_type="final",
            target_date="2027-01-20",
            daily_minutes=90,
            items=[
                PlanDraftItem(
                    item_key="kp:极限计算",
                    knowledge_point="极限计算",
                    estimated_minutes=30,
                    priority_tier="exam_frequency",
                    priority_reason="高频考点",
                ),
                PlanDraftItem(
                    item_key="kp:导数应用",
                    knowledge_point="导数应用",
                    estimated_minutes=30,
                    priority_tier="must_cover",
                    priority_reason="必考题型",
                ),
            ],
            deferred_items=[],
            profile_snapshot={"course": "高等数学"},
            source_action_id="act-1",
        )
    assert archived is None and len(plan.items) == 2
    started_plan, started_item = plan_repo.bind_item_question(
        plan_id=plan.id,
        item_id=plan.items[0].id,
        question_id="q-101",
        build_id="b-1",
        content_sha256="c" * 64,
        selection_id=None,
        conversation_id=conv.id,
    )
    assert started_item.status == "in_progress"
    plan_repo.record_hint(
        plan_id=plan.id,
        item_id=started_item.id,
        conversation_id=conv.id,
        turn_request_id=req_2,
        question_key="q:q-101",
        hint_level="light",
        source_action="hint",
    )
    rev, hl = plan_repo.has_prior_reveal_or_hint(
        item_id=started_item.id,
        question_key="q:q-101",
        question_id="q-101",
        content_sha256="c" * 64,
        before_iso="2099-01-01T00:00:00+00:00",
    )
    assert rev is False and hl == "light"
    with dual_store.write_tx() as conn:
        skipped_plan, skipped_item = plan_repo.skip_item_in_tx(
            conn,
            plan_id=plan.id,
            item_id=plan.items[1].id,
            expected_version=started_plan.version,
            skip_action_id="act-skip-1",
            reason="已掌握",
        )
    assert skipped_item.status == "skipped"
    assert skipped_plan.counts.skipped == 1


def test_fastapi_full_postgres_switch_migrated_v15_and_fail_closed(
    isolated_pg_dsn: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """FastAPI 启用 HHU_DATABASE_URL 走真 PG：旧 v15 迁入可登可看；PG 不可达时显式 503 且不静默回退 SQLite。"""

    # 1. 构造含旧账号与旧会话的合成 SQLite v15 并迁入隔离 PG
    src_v15 = tmp_path / "legacy_v15.sqlite3"
    now = datetime.now(timezone.utc).isoformat()
    legacy_pw = "LegacyPg#2026"
    conn = sqlite3.connect(src_v15, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        sqlite_schema._create_v14(conn)
        sqlite_schema._migrate_v14_to_v15(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO users (
                id, username, username_normalized, password_hash,
                created_at, disabled_at, email, email_verified_at, account_tier
            ) VALUES ('u-v15', 'old_student', 'old_student', ?, ?, NULL, 'old@example.edu.cn', ?, 'invited')
            """,
            (hash_password(legacy_pw), now, now),
        )
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at, owner_id) "
            "VALUES ('11111111-1111-1111-1111-111111111111', '旧高数复习', ?, ?, 'u-v15')",
            (now, now),
        )
        conn.commit()
    finally:
        conn.close()

    migrate_tool.migrate_sqlite_to_pg(
        sqlite_path=src_v15, pg_dsn=isolated_pg_dsn, work_dir=tmp_path / "mig-work"
    )

    # 2. 通过 HHU_DATABASE_URL 启动真实 FastAPI（清除 legacy auth override）
    app.dependency_overrides.clear()
    monkeypatch.setenv("HHU_DATABASE_URL", isolated_pg_dsn)
    monkeypatch.setenv("HHU_DB_POOL_MIN_SIZE", "2")
    monkeypatch.setenv("HHU_DB_POOL_MAX_SIZE", "6")
    with TestClient(app) as client:
        assert app.state.conversation_store.dialect == "postgres"
        assert app.state.conversation_store.db_path is None
        assert app.state.conversation_store.error is None

        csrf_headers = TEST_CSRF_HEADERS
        # 健康检查与登录、旧会话读取、新建会话、学习计划/记忆/资料接口全通
        assert client.get("/api/health").status_code == 200
        login_resp = client.post(
            "/api/auth/login",
            json={"username": "old_student", "password": legacy_pw},
            headers=csrf_headers,
        )
        assert login_resp.status_code == 200, login_resp.text

        list_resp = client.get("/api/conversations")
        assert list_resp.status_code == 200
        items = list_resp.json()["items"]
        assert any(it["title"] == "旧高数复习" for it in items)

        create_resp = client.post(
            "/api/conversations",
            json={},
            headers=csrf_headers,
        )
        assert create_resp.status_code == 201
        assert client.get("/api/materials/pdfs").status_code == 200
        assert client.get("/api/learning-memory/courses").status_code == 200
        assert client.get("/api/study-plans").status_code == 200
        assert client.get("/api/model-settings").status_code == 200

    # 3. 验证 PG 不可达时显式 503 且绝不静默回退到 SQLite（健康检查仍 200）
    monkeypatch.setenv("HHU_DATABASE_URL", "postgresql://postgres:bad@127.0.0.1:1/nonexistent")
    monkeypatch.setenv("HHU_DB_POOL_TIMEOUT_SECONDS", "1")
    with TestClient(app) as bad_client:
        assert bad_client.get("/api/health").status_code == 200
        assert app.state.conversation_store.error is not None
        assert app.state.conversation_store.effective_store is None
        assert bad_client.get("/api/conversations").status_code == 503
        assert bad_client.get("/api/papers").status_code in (200, 503)
