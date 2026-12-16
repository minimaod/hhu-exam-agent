"""R010 A2 首批测试：连接池与锁隔离、v15→v18→PG 事务原子迁移、逆向原子回退与结构契约。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import quote_plus, urlparse, urlunparse
import uuid

import pytest

from app.auth.errors import InvalidCredentialsError
from app.auth.passwords import hash_password
from app.auth.service import AuthService, AuthSettings
from app.config import load_database_config_state, sanitize_database_url
from app.conversations import schema as sqlite_schema
from app.db.backend import (
    DatabaseBackend,
    DatabaseIntegrityError,
    DatabaseRetryExhaustedError,
    DatabaseUnavailableError,
    QuotaLimitExceeded,
    acquire_quota_locks,
    advisory_lock_key,
    run_with_pg_retry,
)
from app.db.pg_schema import (
    INTEGER_PK_TABLES,
    TABLE_ORDER,
    initialize_pg_schema,
    is_compatible_pg_v18,
)
from tools import r010_pg_migrate as migrate_tool


# ---------------------------------------------------------------------------
# 一、无 PG 纯逻辑单元测试（任何环境均可运行）
# ---------------------------------------------------------------------------


def test_database_config_state_defaults_and_sanitization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import app.config as app_config

    monkeypatch.setattr(app_config, "ENV_FILE", tmp_path / "nonexistent.env")
    for key in (
        "HHU_DATABASE_URL",
        "HHU_DB_POOL_MIN_SIZE",
        "HHU_DB_POOL_MAX_SIZE",
        "HHU_DB_POOL_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)

    state = load_database_config_state()
    assert state.error is None
    assert state.backend == "sqlite"
    assert state.pool_min_size == 2
    assert state.pool_max_size == 20
    assert state.pool_timeout_seconds == 5.0
    assert sanitize_database_url(state.database_url) == "<unset>"

    secret_pw = "S3cr3t#Pass!99"
    dsn = f"postgresql://hhu_app:{quote_plus(secret_pw)}@127.0.0.1:5432/hhu_study"
    monkeypatch.setenv("HHU_DATABASE_URL", dsn)
    monkeypatch.setenv("HHU_DB_POOL_MIN_SIZE", "3")
    monkeypatch.setenv("HHU_DB_POOL_MAX_SIZE", "12")
    monkeypatch.setenv("HHU_DB_POOL_TIMEOUT_SECONDS", "4.5")

    pg_state = load_database_config_state()
    assert pg_state.error is None
    assert pg_state.backend == "postgres"
    assert pg_state.pool_min_size == 3
    assert pg_state.pool_max_size == 12
    assert pg_state.pool_timeout_seconds == 4.5
    safe = sanitize_database_url(pg_state.database_url)
    assert secret_pw not in safe
    assert secret_pw not in repr(pg_state)
    assert "***" in safe

    monkeypatch.setenv("HHU_DATABASE_URL", f"mysql://u:{secret_pw}@127.0.0.1/db")
    bad_scheme = load_database_config_state()
    assert bad_scheme.error is not None
    assert secret_pw not in bad_scheme.error

    monkeypatch.setenv("HHU_DATABASE_URL", dsn)
    monkeypatch.setenv("HHU_DB_POOL_MIN_SIZE", "10")
    monkeypatch.setenv("HHU_DB_POOL_MAX_SIZE", "4")
    assert load_database_config_state().error is not None

    monkeypatch.setenv("HHU_DB_POOL_MIN_SIZE", "2")
    monkeypatch.setenv("HHU_DB_POOL_MAX_SIZE", "10")
    monkeypatch.setenv("HHU_DB_POOL_TIMEOUT_SECONDS", "0")
    assert load_database_config_state().error is not None


def test_advisory_lock_key_deterministic_and_distinct() -> None:
    k1 = advisory_lock_key("quota:site", "2026-12-08")
    k2 = advisory_lock_key("quota:site", "2026-12-08")
    k3 = advisory_lock_key("quota:user", "u-1", "2026-12-08")
    k4 = advisory_lock_key("quota:user", "u-2", "2026-12-08")
    assert k1 == k2
    assert len({k1, k3, k4}) == 3
    for k in (k1, k3, k4):
        assert -(2**63) <= k < 2**63


def test_run_with_pg_retry_retries_only_40001_and_40p01() -> None:
    class _FakePgError(Exception):
        def __init__(self, sqlstate: str) -> None:
            super().__init__(sqlstate)
            self.sqlstate = sqlstate

    attempts = {"n": 0}

    def _flaky_40001() -> str:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise _FakePgError("40001")
        return "ok"

    assert run_with_pg_retry(_flaky_40001, max_retries=3, base_delay_seconds=0.001) == "ok"
    assert attempts["n"] == 3

    deadlock_attempts = {"n": 0}

    def _always_40p01() -> str:
        deadlock_attempts["n"] += 1
        raise _FakePgError("40P01")

    with pytest.raises(DatabaseRetryExhaustedError):
        run_with_pg_retry(_always_40p01, max_retries=2, base_delay_seconds=0.001)
    assert deadlock_attempts["n"] == 2

    non_retry_attempts = {"n": 0}

    def _unique_violation() -> str:
        non_retry_attempts["n"] += 1
        raise _FakePgError("23505")

    with pytest.raises(_FakePgError):
        run_with_pg_retry(_unique_violation, max_retries=3, base_delay_seconds=0.001)
    assert non_retry_attempts["n"] == 1


def test_canonical_digest_precision_collation_and_safe_paths(tmp_path: Path) -> None:
    cols = ("k", "v")
    pks = ("k",)

    # 1. 顺序无关（模拟 SQLite BINARY 与 PG locale 排序差异）
    rows_a = [("b", 1.0), ("A", 2.0), ("中", None), ("a", 3.0)]
    rows_b = [("a", 3.0), ("中", None), ("b", 1.0), ("A", 2.0)]
    assert migrate_tool._canonical_table_digest(cols, pks, rows_a) == (
        migrate_tool._canonical_table_digest(cols, pks, rows_b)
    )

    # 2. 极小浮点变化（1e-12）绝不被 round 掩盖
    d1 = migrate_tool._canonical_table_digest(cols, pks, [("x", 1.0)])
    d2 = migrate_tool._canonical_table_digest(cols, pks, [("x", 1.0 + 1e-12)])
    assert d1 != d2

    # 3. 类型严格区分（int 1 vs str "1" vs None）
    dt1 = migrate_tool._canonical_table_digest(cols, pks, [("x", 1)])
    dt2 = migrate_tool._canonical_table_digest(cols, pks, [("x", "1")])
    dt3 = migrate_tool._canonical_table_digest(cols, pks, [("x", None)])
    assert len({dt1, dt2, dt3}) == 3

    # 4. stored_name 安全路径解析：拒绝越界/绝对路径，仅报计数
    root = tmp_path / "mat_root"
    root.mkdir()
    (root / "ok.pdf").write_bytes(b"ok")
    checks, issues = migrate_tool._check_stored_files(
        material_names=["ok.pdf", "../escape.pdf", "/etc/passwd", "sub/nested.pdf", "missing.pdf"],
        attachment_names=[],
        materials_root=root,
        attachments_root=None,
    )
    assert checks["materials"] == {"checked": 5, "missing": 1, "invalid_paths": 3}
    assert any("非法/越界路径引用 3 条" in s for s in issues)
    assert any("原件缺失 1 份" in s for s in issues)


# ---------------------------------------------------------------------------
# 二、真实隔离 PostgreSQL 集成测试辅助（仅操作新建随机隔离库，不动调用者原库）
# ---------------------------------------------------------------------------


def _require_loopback_pg_dsn() -> str:
    dsn = os.environ.get("HHU_TEST_PG_URL", "").strip()
    if not dsn:
        pytest.skip("未设置 HHU_TEST_PG_URL，跳过真实 PostgreSQL 集成测试")
    parsed = urlparse(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(
            f"出于安全限制，真实 PG 集成测试仅允许连接 loopback 实例（当前：{sanitize_database_url(dsn)}）。"
        )
    return dsn


def _replace_dsn_dbname(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{new_db}"))


@pytest.fixture()
def isolated_pg_dsn() -> Any:
    """基于 loopback 管理连接创建全新随机测试库，结束后仅删除本用例新建的同名库。"""

    import psycopg
    from psycopg import sql

    admin_dsn = _require_loopback_pg_dsn()
    db_name = f"r010_a2_case_{uuid.uuid4().hex[:12]}"

    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))

    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    try:
        yield case_dsn, db_name, admin_dsn
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_synthetic_v15_sqlite(
    db_path: Path,
    materials_root: Path,
    attachments_root: Path,
    *,
    with_running_turn: bool = False,
) -> dict[str, Any]:
    """构造真实的 SQLite v15 测试库（含旧账号慢哈希、删尾高水位、密文与磁盘文件）。"""

    materials_root.mkdir(parents=True, exist_ok=True)
    attachments_root.mkdir(parents=True, exist_ok=True)

    mat_file = "mat-v15-sample.pdf"
    att_file = "att-v15-sample.png"
    (materials_root / mat_file).write_bytes(b"%PDF-1.4\n% synthetic v15 material\n")
    (attachments_root / att_file).write_bytes(b"\x89PNG\r\n\x1a\nsynthetic-attachment")

    now = "2026-12-01T10:00:00+08:00"
    old_password = "OldStudent#2026"
    old_pw_hash = hash_password(old_password)

    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        sqlite_schema._create_v14(conn)
        sqlite_schema._migrate_v14_to_v15(conn)
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 15

        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO users (
                id, username, username_normalized, password_hash,
                created_at, disabled_at, email, email_verified_at, account_tier
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, 'invited')
            """,
            (
                "u-v15-1",
                "student_v15",
                "student_v15",
                old_pw_hash,
                now,
                "student_v15@example.edu.cn",
                now,
            ),
        )
        conn.execute(
            """
            INSERT INTO invite_codes (
                id, code_sha256, label, created_by, created_at, expires_at, used_at, used_by
            ) VALUES (?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            ("inv-1", "a" * 64, "首期测试码", "u-v15-1", now, now, "u-v15-1"),
        )
        conn.execute(
            """
            INSERT INTO login_sessions (
                id, user_id, token_sha256, created_at, expires_at, revoked_at
            ) VALUES (?, ?, ?, ?, ?, NULL)
            """,
            ("sess-1", "u-v15-1", "b" * 64, now, "2027-01-01T00:00:00+08:00"),
        )
        conn.execute(
            """
            INSERT INTO user_model_settings (
                owner_id, billing_mode, encrypted_api_key, key_id, key_hint,
                credential_version, key_updated_at, updated_at
            ) VALUES (?, 'personal', ?, 'k-v1', 'sk-...9999', 2, ?, ?)
            """,
            ("u-v15-1", "v1:FAKE_CIPHERTEXT_PAYLOAD_DO_NOT_DECRYPT", now, now),
        )
        conn.execute(
            """
            INSERT INTO conversations (id, title, created_at, updated_at, owner_id)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("conv-v15-1", "高数极限复习", now, now, "u-v15-1"),
        )
        for seq in (1, 2, 3):
            status = "running" if (with_running_turn and seq == 2) else "completed"
            finished = None if status == "running" else now
            conn.execute(
                """
                INSERT INTO conversation_turns (
                    conversation_id, request_id, seq, query, status,
                    started_at, finished_at, kind, billing_source, credential_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'query', 'platform', NULL)
                """,
                ("conv-v15-1", f"req-v15-{seq}", seq, f"问题 {seq}", status, now, finished),
            )
        conn.execute("DELETE FROM conversation_turns WHERE request_id = 'req-v15-3'")

        conn.execute(
            """
            INSERT INTO attachments (
                id, conversation_id, stored_name, mime, width, height,
                size_bytes, sha256, pending, created_at
            ) VALUES (?, ?, ?, 'image/png', 640, 480, 1024, ?, 0, ?)
            """,
            ("att-v15-1", "conv-v15-1", att_file, "c" * 64, now),
        )
        conn.execute(
            """
            INSERT INTO personal_materials (
                id, owner_id, display_name, stored_name, file_sha256,
                size_bytes, page_count, status, dedicated_conversation_id, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 2048, 3, 'active', ?, ?, ?)
            """,
            ("mat-v15-1", "u-v15-1", "高数第一章.pdf", mat_file, "d" * 64, "conv-v15-1", now, now),
        )
        conn.execute(
            """
            INSERT INTO problems (
                id, conversation_id, root_problem_id, supersedes_problem_id, version,
                statement_text, status, clarity, source_type, active, created_at, updated_at
            ) VALUES (?, ?, ?, NULL, 1, ?, 'explained', 'clear', 'student_text', 1, ?, ?)
            """,
            ("prob-v15-1", "conv-v15-1", "root-v15-1", "求 lim (sin x)/x", now, now),
        )
        conn.execute(
            """
            INSERT INTO mistake_records (
                id, conversation_id, problem_id, root_problem_id, problem_version,
                request_id, title, statement_text, source_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, 1, 'req-v15-1', '重要极限错题', '求 lim (sin x)/x', '{}', ?, ?)
            """,
            ("rec-v15-1", "conv-v15-1", "prob-v15-1", "root-v15-1", now, now),
        )
        for idx in (1, 2):
            conn.execute(
                """
                INSERT INTO mistake_record_revisions (
                    record_id, request_id, reason, snapshot_json, created_at
                ) VALUES (?, ?, 'correction', '{}', ?)
                """,
                ("rec-v15-1", f"rev-req-{idx}", now),
            )
        conn.execute("DELETE FROM mistake_record_revisions WHERE request_id = 'rev-req-2'")

        conn.execute(
            """
            INSERT INTO model_usage_events (
                owner_id, usage_date, created_at, kind, conversation_id, request_id, billing_source
            ) VALUES (?, '2026-12-01', ?, 'model_request', 'conv-v15-1', 'req-v15-1', 'platform')
            """,
            ("u-v15-1", now),
        )
        conn.execute(
            """
            INSERT INTO auth_rate_events (bucket, key_digest, created_at)
            VALUES ('login', 'digest-1', 1733018400)
            """
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "old_username": "student_v15",
        "old_password": old_password,
        "mat_file": mat_file,
        "att_file": att_file,
    }


# ---------------------------------------------------------------------------
# 三、真实隔离 PG 集成测试
# ---------------------------------------------------------------------------


def test_pg_repeatable_read_default_lock_wait_zero_oversell(
    isolated_pg_dsn: tuple[str, str, str],
) -> None:
    """复现并回归：DB 默认 repeatable read 下，第二笔等全站锁放行后必须看到新快照且零超卖。"""

    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    case_dsn, db_name, admin_dsn = isolated_pg_dsn
    now = "2026-12-08T17:00:00+08:00"
    day = "2026-12-10"

    # 将该测试库的默认事务隔离级别显式设为 repeatable read
    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(
            sql.SQL(
                "ALTER DATABASE {} SET default_transaction_isolation = 'repeatable read'"
            ).format(sql.Identifier(db_name))
        )

    with DatabaseBackend(dsn=case_dsn, min_size=2, max_size=4, timeout=5.0) as backend:
        with backend.transaction() as conn:
            # 确认默认隔离级别确实已生效为 repeatable read
            iso = conn.execute("SHOW default_transaction_isolation").fetchone()[
                "default_transaction_isolation"
            ]
            assert str(iso).lower() == "repeatable read"
            initialize_pg_schema(conn)
            for uid in ("u-rr-1", "u-rr-2"):
                conn.execute(
                    """
                    INSERT INTO users (
                        id, username, username_normalized, password_hash, created_at, account_tier
                    ) VALUES (%s, %s, %s, 'fake-hash', %s, 'standard')
                    """,
                    (uid, uid, uid, now),
                )

        # 事务 1：持有全站日锁并插入第 1 条记账，然后暂不提交
        t1_conn = psycopg.connect(case_dsn, autocommit=False, row_factory=dict_row)
        t2_result: dict[str, Any] = {}
        t2_started = threading.Event()

        def _worker_t2() -> None:
            t2_started.set()
            try:
                backend.acquire_model_request_tx(
                    owner_id="u-rr-2",
                    day=day,
                    created_at=now,
                    billing_source="platform",
                    user_limit=10,
                    site_limit=1,
                    personal_limit=10,
                    request_id="req-rr-2",
                )
                t2_result["status"] = "ok"
            except QuotaLimitExceeded as exc:
                t2_result["status"] = f"limit:{exc.scope}"
            except Exception as exc:  # pragma: no cover
                t2_result["status"] = f"err:{type(exc).__name__}:{exc}"

        try:
            acquire_quota_locks(t1_conn, day=day, owner_id="u-rr-1", include_site=True)
            t1_conn.execute(
                """
                INSERT INTO model_usage_events (
                    owner_id, usage_date, created_at, kind, request_id, billing_source
                ) VALUES ('u-rr-1', %s, %s, 'model_request', 'req-rr-1', 'platform')
                """,
                (day, now),
            )

            th = threading.Thread(target=_worker_t2, daemon=True)
            th.start()
            assert t2_started.wait(timeout=3.0)

            # 在 pg_locks 中明确观察到线程 2 正在等待同一全站咨询锁（granted = false）
            site_key = advisory_lock_key("quota:site", day)
            # PG advisory lock 在 pg_locks 中拆分到 classid (高32位) 和 objid (低32位)
            classid = (site_key >> 32) & 0xFFFFFFFF
            if classid >= 0x80000000:
                classid -= 0x100000000
            objid = site_key & 0xFFFFFFFF
            if objid >= 0x80000000:
                objid -= 0x100000000

            observed_wait = False
            with psycopg.connect(case_dsn, autocommit=True, row_factory=dict_row) as obs:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    row = obs.execute(
                        """
                        SELECT COUNT(*) AS n
                        FROM pg_locks
                        WHERE locktype = 'advisory'
                          AND NOT granted
                          AND classid = %s::oid
                          AND objid = %s::oid
                        """,
                        (classid & 0xFFFFFFFF, objid & 0xFFFFFFFF),
                    ).fetchone()
                    if row and int(row["n"]) >= 1:
                        observed_wait = True
                        break
                    time.sleep(0.02)
            assert observed_wait is True, "未在 pg_locks 中观察到第二笔事务等待全站咨询锁"

            # 提交事务 1 放行事务 2
            t1_conn.commit()
            th.join(timeout=5.0)
            assert not th.is_alive()
            assert t2_result.get("status") == "limit:site"
        finally:
            t1_conn.close()

        # 最终账本必须精确 1 条
        with backend.connection() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) AS n FROM model_usage_events WHERE usage_date = %s",
                (day,),
            ).fetchone()["n"]
            assert cnt == 1

    # 验证 open() 失败时正确关闭临时池（无残留 worker 线程）且状态可重试
    secret_pw = "FailOpenPw#2026"
    bad_dsn = f"postgresql://no_user:{quote_plus(secret_pw)}@127.0.0.1:1/no_db"
    before_threads = threading.active_count()
    backend_bad = DatabaseBackend(dsn=bad_dsn, min_size=1, max_size=1, timeout=0.6)
    with pytest.raises(DatabaseUnavailableError) as exc_info:
        backend_bad.open()
    assert secret_pw not in str(exc_info.value)
    assert backend_bad._pool is None
    # 给已关闭池的后台线程极短退出窗口，确认无线程泄漏
    time.sleep(0.2)
    assert threading.active_count() <= before_threads + 1
    # 替换为有效连接串后同一实例仍可重试 open()
    backend_bad._dsn = case_dsn
    backend_bad._safe_dsn = sanitize_database_url(case_dsn)
    backend_bad.open()
    assert backend_bad._pool is not None
    backend_bad.close()


def test_pg_v15_to_v18_migration_atomic_rollback_and_in_place_retry(
    isolated_pg_dsn: tuple[str, str, str], tmp_path: Path
) -> None:
    case_dsn, _, _ = isolated_pg_dsn
    src_sqlite = tmp_path / "source_v15.sqlite3"
    mat_root = tmp_path / "materials"
    att_root = tmp_path / "attachments"
    work_dir = tmp_path / "work"

    seed = _build_synthetic_v15_sqlite(src_sqlite, mat_root, att_root)
    before_hash = _sha256_file(src_sqlite)

    # 1. 故意移走个人资料原件 → 事务内核验失败并完整回滚，PG 零提交
    mat_path = mat_root / seed["mat_file"]
    saved_bytes = mat_path.read_bytes()
    mat_path.unlink()

    with pytest.raises(migrate_tool.MigrationError, match="个人资料原件缺失"):
        migrate_tool.migrate_sqlite_to_pg(
            sqlite_path=src_sqlite,
            pg_dsn=case_dsn,
            work_dir=work_dir,
            materials_root=mat_root,
            attachments_root=att_root,
        )

    # 验证目标 PG 零残留（无任何表或序列）
    with DatabaseBackend(dsn=case_dsn, min_size=1, max_size=2, timeout=5.0) as backend:
        with backend.connection() as conn:
            objs = conn.execute(
                """
                SELECT COUNT(*) AS n
                FROM pg_class c
                JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = 'public' AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                """
            ).fetchone()["n"]
            assert objs == 0

    # 2. 补齐原件后无需清理 PG，直接就地重试成功
    mat_path.write_bytes(saved_bytes)
    report = migrate_tool.migrate_sqlite_to_pg(
        sqlite_path=src_sqlite,
        pg_dsn=case_dsn,
        work_dir=work_dir,
        materials_root=mat_root,
        attachments_root=att_root,
    )

    assert _sha256_file(src_sqlite) == before_hash
    with sqlite3.connect(src_sqlite) as check_conn:
        assert int(check_conn.execute("PRAGMA user_version").fetchone()[0]) == 15

    assert report["source_version"] == 15
    assert report["upgraded_version"] == 18
    assert report["tables_migrated"] == 46
    assert report["verification"]["ok"] is True
    assert report["verification"]["verified_in_transaction"] is True
    assert report["verification"]["file_checks"]["materials"] == {
        "checked": 1,
        "missing": 0,
        "invalid_paths": 0,
    }
    # 5 张整数主键表高水位与期望严格相等
    seq_checks = report["verification"]["sequence_checks"]
    assert seq_checks["conversation_turns"] == {"expected_high_water": 3, "pg_high_water": 3}
    assert seq_checks["mistake_record_revisions"] == {"expected_high_water": 2, "pg_high_water": 2}
    assert seq_checks["model_usage_events"] == {"expected_high_water": 1, "pg_high_water": 1}
    assert seq_checks["auth_rate_events"] == {"expected_high_water": 1, "pg_high_water": 1}
    assert seq_checks["turn_trace_events"] == {"expected_high_water": 0, "pg_high_water": 0}

    # 3. 验证 v15 存在活动 running 任务时被拒绝且不无声清理
    running_sqlite = tmp_path / "running_v15.sqlite3"
    _build_synthetic_v15_sqlite(
        running_sqlite, tmp_path / "mat_r", tmp_path / "att_r", with_running_turn=True
    )
    with pytest.raises(migrate_tool.MigrationError, match="遗留活动任务"):
        migrate_tool.migrate_sqlite_to_pg(
            sqlite_path=running_sqlite,
            pg_dsn=case_dsn,
            work_dir=work_dir,
        )


def test_pg_post_cutover_reverse_rollback_all_5_sequences_and_publish_race(
    isolated_pg_dsn: tuple[str, str, str], tmp_path: Path
) -> None:
    case_dsn, _, _ = isolated_pg_dsn
    src_sqlite = tmp_path / "source_v15.sqlite3"
    mat_root = tmp_path / "materials"
    att_root = tmp_path / "attachments"
    work_dir = tmp_path / "work"
    rollback_sqlite = tmp_path / "rollback_v18.sqlite3"

    seed = _build_synthetic_v15_sqlite(src_sqlite, mat_root, att_root)
    migrate_tool.migrate_sqlite_to_pg(
        sqlite_path=src_sqlite,
        pg_dsn=case_dsn,
        work_dir=work_dir,
        materials_root=mat_root,
        attachments_root=att_root,
    )

    # 切换后在 PG 执行新增/修改/删除，并对全部 5 张整数主键表制造“插入后删尾”的高水位空洞
    now2 = "2026-12-08T17:30:00+08:00"
    new_password = "NewStudent#2026"
    new_pw_hash = hash_password(new_password)
    new_mat_file = "mat-after-pg.pdf"
    (mat_root / new_mat_file).write_bytes(b"%PDF-1.4\n% created after PG cutover\n")

    expected_hw: dict[str, int] = {}
    with DatabaseBackend(dsn=case_dsn, min_size=1, max_size=2, timeout=10.0) as backend:
        with backend.transaction() as conn:
            conn.execute(
                """
                INSERT INTO users (
                    id, username, username_normalized, password_hash,
                    created_at, disabled_at, email, email_verified_at, account_tier
                ) VALUES (%s, %s, %s, %s, %s, NULL, %s, %s, 'standard')
                """,
                (
                    "u-after-1",
                    "student_after",
                    "student_after",
                    new_pw_hash,
                    now2,
                    "student_after@example.edu.cn",
                    now2,
                ),
            )
            conn.execute(
                "UPDATE conversations SET title = %s, updated_at = %s WHERE id = 'conv-v15-1'",
                ("高数极限与连续（PG 更新）", now2),
            )
            conn.execute("DELETE FROM conversation_turns WHERE request_id = 'req-v15-2'")

            # 1) conversation_turns：插入两行再删尾 → 高水位=5，MAX(id)=4
            t_id1 = int(
                conn.execute(
                    """
                    INSERT INTO conversation_turns (
                        conversation_id, request_id, seq, query, status,
                        started_at, finished_at, kind, billing_source
                    ) VALUES ('conv-v15-1', 'req-after-1', 4, '切换后提问1', 'completed', %s, %s, 'query', 'platform')
                    RETURNING id
                    """,
                    (now2, now2),
                ).fetchone()["id"]
            )
            t_id2 = int(
                conn.execute(
                    """
                    INSERT INTO conversation_turns (
                        conversation_id, request_id, seq, query, status,
                        started_at, finished_at, kind, billing_source
                    ) VALUES ('conv-v15-1', 'req-after-del', 5, '待删尾部', 'completed', %s, %s, 'query', 'platform')
                    RETURNING id
                    """,
                    (now2, now2),
                ).fetchone()["id"]
            )
            conn.execute("DELETE FROM conversation_turns WHERE id = %s", (t_id2,))
            assert t_id1 == 4 and t_id2 == 5
            expected_hw["conversation_turns"] = t_id2

            # 2) mistake_record_revisions：插入再删尾 → 高水位=3
            rev_del_id = int(
                conn.execute(
                    """
                    INSERT INTO mistake_record_revisions (
                        record_id, request_id, reason, snapshot_json, created_at
                    ) VALUES ('rec-v15-1', 'rev-pg-del', 'retutor', '{}', %s)
                    RETURNING id
                    """,
                    (now2,),
                ).fetchone()["id"]
            )
            conn.execute("DELETE FROM mistake_record_revisions WHERE id = %s", (rev_del_id,))
            expected_hw["mistake_record_revisions"] = rev_del_id

            # 3) auth_rate_events（原 implicit rowid 表）：插入两行再删尾 → 高水位=3 > MAX(id)=2
            ar_keep = int(
                conn.execute(
                    "INSERT INTO auth_rate_events (bucket, key_digest, created_at) VALUES ('login', 'd2', 1733600001) RETURNING id"
                ).fetchone()["id"]
            )
            ar_del = int(
                conn.execute(
                    "INSERT INTO auth_rate_events (bucket, key_digest, created_at) VALUES ('login', 'd3', 1733600002) RETURNING id"
                ).fetchone()["id"]
            )
            conn.execute("DELETE FROM auth_rate_events WHERE id = %s", (ar_del,))
            assert ar_del > ar_keep
            expected_hw["auth_rate_events"] = ar_del

            # 4) model_usage_events（原 implicit rowid 表）：插入两行再删尾 → 高水位=3 > MAX(id)=2
            mu_keep = int(
                conn.execute(
                    """
                    INSERT INTO model_usage_events (
                        owner_id, usage_date, created_at, kind, request_id, billing_source
                    ) VALUES ('u-after-1', '2026-12-08', %s, 'model_request', 'mu-2', 'platform')
                    RETURNING id
                    """,
                    (now2,),
                ).fetchone()["id"]
            )
            mu_del = int(
                conn.execute(
                    """
                    INSERT INTO model_usage_events (
                        owner_id, usage_date, created_at, kind, request_id, billing_source
                    ) VALUES ('u-after-1', '2026-12-08', %s, 'model_request', 'mu-3', 'platform')
                    RETURNING id
                    """,
                    (now2,),
                ).fetchone()["id"]
            )
            conn.execute("DELETE FROM model_usage_events WHERE id = %s", (mu_del,))
            assert mu_del > mu_keep
            expected_hw["model_usage_events"] = mu_del

            # 5) turn_trace_events：插入主表与子表两行再删尾 → 高水位=2
            conn.execute(
                """
                INSERT INTO turn_traces (
                    id, owner_id, conversation_id, request_id, attempt_no,
                    status, started_at, finished_at
                ) VALUES ('tr-1', 'u-v15-1', 'conv-v15-1', 'req-after-1', 1, 'completed', %s, %s)
                """,
                (now2, now2),
            )
            conn.execute(
                """
                INSERT INTO turn_trace_events (
                    trace_id, seq, event_type, name, status, created_at
                ) VALUES ('tr-1', 1, 'stage', 'route', 'ok', %s)
                """,
                (now2,),
            )
            te_del = int(
                conn.execute(
                    """
                    INSERT INTO turn_trace_events (
                        trace_id, seq, event_type, name, status, created_at
                    ) VALUES ('tr-1', 2, 'stage', 'del', 'ok', %s)
                    RETURNING id
                    """,
                    (now2,),
                ).fetchone()["id"]
            )
            conn.execute("DELETE FROM turn_trace_events WHERE id = %s", (te_del,))
            expected_hw["turn_trace_events"] = te_del

            # 写入 v18 专属表与个人资料
            conn.execute(
                """
                INSERT INTO conversation_context_summaries (
                    conversation_id, owner_id, summary_version, covered_until_seq,
                    covered_until_request_id, source_fingerprint, summary_json,
                    summary_text, compressed_turns_count, created_at, updated_at
                ) VALUES (
                    'conv-v15-1', 'u-v15-1', 1, 1, 'req-v15-1', 'fp-1', '{}',
                    '已完成重要极限基础复习', 1, %s, %s
                )
                """,
                (now2, now2),
            )
            conn.execute(
                """
                INSERT INTO study_plans (
                    id, owner_id, course, exam_type, target_date, daily_minutes,
                    status, version, profile_snapshot_json, deferred_items_json,
                    created_at, updated_at
                ) VALUES (
                    'plan-1', 'u-after-1', '高等数学', 'final', '2027-01-15', 90,
                    'active', 1, '{}', '[]', %s, %s
                )
                """,
                (now2, now2),
            )
            conn.execute(
                """
                INSERT INTO personal_materials (
                    id, owner_id, display_name, stored_name, file_sha256,
                    size_bytes, page_count, status, created_at, updated_at
                ) VALUES (
                    'mat-after-1', 'u-after-1', '高数冲刺讲义.pdf', %s, %s,
                    4096, 5, 'active', %s, %s
                )
                """,
                (new_mat_file, "e" * 64, now2, now2),
            )

    # A. 逆向发布前核验失败（缺原件）→ 不发布目标文件且清理自有暂存目录
    fail_out = tmp_path / "should_not_exist.sqlite3"
    saved_new_mat = (mat_root / new_mat_file).read_bytes()
    (mat_root / new_mat_file).unlink()
    with pytest.raises(migrate_tool.MigrationError, match="个人资料原件缺失"):
        migrate_tool.export_pg_to_sqlite(
            pg_dsn=case_dsn,
            sqlite_out=fail_out,
            materials_root=mat_root,
            attachments_root=att_root,
        )
    assert not fail_out.exists()
    assert not list(tmp_path.glob(".r010-export-*"))
    (mat_root / new_mat_file).write_bytes(saved_new_mat)

    # B. 发布竞态回归：核验通过后、原子发布前目标文件被抢先创建 → 保留对方原件、不覆盖
    race_out = tmp_path / "race_target.sqlite3"

    def _create_competitor(dest: Path) -> None:
        dest.write_bytes(b"COMPETITOR_ORIGINAL_FILE")

    with pytest.raises(migrate_tool.MigrationError, match="已保留原文件且未覆盖"):
        migrate_tool.export_pg_to_sqlite(
            pg_dsn=case_dsn,
            sqlite_out=race_out,
            materials_root=mat_root,
            attachments_root=att_root,
            _before_publish_hook=_create_competitor,
        )
    assert race_out.read_bytes() == b"COMPETITOR_ORIGINAL_FILE"
    assert not list(tmp_path.glob(".r010-export-*"))

    # C. 正常逆向回退发布
    export_report = migrate_tool.export_pg_to_sqlite(
        pg_dsn=case_dsn,
        sqlite_out=rollback_sqlite,
        materials_root=mat_root,
        attachments_root=att_root,
    )
    assert export_report["tables_exported"] == 46
    assert export_report["snapshot"] == {
        "transaction_isolation": "repeatable read",
        "transaction_read_only": "on",
    }
    assert export_report["verification"]["ok"] is True
    assert export_report["verification"]["verified_before_publish"] is True
    assert not Path(f"{rollback_sqlite}-wal").exists()
    assert not Path(f"{rollback_sqlite}-shm").exists()
    assert not list(tmp_path.glob(".r010-export-*"))

    # 校验全部 5 张表高水位严格相等
    for tbl, hw in expected_hw.items():
        assert export_report["verification"]["sequence_checks"][tbl] == {
            "sqlite_high_water": hw,
            "pg_high_water": hw,
        }

    # 在任何新业务写入之前，先对全部 5 张整数主键表各插入 1 行，验证首个新 ID 严格等于 expected_hw + 1
    conn = sqlite3.connect(rollback_sqlite)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        assert sqlite_schema._is_compatible_v18(conn)

        new_ids = {
            "conversation_turns": int(
                conn.execute(
                    """
                    INSERT INTO conversation_turns (
                        conversation_id, request_id, seq, query, status, started_at, kind
                    ) VALUES ('conv-v15-1', 'req-after-rb', 6, '回退后继续', 'completed', ?, 'query')
                    """,
                    (now2,),
                ).lastrowid
            ),
            "mistake_record_revisions": int(
                conn.execute(
                    """
                    INSERT INTO mistake_record_revisions (
                        record_id, request_id, reason, snapshot_json, created_at
                    ) VALUES ('rec-v15-1', 'rev-after-rb', 'retutor', '{}', ?)
                    """,
                    (now2,),
                ).lastrowid
            ),
            "auth_rate_events": int(
                conn.execute(
                    "INSERT INTO auth_rate_events (bucket, key_digest, created_at) VALUES ('login', 'd-rb', 1733609999)"
                ).lastrowid
            ),
            "model_usage_events": int(
                conn.execute(
                    """
                    INSERT INTO model_usage_events (
                        owner_id, usage_date, created_at, kind, request_id, billing_source
                    ) VALUES ('u-after-1', '2026-12-08', ?, 'model_request', 'mu-rb', 'platform')
                    """,
                    (now2,),
                ).lastrowid
            ),
            "turn_trace_events": int(
                conn.execute(
                    """
                    INSERT INTO turn_trace_events (
                        trace_id, seq, event_type, name, status, created_at
                    ) VALUES ('tr-1', 3, 'stage', 'rb', 'ok', ?)
                    """,
                    (now2,),
                ).lastrowid
            ),
        }
        for tbl in INTEGER_PK_TABLES:
            assert new_ids[tbl] == expected_hw[tbl] + 1, (
                f"表 {tbl} 回退后新 ID 应为 {expected_hw[tbl] + 1}，实际为 {new_ids[tbl]}"
            )
        conn.commit()
    finally:
        conn.close()

    # 再用既有 AuthService 登录验证旧账号与切换后新账号（同时实测业务写入 auth_rate_events/login_sessions）
    auth = AuthService(rollback_sqlite, AuthSettings())
    u_old, _ = auth.login(username=seed["old_username"], password=seed["old_password"])
    assert u_old.id == "u-v15-1"
    u_new, _ = auth.login(username="student_after", password=new_password)
    assert u_new.id == "u-after-1"
    with pytest.raises(InvalidCredentialsError):
        auth.login(username="student_after", password="WrongPassword#99")


def test_pg_concurrent_quota_zero_oversell_and_lock_order(
    isolated_pg_dsn: tuple[str, str, str],
) -> None:
    case_dsn, _, _ = isolated_pg_dsn
    now = "2026-12-08T16:30:00+08:00"
    with DatabaseBackend(dsn=case_dsn, min_size=2, max_size=8, timeout=5.0) as backend:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
            for uid in ("u-1", "u-2", "u-3", "u-admin"):
                conn.execute(
                    """
                    INSERT INTO users (
                        id, username, username_normalized, password_hash, created_at, account_tier
                    ) VALUES (%s, %s, %s, 'fake-hash', %s, 'standard')
                    """,
                    (uid, uid, uid, now),
                )

        def _call_user(i: int) -> str:
            try:
                backend.acquire_model_request_tx(
                    owner_id="u-1",
                    day="2026-12-08",
                    created_at=now,
                    billing_source="platform",
                    user_limit=3,
                    site_limit=20,
                    personal_limit=5,
                    unlimited_owner_id="u-admin",
                    request_id=f"u1-{i}",
                )
                return "ok"
            except QuotaLimitExceeded as exc:
                return f"limit:{exc.scope}"

        with ThreadPoolExecutor(max_workers=12) as pool:
            res_user = list(pool.map(_call_user, range(12)))
        assert res_user.count("ok") == 3
        assert res_user.count("limit:user") == 9

        targets = [(f"u-{(i % 3) + 1}", i) for i in range(18)]

        def _call_site(item: tuple[str, int]) -> str:
            uid, idx = item
            try:
                backend.acquire_model_request_tx(
                    owner_id=uid,
                    day="2026-12-09",
                    created_at=now,
                    billing_source="platform",
                    user_limit=10,
                    site_limit=5,
                    personal_limit=5,
                    unlimited_owner_id="u-admin",
                    request_id=f"site-{idx}",
                )
                return "ok"
            except QuotaLimitExceeded as exc:
                return f"limit:{exc.scope}"

        with ThreadPoolExecutor(max_workers=12) as pool:
            res_site = list(pool.map(_call_site, targets))
        assert res_site.count("ok") == 5
        assert res_site.count("limit:site") == 13

        def _call_personal(i: int) -> str:
            try:
                backend.acquire_model_request_tx(
                    owner_id="u-1",
                    day="2026-12-09",
                    created_at=now,
                    billing_source="personal",
                    user_limit=10,
                    site_limit=5,
                    personal_limit=4,
                    unlimited_owner_id="u-admin",
                    request_id=f"per-{i}",
                )
                return "ok"
            except QuotaLimitExceeded as exc:
                return f"limit:{exc.scope}"

        with ThreadPoolExecutor(max_workers=10) as pool:
            res_personal = list(pool.map(_call_personal, range(10)))
        assert res_personal.count("ok") == 4
        assert res_personal.count("limit:personal") == 6

        admin_id = backend.acquire_model_request_tx(
            owner_id="u-admin",
            day="2026-12-09",
            created_at=now,
            billing_source="platform",
            user_limit=10,
            site_limit=5,
            personal_limit=4,
            unlimited_owner_id="u-admin",
            request_id="admin-1",
        )
        assert admin_id > 0


def test_pg_schema_contract_drift_and_negative_constraints(
    isolated_pg_dsn: tuple[str, str, str], tmp_path: Path
) -> None:
    case_dsn, _, _ = isolated_pg_dsn
    src_sqlite = tmp_path / "source_v15.sqlite3"
    mat_root = tmp_path / "materials"
    att_root = tmp_path / "attachments"
    _build_synthetic_v15_sqlite(src_sqlite, mat_root, att_root)

    migrate_tool.migrate_sqlite_to_pg(
        sqlite_path=src_sqlite,
        pg_dsn=case_dsn,
        work_dir=tmp_path / "work",
    )

    # 非空 PG 拒绝二次导入
    with pytest.raises(migrate_tool.MigrationError, match="非空"):
        migrate_tool.migrate_sqlite_to_pg(
            sqlite_path=src_sqlite,
            pg_dsn=case_dsn,
            work_dir=tmp_path / "work-dup",
        )

    with DatabaseBackend(dsn=case_dsn, min_size=1, max_size=2, timeout=5.0) as backend:
        # 约束映射与回滚
        with pytest.raises(DatabaseIntegrityError) as exc_uniq:
            with backend.transaction() as conn:
                conn.execute("UPDATE conversations SET title = 'rollback-me' WHERE id = 'conv-v15-1'")
                conn.execute(
                    "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
                    "VALUES ('u-v15-1', 'dup', 'dup', 'h', '2026-12-08')"
                )
        assert exc_uniq.value.kind == "unique"
        with backend.connection() as conn:
            assert (
                conn.execute("SELECT title FROM conversations WHERE id = 'conv-v15-1'").fetchone()["title"]
                == "高数极限复习"
            )

        with pytest.raises(DatabaseIntegrityError) as exc_fk:
            with backend.transaction() as conn:
                conn.execute(
                    "INSERT INTO login_sessions (id, user_id, token_sha256, created_at, expires_at) "
                    "VALUES ('bad-s', 'no-user', 'x', '2026-12-08', '2026-12-09')"
                )
        assert exc_fk.value.kind == "foreign_key"

        with pytest.raises(DatabaseIntegrityError) as exc_chk:
            with backend.transaction() as conn:
                conn.execute(
                    "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
                    "VALUES ('u-bad', 'bad', 'bad', 'h', '2026-12-08', 'invalid_tier')"
                )
        assert exc_chk.value.kind == "check"

        # 结构契约漂移负例 1：放宽 NOT NULL
        with backend.transaction() as conn:
            ok0, issues0 = is_compatible_pg_v18(conn)
            assert ok0 is True and issues0 == []
            conn.execute("ALTER TABLE users ALTER COLUMN username DROP NOT NULL")
            ok1, issues1 = is_compatible_pg_v18(conn)
            assert ok1 is False
            assert any("users.username 契约漂移" in s for s in issues1)
            conn.execute("ALTER TABLE users ALTER COLUMN username SET NOT NULL")

            # 结构契约漂移负例 2：篡改部分唯一索引定义（去掉 WHERE 谓词）
            conn.execute("DROP INDEX users_email")
            conn.execute("CREATE UNIQUE INDEX users_email ON users(email)")
            ok2, issues2 = is_compatible_pg_v18(conn)
            assert ok2 is False
            assert any("索引 users_email 部分谓词漂移" in s for s in issues2)


def test_cli_env_dsn_exclusive_output_and_sanitized_error(tmp_path: Path) -> None:
    secret_pw = "CliSecretPw#888"
    bad_dsn = f"postgresql://u:{quote_plus(secret_pw)}@127.0.0.1:1/no_db"
    env = os.environ.copy()
    env["R010_TEST_BAD_DSN"] = bad_dsn

    # 1. 连接失败仅输出脱敏消息，绝不打印密码或完整 psycopg 堆栈
    dummy_db = tmp_path / "dummy.sqlite3"
    dummy_db.write_bytes(b"")
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(__file__).resolve().parents[1] / "tools" / "r010_pg_migrate.py"),
            "verify",
            "--sqlite",
            str(dummy_db),
            "--pg-dsn-env",
            "R010_TEST_BAD_DSN",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode != 0
    assert secret_pw not in proc.stderr
    assert secret_pw not in proc.stdout
    assert "Traceback" not in proc.stderr

    # 2. --output 已存在时拒绝覆盖
    existing_report = tmp_path / "report.json"
    existing_report.write_text("KEEP_OLD_REPORT", encoding="utf-8")
    proc2 = subprocess.run(
        [
            sys.executable,
            "-B",
            str(Path(__file__).resolve().parents[1] / "tools" / "r010_pg_migrate.py"),
            "verify",
            "--sqlite",
            str(dummy_db),
            "--pg-dsn-env",
            "R010_TEST_BAD_DSN",
            "--output",
            str(existing_report),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc2.returncode != 0
    assert existing_report.read_text(encoding="utf-8") == "KEEP_OLD_REPORT"
    assert "已存在" in proc2.stderr
