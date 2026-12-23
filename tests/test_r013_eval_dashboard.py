"""R013：Agent 评测中心聚合、隔离子进程、全量分页 Bad Case、报告强校验与单轮公开样例回放测试。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.analytics import eval_service
from app.auth.passwords import hash_password
from app.auth.repository import AuthRepository
from app.auth.service import AuthService, AuthSettings
from app.config import AuthConfigState, UsageConfigState
from app.conversations import schema
from app.conversations.service import ConversationStoreState
from app.main import app
from app.tracing.models import TokenUsageRecord
from app.tracing.repository import TraceRepository

CSRF_HEADERS = {
    "x-hhu-csrf": "1",
    "Origin": "http://127.0.0.1:5173",
}


def _setup_eval_app(tmp_path: Path) -> tuple[TestClient, Path, str, str]:
    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    auth_repo = AuthRepository(db_path)

    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            "VALUES ('u-admin', 'cwf', 'cwf', ?, '2026-12-20T01:00:00+00:00', 'invited')",
            (hash_password("AdminPass123!"),),
        )
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            "VALUES ('u-stu', 'stu01', 'stu01', ?, '2026-12-20T02:00:00+00:00', 'standard')",
            (hash_password("StuPass123!"),),
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES ('conv-eval', 'u-stu', '评测样本', '2026-12-20T02:00:00+00:00', '2026-12-20T02:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO pending_actions (id, owner_id, conversation_id, turn_request_id, action_type, status, payload_json, editable_fields_json, created_at) "
            "VALUES ('pa-1', 'u-stu', 'conv-eval', 'req-ok', 'material_generate', 'confirmed', '{}', '[]', '2026-12-21T01:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO pending_actions (id, owner_id, conversation_id, turn_request_id, action_type, status, payload_json, editable_fields_json, created_at) "
            "VALUES ('pa-2', 'u-stu', 'conv-eval', 'req-ok', 'material_generate', 'cancelled', '{}', '[]', '2026-12-21T01:05:00+00:00')"
        )
        conn.commit()

    repo = TraceRepository(db_path)
    rec1 = repo.create_recorder(
        owner_id="u-stu",
        conversation_id="conv-eval",
        request_id="req-ok",
        billing_source="platform",
        scenario_tag="concept_qa",
    )
    rec1.record_llm_call(
        "direct_stream",
        TokenUsageRecord(
            model="deepseek-chat",
            input_tokens=1000,
            output_tokens=200,
            cache_hit_tokens=800,
            cache_miss_tokens=200,
            usage_reported=True,
        ),
        latency_ms=320,
    )
    rec1.mark_first_delta()
    rec1.finish(status="completed", scenario_tag="concept_qa")

    rec2 = repo.create_recorder(
        owner_id="u-stu",
        conversation_id="conv-eval",
        request_id="req-bad-exec",
        billing_source="platform",
        scenario_tag="question_retrieval",
    )
    rec2.record_tool_call(
        "search_questions",
        status="failed",
        reason_code="QUESTION_BANK_UNAVAILABLE",
        latency_ms=45,
    )
    rec2.finish(status="failed", error_code="QUESTION_BANK_UNAVAILABLE", scenario_tag="question_retrieval")
    repo.mark_bad_case(
        "conv-eval",
        "req-bad-exec",
        is_bad_case=True,
        note="题库不可用测试",
        expected_behavior='{"required_tools":["search_questions"],"must_contain":["稍后重试"],"must_succeed":false}',
    )

    rec3 = repo.create_recorder(
        owner_id="u-stu",
        conversation_id="conv-eval",
        request_id="req-bad-nospec",
        billing_source="personal",
        scenario_tag="general",
    )
    rec3.finish(status="failed", error_code="TUTORING_FAILED", scenario_tag="general")
    repo.mark_bad_case(
        "conv-eval",
        "req-bad-nospec",
        is_bad_case=True,
        note="自由备注，非可执行 JSON",
        expected_behavior="希望更清晰一点",
    )

    admin_session = auth_repo.create_session("u-admin", ttl_days=1)
    stu_session = auth_repo.create_session("u-stu", ttl_days=1)

    app.state.conversation_store = ConversationStoreState(db_path=db_path, error=None)
    app.state.auth_config = AuthConfigState(
        admin_owner_ids=frozenset({"u-admin"}),
        admin_usernames=frozenset({"cwf"}),
    )
    app.state.usage_config = UsageConfigState()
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


def test_eval_summary_online_quality_tools_and_pending_actions(tmp_path: Path) -> None:
    saved = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        client, _, admin_token, _ = _setup_eval_app(tmp_path)
        client.cookies.set("hhu_session", admin_token)

        res = client.get("/api/admin/evals/summary?days=0", headers=CSRF_HEADERS)
        assert res.status_code == 200
        data = res.json()
        oq = data["online_quality"]
        assert oq["total_turns"] == 3
        assert oq["completed_turns"] == 1
        assert oq["failed_turns"] == 2
        assert oq["single_hop_rate"] == 1.0
        assert oq["cache_hit_rate"] == 0.8
        assert oq["estimated_platform_cost_cny"] is not None
        assert oq["estimated_personal_cost_cny"] is None
        quad = oq["outcome_quadrants"]
        assert (
            quad["clean_completed"]
            + quad["recovered_completed"]
            + quad["guarded_confirmation"]
            + quad["failed_or_interrupted"]
        ) == oq["total_turns"]
        assert quad["clean_completed"] == 1
        assert quad["failed_or_interrupted"] == 2
        assert oq["tool_total_calls"] == 1
        assert oq["tool_overall_success_rate"] == 0.0
        assert oq["error_recovery_total"] == 1
        assert oq["error_recovery_recovered"] == 0
        assert oq["error_recovery_rate"] == 0.0
        assert oq["avg_tokens_per_turn"] == 1200
        assert oq["avg_cost_per_turn_cny"] is not None

        tools = {t["tool_name"]: t for t in data["tool_health"]}
        assert "search_questions" in tools
        assert tools["search_questions"]["failed_calls"] == 1
        assert tools["search_questions"]["top_reason_code"] == "QUESTION_BANK_UNAVAILABLE"

        assert data["bad_case_summary"]["all_time_total"] == 2
        assert data["bad_case_summary"]["executable_total"] == 1
        assert data["bad_case_summary"]["needs_spec_total"] == 1

        pa_map = {p["action_type"]: p for p in data["pending_actions_summary"]}
        assert pa_map["material_generate"]["confirmed"] == 1
        assert pa_map["material_generate"]["cancelled"] == 1
        assert pa_map["material_generate"]["confirm_rate"] == 0.5
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def test_bad_case_pagination_does_not_miss_older_executable_cases(tmp_path: Path) -> None:
    """验证分页全量扫描：即便最新 120 条都是待补全 Bad Case，仍能找到更早的可执行 Bad Case。"""

    _, db_path, _, _ = _setup_eval_app(tmp_path)
    with sqlite3.connect(db_path) as conn:
        for i in range(120):
            conn.execute(
                """
                INSERT INTO turn_traces (
                    id, owner_id, conversation_id, request_id, attempt_no,
                    billing_source, scenario_tag, status, model_calls,
                    is_bad_case, expected_behavior, started_at
                ) VALUES (?, 'u-stu', 'conv-eval', ?, 1, 'platform', 'general',
                          'failed', 0, 1, '待补全', ?)
                """,
                (f"t-pad-{i}", f"req-pad-{i}", f"2099-01-01T00:{i // 60:02d}:{i % 60:02d}+00:00"),
            )
        conn.commit()
    executable, skipped = eval_service._collect_all_executable_bad_cases(db_path, page_size=50)
    assert len(executable) == 1
    assert skipped == 121


def test_bad_case_pagination_snapshot_does_not_skip_rows_on_concurrent_unmark(
    tmp_path: Path, monkeypatch
) -> None:
    """验证：翻页导出第 1 页后并发取消第 1 页中某条 Bad Case 标记，同一只读快照下第 2 页边界用例不漏跑。"""

    _, db_path, _, _ = _setup_eval_app(tmp_path)
    # 写入 5 条边界记录，page_size=2，使最老的 req-bad-exec 正好落在第 2 页起始位置
    with sqlite3.connect(db_path) as conn:
        for i in range(3):
            conn.execute(
                """
                INSERT INTO turn_traces (
                    id, owner_id, conversation_id, request_id, attempt_no,
                    billing_source, scenario_tag, status, model_calls,
                    is_bad_case, expected_behavior, started_at
                ) VALUES (?, 'u-stu', 'conv-eval', ?, 1, 'platform', 'general',
                          'failed', 0, 1, '待补全', ?)
                """,
                (f"t-top-{i}", f"req-top-{i}", f"2099-01-01T00:0{i}:00+00:00"),
            )
        conn.commit()

    real_export = eval_service.export_anonymized_eval_case
    state = {"unmarked": False, "seen": 0}

    def _export_and_unmark_mid_page(path: Path, *, conversation_id: str, request_id: str, conn=None):
        state["seen"] += 1
        # 第 1 页读完第 1 条时，由独立写连接取消 req-top-2 的 Bad Case 标记
        if not state["unmarked"]:
            state["unmarked"] = True
            with sqlite3.connect(db_path) as wconn:
                wconn.execute(
                    "UPDATE turn_traces SET is_bad_case = 0 WHERE request_id = 'req-top-2'"
                )
                wconn.commit()
        return real_export(
            path, conversation_id=conversation_id, request_id=request_id, conn=conn
        )

    monkeypatch.setattr(eval_service, "export_anonymized_eval_case", _export_and_unmark_mid_page)
    executable, skipped = eval_service._collect_all_executable_bad_cases(db_path, page_size=2)
    assert state["unmarked"] is True
    # 若没有同一只读快照，OFFSET 2 会在取消第 1 页行后跳过下一页首条；有快照则全部 5 条一个不漏
    assert len(executable) == 1
    assert skipped == 4


def test_eval_subprocess_run_r005_bad_case_replay_and_csrf(tmp_path: Path) -> None:
    saved = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        client, _, admin_token, _ = _setup_eval_app(tmp_path)
        client.cookies.set("hhu_session", admin_token)

        assert client.post("/api/admin/evals/run", json={"suite": "r005_core"}).status_code == 403
        assert client.post("/api/admin/traces/conv-eval/req-bad-exec/replay-eval").status_code == 403

        run_res = client.post(
            "/api/admin/evals/run",
            headers=CSRF_HEADERS,
            json={"suite": "r005_core", "label": "R013 离线回归验收"},
        )
        assert run_res.status_code == 200, run_res.text
        run_data = run_res.json()
        assert run_data["total_cases"] == 12
        assert run_data["passed_cases"] == 12
        assert run_data["status"] == "passed"

        bc_res = client.post(
            "/api/admin/evals/run",
            headers=CSRF_HEADERS,
            json={"suite": "bad_case_regression"},
        )
        assert bc_res.status_code == 200, bc_res.text
        bc_data = bc_res.json()
        assert bc_data["total_cases"] == 1
        assert bc_data["passed_cases"] == 1
        assert bc_data["summary"]["planned_cases"] == 1
        assert bc_data["summary"]["executed_cases"] == 1
        assert bc_data["summary"]["unrun_cases"] == 0
        assert bc_data["summary"]["skipped_needs_specification"] == 1

        replay_ok = client.post(
            "/api/admin/traces/conv-eval/req-bad-exec/replay-eval",
            headers=CSRF_HEADERS,
        )
        assert replay_ok.status_code == 200
        assert replay_ok.json()["executed"] is True
        assert replay_ok.json()["passed"] is True

        replay_nospec = client.post(
            "/api/admin/traces/conv-eval/req-bad-nospec/replay-eval",
            headers=CSRF_HEADERS,
        )
        assert replay_nospec.status_code == 200
        assert replay_nospec.json()["executed"] is False
        assert replay_nospec.json()["needs_specification"] is True
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def test_eval_report_import_strict_validation_and_consistency(tmp_path: Path) -> None:
    saved = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        client, _, admin_token, _ = _setup_eval_app(tmp_path)
        client.cookies.set("hhu_session", admin_token)

        # 1. 解析前超过 512KB -> 413
        huge_body = ('{"label":"big","report":{"pad":"' + ("x" * (520 * 1024)) + '"}}').encode("utf-8")
        assert client.post(
            "/api/admin/evals/import",
            headers={**CSRF_HEADERS, "Content-Type": "application/json"},
            content=huge_body,
        ).status_code == 413

        # 2. 严格布尔校验：拒绝 "passed": "false" 被转成 True
        string_bool = {
            "mode": "fake",
            "results": [{"id": "c1", "passed": "false", "model_calls": 1}],
        }
        assert client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={"label": "bad-bool", "report": string_bool},
        ).status_code == 422

        # 3. 汇总与明细不一致拒绝（422）
        mismatch_r005 = {
            "mode": "live_ab",
            "summary": {
                "before_baseline": {"sample_size": 10, "passed": 10},
                "after_r005": {"sample_size": 10, "passed": 10},
            },
            "before": [{"id": "fast-01", "variant": "before_baseline", "passed": True, "model_calls": 2}],
            "after": [{"id": "fast-01", "variant": "after_r005", "passed": True, "model_calls": 1}],
        }
        assert client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={"label": "mismatch", "report": mismatch_r005},
        ).status_code == 422

        # 4. 合法一致的 R005 live_ab 报告导入成功，且彻底剥离 reply_excerpt 与自由 reason
        r005_valid = {
            "mode": "live_ab",
            "model": "deepseek-chat",
            "budget_used": 6,
            "budget_limit": 58,
            "summary": {
                "before_baseline": {"sample_size": 1, "passed": 1, "pass_rate": 1.0, "total_model_calls": 2, "total_cost_cny": 0.01},
                "after_r005": {"sample_size": 1, "passed": 1, "pass_rate": 1.0, "total_model_calls": 1, "total_cost_cny": 0.005},
            },
            "before": [{"id": "fast-01", "category": "single_hop_qa", "variant": "before_baseline", "passed": True, "reason": "隐私原文A不应落库", "model_calls": 2, "reply_excerpt": "秘密原文R005"}],
            "after": [{"id": "fast-01", "category": "single_hop_qa", "variant": "after_r005", "passed": True, "reason": "隐私原文B不应落库", "model_calls": 1, "reply_excerpt": "秘密原文R005"}],
        }
        imp1 = client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={"label": "R005 实模对照", "git_commit": "bc7186b", "report": r005_valid},
        )
        assert imp1.status_code == 200, imp1.text
        dumped1 = json.dumps(imp1.json(), ensure_ascii=False)
        assert "秘密原文R005" not in dumped1
        assert "隐私原文A" not in dumped1
        assert "隐私原文B" not in dumped1

        # 5. 合法一致的 R006 short-reply 报告导入成功，彻底剥离 reply
        r006_valid = {
            "experiment": "short-reply",
            "mode": "live",
            "model": "deepseek-chat",
            "http_calls": 4,
            "http_budget": 60,
            "summary": {
                "baseline": {"passed": 1, "planned": 1, "evaluated": 1, "http_calls": 2, "cost_per_success": 0.005},
                "enabled": {"passed": 1, "planned": 1, "evaluated": 1, "http_calls": 2, "cost_per_success": 0.003},
            },
            "results": [
                {"case": "diag-01", "variant": "baseline", "passed": True, "reason": "隐私C", "http_calls": 2, "total_ms": 1100, "reply": "秘密回复R006"},
                {"case": "diag-01", "variant": "enabled", "passed": True, "reason": "隐私D", "http_calls": 2, "total_ms": 900, "reply": "秘密回复R006"},
            ],
        }
        imp2 = client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={
                "label": "R006 精简回复实模",
                "git_commit": "50b06e17e5bd182d0319f1435894fbda9cab609e",
                "report": r006_valid,
            },
        )
        assert imp2.status_code == 200, imp2.text
        assert imp2.json()["git_commit"] == "50b06e17e5bd182d0319f1435894fbda9cab609e"
        dumped2 = json.dumps(imp2.json(), ensure_ascii=False)
        assert "秘密回复R006" not in dumped2
        assert "隐私C" not in dumped2

        # 6. R006 缺少对照分组 -> 422
        r006_missing_group = {
            "experiment": "short-reply",
            "mode": "live",
            "summary": {
                "baseline": {"passed": 1, "planned": 1, "evaluated": 1},
            },
            "results": [
                {"case": "diag-01", "variant": "baseline", "passed": True, "http_calls": 2},
            ],
        }
        assert client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={"label": "R006 缺组", "report": r006_missing_group},
        ).status_code == 422

        # 7. R006 预算耗尽仅跑部分样本（evaluated < planned）-> 允许归档但必判 failed 且总例按 planned 计
        r006_partial = {
            "experiment": "short-reply",
            "mode": "live",
            "summary": {
                "baseline": {"passed": 1, "planned": 2, "evaluated": 1},
                "enabled": {"passed": 1, "planned": 2, "evaluated": 1},
            },
            "results": [
                {"case": "diag-01", "variant": "baseline", "passed": True, "http_calls": 2},
                {"case": "diag-01", "variant": "enabled", "passed": True, "http_calls": 2},
            ],
        }
        imp3 = client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={"label": "R006 半程报告", "report": r006_partial},
        )
        assert imp3.status_code == 200, imp3.text
        body3 = imp3.json()
        assert body3["status"] == "failed"
        assert body3["total_cases"] == 4
        assert body3["passed_cases"] == 2
        assert body3["failed_cases"] == 2
        assert body3["summary"]["unrun_cases"] == 2

        # 8. experiment 或 mode 传入不可哈希的数组/对象时，稳定返回 422 而非 500
        assert client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={"label": "bad-types-1", "report": {"experiment": ["short-reply"], "mode": "live", "summary": {}}},
        ).status_code == 422
        assert client.post(
            "/api/admin/evals/import",
            headers=CSRF_HEADERS,
            json={"label": "bad-types-2", "report": {"experiment": "short-reply", "mode": {"bad": 1}, "summary": {}}},
        ).status_code == 422
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def test_eval_concurrency_lock_returns_409(tmp_path: Path, monkeypatch) -> None:
    saved = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        client, _, admin_token, _ = _setup_eval_app(tmp_path)
        client.cookies.set("hhu_session", admin_token)

        called = {"collect": 0}

        def _spy_collect(*args, **kwargs):
            called["collect"] += 1
            return [], 0

        monkeypatch.setattr(eval_service, "_collect_all_executable_bad_cases", _spy_collect)

        async def _hold_and_probe() -> tuple[int, int]:
            async with eval_service._EVAL_MUTEX:
                res1 = client.post(
                    "/api/admin/evals/run",
                    headers=CSRF_HEADERS,
                    json={"suite": "r005_core"},
                )
                res2 = client.post(
                    "/api/admin/evals/run",
                    headers=CSRF_HEADERS,
                    json={"suite": "bad_case_regression"},
                )
                return res1.status_code, res2.status_code

        assert asyncio.run(_hold_and_probe()) == (409, 409)
        assert called["collect"] == 0
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def test_bad_case_collect_enforces_deadline_and_releases_lock(
    tmp_path: Path, monkeypatch
) -> None:
    """验证：准备阶段正在执行查询或导出到一半超时，能立即打断 SQLite 查询、返回 504 且释放 _EVAL_MUTEX。"""

    import time as time_mod

    saved = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    try:
        client, db_path, admin_token, _ = _setup_eval_app(tmp_path)
        client.cookies.set("hhu_session", admin_token)

        # 1. 验证 SQLite progress_handler 可在正在执行慢查询中途强行打断
        short_deadline = time_mod.monotonic() + 0.03
        conn = eval_service._open_study_readonly_with_deadline(db_path, short_deadline)
        try:
            interrupted = False
            try:
                conn.execute(
                    "WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 5000000) "
                    "SELECT SUM(x) FROM cnt"
                ).fetchall()
            except sqlite3.OperationalError as exc:
                interrupted = "interrupted" in str(exc).lower()
            assert interrupted is True
        finally:
            conn.set_progress_handler(None, 0)
            conn.close()

        # 2. 验证通过接口触发时，执行到第 2 条 Bad Case 导出中途超时：返回 504 且立即释放 _EVAL_MUTEX
        real_export = eval_service.export_anonymized_eval_case
        real_monotonic = eval_service.time.monotonic
        calls = {"n": 0}
        base_mono = 1000.0
        fake_now = {"t": base_mono}

        monkeypatch.setattr(eval_service.time, "monotonic", lambda: fake_now["t"])
        monkeypatch.setattr(eval_service, "EVAL_SUBPROCESS_TIMEOUT_SECONDS", 1.0)

        def _slow_mid_export(path: Path, *, conversation_id: str, request_id: str, conn=None):
            calls["n"] += 1
            if calls["n"] == 2:
                # 模拟第 2 条导出执行期间越过 deadline，触发连接中断/超时检查
                fake_now["t"] = base_mono + 2.0
            return real_export(
                path, conversation_id=conversation_id, request_id=request_id, conn=conn
            )

        monkeypatch.setattr(eval_service, "export_anonymized_eval_case", _slow_mid_export)
        res = client.post(
            "/api/admin/evals/run",
            headers=CSRF_HEADERS,
            json={"suite": "bad_case_regression"},
        )
        assert calls["n"] >= 2
        assert res.status_code == 504
        assert not eval_service._EVAL_MUTEX.locked()

        # 3. 确认锁已彻底释放，真正恢复原始单调时钟后重试完整跑完且 timed_out=False
        monkeypatch.setattr(eval_service.time, "monotonic", real_monotonic)
        monkeypatch.setattr(eval_service, "export_anonymized_eval_case", real_export)
        monkeypatch.setattr(eval_service, "EVAL_SUBPROCESS_TIMEOUT_SECONDS", 30.0)
        res_after = client.post(
            "/api/admin/evals/run",
            headers=CSRF_HEADERS,
            json={"suite": "bad_case_regression"},
        )
        assert res_after.status_code == 200
        after_body = res_after.json()
        assert after_body["status"] == "passed"
        assert after_body["summary"]["timed_out"] is False
        assert after_body["summary"]["executed_cases"] == after_body["summary"]["planned_cases"] == 1
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved)


def test_eval_worker_r006_budget_truncation_marks_failed_and_tracks_unrun(
    tmp_path: Path,
) -> None:
    """验证：网页子进程运行 R006 若因预算提前停工，即使已跑项全过也必判 failed 且记录未跑数。"""

    from app.analytics import eval_worker

    result = asyncio.run(
        eval_worker._run_r006_suite("short-reply", tmp_path, budget=2)
    )
    assert result["status"] == "failed"
    assert result["summary"]["planned_cases"] > result["summary"]["evaluated_cases"]
    assert result["summary"]["unrun_cases"] == (
        result["summary"]["planned_cases"] - result["summary"]["evaluated_cases"]
    )
    assert result["total_cases"] == result["summary"]["planned_cases"]
    assert result["failed_cases"] >= result["summary"]["unrun_cases"]
