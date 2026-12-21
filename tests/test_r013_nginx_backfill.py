"""R013：Nginx 历史日志安全回填工具测试（防爬虫、零 IP 泄露、搜空判定、去重与幂等性）。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from app.analytics.nginx_backfill import backfill_nginx_access_log
from app.analytics.repository import AnalyticsRepository, analytics_db_path_for
from app.conversations import schema


def test_nginx_backfill_filters_bots_sanitizes_privacy_dedups_and_is_idempotent(
    tmp_path: Path, sample_root: Path
) -> None:
    study_db = tmp_path / "study.sqlite3"
    schema.initialize_database(study_db)
    analytics_db = analytics_db_path_for(study_db)

    # 先预置一条 R013 实时浏览器埋点，验证回填重跑绝不会覆盖或删除实时埋点
    repo = AnalyticsRepository(analytics_db)
    repo.insert_event(
        created_at="2026-12-21T08:00:00+00:00",
        event_date="2026-12-21",
        visitor_id="v_livebrowser01",
        source_kind="client",
        event="page_view",
        client_type="desktop",
    )

    # 构造混合日志：爬虫、只扫根路径的扫描器、以及真实微信/桌面访客（含搜空、隐私词、5B 探活、分段下载、注册）
    # 取 sample_root 中第一份真实已登记的 paper_id
    from app.papers.repository import PaperRepository

    sample_paper = PaperRepository(sample_root).list_papers()[0]
    pid = sample_paper.id

    log_lines = [
        # 1. 爬虫与扫描器（必须全部剔除）
        '203.0.113.10 - - [19/Dec/2026:10:00:00 +0800] "GET /api/papers HTTP/1.1" 200 1500 "-" "Mozilla/5.0 (compatible; CensysInspect/1.1)"',
        '203.0.113.11 - - [19/Dec/2026:10:01:00 +0800] "GET / HTTP/1.1" 200 660 "-" "Mozilla/5.0 (Windows NT 10.0)"',
        # 2. 真实微信用户：加载资源 -> 查卷 -> 搜「工程制图」搜空(22B) -> 搜「我叫张三」搜空(22B，必须丢弃) -> 5B探活(忽略) -> 下载+20秒后Range重试(60s去重为1次) -> 内联预览(1次)
        '198.51.100.7 - - [19/Dec/2026:14:00:00 +0800] "GET /assets/index.js HTTP/1.1" 200 50000 "https://hhu-exam.online/" "Mozilla/5.0 MicroMessenger/8.0"',
        '198.51.100.7 - - [19/Dec/2026:14:00:02 +0800] "GET /api/papers HTTP/1.1" 200 5000 "https://hhu-exam.online/papers" "Mozilla/5.0 MicroMessenger/8.0"',
        '198.51.100.7 - - [19/Dec/2026:14:00:05 +0800] "GET /api/papers?course=%E5%B7%A5%E7%A8%8B%E5%88%B6%E5%9B%BE HTTP/1.1" 200 22 "https://hhu-exam.online/papers" "Mozilla/5.0 MicroMessenger/8.0"',
        '198.51.100.7 - - [19/Dec/2026:14:00:08 +0800] "GET /api/papers?course=%E6%88%91%E5%8F%AB%E5%BC%A0%E4%B8%89 HTTP/1.1" 200 22 "https://hhu-exam.online/papers" "Mozilla/5.0 MicroMessenger/8.0"',
        f'198.51.100.7 - - [19/Dec/2026:14:00:10 +0800] "GET /api/papers/{pid}/download HTTP/1.1" 206 5 "https://hhu-exam.online/papers" "Mozilla/5.0 MicroMessenger/8.0"',
        f'198.51.100.7 - - [19/Dec/2026:14:00:12 +0800] "GET /api/papers/{pid}/download HTTP/1.1" 200 800000 "https://hhu-exam.online/papers" "Mozilla/5.0 MicroMessenger/8.0"',
        f'198.51.100.7 - - [19/Dec/2026:14:00:32 +0800] "GET /api/papers/{pid}/download HTTP/1.1" 206 200000 "https://hhu-exam.online/papers" "Mozilla/5.0 MicroMessenger/8.0"',
        f'198.51.100.7 - - [19/Dec/2026:14:00:40 +0800] "GET /api/papers/{pid}/download?disposition=inline HTTP/1.1" 200 800000 "https://hhu-exam.online/papers" "Mozilla/5.0 MicroMessenger/8.0"',
        # 3. 真实桌面用户：进入注册页(?from=nav_auth) -> 完成注册
        '198.51.100.8 - - [20/Dec/2026:09:00:00 +0800] "GET /api/auth/options HTTP/1.1" 200 200 "https://hhu-exam.online/register?from=nav_auth" "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"',
        '198.51.100.8 - - [20/Dec/2026:09:01:00 +0800] "POST /api/auth/email/register HTTP/1.1" 200 120 "https://hhu-exam.online/register?from=nav_auth" "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"',
        # 4. 超过截止时间的记录（传 before_iso 时不应入库）
        '198.51.100.9 - - [21/Dec/2026:16:00:00 +0800] "GET /api/papers HTTP/1.1" 200 5000 "-" "Mozilla/5.0 (Windows NT 10.0) Chrome/130.0"',
    ]
    log_file = tmp_path / "nginx-access.log"
    log_file.write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    stats1 = backfill_nginx_access_log(
        log_file,
        study_db,
        papers_root=sample_root,
        before_iso="2026-12-21T07:00:00+00:00",
    )
    assert stats1.real_visitors == 2
    assert stats1.page_views == 2
    assert stats1.papers_views == 1
    assert stats1.paper_searches == 1
    assert stats1.zero_hit_searches == 1
    assert stats1.paper_downloads == 1
    assert stats1.paper_previews == 1
    assert stats1.auth_opens == 1
    assert stats1.register_successes == 1

    # 二次重复执行必须完全幂等，且保留实时埋点 v_livebrowser01
    stats2 = backfill_nginx_access_log(
        log_file,
        study_db,
        papers_root=sample_root,
        before_iso="2026-12-21T07:00:00+00:00",
    )
    assert stats2.events_inserted == stats1.events_inserted

    with sqlite3.connect(analytics_db) as conn:
        all_text = str(conn.execute("SELECT * FROM analytics_events").fetchall())
        # 严禁任何真实 IP 原文、隐私词或 UA 原文入库
        assert "198.51.100" not in all_text
        assert "203.0.113" not in all_text
        assert "张三" not in all_text
        assert "MicroMessenger" not in all_text
        # 实时埋点必须完好保留
        live_cnt = conn.execute(
            "SELECT COUNT(*) FROM analytics_events WHERE visitor_id = 'v_livebrowser01'"
        ).fetchone()[0]
        assert live_cnt == 1

    agg = repo.aggregate_analytics(start_date_bj="2026-12-19", end_date_bj="2026-12-20")
    assert agg["visitor_uv"] == 2
    assert agg["papers_uv"] == 1
    assert agg["download_count"] == 1
    assert agg["preview_count"] == 1
    assert agg["auth_open_uv"] == 1
    assert agg["registered_from_auth_uv"] == 1
    assert [q["query"] for q in agg["top_zero_hit_queries"]] == ["工程制图"]
    assert agg["top_downloaded_courses"][0]["course"] == sample_paper.course
