"""R010 A2 学习库 PostgreSQL 正向迁移、逆向回退保全与一致性核验工具。

安全与隔离约定：
- 仅操作显式传入的路径与环境变量 DSN（`--pg-dsn-env`），绝不读取项目 `.env` 或默认生产库路径；
- `sqlite-to-pg` 通过只读 URI + SQLite backup API 获取一致工作副本，绝不修改或覆盖源 SQLite；
  源 v18 直接校验不触发启动恢复；v15–17 拒绝遗留活动任务并仅跑纯 schema 升级，杜绝无声修改；
- `sqlite-to-pg` 在单个 PG 写事务内通过咨询锁串行确认空库、建表导数、同步序列并完成全量核验，
  任何数据/结构/高水位/原件缺失异常均在提交前整事务回滚，不发布部分或未验数据；
- `pg-to-sqlite` 在同父目录独占随机暂存子目录内构建候选库，复用单次 `REPEATABLE READ READ ONLY`
  快照完成导数与全量核验，全部 5 张整数主键表均通过 `sqlite_sequence` 保全高水位，经 checkpoint
  切回 `DELETE` journal 后通过不可覆盖原子硬链接发布，失败不发布且仅清理自有暂存目录；
- `verify` 使用跨方言统一规范编码与 Python 端确定性排序（保留原精度浮点与类型，不依赖数据库
  collation），限制 `stored_name` 在指定根目录内解析且只报异常计数，绝不输出敏感字段。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.append(str(PROJECT_ROOT))

from app.config import sanitize_database_url
from app.conversations import schema as sqlite_schema
from app.db.backend import DatabaseBackend, DatabaseError, advisory_lock_key
from app.db.pg_schema import (
    ALLOWED_TABLES,
    AUTOINCREMENT_TABLES,
    INTEGER_PK_TABLES,
    PG_SCHEMA_VERSION,
    TABLE_ORDER,
    initialize_pg_schema,
    is_compatible_pg_v18,
)


class MigrationError(RuntimeError):
    """迁移、回退或核验失败（错误信息脱敏，不含凭据或私密字段）。"""


# 回退 SQLite 中将 2 张原本隐式 rowid 表升级为 AUTOINCREMENT 的精确定义
# （与 app/conversations/schema.py 中列、外键、CHECK 约束、索引完全一致，通过 _is_compatible_v18）
_ROLLBACK_AUTOINCREMENT_REBUILD: dict[str, tuple[str, tuple[str, ...]]] = {
    "auth_rate_events": (
        """
        CREATE TABLE auth_rate_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bucket TEXT NOT NULL,
            key_digest TEXT NOT NULL,
            created_at INTEGER NOT NULL
        )
        """,
        (
            "CREATE INDEX auth_rate_bucket ON auth_rate_events(bucket, key_digest, created_at)",
            "CREATE INDEX auth_rate_created ON auth_rate_events(created_at)",
        ),
    ),
    "model_usage_events": (
        """
        CREATE TABLE model_usage_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
            usage_date TEXT NOT NULL,
            created_at TEXT NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('model_request', 'image_upload', 'personal_key_verify')),
            conversation_id TEXT,
            request_id TEXT,
            billing_source TEXT NOT NULL DEFAULT 'platform'
                CHECK (billing_source IN ('platform', 'personal'))
        )
        """,
        (
            "CREATE INDEX model_usage_user_day ON model_usage_events(owner_id, usage_date, kind)",
            "CREATE INDEX model_usage_source_day ON model_usage_events(owner_id, billing_source, usage_date, kind)",
            "CREATE INDEX model_usage_site_day ON model_usage_events(usage_date, kind)",
        ),
    ),
}


# ---------------------------------------------------------------------------
# 通用校验：表白名单、只读 SQLite 备份、统一规范编码与安全文件路径
# ---------------------------------------------------------------------------


def _assert_allowed_table(table: str) -> str:
    from app.db.pg_schema import RUNTIME_AUXILIARY_TABLES

    if table not in ALLOWED_TABLES and table not in RUNTIME_AUXILIARY_TABLES:
        raise MigrationError(f"拒绝访问未登记表：{table}")
    return table


def _open_sqlite_readonly(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise MigrationError(f"源 SQLite 文件不存在：{path}")
    uri = f"{path.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def copy_sqlite_via_backup(source: Path, dest: Path) -> int:
    """只读打开源 SQLite，经官方 backup API 制作一致工作副本，返回源库 user_version。"""

    if dest.exists():
        raise MigrationError(f"目标工作副本已存在，拒绝覆盖：{dest}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = _open_sqlite_readonly(source)
    try:
        src_version = int(src.execute("PRAGMA user_version").fetchone()[0])
        dst = sqlite3.connect(dest, timeout=5.0)
        try:
            src.backup(dst)
            dst.commit()
        finally:
            dst.close()
        return src_version
    finally:
        src.close()


def _sqlite_table_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    _assert_allowed_table(table)
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    return tuple(str(r["name"]) for r in rows)


def _sqlite_pk_columns(conn: sqlite3.Connection, table: str) -> tuple[str, ...]:
    _assert_allowed_table(table)
    rows = conn.execute(f'PRAGMA table_info("{table}")').fetchall()
    ordered = sorted(
        ((int(r["pk"]), str(r["name"])) for r in rows if int(r["pk"]) > 0),
        key=lambda x: x[0],
    )
    return tuple(name for _, name in ordered)


def _sqlite_sequence_map(conn: sqlite3.Connection) -> dict[str, int]:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'sqlite_sequence'"
    ).fetchone()
    if exists is None:
        return {}
    rows = conn.execute("SELECT name, seq FROM sqlite_sequence").fetchall()
    return {str(r["name"]): int(r["seq"]) for r in rows if str(r["name"]) in ALLOWED_TABLES}


def _sqlite_has_autoincrement(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if row is None or not row["sql"]:
        return False
    return "AUTOINCREMENT" in str(row["sql"]).upper()


def _canonical_cell(val: Any) -> list[Any]:
    """跨 SQLite / PostgreSQL 统一规范单元格编码（保留精确类型与原始 IEEE-754 浮点精度）。"""

    if val is None:
        return ["null"]
    if isinstance(val, bool):
        return ["int", int(val)]
    if isinstance(val, int):
        return ["int", val]
    if isinstance(val, float):
        if math.isnan(val):
            return ["float", "NaN"]
        if math.isinf(val):
            return ["float", "+Inf" if val > 0 else "-Inf"]
        normalized = 0.0 if val == 0.0 else val
        return ["float", normalized.hex()]
    if isinstance(val, (bytes, bytearray, memoryview)):
        return ["bytes", bytes(val).hex()]
    return ["str", str(val)]


def _cell_sort_key(val: Any) -> tuple[int, Any]:
    """Python 端确定性排序键（完全不依赖 SQLite/PG 数据库 collation）。"""

    if val is None:
        return (0, 0)
    if isinstance(val, bool):
        return (1, int(val))
    if isinstance(val, int):
        return (1, val)
    if isinstance(val, float):
        if math.isnan(val):
            return (2, (1, 0.0))
        return (2, (0, 0.0 if val == 0.0 else val))
    if isinstance(val, (bytes, bytearray, memoryview)):
        return (3, bytes(val))
    return (4, str(val))


def _canonical_table_digest(
    cols: tuple[str, ...],
    pk_cols: tuple[str, ...],
    rows: list[tuple[Any, ...]],
) -> str:
    """在 Python 端按确定性键排序后计算整表规范 SHA-256 摘要。"""

    col_index = {c: i for i, c in enumerate(cols)}
    key_indices = tuple(col_index[c] for c in (pk_cols if pk_cols else cols))
    sorted_rows = sorted(
        rows,
        key=lambda r: tuple(_cell_sort_key(r[i]) for i in key_indices),
    )
    h = hashlib.sha256()
    for row in sorted_rows:
        payload = json.dumps(
            [_canonical_cell(v) for v in row],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        h.update(payload.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _resolve_safe_stored_file(root: Path, stored_name: str) -> Path | None:
    """将 stored_name 严格限制在指定根目录内，拒绝绝对路径、分隔符、..、越界或符号链接。"""

    if not stored_name or not isinstance(stored_name, str):
        return None
    if stored_name in {".", ".."}:
        return None
    if "/" in stored_name or "\\" in stored_name or "\x00" in stored_name:
        return None
    p = Path(stored_name)
    if p.is_absolute() or p.drive or len(p.parts) != 1:
        return None
    root_resolved = root.resolve()
    candidate = root_resolved / stored_name
    try:
        if candidate.is_symlink():
            return None
        resolved = candidate.resolve(strict=False)
        if resolved.parent != root_resolved:
            return None
    except OSError:
        return None
    return resolved


def _check_stored_files(
    *,
    material_names: list[str],
    attachment_names: list[str],
    materials_root: Path | None,
    attachments_root: Path | None,
) -> tuple[dict[str, dict[str, int]], list[str]]:
    """只读核对磁盘持久化文件引用（绝不越界、绝不泄露路径、仅报异常计数）。"""

    file_checks: dict[str, dict[str, int]] = {}
    issues: list[str] = []

    if materials_root is not None:
        invalid_cnt = 0
        missing_cnt = 0
        for name in material_names:
            target = _resolve_safe_stored_file(materials_root, name)
            if target is None:
                invalid_cnt += 1
            elif not target.is_file():
                missing_cnt += 1
        file_checks["materials"] = {
            "checked": len(material_names),
            "missing": missing_cnt,
            "invalid_paths": invalid_cnt,
        }
        if invalid_cnt:
            issues.append(f"个人资料存在非法/越界路径引用 {invalid_cnt} 条")
        if missing_cnt:
            issues.append(f"个人资料原件缺失 {missing_cnt} 份")

    if attachments_root is not None:
        invalid_cnt = 0
        missing_cnt = 0
        for name in attachment_names:
            target = _resolve_safe_stored_file(attachments_root, name)
            if target is None:
                invalid_cnt += 1
            elif not target.is_file():
                missing_cnt += 1
        file_checks["attachments"] = {
            "checked": len(attachment_names),
            "missing": missing_cnt,
            "invalid_paths": invalid_cnt,
        }
        if invalid_cnt:
            issues.append(f"会话附件存在非法/越界路径引用 {invalid_cnt} 条")
        if missing_cnt:
            issues.append(f"会话附件原件缺失 {missing_cnt} 份")

    return file_checks, issues


def _assert_pg_target_empty(conn: Any, *, schema: str = "public") -> None:
    """确认目标 PG schema 中无任何业务表/视图/物化视图/序列等冲突对象。"""

    row = conn.execute(
        """
        SELECT COUNT(*) AS n
        FROM pg_class c
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
        """,
        (schema,),
    ).fetchone()
    count = int(row["n"]) if row else 0
    if count > 0:
        raise MigrationError(
            f"目标 PostgreSQL {schema} schema 非空（已有 {count} 个冲突对象），拒绝导入。"
        )


def _pg_effective_high_water(conn: Any, table: str, *, schema: str = "public") -> int:
    _assert_allowed_table(table)
    seq_row = conn.execute(
        "SELECT pg_get_serial_sequence(%s, 'id') AS seq",
        (f"{schema}.{table}",),
    ).fetchone()
    if seq_row is None or not seq_row["seq"]:
        raise MigrationError(f"PostgreSQL 表 {table} 缺少 id 序列。")
    seq_name = str(seq_row["seq"])
    # 使用 psycopg sql.Identifier 安全读取序列状态（last_value, is_called）
    from psycopg import sql

    if "." in seq_name:
        s_schema, s_name = seq_name.split(".", 1)
        seq_ident = sql.SQL("{}.{}").format(
            sql.Identifier(s_schema.strip('"')),
            sql.Identifier(s_name.strip('"')),
        )
    else:
        seq_ident = sql.Identifier(seq_name.strip('"'))
    st = conn.execute(
        sql.SQL("SELECT last_value, is_called FROM {}").format(seq_ident)
    ).fetchone()
    if st is None:
        return 0
    return int(st["last_value"]) if bool(st["is_called"]) else 0


def _check_sqlite_active_tasks(conn: sqlite3.Connection) -> list[str]:
    """检查源 SQLite 是否存在未收尾的在线活动任务。"""

    active_reasons: list[str] = []
    running_turns = int(
        conn.execute(
            "SELECT COUNT(*) FROM conversation_turns WHERE status = 'running'"
        ).fetchone()[0]
    )
    if running_turns > 0:
        active_reasons.append(f"conversation_turns 仍有 {running_turns} 条 running 轮次")

    active_leases = int(conn.execute("SELECT COUNT(*) FROM user_active_turns").fetchone()[0])
    if active_leases > 0:
        active_reasons.append(f"user_active_turns 仍有 {active_leases} 条活动占用")

    gen_guides = int(
        conn.execute(
            "SELECT COUNT(*) FROM material_review_guides WHERE status = 'generating'"
        ).fetchone()[0]
    )
    if gen_guides > 0:
        active_reasons.append(f"material_review_guides 仍有 {gen_guides} 条生成中任务")

    gen_artifacts = int(
        conn.execute(
            "SELECT COUNT(*) FROM material_artifacts WHERE status = 'generating'"
        ).fetchone()[0]
    )
    if gen_artifacts > 0:
        active_reasons.append(f"material_artifacts 仍有 {gen_artifacts} 条生成中成果")

    return active_reasons


def _upgrade_work_copy_without_recovery(work_copy: Path) -> int:
    """在工作副本上仅执行受控 schema 校验/升级（v15–17→v18），绝不调用 _recover_running。"""

    conn = sqlite3.connect(work_copy, timeout=5.0, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        if ver == PG_SCHEMA_VERSION:
            if not sqlite_schema._is_compatible_v18(conn):
                raise MigrationError("源 SQLite v18 结构未通过兼容性校验。")
            return ver
        if ver not in (15, 16, 17):
            raise MigrationError(
                f"源 SQLite 版本 v{ver} 不在受控迁移范围（仅支持 v15–v18）。"
            )

        compat_map = {
            15: sqlite_schema._is_compatible_v15,
            16: sqlite_schema._is_compatible_v16,
            17: sqlite_schema._is_compatible_v17,
        }
        if not compat_map[ver](conn):
            raise MigrationError(f"源 SQLite v{ver} 结构未通过兼容性校验。")

        active = _check_sqlite_active_tasks(conn)
        if active:
            raise MigrationError(
                "检测到源库存在遗留活动任务，请先停止在线写入并收尾后再迁移："
                + "；".join(active)
            )

        if ver == 15:
            sqlite_schema._migrate_v15_to_v16(conn)
            ver = 16
        if ver == 16:
            sqlite_schema._migrate_v16_to_v17(conn)
            ver = 17
        if ver == 17:
            sqlite_schema._migrate_v17_to_v18(conn)
            ver = 18

        if int(conn.execute("PRAGMA user_version").fetchone()[0]) != PG_SCHEMA_VERSION:
            raise MigrationError("工作副本升级后版本号不是 v18。")
        if not sqlite_schema._is_compatible_v18(conn):
            raise MigrationError("工作副本升级后未通过 SQLite v18 结构校验。")
        return ver
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. 正向迁移：SQLite v15..v18 -> 空 PostgreSQL v18（同事务核验，失败零提交）
# ---------------------------------------------------------------------------


def migrate_sqlite_to_pg(
    *,
    sqlite_path: Path,
    pg_dsn: str,
    work_dir: Path,
    materials_root: Path | None = None,
    attachments_root: Path | None = None,
    allow_active_jobs: bool = False,
) -> dict[str, Any]:
    """只读备份源 SQLite → 受控升级至 v18 → 单事务建表导数（含可选 material_jobs）并在提交前完成全量核验。"""

    from psycopg import sql

    work_dir.mkdir(parents=True, exist_ok=True)
    run_dir = Path(tempfile.mkdtemp(prefix="sqlite-to-pg-", dir=work_dir))
    work_copy = run_dir / "working_v18.sqlite3"

    source_version = copy_sqlite_via_backup(sqlite_path, work_copy)
    if source_version < 15 or source_version > PG_SCHEMA_VERSION:
        raise MigrationError(
            f"源 SQLite 版本 v{source_version} 不在支持范围内（仅支持 v15–v18）。"
        )

    upgraded_version = _upgrade_work_copy_without_recovery(work_copy)

    # 读取工作副本 46 表数据、统一规范摘要、期望高水位及磁盘引用
    sconn = _open_sqlite_readonly(work_copy)
    try:
        fk_issues = sconn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_issues:
            raise MigrationError(f"源库升级副本存在外键违规（{len(fk_issues)} 条），中止导入。")

        seq_map = _sqlite_sequence_map(sconn)
        table_payloads: dict[str, tuple[tuple[str, ...], tuple[str, ...], list[tuple[Any, ...]]]] = {}
        expected_digests: dict[str, str] = {}
        expected_high_waters: dict[str, int] = {}

        for table in TABLE_ORDER:
            cols = _sqlite_table_columns(sconn, table)
            pks = _sqlite_pk_columns(sconn, table)
            col_sql = ", ".join(f'"{c}"' for c in cols)
            rows = [tuple(r) for r in sconn.execute(f'SELECT {col_sql} FROM "{table}"').fetchall()]
            table_payloads[table] = (cols, pks, rows)
            expected_digests[table] = _canonical_table_digest(cols, pks, rows)
            if table in INTEGER_PK_TABLES:
                max_row_id = max((int(r[0]) for r in rows), default=0)
                has_auto = _sqlite_has_autoincrement(sconn, table) or (table in AUTOINCREMENT_TABLES)
                seq_val = seq_map.get(table, 0) if has_auto else 0
                expected_high_waters[table] = max(max_row_id, seq_val)

        has_material_jobs = False
        active_material_jobs = 0
        material_jobs_payload: tuple[tuple[str, ...], tuple[str, ...], list[tuple[Any, ...]]] | None = None
        material_jobs_digest: str | None = None
        mj_exists = sconn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'material_jobs'"
        ).fetchone()
        if mj_exists is not None:
            has_material_jobs = True
            active_material_jobs = int(
                sconn.execute(
                    "SELECT COUNT(*) FROM material_jobs WHERE status IN ('queued', 'running')"
                ).fetchone()[0]
            )
            if active_material_jobs > 0 and not allow_active_jobs:
                raise MigrationError(
                    f"源 SQLite 存在 {active_material_jobs} 条未收尾的资料队列任务（queued/running），"
                    "已阻止正向迁移；请待任务结束或取消后再迁移，或离线停机后显式传 --allow-active-jobs。"
                )
            mj_cols = _sqlite_table_columns(sconn, "material_jobs")
            mj_pks = _sqlite_pk_columns(sconn, "material_jobs")
            mj_col_sql = ", ".join(f'"{c}"' for c in mj_cols)
            mj_rows = [
                tuple(r)
                for r in sconn.execute(f'SELECT {mj_col_sql} FROM "material_jobs"').fetchall()
            ]
            material_jobs_payload = (mj_cols, mj_pks, mj_rows)
            material_jobs_digest = _canonical_table_digest(mj_cols, mj_pks, mj_rows)

        mat_names = [
            str(r[0])
            for r in sconn.execute(
                "SELECT stored_name FROM personal_materials WHERE status = 'active'"
            ).fetchall()
        ]
        att_names = [
            str(r[0])
            for r in sconn.execute("SELECT stored_name FROM attachments").fetchall()
        ]
    finally:
        sconn.close()

    # 同一 PG 写事务内：串行加锁 -> 验空 -> 建表导数 -> 同步序列 -> 事务内全量核验 -> 提交
    # 任何核验失败或原件缺失均抛出 MigrationError，整事务自动回滚，目标 PG 零残留
    imported_counts: dict[str, int] = {}
    verify_report: dict[str, Any] = {}
    migrate_lock_key = advisory_lock_key("r010:migrate:sqlite_to_pg", "public")

    with DatabaseBackend(dsn=pg_dsn, min_size=1, max_size=4, timeout=10.0) as backend:
        with backend.transaction() as pconn:
            pconn.execute("SELECT pg_advisory_xact_lock(%s)", (migrate_lock_key,))
            _assert_pg_target_empty(pconn)
            initialize_pg_schema(pconn)

            for table in TABLE_ORDER:
                cols, _pks, rows = table_payloads[table]
                imported_counts[table] = len(rows)
                if not rows:
                    continue
                insert_stmt = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                    sql.SQL(", ").join(sql.Placeholder() for _ in cols),
                )
                with pconn.cursor() as cur:
                    cur.executemany(insert_stmt, rows)

            if has_material_jobs and material_jobs_payload is not None:
                from app.materials.job_queue import (
                    _MATERIAL_JOBS_DDL_PG,
                    _MATERIAL_JOBS_INDEXES,
                )

                pconn.execute(_MATERIAL_JOBS_DDL_PG)
                for idx_sql in _MATERIAL_JOBS_INDEXES:
                    pconn.execute(idx_sql)
                mj_cols, _mj_pks, mj_rows = material_jobs_payload
                if mj_rows:
                    mj_insert = sql.SQL("INSERT INTO material_jobs ({}) VALUES ({})").format(
                        sql.SQL(", ").join(sql.Identifier(c) for c in mj_cols),
                        sql.SQL(", ").join(sql.Placeholder() for _ in mj_cols),
                    )
                    with pconn.cursor() as cur:
                        cur.executemany(mj_insert, mj_rows)

            # 在新 schema 事务内同步 5 张整数主键表序列高水位
            for table in INTEGER_PK_TABLES:
                hw = expected_high_waters[table]
                seq_row = pconn.execute(
                    "SELECT pg_get_serial_sequence(%s, 'id') AS seq",
                    (f"public.{table}",),
                ).fetchone()
                if seq_row is None or not seq_row["seq"]:
                    raise MigrationError(f"目标 PG 表 {table} 缺少序列。")
                seq_name = str(seq_row["seq"])
                if hw > 0:
                    pconn.execute("SELECT setval(%s, %s, true)", (seq_name, hw))
                else:
                    pconn.execute("SELECT setval(%s, 1, false)", (seq_name,))

            # 事务提交前在同一个 PG 写事务内执行全量核验
            issues: list[str] = []
            pg_ok, pg_issues = is_compatible_pg_v18(pconn)
            if not pg_ok:
                issues.extend(pg_issues)

            table_stats: dict[str, dict[str, Any]] = {}
            for table in TABLE_ORDER:
                cols, pks, s_rows = table_payloads[table]
                p_query = sql.SQL("SELECT {} FROM {}").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                    sql.Identifier(table),
                )
                p_rows = [tuple(r[c] for c in cols) for r in pconn.execute(p_query).fetchall()]
                p_digest = _canonical_table_digest(cols, pks, p_rows)
                matched = len(s_rows) == len(p_rows) and expected_digests[table] == p_digest
                table_stats[table] = {
                    "sqlite_rows": len(s_rows),
                    "pg_rows": len(p_rows),
                    "digest_match": matched,
                }
                if not matched:
                    issues.append(
                        f"事务内核验表 {table} 不一致：sqlite={len(s_rows)} 行，pg={len(p_rows)} 行"
                    )

            if has_material_jobs and material_jobs_payload is not None:
                mj_cols, mj_pks, mj_s_rows = material_jobs_payload
                p_mj_query = sql.SQL("SELECT {} FROM material_jobs").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in mj_cols)
                )
                mj_p_rows = [
                    tuple(r[c] for c in mj_cols) for r in pconn.execute(p_mj_query).fetchall()
                ]
                mj_p_digest = _canonical_table_digest(mj_cols, mj_pks, mj_p_rows)
                mj_matched = (
                    len(mj_s_rows) == len(mj_p_rows) and material_jobs_digest == mj_p_digest
                )
                table_stats["material_jobs"] = {
                    "sqlite_rows": len(mj_s_rows),
                    "pg_rows": len(mj_p_rows),
                    "active_jobs": active_material_jobs,
                    "digest_match": mj_matched,
                }
                if not mj_matched:
                    issues.append(
                        f"事务内核验表 material_jobs 不一致：sqlite={len(mj_s_rows)} 行，pg={len(mj_p_rows)} 行"
                    )

            sequence_checks: dict[str, dict[str, int]] = {}
            for table in INTEGER_PK_TABLES:
                pg_hw = _pg_effective_high_water(pconn, table)
                exp_hw = expected_high_waters[table]
                sequence_checks[table] = {
                    "expected_high_water": exp_hw,
                    "pg_high_water": pg_hw,
                }
                if pg_hw != exp_hw:
                    issues.append(
                        f"表 {table} PG 序列高水位 ({pg_hw}) 与期望 ({exp_hw}) 不一致"
                    )

            file_checks, file_issues = _check_stored_files(
                material_names=mat_names,
                attachment_names=att_names,
                materials_root=materials_root,
                attachments_root=attachments_root,
            )
            issues.extend(file_issues)

            verify_report = {
                "ok": len(issues) == 0,
                "verified_in_transaction": True,
                "tables_checked": len(table_stats),
                "total_rows": sum(v["sqlite_rows"] for v in table_stats.values()),
                "sequence_checks": sequence_checks,
                "file_checks": file_checks,
                "issues": issues,
            }
            if issues:
                raise MigrationError("事务内核验未通过，已完整回滚：" + "；".join(issues))

    report: dict[str, Any] = {
        "action": "sqlite-to-pg",
        "source_sqlite": str(sqlite_path),
        "source_version": source_version,
        "upgraded_version": upgraded_version,
        "working_copy": str(work_copy),
        "target_pg": sanitize_database_url(pg_dsn),
        "tables_migrated": len(TABLE_ORDER),
        "total_rows": sum(imported_counts.values()),
        "high_waters": expected_high_waters,
        "verification": verify_report,
    }
    if has_material_jobs and material_jobs_payload is not None:
        report["material_jobs_migrated"] = True
        report["material_jobs_rows"] = len(material_jobs_payload[2])
        report["active_material_jobs"] = active_material_jobs
        if active_material_jobs > 0 and allow_active_jobs:
            report["active_jobs_takeover_note"] = (
                "已允许离线迁移未收尾队列任务：须确认旧 SQLite worker 已停机，"
                "目标 PostgreSQL 上的 running 任务将在 lease_expires_at 过期后由新 worker 接管。"
            )
    return report


# ---------------------------------------------------------------------------
# 2. 逆向回退保全：PostgreSQL v18 RR/RO 快照 -> 独占暂存核验 -> 不可覆盖原子发布
# ---------------------------------------------------------------------------


def _create_empty_v18_sqlite_for_rollback(path: Path) -> None:
    """创建全新空 SQLite v18（不跑 _recover_running），并为全部 5 张整数主键表启用 AUTOINCREMENT。"""

    conn = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        sqlite_schema._create_v14(conn)
        sqlite_schema._migrate_v14_to_v15(conn)
        sqlite_schema._migrate_v15_to_v16(conn)
        sqlite_schema._migrate_v16_to_v17(conn)
        sqlite_schema._migrate_v17_to_v18(conn)

        # 在空表阶段为 auth_rate_events 和 model_usage_events 启用 AUTOINCREMENT，
        # 保留完全相同的列、外键、CHECK 约束与索引，无额外业务表
        conn.execute("BEGIN IMMEDIATE")
        for tbl, (create_sql, idx_sqls) in _ROLLBACK_AUTOINCREMENT_REBUILD.items():
            conn.execute(f'DROP TABLE "{tbl}"')
            conn.execute(create_sql)
            for idx_sql in idx_sqls:
                conn.execute(idx_sql)
        conn.commit()

        if int(conn.execute("PRAGMA user_version").fetchone()[0]) != PG_SCHEMA_VERSION:
            raise MigrationError("候选回退 SQLite 版本号非 v18。")
        if not sqlite_schema._is_compatible_v18(conn):
            raise MigrationError("候选回退 SQLite 启用 5 表 AUTOINCREMENT 后未通过 v18 兼容性校验。")
    finally:
        conn.close()


def _atomic_publish_no_overwrite(candidate: Path, dest: Path) -> None:
    """同文件系统硬链接原子发布：目标已存在时必然抛 FileExistsError，绝不覆盖。"""

    try:
        os.link(candidate, dest)
    except FileExistsError as exc:
        raise MigrationError(
            f"输出 SQLite 文件已存在（并发竞争或已有目标），已保留原文件且未覆盖：{dest}"
        ) from exc
    except OSError as exc:
        raise MigrationError(
            f"原子发布失败（不支持跨文件系统或权限不足，未执行覆盖回退）：{type(exc).__name__}"
        ) from exc


def export_pg_to_sqlite(
    *,
    pg_dsn: str,
    sqlite_out: Path,
    materials_root: Path | None = None,
    attachments_root: Path | None = None,
    allow_active_jobs: bool = False,
    _before_publish_hook: Any | None = None,
) -> dict[str, Any]:
    """在单次 PG REPEATABLE READ READ ONLY 快照下导出 46 表、可选运行态资料队列与 5 表高水位，核验通过后原子发布。

    若源 PostgreSQL 存在 ``material_jobs`` 表：
    - 只要存在未收尾的活跃任务（``queued`` / ``running``）且未显式开启 ``allow_active_jobs``，
      拒绝执行回退导出，防止静默丢弃进行中的后台任务；
    - 获准导出时，将 ``material_jobs`` 完整导出到候选 SQLite 并纳入发布前逐行核验。
    """

    from psycopg import sql
    from app.materials.job_queue import (
    _MATERIAL_JOBS_DDL_PG,
    _MATERIAL_JOBS_DDL_SQLITE,
    _MATERIAL_JOBS_INDEXES,
)

    if sqlite_out.exists():
        raise MigrationError(f"输出 SQLite 文件已存在，拒绝覆盖：{sqlite_out}")
    sqlite_out.parent.mkdir(parents=True, exist_ok=True)

    exported_payloads: dict[str, tuple[tuple[str, ...], list[tuple[Any, ...]]]] = {}
    pg_high_waters: dict[str, int] = {}
    snapshot_meta: dict[str, str] = {}
    has_material_jobs = False
    material_jobs_payload: tuple[tuple[str, ...], list[tuple[Any, ...]]] | None = None
    active_material_jobs = 0

    # 1. 在单次 REPEATABLE READ READ ONLY 快照内读取 46 表（含可选 material_jobs）与 5 表高水位
    with DatabaseBackend(dsn=pg_dsn, min_size=1, max_size=4, timeout=10.0) as backend:
        with backend.connection() as pconn:
            pconn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            try:
                iso = str(pconn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]).lower()
                ro = str(pconn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"]).lower()
                snapshot_meta = {"transaction_isolation": iso, "transaction_read_only": ro}
                if iso != "repeatable read" or ro != "on":
                    raise MigrationError(
                        f"逆向导出快照属性异常：isolation={iso}, read_only={ro}"
                    )

                ok, issues = is_compatible_pg_v18(pconn)
                if not ok:
                    raise MigrationError(f"源 PostgreSQL 未通过 v18 结构校验：{issues}")

                mj_exists = pconn.execute(
                    """
                    SELECT 1 FROM information_schema.tables
                    WHERE table_schema = 'public' AND table_name = 'material_jobs'
                    """
                ).fetchone()
                if mj_exists is not None:
                    has_material_jobs = True
                    active_row = pconn.execute(
                        "SELECT COUNT(*) AS cnt FROM material_jobs WHERE status IN ('queued', 'running')"
                    ).fetchone()
                    active_material_jobs = int(active_row["cnt"]) if active_row is not None else 0
                    if active_material_jobs > 0 and not allow_active_jobs:
                        raise MigrationError(
                            f"源 PostgreSQL 存在 {active_material_jobs} 条未收尾的资料队列任务（queued/running），"
                            "已阻止回退导出；请待任务结束或取消后再回退，或显式传 --allow-active-jobs。"
                        )
                    mj_col_rows = pconn.execute(
                        """
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = 'material_jobs'
                        ORDER BY ordinal_position
                        """
                    ).fetchall()
                    mj_cols = tuple(str(r["column_name"]) for r in mj_col_rows)
                    mj_query = sql.SQL("SELECT {} FROM material_jobs").format(
                        sql.SQL(", ").join(sql.Identifier(c) for c in mj_cols)
                    )
                    mj_rows = [tuple(r[c] for c in mj_cols) for r in pconn.execute(mj_query).fetchall()]
                    material_jobs_payload = (mj_cols, mj_rows)

                for table in TABLE_ORDER:
                    col_rows = pconn.execute(
                        """
                        SELECT column_name
                        FROM information_schema.columns
                        WHERE table_schema = 'public' AND table_name = %s
                        ORDER BY ordinal_position
                        """,
                        (table,),
                    ).fetchall()
                    cols = tuple(str(r["column_name"]) for r in col_rows)
                    query = sql.SQL("SELECT {} FROM {}").format(
                        sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                        sql.Identifier(table),
                    )
                    rows = [tuple(r[c] for c in cols) for r in pconn.execute(query).fetchall()]
                    exported_payloads[table] = (cols, rows)

                for table in INTEGER_PK_TABLES:
                    pg_high_waters[table] = _pg_effective_high_water(pconn, table)
            finally:
                pconn.rollback()

    # 2. 在同父目录的独占随机暂存子目录内构建、核验并发布候选 SQLite
    staging_dir = Path(tempfile.mkdtemp(prefix=".r010-export-", dir=sqlite_out.parent))
    candidate_sqlite = staging_dir / "candidate_v18.sqlite3"
    try:
        _create_empty_v18_sqlite_for_rollback(candidate_sqlite)

        sconn = sqlite3.connect(candidate_sqlite, timeout=5.0, isolation_level=None)
        try:
            sconn.row_factory = sqlite3.Row
            sconn.execute("PRAGMA foreign_keys = ON")
            sconn.execute("BEGIN IMMEDIATE")

            for table in TABLE_ORDER:
                pg_cols, rows = exported_payloads[table]
                if not rows:
                    continue
                col_sql = ", ".join(f'"{c}"' for c in pg_cols)
                placeholders = ", ".join("?" for _ in pg_cols)
                sconn.executemany(
                    f'INSERT INTO "{table}" ({col_sql}) VALUES ({placeholders})',
                    rows,
                )

            if has_material_jobs and material_jobs_payload is not None:
                sconn.execute(_MATERIAL_JOBS_DDL_SQLITE)
                for idx_sql in _MATERIAL_JOBS_INDEXES:
                    sconn.execute(idx_sql)
                mj_cols, mj_rows = material_jobs_payload
                if mj_rows:
                    col_sql = ", ".join(f'"{c}"' for c in mj_cols)
                    placeholders = ", ".join("?" for _ in mj_cols)
                    sconn.executemany(
                        f'INSERT INTO "material_jobs" ({col_sql}) VALUES ({placeholders})',
                        mj_rows,
                    )

            # 同步全部 5 张整数主键表的 sqlite_sequence 高水位（兼容删尾空洞）
            for table in INTEGER_PK_TABLES:
                hw = pg_high_waters[table]
                if hw > 0:
                    existing = sconn.execute(
                        "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
                    ).fetchone()
                    if existing is None:
                        sconn.execute(
                            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
                            (table, hw),
                        )
                    elif int(existing["seq"]) != hw:
                        sconn.execute(
                            "UPDATE sqlite_sequence SET seq = ? WHERE name = ?",
                            (hw, table),
                        )
            sconn.commit()

            # 发布前在候选 SQLite 上与已捕获的同一 PG 快照做全量核验（无需二次 PG 查询）
            issues: list[str] = []
            if not sqlite_schema._is_compatible_v18(sconn):
                issues.append("候选 SQLite 未通过 v18 兼容校验")
            fk_rows = sconn.execute("PRAGMA foreign_key_check").fetchall()
            if fk_rows:
                issues.append(f"候选 SQLite 存在外键违规（{len(fk_rows)} 条）")

            table_stats: dict[str, dict[str, Any]] = {}
            for table in TABLE_ORDER:
                pg_cols, pg_rows = exported_payloads[table]
                pks = _sqlite_pk_columns(sconn, table)
                s_col_sql = ", ".join(f'"{c}"' for c in pg_cols)
                s_rows = [
                    tuple(r)
                    for r in sconn.execute(f'SELECT {s_col_sql} FROM "{table}"').fetchall()
                ]
                pg_digest = _canonical_table_digest(pg_cols, pks, pg_rows)
                s_digest = _canonical_table_digest(pg_cols, pks, s_rows)
                matched = len(s_rows) == len(pg_rows) and s_digest == pg_digest
                table_stats[table] = {
                    "sqlite_rows": len(s_rows),
                    "pg_rows": len(pg_rows),
                    "digest_match": matched,
                }
                if not matched:
                    issues.append(
                        f"候选 SQLite 表 {table} 与 PG 快照不一致：sqlite={len(s_rows)}，pg={len(pg_rows)}"
                    )

            if has_material_jobs and material_jobs_payload is not None:
                mj_cols, mj_pg_rows = material_jobs_payload
                mj_pks = _sqlite_pk_columns(sconn, "material_jobs")
                mj_col_sql = ", ".join(f'"{c}"' for c in mj_cols)
                mj_s_rows = [
                    tuple(r)
                    for r in sconn.execute(f'SELECT {mj_col_sql} FROM "material_jobs"').fetchall()
                ]
                mj_matched = (
                    len(mj_s_rows) == len(mj_pg_rows)
                    and _canonical_table_digest(mj_cols, mj_pks, mj_s_rows)
                    == _canonical_table_digest(mj_cols, mj_pks, mj_pg_rows)
                )
                table_stats["material_jobs"] = {
                    "sqlite_rows": len(mj_s_rows),
                    "pg_rows": len(mj_pg_rows),
                    "active_jobs": active_material_jobs,
                    "digest_match": mj_matched,
                }
                if not mj_matched:
                    issues.append(
                        f"候选 SQLite 表 material_jobs 与 PG 快照不一致：sqlite={len(mj_s_rows)}，pg={len(mj_pg_rows)}"
                    )

            seq_map = _sqlite_sequence_map(sconn)
            sequence_checks: dict[str, dict[str, int]] = {}
            for table in INTEGER_PK_TABLES:
                s_max = int(
                    sconn.execute(f'SELECT COALESCE(MAX(id), 0) FROM "{table}"').fetchone()[0]
                )
                s_hw = max(s_max, seq_map.get(table, 0))
                pg_hw = pg_high_waters[table]
                sequence_checks[table] = {
                    "sqlite_high_water": s_hw,
                    "pg_high_water": pg_hw,
                }
                if s_hw != pg_hw:
                    issues.append(
                        f"候选 SQLite 表 {table} 高水位 ({s_hw}) 与 PG 快照 ({pg_hw}) 不一致"
                    )

            mat_names = [
                str(r[0])
                for r in sconn.execute(
                    "SELECT stored_name FROM personal_materials WHERE status = 'active'"
                ).fetchall()
            ]
            att_names = [
                str(r[0])
                for r in sconn.execute("SELECT stored_name FROM attachments").fetchall()
            ]
            file_checks, file_issues = _check_stored_files(
                material_names=mat_names,
                attachment_names=att_names,
                materials_root=materials_root,
                attachments_root=attachments_root,
            )
            issues.extend(file_issues)

            verify_report = {
                "ok": len(issues) == 0,
                "verified_before_publish": True,
                "snapshot": snapshot_meta,
                "tables_checked": len(table_stats),
                "total_rows": sum(v["sqlite_rows"] for v in table_stats.values()),
                "sequence_checks": sequence_checks,
                "file_checks": file_checks,
                "issues": issues,
            }
            if issues:
                raise MigrationError("逆向导出发布前核验未通过：" + "；".join(issues))

            # 可靠落盘：先 checkpoint 再切回 DELETE journal，确保单文件无残留 WAL
            sconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            sconn.execute("PRAGMA journal_mode = DELETE")
        finally:
            sconn.close()

        # 仅供测试注入发布竞态场景的钩子
        if _before_publish_hook is not None:
            _before_publish_hook(sqlite_out)

        _atomic_publish_no_overwrite(candidate_sqlite, sqlite_out)
    finally:
        # 无论成功或失败，仅清理本进程创建的独占暂存子目录
        shutil.rmtree(staging_dir, ignore_errors=True)

    return {
        "action": "pg-to-sqlite",
        "source_pg": sanitize_database_url(pg_dsn),
        "sqlite_out": str(sqlite_out),
        "snapshot": snapshot_meta,
        "tables_exported": len(TABLE_ORDER),
        "total_rows": sum(len(rows) for _, rows in exported_payloads.values()),
        "pg_high_waters": pg_high_waters,
        "verification": verify_report,
    }


# ---------------------------------------------------------------------------
# 3. 独立双向一致性核验（46 表深度结构契约、统一规范摘要、5 表高水位与文件引用）
# ---------------------------------------------------------------------------


def verify_sqlite_and_pg(
    *,
    sqlite_path: Path,
    pg_dsn: str,
    materials_root: Path | None = None,
    attachments_root: Path | None = None,
) -> dict[str, Any]:
    """独立核对 SQLite v18 与 PostgreSQL v18 全表一致，并只读校验磁盘文件关联。"""

    from psycopg import sql

    issues: list[str] = []
    table_stats: dict[str, dict[str, Any]] = {}
    sequence_checks: dict[str, dict[str, int]] = {}
    snapshot_meta: dict[str, str] = {}

    sconn = _open_sqlite_readonly(sqlite_path)
    try:
        s_ver = int(sconn.execute("PRAGMA user_version").fetchone()[0])
        if s_ver != PG_SCHEMA_VERSION or not sqlite_schema._is_compatible_v18(sconn):
            issues.append(f"SQLite 未通过 v18 校验（user_version={s_ver}）")
        fk_rows = sconn.execute("PRAGMA foreign_key_check").fetchall()
        if fk_rows:
            issues.append(f"SQLite 外键检查失败（{len(fk_rows)} 条）")
        sqlite_seq = _sqlite_sequence_map(sconn)

        with DatabaseBackend(dsn=pg_dsn, min_size=1, max_size=2, timeout=10.0) as backend:
            with backend.connection() as pconn:
                pconn.execute("BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                try:
                    iso = str(
                        pconn.execute("SHOW transaction_isolation").fetchone()["transaction_isolation"]
                    ).lower()
                    ro = str(
                        pconn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"]
                    ).lower()
                    snapshot_meta = {"transaction_isolation": iso, "transaction_read_only": ro}

                    pg_ok, pg_issues = is_compatible_pg_v18(pconn)
                    if not pg_ok:
                        issues.extend(pg_issues)

                    for table in TABLE_ORDER:
                        cols = _sqlite_table_columns(sconn, table)
                        pks = _sqlite_pk_columns(sconn, table)

                        s_col_sql = ", ".join(f'"{c}"' for c in cols)
                        s_rows = [
                            tuple(r)
                            for r in sconn.execute(f'SELECT {s_col_sql} FROM "{table}"').fetchall()
                        ]
                        p_query = sql.SQL("SELECT {} FROM {}").format(
                            sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                            sql.Identifier(table),
                        )
                        p_rows = [
                            tuple(r[c] for c in cols)
                            for r in pconn.execute(p_query).fetchall()
                        ]

                        s_digest = _canonical_table_digest(cols, pks, s_rows)
                        p_digest = _canonical_table_digest(cols, pks, p_rows)
                        matched = len(s_rows) == len(p_rows) and s_digest == p_digest
                        table_stats[table] = {
                            "sqlite_rows": len(s_rows),
                            "pg_rows": len(p_rows),
                            "digest_match": matched,
                        }
                        if not matched:
                            issues.append(
                                f"表 {table} 不一致：sqlite={len(s_rows)} 行，pg={len(p_rows)} 行"
                            )

                    # 同步核验可选运行态表 material_jobs（杜绝回退遗漏或双边漂移）
                    pg_has_mj = (
                        pconn.execute(
                            """
                            SELECT 1 FROM information_schema.tables
                            WHERE table_schema = 'public' AND table_name = 'material_jobs'
                            """
                        ).fetchone()
                        is not None
                    )
                    sqlite_has_mj = (
                        sconn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'material_jobs'"
                        ).fetchone()
                        is not None
                    )
                    if pg_has_mj or sqlite_has_mj:
                        if pg_has_mj != sqlite_has_mj:
                            pg_mj_cnt = (
                                int(pconn.execute("SELECT COUNT(*) AS cnt FROM material_jobs").fetchone()["cnt"])
                                if pg_has_mj
                                else 0
                            )
                            s_mj_cnt = (
                                int(sconn.execute('SELECT COUNT(*) FROM "material_jobs"').fetchone()[0])
                                if sqlite_has_mj
                                else 0
                            )
                            table_stats["material_jobs"] = {
                                "sqlite_rows": s_mj_cnt,
                                "pg_rows": pg_mj_cnt,
                                "digest_match": False,
                            }
                            if pg_mj_cnt > 0 or s_mj_cnt > 0:
                                issues.append(
                                    f"表 material_jobs 仅单侧存在且含数据：sqlite={s_mj_cnt} 行，pg={pg_mj_cnt} 行"
                                )
                        else:
                            mj_cols = _sqlite_table_columns(sconn, "material_jobs")
                            mj_pks = _sqlite_pk_columns(sconn, "material_jobs")
                            s_col_sql = ", ".join(f'"{c}"' for c in mj_cols)
                            s_mj_rows = [
                                tuple(r)
                                for r in sconn.execute(f'SELECT {s_col_sql} FROM "material_jobs"').fetchall()
                            ]
                            p_mj_query = sql.SQL("SELECT {} FROM material_jobs").format(
                                sql.SQL(", ").join(sql.Identifier(c) for c in mj_cols)
                            )
                            p_mj_rows = [
                                tuple(r[c] for c in mj_cols)
                                for r in pconn.execute(p_mj_query).fetchall()
                            ]
                            mj_matched = (
                                len(s_mj_rows) == len(p_mj_rows)
                                and _canonical_table_digest(mj_cols, mj_pks, s_mj_rows)
                                == _canonical_table_digest(mj_cols, mj_pks, p_mj_rows)
                            )
                            table_stats["material_jobs"] = {
                                "sqlite_rows": len(s_mj_rows),
                                "pg_rows": len(p_mj_rows),
                                "digest_match": mj_matched,
                            }
                            if not mj_matched:
                                issues.append(
                                    f"表 material_jobs 不一致：sqlite={len(s_mj_rows)} 行，pg={len(p_mj_rows)} 行"
                                )

                    for table in INTEGER_PK_TABLES:
                        pg_hw = _pg_effective_high_water(pconn, table)
                        s_max = int(
                            sconn.execute(f'SELECT COALESCE(MAX(id), 0) FROM "{table}"').fetchone()[0]
                        )
                        has_auto = _sqlite_has_autoincrement(sconn, table) or (
                            table in AUTOINCREMENT_TABLES
                        )
                        s_hw = max(s_max, sqlite_seq.get(table, 0)) if has_auto else s_max
                        sequence_checks[table] = {
                            "sqlite_high_water": s_hw,
                            "pg_high_water": pg_hw,
                        }
                        if has_auto:
                            if pg_hw != s_hw:
                                issues.append(
                                    f"表 {table} 序列高水位不一致：sqlite={s_hw}，pg={pg_hw}"
                                )
                        else:
                            if pg_hw < s_max:
                                issues.append(
                                    f"表 {table} PG 序列高水位 ({pg_hw}) 小于 SQLite MAX(id) ({s_max})"
                                )
                finally:
                    pconn.rollback()

        mat_names = [
            str(r[0])
            for r in sconn.execute(
                "SELECT stored_name FROM personal_materials WHERE status = 'active'"
            ).fetchall()
        ]
        att_names = [
            str(r[0])
            for r in sconn.execute("SELECT stored_name FROM attachments").fetchall()
        ]
        file_checks, file_issues = _check_stored_files(
            material_names=mat_names,
            attachment_names=att_names,
            materials_root=materials_root,
            attachments_root=attachments_root,
        )
        issues.extend(file_issues)
    finally:
        sconn.close()

    return {
        "ok": len(issues) == 0,
        "snapshot": snapshot_meta,
        "tables_checked": len(table_stats),
        "total_rows": sum(v["sqlite_rows"] for v in table_stats.values()),
        "sequence_checks": sequence_checks,
        "file_checks": file_checks,
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# CLI 入口（环境变量读 DSN、独占写报告、顶层脱敏错误输出）
# ---------------------------------------------------------------------------


def _read_dsn_from_env(env_name: str) -> str:
    if not env_name or any(ch.isspace() for ch in env_name):
        raise MigrationError("环境变量名无效（--pg-dsn-env）。")
    val = os.environ.get(env_name, "").strip()
    if not val:
        raise MigrationError(f"未设置目标 PostgreSQL 环境变量：{env_name}")
    return val


def _write_report_exclusive(out_path: Path, text: str, forbidden: tuple[Path, ...]) -> None:
    resolved_out = out_path.resolve()
    for p in forbidden:
        if resolved_out == p.resolve():
            raise MigrationError("报告输出路径不得与迁移 SQLite 文件相同。")
    resolved_out.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(resolved_out, "x", encoding="utf-8") as fh:
            fh.write(text)
    except FileExistsError as exc:
        raise MigrationError(f"报告输出文件已存在，拒绝覆盖：{resolved_out}") from exc


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="R010 A2 学习库 PostgreSQL 迁移、回退与核验工具")
    sub = parser.add_subparsers(dest="command", required=True)

    p_in = sub.add_parser("sqlite-to-pg", help="只读复制 SQLite 源库，升级至 v18 并导入空 PostgreSQL")
    p_in.add_argument("--sqlite", required=True, help="源 SQLite 文件路径（只读，不修改原文件）")
    p_in.add_argument(
        "--pg-dsn-env",
        default="HHU_DATABASE_URL",
        help="保存目标 PostgreSQL 连接串的环境变量名（默认 HHU_DATABASE_URL，不在命令行传密码）",
    )
    p_in.add_argument(
        "--work-dir",
        default=str(PROJECT_ROOT / "tmp" / "r010-a2" / "migrate-work"),
        help="工作副本临时目录（默认 tmp/r010-a2/migrate-work）",
    )
    p_in.add_argument("--materials-root", default="", help="可选：个人资料磁盘目录（只读核对）")
    p_in.add_argument("--attachments-root", default="", help="可选：会话附件磁盘目录（只读核对）")
    p_in.add_argument(
        "--allow-active-jobs",
        action="store_true",
        help="允许在离线停机迁移时导入含 queued/running 状态的资料队列任务（默认阻止；旧 running 租约需在过期后由新 worker 接管）",
    )
    p_in.add_argument("--output", default="", help="可选：独占输出 JSON 报告路径（已存在则拒绝）")

    p_out = sub.add_parser("pg-to-sqlite", help="从 PostgreSQL 一致性快照逆向导出全新 SQLite v18")
    p_out.add_argument(
        "--pg-dsn-env",
        default="HHU_DATABASE_URL",
        help="保存源 PostgreSQL 连接串的环境变量名（默认 HHU_DATABASE_URL）",
    )
    p_out.add_argument("--sqlite-out", required=True, help="输出 SQLite 文件路径（不得已存在）")
    p_out.add_argument("--materials-root", default="", help="可选：个人资料磁盘目录（只读核对）")
    p_out.add_argument("--attachments-root", default="", help="可选：会话附件磁盘目录（只读核对）")
    p_out.add_argument(
        "--allow-active-jobs",
        action="store_true",
        help="允许在存在 queued/running 资料队列任务时一并导出（默认阻止）",
    )
    p_out.add_argument("--output", default="", help="可选：独占输出 JSON 报告路径（已存在则拒绝）")

    p_ver = sub.add_parser("verify", help="双向核对 SQLite v18 与 PostgreSQL v18 全表与文件关联")
    p_ver.add_argument("--sqlite", required=True, help="SQLite v18 文件路径")
    p_ver.add_argument(
        "--pg-dsn-env",
        default="HHU_DATABASE_URL",
        help="保存 PostgreSQL 连接串的环境变量名（默认 HHU_DATABASE_URL）",
    )
    p_ver.add_argument("--materials-root", default="", help="可选：个人资料磁盘目录（只读核对）")
    p_ver.add_argument("--attachments-root", default="", help="可选：会话附件磁盘目录（只读核对）")
    p_ver.add_argument("--output", default="", help="可选：独占输出 JSON 报告路径（已存在则拒绝）")

    args = parser.parse_args(argv)
    mat_root = Path(args.materials_root).resolve() if args.materials_root else None
    att_root = Path(args.attachments_root).resolve() if args.attachments_root else None

    try:
        pg_dsn = _read_dsn_from_env(args.pg_dsn_env)
        forbidden_outputs: tuple[Path, ...] = ()
        if args.command == "sqlite-to-pg":
            src = Path(args.sqlite).resolve()
            forbidden_outputs = (src,)
            if args.output:
                # 在耗时迁移前预检报告路径不冲突
                out_p = Path(args.output).resolve()
                if out_p.exists() or out_p == src:
                    raise MigrationError("报告输出路径已存在或与源库冲突，拒绝执行。")
            result = migrate_sqlite_to_pg(
                sqlite_path=src,
                pg_dsn=pg_dsn,
                work_dir=Path(args.work_dir).resolve(),
                materials_root=mat_root,
                attachments_root=att_root,
                allow_active_jobs=bool(args.allow_active_jobs),
            )
        elif args.command == "pg-to-sqlite":
            out_db = Path(args.sqlite_out).resolve()
            forbidden_outputs = (out_db,)
            if args.output:
                out_p = Path(args.output).resolve()
                if out_p.exists() or out_p == out_db:
                    raise MigrationError("报告输出路径已存在或与输出库冲突，拒绝执行。")
            result = export_pg_to_sqlite(
                pg_dsn=pg_dsn,
                sqlite_out=out_db,
                materials_root=mat_root,
                attachments_root=att_root,
                allow_active_jobs=bool(args.allow_active_jobs),
            )
        else:
            src = Path(args.sqlite).resolve()
            forbidden_outputs = (src,)
            if args.output:
                out_p = Path(args.output).resolve()
                if out_p.exists() or out_p == src:
                    raise MigrationError("报告输出路径已存在或与目标库冲突，拒绝执行。")
            result = verify_sqlite_and_pg(
                sqlite_path=src,
                pg_dsn=pg_dsn,
                materials_root=mat_root,
                attachments_root=att_root,
            )

        text = json.dumps(result, ensure_ascii=False, indent=2)
        if args.output:
            _write_report_exclusive(Path(args.output), text, forbidden_outputs)
        print(text)
        if args.command == "verify" and not result["ok"]:
            sys.exit(1)
    except (MigrationError, DatabaseError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        # 顶层脱敏兜底：不输出完整 psycopg 异常链、SQL 或凭据
        print(f"错误：执行失败（{type(exc).__name__}）。", file=sys.stderr)
        sys.exit(2)


if __name__ == "__main__":
    main()
