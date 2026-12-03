"""R005 数据在当前数据库版本中的迁移、备份与恢复。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from app.auth.migrate import migrate_database, restore_backup
from app.conversations import schema


def _create_v13_db(db_path: Path) -> None:
    conn = schema._open(db_path)
    try:
        schema._create_v13(conn)
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u-1', 'alice', 'alice', 'hash', '2026-11-28T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO conversations (id, owner_id, title, created_at, updated_at) "
            "VALUES ('c-1', 'u-1', '高数复习', '2026-11-28T00:00:00Z', '2026-11-28T00:00:00Z')"
        )
        conn.commit()
    finally:
        conn.close()


def test_fresh_database_includes_trace_and_pending_tables(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.sqlite3"
    schema.initialize_database(db_path)

    conn = schema._open(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION
        assert schema._is_compatible_v16(conn)
    finally:
        conn.close()


def test_v13_backup_migrate_to_current_version_and_restore_drill(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    backup_dir = tmp_path / "backups"
    _create_v13_db(db_path)

    report = migrate_database(db_path, backup_dir=backup_dir)
    assert report.version == schema.SCHEMA_VERSION
    assert report.already_migrated is False
    assert report.backup_path is not None and report.backup_path.is_file()
    assert report.conversations == 1

    # 幂等重跑
    second = migrate_database(db_path, backup_dir=backup_dir)
    assert second.version == schema.SCHEMA_VERSION
    assert second.already_migrated is True
    assert second.conversations == 1

    # 核对新表可写且受外键与 CHECK 约束保护
    conn = schema._open(db_path)
    try:
        assert schema._is_compatible_v16(conn)
        conn.execute(
            """
            INSERT INTO turn_traces (
                id, owner_id, conversation_id, request_id, attempt_no,
                billing_source, status, model_calls, is_bad_case, started_at
            ) VALUES (
                't-1', 'u-1', 'c-1', 'req-1', 1,
                'platform', 'completed', 2, 0, '2026-11-28T00:00:00Z'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO turn_trace_events (
                trace_id, seq, event_type, name, status, created_at
            ) VALUES (
                't-1', 1, 'stage', 'scheduling', 'ok', '2026-11-28T00:00:01Z'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO pending_actions (
                id, owner_id, conversation_id, turn_request_id, action_type,
                status, payload_json, editable_fields_json, created_at
            ) VALUES (
                'pa-1', 'u-1', 'c-1', 'req-1', 'select_question',
                'pending', '{}', '[]', '2026-11-28T00:00:02Z'
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

    # 恢复到 v13 备份
    restore_backup(report.backup_path, db_path)
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 13
        assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1
    finally:
        conn.close()
