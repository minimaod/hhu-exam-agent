"""R005 交付 A：轻量 Trace、Token/Cache 区分、管理员权限与脱敏导出测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.auth.models import User
from app.auth.passwords import hash_password, normalize_username
from app.auth.repository import AuthRepository
from app.config import AuthConfigState
from app.conversations import schema
from app.conversations.service import ConversationStoreState
from app.llm import log_usage
from app.main import app
from app.tracing.context import bind_trace_recorder, extract_token_usage
from app.tracing.exporter import export_anonymized_eval_case
from app.tracing.repository import TraceRepository


def _setup_app(tmp_path: Path) -> tuple[TestClient, Path, str, str]:
    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    auth_repo = AuthRepository(db_path)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u-admin', 'admin', 'admin', ?, '2026-11-28T00:00:00Z')",
            (hash_password("AdminPass123!"),),
        )
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u-stu', 'student1', 'student1', ?, '2026-11-28T00:00:00Z')",
            (hash_password("StudentPass123!"),),
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES ('11111111-1111-1111-1111-111111111111', 'u-stu', '线代诊断', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at, finished_at) "
            "VALUES ('11111111-1111-1111-1111-111111111111', '22222222-2222-2222-2222-222222222222', 1, "
            "'请帮我查 sk-secret-1234567890 和邮箱 foo@example.com 的题', 'failed', '2026-11-28T00:00:00Z', '2026-11-28T00:00:05Z')"
        )
        conn.commit()

    admin_session = auth_repo.create_session("u-admin", ttl_days=1)
    stu_session = auth_repo.create_session("u-stu", ttl_days=1)

    app.state.conversation_store = ConversationStoreState(db_path=db_path, error=None)
    app.state.auth_config = AuthConfigState(
        admin_owner_ids=frozenset({"u-admin"}),
        admin_usernames=frozenset({"admin"}),
    )
    from app.auth.service import AuthService, AuthSettings

    app.state.auth_service = AuthService(
        db_path,
        AuthSettings(
            cookie_name=app.state.auth_config.cookie_name,
            cookie_secure=False,
            session_ttl_days=1,
            allowed_origins=app.state.auth_config.allowed_origins,
        ),
    )
    return TestClient(app), db_path, admin_session.token, stu_session.token


def test_token_usage_distinguishes_unreported_from_zero() -> None:
    empty_resp = SimpleNamespace(response_metadata={}, usage_metadata=None)
    rec_none = extract_token_usage(empty_resp)
    assert rec_none.usage_reported is False
    assert rec_none.input_tokens is None
    assert rec_none.cache_hit_tokens is None

    zero_resp = SimpleNamespace(
        response_metadata={"model_name": "deepseek-chat"},
        usage_metadata={
            "input_tokens": 120,
            "output_tokens": 0,
            "input_token_details": {"cache_read": 0},
        },
    )
    rec_zero = extract_token_usage(zero_resp)
    assert rec_zero.usage_reported is True
    assert rec_zero.input_tokens == 120
    assert rec_zero.output_tokens == 0
    assert rec_zero.cache_hit_tokens == 0
    assert rec_zero.cache_miss_tokens == 120


def test_admin_routes_enforce_role_and_export_sanitized_bad_case(tmp_path: Path) -> None:
    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        _run_admin_routes_check(tmp_path)
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)


def _run_admin_routes_check(tmp_path: Path) -> None:
    client, db_path, admin_token, stu_token = _setup_app(tmp_path)
    conv_id = "11111111-1111-1111-1111-111111111111"
    req_id = "22222222-2222-2222-2222-222222222222"

    # 构造一条失败轮次 Trace（含重试关联、LLM 用量、工具拒绝与受屏蔽私有字段）
    repo = TraceRepository(db_path)
    rec = repo.create_recorder(
        owner_id="u-stu",
        conversation_id=conv_id,
        request_id=req_id,
        billing_source="platform",
        scenario_tag="tutoring_diagnosis",
    )
    with bind_trace_recorder(rec):
        rec.mark_progress("scheduling", "正在分析")
        log_usage(
            "scheduler_tools",
            SimpleNamespace(
                response_metadata={"model_name": "deepseek-chat"},
                usage_metadata={
                    "input_tokens": 500,
                    "output_tokens": 80,
                    "input_token_details": {"cache_read": 320},
                },
            ),
            latency_ms=420,
        )
        rec.record_tool_call(
            "search_questions",
            status="failed",
            reason_code="QUESTION_BANK_UNAVAILABLE",
            latency_ms=35,
            public_meta={
                "paper_id": "geo-2020-2021-s1-final",
                "api_key": "sk-should-never-appear",
                "material_text": "学生私有讲义正文不得落盘",
                "reasoning_content": "隐藏推理不得落盘",
            },
        )
        rec.finish(status="failed", error_code="QUESTION_BANK_UNAVAILABLE")

    # 1. 未登录返回 401
    assert client.get("/api/admin/traces").status_code == 401

    # 2. 普通学生访问管理员接口返回 403，且 /api/me 标记 is_admin=False
    client.cookies.set("hhu_session", stu_token)
    csrf_headers = {
        "x-hhu-csrf": "1",
        "Origin": "http://127.0.0.1:5173",
    }
    me_stu = client.get("/api/me", headers=csrf_headers)
    assert me_stu.status_code == 200
    assert me_stu.json()["is_admin"] is False
    assert client.get("/api/admin/traces", headers=csrf_headers).status_code == 403
    assert client.get("/api/admin/metrics", headers=csrf_headers).status_code == 403

    # 3. 学生可以上报自己轮次的客户端首字延迟
    cm = client.post(
        f"/api/conversations/{conv_id}/turns/{req_id}/client-metrics",
        headers=csrf_headers,
        json={"first_progress_ms": 110, "first_delta_ms": 680},
    )
    assert cm.status_code == 204

    # 4. 管理员可查列表、详情、指标、标注 Bad Case 并脱敏导出
    client.cookies.clear()
    client.cookies.set("hhu_session", admin_token)
    admin_headers = csrf_headers
    me_admin = client.get("/api/me", headers=admin_headers)
    assert me_admin.status_code == 200
    assert me_admin.json()["id"] == "u-admin"
    assert me_admin.json()["is_admin"] is True

    listing = client.get("/api/admin/traces", headers=admin_headers)
    assert listing.status_code == 200
    assert listing.json()["total"] == 1

    detail = client.get(f"/api/admin/traces/{conv_id}/{req_id}", headers=admin_headers)
    assert detail.status_code == 200
    body = detail.json()
    assert body["trace"]["failed_stage"] == "tool:search_questions"
    assert body["trace"]["first_delta_ms"] == 680
    assert body["trace"]["cache_hit_tokens"] == 320
    assert body["trace"]["cache_miss_tokens"] == 180
    # 核对私有字段已被屏蔽
    tool_events = [e for e in body["events"] if e["event_type"] == "tool_call"]
    assert len(tool_events) == 1
    meta = tool_events[0]["public_meta"]
    assert meta.get("paper_id") == "geo-2020-2021-s1-final"
    assert "api_key" not in meta
    assert "material_text" not in meta
    assert "reasoning_content" not in meta

    # 标注 Bad Case
    marked = client.post(
        f"/api/admin/traces/{conv_id}/{req_id}/bad-case",
        headers=admin_headers,
        json={
            "is_bad_case": True,
            "note": "题库故障时应给出明确重试提示",
            "expected_behavior": "返回可重试错误并保留上下文",
        },
    )
    assert marked.status_code == 200
    assert marked.json()["is_bad_case"] is True

    # 脱敏导出
    exported = client.post(
        f"/api/admin/traces/{conv_id}/{req_id}/export-eval",
        headers=admin_headers,
    )
    assert exported.status_code == 200
    exp_data = exported.json()
    assert exp_data["source"] == "beta_anonymized"
    preview_str = str(exp_data["preview"])
    assert "sk-secret-1234567890" not in preview_str
    assert "foo@example.com" not in preview_str
    assert "u-stu" not in preview_str
    assert exp_data["preview"]["needs_specification"] is True

    # 指标汇总
    metrics = client.get("/api/admin/metrics", headers=admin_headers)
    assert metrics.status_code == 200
    m_data = metrics.json()
    assert m_data["scope"] == "chat_scheduler"
    assert len(m_data["items"]) == 1
    assert m_data["items"][0]["cache_hit_rate"] == 0.64


def test_export_redacts_private_excerpt_and_drops_admin_note(tmp_path: Path) -> None:
    """复现并回归：私有讲义段落与管理员备注不得进入脱敏导出，且导出样例可在 Eval 真实重跑。"""

    import asyncio
    from evals.r005.run import _run_fake_case

    db_path = tmp_path / "privacy.sqlite3"
    schema.initialize_database(db_path)
    conv_id = "33333333-3333-3333-3333-333333333333"
    req_id = "44444444-4444-4444-4444-444444444444"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u-p', 'stu', 'stu', 'h', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES (?, 'u-p', '私有资料测试', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (conv_id,),
        )
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at, finished_at) "
            "VALUES (?, ?, 1, ?, 'failed', '2026-11-28T00:00:00Z', '2026-11-28T00:00:02Z')",
            (
                conv_id,
                req_id,
                "第一行提问：这道讲义题怎么做\n第二行私有讲义原文：河海大学内部未公开讲义密级段落ABC\n第三行私有段落：学号 2023010203 路径 D:\\private\\notes.pdf",
            ),
        )
        conn.commit()

    repo = TraceRepository(db_path)
    rec = repo.create_recorder(
        owner_id="u-p",
        conversation_id=conv_id,
        request_id=req_id,
        scenario_tag="question_retrieval",
    )
    rec.record_tool_call(
        "search_questions",
        status="failed",
        reason_code="QUESTION_BANK_UNAVAILABLE",
    )
    rec.finish(status="failed", error_code="QUESTION_BANK_UNAVAILABLE")
    repo.mark_bad_case(
        conv_id,
        req_id,
        is_bad_case=True,
        note="管理员内部备注：张三同学 13800138000 反馈私有讲义出错",
        expected_behavior='{"required_tools":["search_questions"],"must_contain":["稍后重试"],"must_succeed":false}',
    )

    exported = export_anonymized_eval_case(db_path, conversation_id=conv_id, request_id=req_id)
    assert exported is not None
    dumped = str(exported.preview)
    assert "内部未公开讲义密级段落ABC" not in dumped
    assert "张三同学" not in dumped
    assert "13800138000" not in dumped
    assert "/srv/hhu/secret.db" not in dumped
    assert "D:\\private\\notes.pdf" not in dumped
    assert "2023010203" not in dumped
    assert "bad_case_note" in exported.redacted_fields
    assert "private_text_excerpt" in exported.redacted_fields

    # 导出的脱敏样例在隔离 Eval 中真实重跑并通过（model_calls >= 1）
    replay_result = asyncio.run(_run_fake_case(exported.preview))
    assert replay_result["passed"] is True
    assert replay_result["model_calls"] >= 1
    mismatch = {**exported.preview, "expected": {"must_succeed": False, "required_tools": ["search_questions", "view_workspace"]}}
    assert not asyncio.run(_run_fake_case(mismatch))["passed"]
    mismatch["expected"] = {"must_succeed": False, "must_contain": ["最终答案"]}
    assert not asyncio.run(_run_fake_case(mismatch))["passed"]


def test_export_redacts_short_and_multiline_private_text_and_eval_detects_unmet_expectation(
    tmp_path: Path,
) -> None:
    """复现并回归：短段/多行私有正文零原文导出，且 Bad Case 重跑在期望未满足时必须判失败。"""

    import asyncio
    from evals.r005.run import _run_fake_case

    db_path = tmp_path / "privacy_strict.sqlite3"
    schema.initialize_database(db_path)
    conv_id = "55555555-5555-5555-5555-555555555555"
    req_short = "66666666-6666-6666-6666-666666666661"
    req_multi = "66666666-6666-6666-6666-666666666662"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u-p2', 'stu2', 'stu2', 'h', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES (?, 'u-p2', '私有短段测试', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')",
            (conv_id,),
        )
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at, finished_at) "
            "VALUES (?, ?, 1, ?, 'failed', '2026-11-28T00:00:00Z', '2026-11-28T00:00:02Z')",
            (conv_id, req_short, "内部秘制例题XYZ"),
        )
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at, finished_at) "
            "VALUES (?, ?, 2, ?, 'failed', '2026-11-28T00:00:00Z', '2026-11-28T00:00:02Z')",
            (conv_id, req_multi, "首行秘密内容ALPHA\n次行秘密内容BETA"),
        )
        conn.commit()

    repo = TraceRepository(db_path)
    for rid in (req_short, req_multi):
        rec = repo.create_recorder(
            owner_id="u-p2",
            conversation_id=conv_id,
            request_id=rid,
            scenario_tag="material_flow",
        )
        rec.record_tool_call("generate_material_artifact", status="failed", reason_code="MATERIAL_FAILED")
        rec.finish(status="failed", error_code="MATERIAL_FAILED")
        repo.mark_bad_case(
            conv_id,
            rid,
            is_bad_case=True,
            note="内部备注",
            expected_behavior='{"must_contain":["确认","页码"]}',
        )

    exp_short = export_anonymized_eval_case(db_path, conversation_id=conv_id, request_id=req_short)
    exp_multi = export_anonymized_eval_case(db_path, conversation_id=conv_id, request_id=req_multi)
    assert exp_short is not None and exp_multi is not None
    assert "内部秘制例题XYZ" not in str(exp_short.preview)
    assert "首行秘密内容ALPHA" not in str(exp_multi.preview)
    assert "次行秘密内容BETA" not in str(exp_multi.preview)

    assert asyncio.run(_run_fake_case(exp_short.preview))["passed"]

    # 不接收从外部覆盖回放回复或错误的样例
    unmet_case = {
        **exp_short.preview,
        "simulated_reply": "直接给你最终答案是 42。",
        "expected": {
            "behavior": "不要给答案，应先给出起手提示",
            "must_contain": ["提示"],
        },
    }
    unmet_res = asyncio.run(_run_fake_case(unmet_case))
    assert unmet_res["passed"] is False

    still_broken_case = {
        **exp_short.preview,
        "simulated_error_code": "MATERIAL_FAILED",
    }
    broken_res = asyncio.run(_run_fake_case(still_broken_case))
    assert broken_res["passed"] is False
