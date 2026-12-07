"""R009 A：隔离演练 v16 → v17 迁移、历史版本迁移、失败回滚与备份恢复。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.auth.migrate import (
    MigrationRolledBackError,
    migrate_database,
    restore_backup,
)
from app.conversations import schema


def _seed_v16_db(db_path: Path) -> None:
    conn = schema._open(db_path)
    try:
        schema._create_v14(conn)
        schema._migrate_v14_to_v15(conn)
        schema._migrate_v15_to_v16(conn)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        assert schema._is_compatible_v16(conn)
        now = "2026-12-01T00:00:00+00:00"
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
            "VALUES ('u-old', 'olduser', 'olduser', 'hash', ?, 'invited')",
            (now,),
        )
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at, owner_id) "
            "VALUES ('c-old', '历史高数会话', ?, ?, 'u-old')",
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO memory_corrections (owner_id, entry_key, course, knowledge_point, note, created_at, updated_at)
            VALUES ('u-old', 'exercise:e-old', '高等数学', '极限', '历史纠正', ?, ?)
            """,
            (now, now),
        )
        conn.execute(
            """
            INSERT INTO pending_actions (
                id, owner_id, conversation_id, turn_request_id, action_type, status,
                payload_json, editable_fields_json, created_at
            ) VALUES ('pa-old', 'u-old', 'c-old', 'req-old', 'memory_mutate', 'confirmed', '{}', '[]', ?)
            """,
            (now,),
        )
        conn.commit()
    finally:
        conn.close()


def test_v16_to_v17_migration_and_data_preservation(tmp_path: Path) -> None:
    db_path = tmp_path / "study_v16.sqlite3"
    backup_dir = tmp_path / "backups"
    _seed_v16_db(db_path)

    report = migrate_database(db_path, backup_dir=backup_dir)
    assert report.version == 18
    assert report.already_migrated is False
    assert report.backup_path is not None and report.backup_path.is_file()
    assert report.conversations == 1
    assert report.memory_rows == 1

    conn = schema._open(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 18
        assert schema._is_compatible_v18(conn)
        # 抽查旧会话、旧记忆、旧 pending_actions 完整可读
        assert (
            conn.execute("SELECT title FROM conversations WHERE id = 'c-old'").fetchone()[0]
            == "历史高数会话"
        )
        assert (
            conn.execute(
                "SELECT note FROM memory_corrections WHERE owner_id = 'u-old' AND entry_key = 'exercise:e-old'"
            ).fetchone()[0]
            == "历史纠正"
        )
        assert (
            conn.execute("SELECT action_type FROM pending_actions WHERE id = 'pa-old'").fetchone()[0]
            == "memory_mutate"
        )
        # 验证新约束：同账号同课限一份 active 计划
        now = "2026-12-03T00:00:00+00:00"
        conn.execute(
            """
            INSERT INTO study_plans (
                id, owner_id, course, exam_type, target_date, daily_minutes,
                status, version, profile_snapshot_json, deferred_items_json,
                created_at, updated_at
            ) VALUES ('p1', 'u-old', '高等数学', 'final', '2026-12-20', 120,
                      'active', 1, '{}', '[]', ?, ?)
            """,
            (now, now),
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO study_plans (
                    id, owner_id, course, exam_type, target_date, daily_minutes,
                    status, version, profile_snapshot_json, deferred_items_json,
                    created_at, updated_at
                ) VALUES ('p2', 'u-old', '高等数学', 'final', '2026-12-25', 90,
                          'active', 1, '{}', '[]', ?, ?)
                """,
                (now, now),
            )
    finally:
        conn.close()


def test_v16_migration_failure_rollback_and_backup_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "study_fail.sqlite3"
    backup_dir = tmp_path / "backups"
    _seed_v16_db(db_path)

    # 注入迁移中途失败：替换 _V17_NEW_STATEMENTS 使其在建第二张表后抛错
    bad_statements = (*schema._V17_NEW_STATEMENTS, "CREATE TABLE invalid syntax ((")
    monkeypatch.setattr(schema, "_V17_NEW_STATEMENTS", bad_statements)

    with pytest.raises(MigrationRolledBackError):
        migrate_database(db_path, backup_dir=backup_dir)

    # 原库事务已回滚，仍为兼容 v16 且原数据完好
    conn = schema._open(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        assert schema._is_compatible_v16(conn)
        assert (
            conn.execute("SELECT title FROM conversations WHERE id = 'c-old'").fetchone()[0]
            == "历史高数会话"
        )
    finally:
        conn.close()

    # 验证备份存在且可通过 restore_backup 安全恢复
    backups = list(backup_dir.rglob("study.sqlite3"))
    assert len(backups) == 1
    restore_backup(backups[0], db_path)
    conn = schema._open(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 16
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
