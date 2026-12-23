"""R013：公开匿名埋点、服务端下载记账、跨库口径、严格脱敏与运营总览接口测试。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from app.analytics.repository import (
    ANALYTICS_WRITE_QUEUE,
    AnalyticsRepository,
    analytics_db_path_for,
)
from app.analytics.service import (
    ANALYTICS_RATE_LIMITER,
    BoundedRateLimiter,
    build_admin_overview,
    enqueue_server_event,
    sanitize_recent_query,
    sanitize_search_query,
)
from app.auth.passwords import hash_password
from app.auth.repository import AuthRepository
from app.auth.service import AuthService, AuthSettings
from app.config import AuthConfigState, UsageConfigState
from app.conversations import schema
from app.conversations.service import ConversationStoreState
from app.main import app
from app.papers.repository import PaperRepository
from app.papers.service import PaperService, get_paper_service

CSRF_HEADERS = {
    "x-hhu-csrf": "1",
    "Origin": "http://127.0.0.1:5173",
}


def _setup_r013_app(tmp_path: Path) -> tuple[TestClient, Path, str, str]:
    ANALYTICS_RATE_LIMITER.reset()
    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    auth_repo = AuthRepository(db_path)

    with sqlite3.connect(db_path) as conn:
        # 老用户 u-admin 注册于 2026-12-01（不在「今日」新注册队列，但在今日发过对话）
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            "VALUES ('u-admin', 'cwf', 'cwf', ?, '2026-12-01T01:00:00+00:00', 'invited')",
            (hash_password("AdminPass123!"),),
        )
        # 新用户 u-stu 注册于 2026-12-20T18:30:00Z = 北京时间 2026-12-21 02:30:00
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            "VALUES ('u-stu', 'stu01', 'stu01', ?, '2026-12-20T18:30:00+00:00', 'standard')",
            (hash_password("StuPass123!"),),
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES ('conv-1', 'u-stu', '高数复习', '2026-12-20T19:00:00+00:00', '2026-12-20T19:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES ('conv-old', 'u-admin', '老用户复习', '2026-12-20T19:10:00+00:00', '2026-12-20T19:10:00+00:00')"
        )
        # 含敏感内容提问 + 多行私有片段 + 干净短问句
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at, finished_at) "
            "VALUES ('conv-1', 'req-1', 1, '请帮我看 sk-secret12345678 邮箱 a@b.com 的题', "
            "'completed', '2026-12-20T19:00:00+00:00', '2026-12-20T19:00:03+00:00')"
        )
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at, finished_at) "
            "VALUES ('conv-1', 'req-2', 2, '第一行\n第二行私有讲义内容', "
            "'failed', '2026-12-20T19:05:00+00:00', '2026-12-20T19:05:02+00:00')"
        )
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at, finished_at) "
            "VALUES ('conv-old', 'req-old-1', 1, '我要复习高数期末', "
            "'completed', '2026-12-20T19:10:00+00:00', '2026-12-20T19:10:02+00:00')"
        )
        # 今日模型额度：1 次普通 platform、1 次 personal、1 次管理员豁免
        conn.execute(
            "INSERT INTO model_usage_events (owner_id, usage_date, created_at, kind, billing_source) "
            "VALUES ('u-stu', '2026-12-21', '2026-12-20T19:00:01+00:00', 'model_request', 'platform')"
        )
        conn.execute(
            "INSERT INTO model_usage_events (owner_id, usage_date, created_at, kind, billing_source) "
            "VALUES ('u-stu', '2026-12-21', '2026-12-20T19:01:01+00:00', 'model_request', 'personal')"
        )
        conn.execute(
            "INSERT INTO model_usage_events (owner_id, usage_date, created_at, kind, billing_source) "
            "VALUES ('u-admin', '2026-12-21', '2026-12-20T19:02:01+00:00', 'model_request', 'platform')"
        )
        conn.commit()

    admin_session = auth_repo.create_session("u-admin", ttl_days=1)
    stu_session = auth_repo.create_session("u-stu", ttl_days=1)

    app.state.conversation_store = ConversationStoreState(db_path=db_path, error=None)
    app.state.auth_config = AuthConfigState(
        admin_owner_ids=frozenset({"u-admin"}),
        admin_usernames=frozenset({"cwf"}),
    )
    app.state.usage_config = UsageConfigState(
        model_requests=50,
        site_requests=1000,
        standard_model_requests=50,
        unlimited_owner_id="u-admin",
    )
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


def test_strict_sanitizers_drop_unsafe_search_and_private_questions() -> None:
    assert sanitize_search_query("工程制图") == "工程制图"
    assert sanitize_search_query("工程制图期末真题") == "工程制图"
    assert sanitize_search_query("高等数学BⅠ") == "高等数学"
    assert sanitize_search_query("我叫张三") is None
    assert sanitize_search_query("帮我查李四的卷子") is None
    assert sanitize_search_query("test@example.com") is None
    assert sanitize_search_query("13812345678") is None
    assert sanitize_search_query("学号 202301") is None
    assert sanitize_search_query("sk-abc123456789") is None
    assert sanitize_search_query("这是一段非常长的私人题目摘录超过二十四个字不应入库") is None
    assert sanitize_search_query("$\\int x dx$") is None

    assert sanitize_recent_query("我要复习高数期末") == "我要复习高数期末"
    assert sanitize_recent_query("我叫张三") == "[已脱敏：复习对话提问，约 4 字]"
    course_summary = sanitize_recent_query("我叫张三想复习线代矩阵", scenario_tag="concept_qa")
    assert "张三" not in course_summary
    assert "几何与线性代数" in course_summary
    assert sanitize_recent_query("问下 sk-abc123456789 怎么做").startswith("[已脱敏")
    assert sanitize_recent_query("第一行\n第二行私有内容").startswith("[已脱敏")
    assert sanitize_recent_query("一段超过四十个字符的完整私有讲义或者题干文字内容应当整体替换为脱敏占位而不是截取前段展示").startswith("[已脱敏")


def test_bounded_rate_limiter_evicts_oldest_and_caps_memory() -> None:
    limiter = BoundedRateLimiter(max_buckets=3, window_seconds=60.0, max_per_window=2)
    assert limiter.allow("k1", now=1.0) is True
    assert limiter.allow("k1", now=2.0) is True
    assert limiter.allow("k1", now=3.0) is False
    assert limiter.allow("k2", now=4.0) is True
    assert limiter.allow("k3", now=5.0) is True
    assert limiter.allow("k4", now=6.0) is True
    assert len(limiter._buckets) == 3
    assert "k1" not in limiter._buckets


def test_analytics_event_csrf_size_download_dedup_inline_and_invalid_range(
    tmp_path: Path, sample_root: Path
) -> None:
    saved_overrides = dict(app.dependency_overrides)
    app.dependency_overrides.clear()
    app.dependency_overrides[get_paper_service] = lambda: PaperService(
        PaperRepository(sample_root)
    )
    try:
        client, db_path, admin_token, stu_token = _setup_r013_app(tmp_path)

        # 1. 缺 CSRF 403，超 4KB 返回 413，非法事件 422 不回显
        assert client.post(
            "/api/analytics/event",
            json={"visitor_id": "v_1234567890", "event": "page_view", "client_type": "desktop"},
        ).status_code == 403

        huge = '{"visitor_id":"v_1234567890","event":"page_view","pad":"' + ("a" * 5000) + '"}'
        assert client.post(
            "/api/analytics/event",
            content=huge.encode("utf-8"),
            headers={**CSRF_HEADERS, "Content-Type": "application/json"},
        ).status_code == 413

        secret_probe = "sk-never-echo-99999"
        bad_ev = client.post(
            "/api/analytics/event",
            headers=CSRF_HEADERS,
            json={"visitor_id": secret_probe, "event": "paper_download", "client_type": "desktop"},
        )
        assert bad_ev.status_code == 422
        assert secret_probe not in bad_ev.text

        # 2. 合法前端事件（含 R012 papers_empty_material 与隐私词丢弃）
        for payload in (
            {"visitor_id": "v_alpha12345", "event": "page_view", "client_type": "wechat"},
            {"visitor_id": "v_alpha12345", "event": "papers_view", "client_type": "wechat"},
            {"visitor_id": "v_alpha12345", "event": "paper_search", "client_type": "wechat", "course": "工程制图", "query": "工程制图", "zero_hit": True},
            {"visitor_id": "v_alpha12345", "event": "paper_search", "client_type": "wechat", "course": "我叫张三", "query": "我叫张三", "zero_hit": True},
            {"visitor_id": "v_alpha12345", "event": "paper_search", "client_type": "wechat", "query": "foo@hhu.edu.cn", "zero_hit": True},
            {"visitor_id": "v_alpha12345", "event": "auth_open", "client_type": "wechat", "from_source": "papers_empty_material"},
            {"visitor_id": "v_beta678901", "event": "page_view", "client_type": "desktop"},
        ):
            assert client.post("/api/analytics/event", headers=CSRF_HEADERS, json=payload).status_code == 204

        papers = client.get("/api/papers").json()["items"]
        assert papers
        target_id = papers[0]["id"]

        # 3. 无效 Range 返回 416：绝不记为下载
        bad_range = client.get(
            f"/api/papers/{target_id}/download",
            headers={"Range": "bytes=99999999-", "X-HHU-Visitor-Id": "v_alpha12345"},
        )
        assert bad_range.status_code == 416

        # 4. 5 字节探活不计数
        probe = client.get(
            f"/api/papers/{target_id}/download",
            headers={"Range": "bytes=0-4", "X-HHU-Visitor-Id": "v_alpha12345"},
        )
        assert probe.status_code in (200, 206)

        # 5. 非首段 Range（bytes=10-20）不重复计数
        mid_range = client.get(
            f"/api/papers/{target_id}/download",
            headers={"Range": "bytes=10-20", "X-HHU-Visitor-Id": "v_alpha12345"},
        )
        assert mid_range.status_code in (200, 206)

        # 6. 微信直链带 hhu_vid Cookie 内联预览：记入 preview_count，不混入附件下载主计数
        client.cookies.set("hhu_vid", "v_alpha12345")
        inline_res = client.get(f"/api/papers/{target_id}/download?disposition=inline")
        assert inline_res.status_code == 200

        # 7. 正常附件下载连续两次（同一 visitor_id 在 60s 内事务落盘去重，只计 1 次附件下载）
        assert client.get(f"/api/papers/{target_id}/download").status_code == 200
        assert client.get(f"/api/papers/{target_id}/download").status_code == 200

        # 8. 无 Cookie/访客头的独立匿名下载（如 curl/禁 Cookie 客户端）不得被错误合并去重
        client.cookies.clear()
        assert client.get(f"/api/papers/{target_id}/download").status_code == 200
        assert client.get(f"/api/papers/{target_id}/download").status_code == 200

        ANALYTICS_WRITE_QUEUE.flush(timeout=3.0)

        # study.sqlite3 保持 SQLite v15 零迁移
        with sqlite3.connect(db_path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 15
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            assert "analytics_events" not in tables
            assert "eval_runs" not in tables

        # 直查 analytics.sqlite3 原始落盘行：自由文本「我叫张三」绝不能出现在 course 或 query_text 列
        with sqlite3.connect(analytics_db_path_for(db_path)) as aconn:
            bad_rows = aconn.execute(
                "SELECT course, query_text FROM analytics_events "
                "WHERE course LIKE '%张三%' OR query_text LIKE '%张三%'"
            ).fetchall()
            assert bad_rows == []
            search_rows = aconn.execute(
                "SELECT course, query_text FROM analytics_events WHERE event = 'paper_search' ORDER BY id ASC"
            ).fetchall()
            assert search_rows == [
                ("工程制图", "工程制图"),
                (None, None),
                (None, None),
            ]
            # 确认下载去重与注册交集查询计划命中复合索引
            dedup_plan = " ".join(
                str(r[3])
                for r in aconn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT 1 FROM analytics_events
                    WHERE event = 'paper_download'
                      AND source_kind = 'server'
                      AND visitor_id = 'v_alpha12345'
                      AND paper_id = 'p1'
                      AND COALESCE(mode, 'attachment') = 'attachment'
                      AND created_at >= '2026-12-21T00:00:00+00:00'
                    LIMIT 1
                    """
                ).fetchall()
            )
            assert "idx_analytics_download_dedup" in dedup_plan
            reg_plan = " ".join(
                str(r[3])
                for r in aconn.execute(
                    """
                    EXPLAIN QUERY PLAN
                    SELECT
                        COUNT(DISTINCT a.visitor_id) AS auth_open_uv,
                        COUNT(DISTINCT CASE
                            WHEN EXISTS (
                                SELECT 1 FROM analytics_events r
                                WHERE r.event_date >= '2026-12-15' AND r.event_date <= '2026-12-21'
                                  AND r.event = 'register_success'
                                  AND r.source_kind = 'server'
                                  AND r.visitor_id = a.visitor_id
                            ) THEN a.visitor_id
                        END) AS registered_from_auth_uv
                    FROM analytics_events a
                    WHERE a.event_date >= '2026-12-15' AND a.event_date <= '2026-12-21'
                      AND a.event = 'auth_open'
                      AND (a.visitor_id <> '' AND a.visitor_id NOT LIKE 'srv:%')
                    """
                ).fetchall()
            )
            assert "idx_analytics_event_date_visitor" in reg_plan
            assert "idx_analytics_event_visitor_date" in reg_plan

        assert client.get("/api/admin/overview").status_code == 401
        client.cookies.set("hhu_session", stu_token)
        assert client.get("/api/admin/overview", headers=CSRF_HEADERS).status_code == 403

        client.cookies.clear()
        client.cookies.set("hhu_session", admin_token)
        assert client.get("/api/admin/overview?days=99", headers=CSRF_HEADERS).status_code == 422

        ov = client.get("/api/admin/overview?days=7", headers=CSRF_HEADERS)
        assert ov.status_code == 200
        body = ov.json()
        assert body["summary"]["visitor_uv"] == 2
        assert body["summary"]["papers_uv"] == 1
        assert body["summary"]["download_uv"] == 1
        assert body["summary"]["download_count"] == 3
        assert body["summary"]["preview_count"] == 1
        assert body["summary"]["auth_open_uv"] == 1
        assert any(item["source"] == "papers_empty_material" for item in body["from_sources"])
        assert [q["query"] for q in body["top_zero_hit_queries"]] == ["工程制图"]
        dumped_recent = str(body["recent_queries"])
        assert "sk-secret12345678" not in dumped_recent
        assert "a@b.com" not in dumped_recent
        assert "私有讲义内容" not in dumped_recent
        assert "stu01" not in dumped_recent
        assert "我要复习高数期末" in dumped_recent
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(saved_overrides)


def test_overview_beijing_boundary_cohort_funnel_and_quota_scope(tmp_path: Path) -> None:
    """验证：同批新注册首聊转化率不被老用户推过 100%、北京时间零点跨日与全站额度口径。"""

    _, db_path, _, _ = _setup_r013_app(tmp_path)
    fixed_now = datetime(2026, 12, 21, 4, 0, 0, tzinfo=timezone.utc)
    ov_today = build_admin_overview(
        db_path,
        days=1,
        usage_config=UsageConfigState(
            model_requests=50,
            site_requests=1000,
            standard_model_requests=50,
            unlimited_owner_id="u-admin",
        ),
        now_utc=fixed_now,
    )
    assert ov_today.analytics_since is None
    assert ov_today.summary.visitor_uv == 0
    # 今日仅新注册 1 人（u-stu），老用户 u-admin 也发了对话，但同批新注册首聊只能是 1/1 = 100%（不超 100%）
    assert ov_today.summary.registered_new == 1
    assert ov_today.summary.ai_active_users == 2
    assert ov_today.summary.new_registered_ai_users == 1
    assert ov_today.summary.feature_usage.active_users == 2
    assert len(ov_today.summary.feature_usage.items) == 4
    feat_step = next(step for step in ov_today.funnel if step.key == "feature_active")
    assert feat_step.segment == "activation"
    assert feat_step.count == 1
    assert feat_step.conversion_from_prev == 1.0
    ai_step = next(step for step in ov_today.funnel if step.key == "ai_active")
    assert ai_step.segment == "activation"
    assert ai_step.count == 1
    assert ai_step.conversion_from_prev == 1.0
    assert ov_today.summary.ai_turns_total == 3
    assert ov_today.summary.quota_today.usage_date == "2026-12-21"
    assert ov_today.summary.quota_today.site_used == 1
    assert ov_today.summary.quota_today.personal_used == 1
    assert ov_today.summary.quota_today.admin_exempt_used == 1


def test_registration_funnel_uses_same_browser_intersection_without_clamping(
    tmp_path: Path,
) -> None:
    """验证：注册转化率按同浏览器 auth_open ∩ register_success 计算，不被无埋点注册推超 100%。"""

    _, db_path, _, _ = _setup_r013_app(tmp_path)
    fixed_now = datetime(2026, 12, 21, 4, 0, 0, tzinfo=timezone.utc)
    repo = AnalyticsRepository(analytics_db_path_for(db_path))
    # 两个匿名浏览器打开注册页（v_open_1, v_open_2）
    for vid in ("v_open_10001", "v_open_20002"):
        repo.insert_event(
            created_at=fixed_now.isoformat(),
            event_date="2026-12-21",
            visitor_id=vid,
            source_kind="client",
            event="auth_open",
            client_type="desktop",
            from_source="nav_auth",
        )
    # 其中仅 v_open_10001 完成注册；另有一条未触发 auth_open 的服务端注册 v_direct_9999
    enqueue_server_event(
        db_path,
        event="register_success",
        visitor_id="v_open_10001",
        from_source="nav_auth",
        now_utc=fixed_now,
    )
    enqueue_server_event(
        db_path,
        event="register_success",
        visitor_id="v_direct_9999",
        from_source="nav_auth",
        now_utc=fixed_now,
    )
    ANALYTICS_WRITE_QUEUE.flush(timeout=3.0)

    ov = build_admin_overview(db_path, days=1, now_utc=fixed_now)
    reg_step = next(step for step in ov.funnel if step.key == "registered")
    assert ov.summary.auth_open_uv == 2
    assert reg_step.segment == "activation"
    assert reg_step.conversion_from_prev is None
    assert "同浏览器追踪注册 1 人" in (reg_step.note or "")


def test_aggregate_analytics_snapshot_isolates_concurrent_writes(
    tmp_path: Path, monkeypatch
) -> None:
    """验证：聚合期间有新 auth_open + register_success 并发落库时，同一只读快照不受干扰，转化率绝不超 100%。"""

    _, db_path, _, _ = _setup_r013_app(tmp_path)
    fixed_now = datetime(2026, 12, 21, 4, 0, 0, tzinfo=timezone.utc)
    repo = AnalyticsRepository(analytics_db_path_for(db_path))
    repo.insert_event(
        created_at=fixed_now.isoformat(),
        event_date="2026-12-21",
        visitor_id="v_snap_0001",
        source_kind="client",
        event="auth_open",
        client_type="desktop",
        from_source="nav_auth",
    )

    original_agg = AnalyticsRepository._aggregate_in_snapshot
    injected = {"done": False}

    def _agg_with_mid_write(self_repo: AnalyticsRepository, conn: sqlite3.Connection, **kwargs):
        before_cnt = int(conn.execute("SELECT COUNT(*) FROM analytics_events").fetchone()[0])
        assert before_cnt == 1
        if not injected["done"]:
            injected["done"] = True
            self_repo.insert_event(
                created_at=fixed_now.isoformat(),
                event_date="2026-12-21",
                visitor_id="v_snap_0002",
                source_kind="client",
                event="auth_open",
                client_type="desktop",
                from_source="nav_auth",
            )
            self_repo.insert_event(
                created_at=fixed_now.isoformat(),
                event_date="2026-12-21",
                visitor_id="v_snap_0002",
                source_kind="server",
                event="register_success",
                client_type="desktop",
                from_source="nav_auth",
            )
        return original_agg(self_repo, conn, **kwargs)

    monkeypatch.setattr(AnalyticsRepository, "_aggregate_in_snapshot", _agg_with_mid_write)
    snap = repo.aggregate_analytics(start_date_bj="2026-12-21", end_date_bj="2026-12-21")
    assert injected["done"] is True
    assert snap["visitor_uv"] == 1
    assert snap["auth_open_uv"] == 1
    assert snap["registered_from_auth_uv"] == 0
    assert snap["registered_from_auth_uv"] <= snap["auth_open_uv"]

    monkeypatch.setattr(AnalyticsRepository, "_aggregate_in_snapshot", original_agg)
    after = repo.aggregate_analytics(start_date_bj="2026-12-21", end_date_bj="2026-12-21")
    assert after["auth_open_uv"] == 2
    assert after["registered_from_auth_uv"] == 1
