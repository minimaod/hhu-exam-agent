"""R010 B：基于 PostgreSQL / SQLite 的持久化资料任务队列与租约回收（Fencing Token）。

核心保证：
1. 重复提交幂等复用：部分唯一索引 ``material_jobs_active_dedupe`` 约束同一账号的同一
   ``dedupe_key`` 同时最多只有一条 ``queued`` 或 ``running`` 任务，并发重复点击原子复用；
2. 无冲突多 worker 领取：PostgreSQL 使用 ``FOR UPDATE SKIP LOCKED`` 领取新任务或已过期的
   僵尸任务（``status='running' AND lease_expires_at <= now``），每次领取生成新的
   ``lease_token``（fencing token）；
3. 防旧覆盖：所有心跳、进度更新、完成、失败和取消落库均要求
   ``WHERE id = ? AND lease_token = ? AND status = 'running'``，已被重新领取的旧 worker 写回直接被拒绝；
4. 归属强隔离：所有对外查询、取消接口强制按 ``owner_id`` 过滤，跨账号不可见。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
from typing import Any, Iterator, Literal
import uuid

from app.db.backend import DatabaseError, DatabaseIntegrityError
from app.db.runtime import StoreHandle, coerce_store_handle, unwrap_conn, wrap_conn
from app.materials.errors import (
    MaterialConflictError,
    MaterialNotFoundError,
    MaterialStorageError,
)

JobType = Literal["artifact_generate", "pdf_ocr"]
JobStatus = Literal["queued", "running", "completed", "failed", "cancelled"]

_MATERIAL_JOBS_DDL_PG = """
CREATE TABLE IF NOT EXISTS material_jobs (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    material_id TEXT NOT NULL REFERENCES personal_materials(id) ON DELETE CASCADE,
    artifact_id TEXT NULL REFERENCES material_artifacts(id) ON DELETE CASCADE,
    job_type TEXT NOT NULL CHECK (job_type IN ('artifact_generate', 'pdf_ocr')),
    dedupe_key TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('queued', 'running', 'completed', 'failed', 'cancelled')),
    worker_id TEXT NULL,
    lease_token TEXT NULL,
    heartbeat_at TEXT NULL,
    lease_expires_at TEXT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    progress_json TEXT NULL,
    result_json TEXT NULL,
    error_code TEXT NULL,
    error_message TEXT NULL,
    cancel_requested_at TEXT NULL,
    created_at TEXT NOT NULL,
    started_at TEXT NULL,
    finished_at TEXT NULL,
    updated_at TEXT NOT NULL
)
"""

_MATERIAL_JOBS_DDL_SQLITE = _MATERIAL_JOBS_DDL_PG

_MATERIAL_JOBS_INDEXES: tuple[str, ...] = (
    (
        "CREATE UNIQUE INDEX IF NOT EXISTS material_jobs_active_dedupe "
        "ON material_jobs(owner_id, dedupe_key) WHERE status IN ('queued', 'running')"
    ),
    (
        "CREATE INDEX IF NOT EXISTS material_jobs_claimable "
        "ON material_jobs(status, lease_expires_at, created_at)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS material_jobs_owner_material "
        "ON material_jobs(owner_id, material_id, created_at DESC)"
    ),
    (
        "CREATE INDEX IF NOT EXISTS material_jobs_artifact "
        "ON material_jobs(artifact_id) WHERE artifact_id IS NOT NULL"
    ),
)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def build_artifact_dedupe_key(
    *,
    material_id: str,
    start_page: int,
    end_page: int,
    outputs: list[str],
    coverage_mode: str = "full",
) -> str:
    canonical = json.dumps(
        {
            "t": "artifact_generate",
            "m": material_id,
            "s": int(start_page),
            "e": int(end_page),
            "o": sorted(set(outputs)),
            "c": coverage_mode,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "art:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def build_ocr_dedupe_key(*, material_id: str, pages: list[int]) -> str:
    canonical = json.dumps(
        {
            "t": "pdf_ocr",
            "m": material_id,
            "p": sorted(set(int(p) for p in pages)),
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return "ocr:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class MaterialJobRecord:
    id: str
    owner_id: str
    material_id: str
    artifact_id: str | None
    job_type: JobType
    dedupe_key: str
    payload: dict[str, Any]
    status: JobStatus
    worker_id: str | None
    lease_token: str | None
    heartbeat_at: str | None
    lease_expires_at: str | None
    attempt_count: int
    max_attempts: int
    progress: dict[str, Any] | None
    result: dict[str, Any] | None
    error_code: str | None
    error_message: str | None
    cancel_requested_at: str | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    updated_at: str


@dataclass(frozen=True)
class HeartbeatResult:
    alive: bool
    cancel_requested: bool


def _parse_json_obj(raw: Any) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return None
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _row_to_job(row: Any) -> MaterialJobRecord:
    return MaterialJobRecord(
        id=str(row["id"]),
        owner_id=str(row["owner_id"]),
        material_id=str(row["material_id"]),
        artifact_id=str(row["artifact_id"]) if row["artifact_id"] is not None else None,
        job_type=row["job_type"],
        dedupe_key=str(row["dedupe_key"]),
        payload=_parse_json_obj(row["payload_json"]) or {},
        status=row["status"],
        worker_id=str(row["worker_id"]) if row["worker_id"] is not None else None,
        lease_token=str(row["lease_token"]) if row["lease_token"] is not None else None,
        heartbeat_at=str(row["heartbeat_at"]) if row["heartbeat_at"] is not None else None,
        lease_expires_at=str(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None,
        attempt_count=int(row["attempt_count"] or 0),
        max_attempts=int(row["max_attempts"] or 3),
        progress=_parse_json_obj(row["progress_json"]),
        result=_parse_json_obj(row["result_json"]),
        error_code=str(row["error_code"]) if row["error_code"] is not None else None,
        error_message=str(row["error_message"]) if row["error_message"] is not None else None,
        cancel_requested_at=(
            str(row["cancel_requested_at"]) if row["cancel_requested_at"] is not None else None
        ),
        created_at=str(row["created_at"]),
        started_at=str(row["started_at"]) if row["started_at"] is not None else None,
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        updated_at=str(row["updated_at"]),
    )


class MaterialJobQueue:
    """资料异步任务队列（支持 PostgreSQL 与 SQLite 双库）。"""

    def __init__(self, target: Path | StoreHandle) -> None:
        self._store = coerce_store_handle(target)

    @property
    def store(self) -> StoreHandle:
        return self._store

    @contextmanager
    def _read(self) -> Iterator[Any]:
        try:
            with self._store.read_conn() as conn:
                yield wrap_conn(conn)
        except (MaterialConflictError, MaterialNotFoundError, MaterialStorageError):
            raise
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise MaterialStorageError("资料任务队列暂时不可用，请稍后再试。") from exc

    @contextmanager
    def _write(self) -> Iterator[Any]:
        try:
            with self._store.write_tx() as conn:
                yield wrap_conn(conn)
        except (MaterialConflictError, MaterialNotFoundError, MaterialStorageError):
            raise
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise MaterialStorageError("资料任务队列写入失败，请稍后再试。") from exc

    def ensure_schema(self) -> None:
        """幂等创建 material_jobs 表与全部索引。"""

        ddl = _MATERIAL_JOBS_DDL_PG if self._store.is_postgres else _MATERIAL_JOBS_DDL_SQLITE
        with self._write() as conn:
            conn.execute(ddl)
            for idx_sql in _MATERIAL_JOBS_INDEXES:
                conn.execute(idx_sql)

    def enqueue_or_reuse(
        self,
        *,
        owner_id: str,
        material_id: str,
        job_type: JobType,
        dedupe_key: str,
        payload: dict[str, Any],
        artifact_id: str | None = None,
        max_attempts: int = 3,
        initial_progress: dict[str, Any] | None = None,
    ) -> tuple[MaterialJobRecord, bool]:
        """校验资料归属后登记任务；若同账号同 dedupe_key 已有活跃任务则直接复用。

        返回 ``(job, reused)``。
        """

        now = _iso(_now_utc())
        job_id = str(uuid.uuid4())
        normalized_payload = dict(payload)
        incoming_conv_ids: list[str] = []
        raw_conv = normalized_payload.get("conversation_id")
        if isinstance(raw_conv, str) and raw_conv.strip():
            incoming_conv_ids.append(raw_conv.strip())
        for item in normalized_payload.get("conversation_ids") or []:
            if isinstance(item, str) and item.strip() and item.strip() not in incoming_conv_ids:
                incoming_conv_ids.append(item.strip())
        if incoming_conv_ids:
            normalized_payload["conversation_ids"] = incoming_conv_ids
            if not normalized_payload.get("conversation_id"):
                normalized_payload["conversation_id"] = incoming_conv_ids[0]
        payload_json = json.dumps(normalized_payload, ensure_ascii=False)
        progress_json = (
            json.dumps(initial_progress, ensure_ascii=False)
            if initial_progress is not None
            else json.dumps({"stage": "queued", "message": "任务已进入队列，等待执行…"}, ensure_ascii=False)
        )

        def _merge_reused_conversations(conn: Any, row: Any) -> MaterialJobRecord:
            job = _row_to_job(row)
            if not incoming_conv_ids:
                return job
            existing_payload = dict(job.payload or {})
            merged_ids: list[str] = []
            prev_conv = existing_payload.get("conversation_id")
            if isinstance(prev_conv, str) and prev_conv.strip():
                merged_ids.append(prev_conv.strip())
            for item in existing_payload.get("conversation_ids") or []:
                if isinstance(item, str) and item.strip() and item.strip() not in merged_ids:
                    merged_ids.append(item.strip())
            changed = False
            for cid in incoming_conv_ids:
                if cid not in merged_ids:
                    merged_ids.append(cid)
                    changed = True
            if not changed and existing_payload.get("conversation_ids") == merged_ids:
                return job
            existing_payload["conversation_ids"] = merged_ids
            if not existing_payload.get("conversation_id") and merged_ids:
                existing_payload["conversation_id"] = merged_ids[0]
            conn.execute(
                "UPDATE material_jobs SET payload_json = ?, updated_at = ? "
                "WHERE id = ? AND owner_id = ?",
                (json.dumps(existing_payload, ensure_ascii=False), now, job.id, owner_id),
            )
            refreshed = conn.execute(
                "SELECT * FROM material_jobs WHERE id = ? AND owner_id = ?",
                (job.id, owner_id),
            ).fetchone()
            return _row_to_job(refreshed) if refreshed is not None else job

        with self._write() as conn:
            mat = conn.execute(
                "SELECT 1 FROM personal_materials WHERE id = ? AND owner_id = ? AND status = 'active'",
                (material_id, owner_id),
            ).fetchone()
            if mat is None:
                raise MaterialNotFoundError("个人资料不存在。")

            existing = conn.execute(
                """
                SELECT * FROM material_jobs
                WHERE owner_id = ? AND dedupe_key = ? AND status IN ('queued', 'running')
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (owner_id, dedupe_key),
            ).fetchone()
            if existing is not None:
                return _merge_reused_conversations(conn, existing), True

            cur = conn.execute(
                """
                INSERT INTO material_jobs (
                    id, owner_id, material_id, artifact_id, job_type, dedupe_key,
                    payload_json, status, attempt_count, max_attempts,
                    progress_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)
                ON CONFLICT DO NOTHING
                """,
                (
                    job_id,
                    owner_id,
                    material_id,
                    artifact_id,
                    job_type,
                    dedupe_key,
                    payload_json,
                    max(1, int(max_attempts)),
                    progress_json,
                    now,
                    now,
                ),
            )
            if cur.rowcount == 0:
                raced = conn.execute(
                    """
                    SELECT * FROM material_jobs
                    WHERE owner_id = ? AND dedupe_key = ? AND status IN ('queued', 'running')
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (owner_id, dedupe_key),
                ).fetchone()
                if raced is not None:
                    return _merge_reused_conversations(conn, raced), True
                raise MaterialConflictError("资料任务提交冲突，请稍后重试。")

            row = conn.execute("SELECT * FROM material_jobs WHERE id = ?", (job_id,)).fetchone()
            assert row is not None
            return _row_to_job(row), False

    def get_job(self, owner_id: str, job_id: str) -> MaterialJobRecord | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM material_jobs WHERE id = ? AND owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
        return _row_to_job(row) if row is not None else None

    def get_job_internal(self, job_id: str) -> MaterialJobRecord | None:
        with self._read() as conn:
            row = conn.execute(
                "SELECT * FROM material_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
        return _row_to_job(row) if row is not None else None

    def list_jobs(
        self,
        owner_id: str,
        *,
        material_id: str | None = None,
        artifact_id: str | None = None,
        limit: int = 20,
    ) -> list[MaterialJobRecord]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [owner_id]
        if material_id is not None:
            clauses.append("material_id = ?")
            params.append(material_id)
        if artifact_id is not None:
            clauses.append("artifact_id = ?")
            params.append(artifact_id)
        params.append(max(1, min(100, int(limit))))
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM material_jobs WHERE "
                + " AND ".join(clauses)
                + " ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
        return [_row_to_job(r) for r in rows]

    def list_active_jobs_for_conversation(
        self,
        owner_id: str,
        conversation_id: str,
        *,
        limit: int = 20,
    ) -> list[MaterialJobRecord]:
        """列出归属指定账号且关联某会话的活跃队列任务（queued/running）。"""

        with self._read() as conn:
            rows = conn.execute(
                """
                SELECT * FROM material_jobs
                WHERE owner_id = ? AND status IN ('queued', 'running')
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (owner_id, max(1, min(100, int(limit) * 3))),
            ).fetchall()
        matched: list[MaterialJobRecord] = []
        for row in rows:
            job = _row_to_job(row)
            payload = job.payload or {}
            conv_ids = [
                str(x) for x in (payload.get("conversation_ids") or []) if x
            ]
            primary_conv = str(payload.get("conversation_id") or "")
            if primary_conv == conversation_id or conversation_id in conv_ids:
                matched.append(job)
                if len(matched) >= limit:
                    break
        return matched

    def find_active_job_for_artifact(
        self, owner_id: str, artifact_id: str
    ) -> MaterialJobRecord | None:
        with self._read() as conn:
            row = conn.execute(
                """
                SELECT * FROM material_jobs
                WHERE owner_id = ? AND artifact_id = ? AND status IN ('queued', 'running')
                ORDER BY created_at DESC
                LIMIT 1
                """,
                (owner_id, artifact_id),
            ).fetchone()
        return _row_to_job(row) if row is not None else None

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_ttl_seconds: float = 60.0,
        now_dt: datetime | None = None,
    ) -> MaterialJobRecord | None:
        """原子领取一条待执行或租约已过期的任务。"""

        now = now_dt or _now_utc()
        now_str = _iso(now)
        expires_str = _iso(now + timedelta(seconds=max(1.0, float(lease_ttl_seconds))))
        skip_locked = " FOR UPDATE SKIP LOCKED" if self._store.is_postgres else ""

        for _ in range(10):
            with self._write() as conn:
                candidate = conn.execute(
                    f"""
                    SELECT * FROM material_jobs
                    WHERE status = 'queued'
                       OR (status = 'running' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?)
                    ORDER BY created_at ASC
                    LIMIT 1{skip_locked}
                    """,
                    (now_str,),
                ).fetchone()
                if candidate is None:
                    return None

                job_id = str(candidate["id"])
                cancel_at = candidate["cancel_requested_at"]
                attempts = int(candidate["attempt_count"] or 0)
                max_attempts = int(candidate["max_attempts"] or 3)

                if cancel_at is not None:
                    conn.execute(
                        """
                        UPDATE material_jobs
                        SET status = 'cancelled', finished_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (now_str, now_str, job_id),
                    )
                    continue

                if attempts >= max_attempts:
                    conn.execute(
                        """
                        UPDATE material_jobs
                        SET status = 'failed',
                            error_code = 'WORKER_LEASE_EXHAUSTED',
                            error_message = '后台任务多次中断重试后仍未完成，请稍后重新发起。',
                            finished_at = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (now_str, now_str, job_id),
                    )
                    continue

                new_token = uuid.uuid4().hex
                new_attempt = attempts + 1
                started_at = candidate["started_at"] or now_str
                conn.execute(
                    """
                    UPDATE material_jobs
                    SET status = 'running',
                        worker_id = ?,
                        lease_token = ?,
                        heartbeat_at = ?,
                        lease_expires_at = ?,
                        attempt_count = ?,
                        started_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        worker_id,
                        new_token,
                        now_str,
                        expires_str,
                        new_attempt,
                        started_at,
                        now_str,
                        job_id,
                    ),
                )
                claimed = conn.execute(
                    "SELECT * FROM material_jobs WHERE id = ?", (job_id,)
                ).fetchone()
                assert claimed is not None
                return _row_to_job(claimed)
        return None

    def heartbeat(
        self,
        *,
        job_id: str,
        lease_token: str,
        lease_ttl_seconds: float = 60.0,
        now_dt: datetime | None = None,
    ) -> HeartbeatResult:
        """续期当前租约并检查是否收到取消信号；若已被其他 worker 接管则返回 alive=False。"""

        now = now_dt or _now_utc()
        now_str = _iso(now)
        expires_str = _iso(now + timedelta(seconds=max(1.0, float(lease_ttl_seconds))))
        with self._write() as conn:
            cur = conn.execute(
                """
                UPDATE material_jobs
                SET heartbeat_at = ?, lease_expires_at = ?, updated_at = ?
                WHERE id = ? AND lease_token = ? AND status = 'running'
                """,
                (now_str, expires_str, now_str, job_id, lease_token),
            )
            if cur.rowcount != 1:
                return HeartbeatResult(alive=False, cancel_requested=False)
            row = conn.execute(
                "SELECT cancel_requested_at FROM material_jobs WHERE id = ?",
                (job_id,),
            ).fetchone()
            return HeartbeatResult(
                alive=True,
                cancel_requested=(row is not None and row["cancel_requested_at"] is not None),
            )

    def is_lease_valid(self, *, job_id: str, lease_token: str) -> bool:
        with self._read() as conn:
            row = conn.execute(
                "SELECT 1 FROM material_jobs WHERE id = ? AND lease_token = ? AND status = 'running'",
                (job_id, lease_token),
            ).fetchone()
        return row is not None

    def update_progress(
        self,
        *,
        job_id: str,
        lease_token: str,
        progress: dict[str, Any],
        artifact_id: str | None = None,
    ) -> bool:
        """带 fencing token 校验更新任务进度；过期租约返回 False 绝不覆盖。"""

        now_str = _iso(_now_utc())
        progress_json = json.dumps(progress, ensure_ascii=False)
        with self._write() as conn:
            if artifact_id is not None:
                cur = conn.execute(
                    """
                    UPDATE material_jobs
                    SET progress_json = ?, artifact_id = COALESCE(artifact_id, ?), updated_at = ?
                    WHERE id = ? AND lease_token = ? AND status = 'running'
                    """,
                    (progress_json, artifact_id, now_str, job_id, lease_token),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE material_jobs
                    SET progress_json = ?, updated_at = ?
                    WHERE id = ? AND lease_token = ? AND status = 'running'
                    """,
                    (progress_json, now_str, job_id, lease_token),
                )
            return cur.rowcount == 1

    def complete_job(
        self,
        *,
        job_id: str,
        lease_token: str,
        result: dict[str, Any],
        artifact_id: str | None = None,
        on_accepted: Any | None = None,
    ) -> bool:
        """带 fencing token 与取消意图原子校验将任务置为 completed。

        - 若旧 worker 租约已失效，拒绝写回并返回 False；
        - 若任务已登记 ``cancel_requested_at``，绝不覆盖为 completed，而是在同一事务内
          原子落盘为 ``cancelled`` 并返回 False；
        - 可选 ``on_accepted(conn, latest_payload)`` 仅在队列原子接受完成后、事务提交前
          在同一数据库连接上执行（例如同步发布会话成果轮次，彻底消除「任务已完成但刷新
          尚无成果」以及「已取消/失租却提前向会话展示完成」两类窗口）。
        """

        now_str = _iso(_now_utc())
        result_json = json.dumps(result, ensure_ascii=False)
        with self._write() as conn:
            cur = conn.execute(
                """
                UPDATE material_jobs
                SET status = 'completed',
                    artifact_id = COALESCE(artifact_id, ?),
                    result_json = ?,
                    progress_json = ?,
                    error_code = NULL,
                    error_message = NULL,
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ? AND lease_token = ? AND status = 'running' AND cancel_requested_at IS NULL
                """,
                (
                    artifact_id,
                    result_json,
                    json.dumps({"stage": "completed", "message": "生成完成"}, ensure_ascii=False),
                    now_str,
                    now_str,
                    job_id,
                    lease_token,
                ),
            )
            if cur.rowcount == 1:
                if callable(on_accepted):
                    row = conn.execute(
                        "SELECT payload_json FROM material_jobs WHERE id = ?",
                        (job_id,),
                    ).fetchone()
                    latest_payload: dict[str, Any] = {}
                    if row is not None and row["payload_json"]:
                        try:
                            parsed = json.loads(str(row["payload_json"]))
                            if isinstance(parsed, dict):
                                latest_payload = parsed
                        except json.JSONDecodeError:
                            latest_payload = {}
                    on_accepted(conn, latest_payload)
                return True
            # 若同一租约仍有效但已登记取消意图，原子转入 cancelled，绝不覆盖取消。
            conn.execute(
                """
                UPDATE material_jobs
                SET status = 'cancelled',
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ? AND lease_token = ? AND status = 'running' AND cancel_requested_at IS NOT NULL
                """,
                (now_str, now_str, job_id, lease_token),
            )
            return False

    def fail_job(
        self,
        *,
        job_id: str,
        lease_token: str,
        error_code: str,
        error_message: str,
    ) -> bool:
        now_str = _iso(_now_utc())
        with self._write() as conn:
            cur = conn.execute(
                """
                UPDATE material_jobs
                SET status = 'failed',
                    error_code = ?,
                    error_message = ?,
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ? AND lease_token = ? AND status = 'running' AND cancel_requested_at IS NULL
                """,
                (error_code, error_message, now_str, now_str, job_id, lease_token),
            )
            if cur.rowcount == 1:
                return True
            conn.execute(
                """
                UPDATE material_jobs
                SET status = 'cancelled',
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ? AND lease_token = ? AND status = 'running' AND cancel_requested_at IS NOT NULL
                """,
                (now_str, now_str, job_id, lease_token),
            )
            return False

    def mark_cancelled(self, *, job_id: str, lease_token: str) -> bool:
        now_str = _iso(_now_utc())
        with self._write() as conn:
            cur = conn.execute(
                """
                UPDATE material_jobs
                SET status = 'cancelled',
                    finished_at = ?,
                    updated_at = ?
                WHERE id = ? AND lease_token = ? AND status = 'running'
                """,
                (now_str, now_str, job_id, lease_token),
            )
            return cur.rowcount == 1

    def request_cancel(self, owner_id: str, job_id: str) -> MaterialJobRecord:
        """学生主动取消资料任务；校验归属。

        PG 下使用行级锁（``FOR UPDATE``）与单条条件 ``UPDATE`` 序列化并发取消与
        ``claim_next`` 领取，消除「先读到 queued 再被 worker 领取导致取消静默丢失」窗口：
        - 写入时为 ``queued``：原子置为 ``cancelled`` 并记录 ``cancel_requested_at`` 与 ``finished_at``；
        - 写入时为 ``running``：原子登记 ``cancel_requested_at``（幂等保留首次时间戳）；
        - 写入时已是终态（``completed`` / ``failed`` / ``cancelled``）：保持原状态不变。
        """

        now_str = _iso(_now_utc())
        for_update = " FOR UPDATE" if self._store.is_postgres else ""
        with self._write() as conn:
            row = conn.execute(
                f"SELECT * FROM material_jobs WHERE id = ? AND owner_id = ?{for_update}",
                (job_id, owner_id),
            ).fetchone()
            if row is None:
                raise MaterialNotFoundError("资料任务不存在。")
            conn.execute(
                """
                UPDATE material_jobs
                SET status = CASE WHEN status = 'queued' THEN 'cancelled' ELSE status END,
                    cancel_requested_at = CASE
                        WHEN status IN ('queued', 'running') THEN COALESCE(cancel_requested_at, ?)
                        ELSE cancel_requested_at
                    END,
                    finished_at = CASE WHEN status = 'queued' THEN ? ELSE finished_at END,
                    updated_at = CASE WHEN status IN ('queued', 'running') THEN ? ELSE updated_at END
                WHERE id = ? AND owner_id = ? AND status IN ('queued', 'running')
                """,
                (now_str, now_str, now_str, job_id, owner_id),
            )
            updated = conn.execute(
                "SELECT * FROM material_jobs WHERE id = ? AND owner_id = ?",
                (job_id, owner_id),
            ).fetchone()
            assert updated is not None
            return _row_to_job(updated)

    def expire_lease_for_test(self, job_id: str) -> None:
        """将租约过期时间置为过去（仅供测试演练 worker 异常退出与租约回收）。"""

        past = _iso(_now_utc() - timedelta(seconds=120))
        with self._write() as conn:
            conn.execute(
                "UPDATE material_jobs SET lease_expires_at = ?, updated_at = ? WHERE id = ?",
                (past, past, job_id),
            )
