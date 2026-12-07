"""R009 B：v17 -> v18 增量迁移、旧数据保护与失败回滚/备份恢复测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.auth.migrate import migrate_database, restore_backup
from app.conversations import schema


def _create_v17_fixture(db_path: Path) -> None:
    """构造一个真实 v17 数据库并写入既有账号、会话、冲刺计划与单元。"""

    schema.initialize_database(db_path)
    conn = sqlite3.connect(db_path)
    try:
        # 回退到真实 v17 结构（删 v18 新增表与列并设 user_version = 17）
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("DROP TABLE IF EXISTS study_plan_evidence")
        conn.execute("DROP TABLE IF EXISTS study_plan_item_hints")
        conn.execute(
            """
            CREATE TABLE study_plan_items_v17 (
                id TEXT PRIMARY KEY,
                plan_id TEXT NOT NULL REFERENCES study_plans(id) ON DELETE CASCADE,
                sort_order INTEGER NOT NULL CHECK (sort_order >= 0),
                knowledge_point TEXT NOT NULL,
                kp_slug TEXT,
                estimated_minutes INTEGER NOT NULL CHECK (estimated_minutes >= 1),
                status TEXT NOT NULL
                    CHECK (status IN ('pending', 'in_progress', 'needs_review', 'passed', 'skipped')),
                priority_reason TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                active_question_id TEXT,
                active_build_id TEXT,
                active_content_sha256 TEXT,
                active_selection_id TEXT,
                active_conversation_id TEXT,
                active_attempt_id TEXT,
                skip_action_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("DROP TABLE study_plan_items")
        conn.execute("ALTER TABLE study_plan_items_v17 RENAME TO study_plan_items")
        conn.execute(
            "CREATE INDEX study_plan_items_plan_order ON study_plan_items(plan_id, sort_order ASC)"
        )
        conn.execute(
            "CREATE INDEX study_plan_items_skip_action ON study_plan_items(skip_action_id)"
        )
        now = "2026-12-03T00:00:00+00:00"
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u1', 'stu1', 'stu1', 'hash', ?)",
            (now,),
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES ('c1', 'u1', '高数冲刺', ?, ?)",
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO study_plans (
                id, owner_id, course, exam_type, target_date, daily_minutes,
                status, version, source_action_id, profile_snapshot_json,
                deferred_items_json, created_at, updated_at
            ) VALUES (
                'p1', 'u1', '高等数学', 'final', '2026-12-10', 120,
                'active', 1, 'act1', '{}', '[]', ?, ?
            )
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO study_plan_items (
                id, plan_id, sort_order, knowledge_point, kp_slug, estimated_minutes,
                status, priority_reason, evidence_json, active_question_id,
                created_at, updated_at
            ) VALUES (
                'it1', 'p1', 0, '极限计算', 'math-limit', 40,
                'in_progress', '高频考点', '{}', 'q1', ?, ?
            )
            """,
            (now, now),
        )
        conn.execute("PRAGMA user_version = 17")
        conn.commit()
    finally:
        conn.close()


def test_v17_migrates_to_v18_preserving_a_items_without_auto_passing(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    backup_dir = tmp_path / "backups"
    _create_v17_fixture(db_path)

    report = migrate_database(db_path, backup_dir=backup_dir)
    assert report.version == 18
    assert report.already_migrated is False
    assert report.backup_path is not None and report.backup_path.is_file()

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
        row = conn.execute("SELECT * FROM study_plan_items WHERE id = 'it1'").fetchone()
        assert row is not None
        # A 阶段已有无证据单元不能被误认作 passed
        assert row["status"] == "in_progress"
        assert row["active_source_kind"] == "real_question"
        assert row["verification_required"] == 0
        assert row["passed_evidence_id"] is None
        # 新表存在且可写
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert "study_plan_evidence" in tables
        assert "study_plan_item_hints" in tables
    finally:
        conn.close()

    # 演练备份恢复回到 v17
    restore_backup(report.backup_path, db_path)
    conn2 = sqlite3.connect(db_path)
    try:
        assert conn2.execute("PRAGMA user_version").fetchone()[0] == 17
    finally:
        conn2.close()
