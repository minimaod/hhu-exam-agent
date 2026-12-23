"""R013：独立轻量运维数据库 analytics.sqlite3 读写仓库与后台有界异步写入队列。

加固特性（落实 GPT 6.2 Sol 复审）：
1. 表结构初始化按路径缓存，仅初始化一次，不每次写入重跑 DDL；
2. 客户端与服务端事件均在 BEGIN IMMEDIATE 同一事务内原子检查日写入预算，并定期清理超 180 天旧记录；
3. 主业务接口（埋点、下载、注册、首聊）通过有界内存队列异步落盘，0ms 阻塞 FastAPI 事件循环；
4. 所有读查询走 mode=ro + PRAGMA query_only = ON 短事务。
"""

from __future__ import annotations

import json
import logging
import queue
import sqlite3
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.analytics.models import EvalRunDetail, EvalRunSummary

logger = logging.getLogger(__name__)

MAX_DAILY_CLIENT_EVENTS = 100_000
MAX_DAILY_SERVER_EVENTS = 50_000
EVENT_RETENTION_DAYS = 180
MAX_EVAL_RESULTS_BYTES = 512 * 1024
DOWNLOAD_DEDUP_WINDOW_SECONDS = 60.0
DOWNLOAD_DEDUP_MAX_KEYS = 4096

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS analytics_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    event_date TEXT NOT NULL,
    visitor_id TEXT NOT NULL,
    source_kind TEXT NOT NULL DEFAULT 'client' CHECK (source_kind IN ('client', 'server')),
    event TEXT NOT NULL,
    client_type TEXT NOT NULL DEFAULT 'other',
    from_source TEXT,
    course TEXT,
    query_text TEXT,
    zero_hit INTEGER NOT NULL DEFAULT 0 CHECK (zero_hit IN (0, 1)),
    paper_id TEXT,
    mode TEXT
);

CREATE INDEX IF NOT EXISTS idx_analytics_date_event
    ON analytics_events(event_date, event);

CREATE INDEX IF NOT EXISTS idx_analytics_date_visitor
    ON analytics_events(event_date, visitor_id);

CREATE INDEX IF NOT EXISTS idx_analytics_event_course
    ON analytics_events(event, course);

CREATE INDEX IF NOT EXISTS idx_analytics_date_source
    ON analytics_events(event_date, source_kind);

CREATE INDEX IF NOT EXISTS idx_analytics_download_dedup
    ON analytics_events(event, source_kind, visitor_id, paper_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_analytics_event_date_visitor
    ON analytics_events(event, event_date, visitor_id);

CREATE INDEX IF NOT EXISTS idx_analytics_event_visitor_date
    ON analytics_events(event, source_kind, visitor_id, event_date);

CREATE TABLE IF NOT EXISTS eval_runs (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    run_date TEXT NOT NULL,
    suite TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('fake', 'live_ab')),
    trigger_source TEXT NOT NULL CHECK (trigger_source IN ('admin_ui', 'cli_import')),
    label TEXT,
    git_commit TEXT,
    status TEXT NOT NULL CHECK (status IN ('passed', 'failed', 'error')),
    total_cases INTEGER NOT NULL CHECK (total_cases >= 0),
    passed_cases INTEGER NOT NULL CHECK (passed_cases >= 0),
    failed_cases INTEGER NOT NULL CHECK (failed_cases >= 0),
    duration_ms INTEGER NOT NULL CHECK (duration_ms >= 0),
    summary_json TEXT NOT NULL,
    results_json TEXT NOT NULL,
    created_by TEXT
);

CREATE INDEX IF NOT EXISTS idx_eval_runs_suite_created
    ON eval_runs(suite, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_eval_runs_created
    ON eval_runs(created_at DESC);
"""

_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[Path] = set()
_PRUNED_DAY_BY_DB: dict[Path, str] = {}


def analytics_db_path_for(study_db_path: Path) -> Path:
    return Path(study_db_path).parent / "analytics.sqlite3"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_browser_visitor_sql(col: str = "visitor_id") -> str:
    return f"({col} <> '' AND {col} NOT LIKE 'srv:%')"


class AnalyticsRepository:
    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path).resolve()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def ensure_initialized(self) -> None:
        if self._db_path in _INITIALIZED_DBS and self._db_path.is_file():
            return
        with _INIT_LOCK:
            if self._db_path in _INITIALIZED_DBS and self._db_path.is_file():
                return
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            with sqlite3.connect(self._db_path, timeout=2.0) as conn:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.execute("PRAGMA busy_timeout = 1500")
                conn.executescript(_SCHEMA_SQL)
                conn.commit()
            _INITIALIZED_DBS.add(self._db_path)

    @contextmanager
    def _open(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        if write:
            self.ensure_initialized()
            conn = sqlite3.connect(self._db_path, timeout=1.5, isolation_level=None)
        else:
            if not self._db_path.is_file():
                self.ensure_initialized()
            conn = sqlite3.connect(
                f"file:{self._db_path.as_posix()}?mode=ro",
                uri=True,
                timeout=2.0,
                isolation_level=None,
            )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 1500")
            if not write:
                conn.execute("PRAGMA query_only = ON")
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # 原子预算检查 + 写入 + 180 天保留清理
    # ------------------------------------------------------------------

    def insert_event(
        self,
        *,
        created_at: str,
        event_date: str,
        visitor_id: str,
        source_kind: str,
        event: str,
        client_type: str,
        from_source: str | None = None,
        course: str | None = None,
        query_text: str | None = None,
        zero_hit: bool = False,
        paper_id: str | None = None,
        mode: str | None = None,
    ) -> bool:
        """在同一 BEGIN IMMEDIATE 事务内检查日预算并写入；超限时静默返回 False。"""

        daily_limit = (
            MAX_DAILY_CLIENT_EVENTS
            if source_kind == "client"
            else MAX_DAILY_SERVER_EVENTS
        )
        should_prune = _PRUNED_DAY_BY_DB.get(self._db_path) != event_date
        cutoff_date: str | None = None
        if should_prune:
            try:
                cutoff_date = (
                    date.fromisoformat(event_date) - timedelta(days=EVENT_RETENTION_DAYS)
                ).isoformat()
            except ValueError:
                should_prune = False

        with self._open(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT COUNT(*) FROM analytics_events "
                    "WHERE event_date = ? AND source_kind = ?",
                    (event_date, source_kind),
                ).fetchone()
                if row is not None and int(row[0]) >= daily_limit:
                    conn.execute("ROLLBACK")
                    return False

                # 仅对带真实匿名浏览器 ID 的服务端下载在落盘事务内执行 60 秒分段/重试去重；
                # 缺少浏览器 ID（srv:anonymous）时跳过跨请求去重，避免合并两个独立访客。
                if (
                    event == "paper_download"
                    and source_kind == "server"
                    and paper_id
                    and not visitor_id.startswith("srv:")
                ):
                    try:
                        ts_dt = datetime.fromisoformat(
                            created_at[:-1] + "+00:00" if created_at.endswith("Z") else created_at
                        ).astimezone(timezone.utc)
                        cutoff_iso = (
                            ts_dt - timedelta(seconds=DOWNLOAD_DEDUP_WINDOW_SECONDS)
                        ).isoformat()
                        dup = conn.execute(
                            """
                            SELECT 1 FROM analytics_events
                            WHERE event = 'paper_download'
                              AND source_kind = 'server'
                              AND visitor_id = ?
                              AND paper_id = ?
                              AND COALESCE(mode, 'attachment') = ?
                              AND created_at >= ?
                            LIMIT 1
                            """,
                            (visitor_id, paper_id, mode or "attachment", cutoff_iso),
                        ).fetchone()
                        if dup is not None:
                            conn.execute("ROLLBACK")
                            return False
                    except ValueError:
                        pass

                conn.execute(
                    """
                    INSERT INTO analytics_events (
                        created_at, event_date, visitor_id, source_kind, event,
                        client_type, from_source, course, query_text, zero_hit,
                        paper_id, mode
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        created_at,
                        event_date,
                        visitor_id,
                        source_kind,
                        event,
                        client_type,
                        from_source,
                        course,
                        query_text,
                        1 if zero_hit else 0,
                        paper_id,
                        mode,
                    ),
                )
                if should_prune and cutoff_date is not None:
                    conn.execute(
                        "DELETE FROM analytics_events WHERE event_date < ?",
                        (cutoff_date,),
                    )
                    _PRUNED_DAY_BY_DB[self._db_path] = event_date
                conn.execute("COMMIT")
                return True
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise

    # ------------------------------------------------------------------
    # 运营总览只读聚合（区分附件下载与内联预览，并聚合入口注册归因）
    # ------------------------------------------------------------------

    def aggregate_analytics(
        self,
        *,
        start_date_bj: str | None,
        end_date_bj: str,
    ) -> dict[str, Any]:
        empty = {
            "analytics_since": None,
            "visitor_uv": 0,
            "papers_uv": 0,
            "download_uv": 0,
            "download_count": 0,
            "preview_count": 0,
            "download_and_preview_uv": 0,
            "auth_open_uv": 0,
            "registered_from_auth_uv": 0,
            "from_sources": [],
            "daily_uv": {},
            "daily_downloads": {},
            "top_downloaded_courses": [],
            "top_zero_hit_queries": [],
            "client_breakdown": [],
        }
        if not self._db_path.is_file():
            return empty

        date_clause = (
            "event_date >= ? AND event_date <= ?"
            if start_date_bj is not None
            else "event_date <= ?"
        )
        date_params: tuple[Any, ...] = (
            (start_date_bj, end_date_bj) if start_date_bj is not None else (end_date_bj,)
        )
        browser_filter = _is_browser_visitor_sql("visitor_id")

        with self._open(write=False) as conn:
            # 在单一只读快照事务内执行全部统计查询，避免并发写入导致跨查询口径不一致或转化率超 100%
            conn.execute("BEGIN DEFERRED")
            try:
                return self._aggregate_in_snapshot(
                    conn,
                    date_clause=date_clause,
                    date_params=date_params,
                    browser_filter=browser_filter,
                )
            finally:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")

    def _aggregate_in_snapshot(
        self,
        conn: sqlite3.Connection,
        *,
        date_clause: str,
        date_params: tuple[Any, ...],
        browser_filter: str,
    ) -> dict[str, Any]:
        if True:
            since_row = conn.execute(
                "SELECT MIN(event_date) FROM analytics_events"
            ).fetchone()
            analytics_since = str(since_row[0]) if since_row and since_row[0] else None

            visitor_uv = int(
                conn.execute(
                    f"SELECT COUNT(DISTINCT visitor_id) FROM analytics_events "
                    f"WHERE {date_clause} AND {browser_filter}",
                    date_params,
                ).fetchone()[0]
            )
            papers_uv = int(
                conn.execute(
                    f"SELECT COUNT(DISTINCT visitor_id) FROM analytics_events "
                    f"WHERE {date_clause} AND event IN ('papers_view', 'paper_search', 'paper_download') "
                    f"AND {browser_filter}",
                    date_params,
                ).fetchone()[0]
            )
            # 附件下载为主下载口径，inline 内联预览单独列出不混入附件下载
            download_row = conn.execute(
                f"SELECT COUNT(*) AS cnt, "
                f"COUNT(DISTINCT CASE WHEN {browser_filter} THEN visitor_id END) AS uv "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND event = 'paper_download' AND source_kind = 'server' "
                f"AND COALESCE(mode, 'attachment') = 'attachment'",
                date_params,
            ).fetchone()
            download_count = int(download_row["cnt"]) if download_row else 0
            download_uv = int(download_row["uv"]) if download_row else 0

            preview_count = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM analytics_events "
                    f"WHERE {date_clause} AND event = 'paper_download' AND source_kind = 'server' "
                    f"AND mode = 'inline'",
                    date_params,
                ).fetchone()[0]
            )

            download_and_preview_uv = int(
                conn.execute(
                    f"SELECT COUNT(DISTINCT visitor_id) FROM analytics_events "
                    f"WHERE {date_clause} AND event = 'paper_download' AND source_kind = 'server' "
                    f"AND {browser_filter}",
                    date_params,
                ).fetchone()[0]
            )

            # 单条 SQL + 同只读快照同时统计 auth_open_uv 与同浏览器交集 registered_from_auth_uv，恒满足交集 <= 分母
            auth_reg_row = conn.execute(
                f"""
                SELECT
                    COUNT(DISTINCT a.visitor_id) AS auth_open_uv,
                    COUNT(DISTINCT CASE
                        WHEN EXISTS (
                            SELECT 1 FROM analytics_events r
                            WHERE {date_clause.replace('event_date', 'r.event_date')}
                              AND r.event = 'register_success'
                              AND r.source_kind = 'server'
                              AND r.visitor_id = a.visitor_id
                        ) THEN a.visitor_id
                    END) AS registered_from_auth_uv
                FROM analytics_events a
                WHERE {date_clause.replace('event_date', 'a.event_date')}
                  AND a.event = 'auth_open'
                  AND {_is_browser_visitor_sql('a.visitor_id')}
                """,
                date_params + date_params,
            ).fetchone()
            auth_open_uv = int(auth_reg_row["auth_open_uv"]) if auth_reg_row else 0
            registered_from_auth_uv = (
                int(auth_reg_row["registered_from_auth_uv"]) if auth_reg_row else 0
            )

            # 入口归因：同时统计 auth_open 点击/UV 与服务端 register_success 归因注册数
            from_rows = conn.execute(
                f"SELECT from_source, COUNT(*) AS clicks, COUNT(DISTINCT visitor_id) AS uv "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND event = 'auth_open' "
                f"AND from_source IS NOT NULL AND from_source <> '' AND {browser_filter} "
                f"GROUP BY from_source ORDER BY clicks DESC, uv DESC",
                date_params,
            ).fetchall()
            reg_from_rows = conn.execute(
                f"SELECT from_source, COUNT(*) AS regs "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND event = 'register_success' AND source_kind = 'server' "
                f"AND from_source IS NOT NULL AND from_source <> '' "
                f"GROUP BY from_source",
                date_params,
            ).fetchall()
            reg_from_map = {str(r["from_source"]): int(r["regs"]) for r in reg_from_rows}

            from_sources_map: dict[str, dict[str, Any]] = {}
            for r in from_rows:
                src = str(r["from_source"])
                from_sources_map[src] = {
                    "source": src,
                    "clicks": int(r["clicks"]),
                    "uv": int(r["uv"]),
                    "registrations": reg_from_map.get(src, 0),
                }
            for src, regs in reg_from_map.items():
                if src not in from_sources_map:
                    from_sources_map[src] = {
                        "source": src,
                        "clicks": 0,
                        "uv": 0,
                        "registrations": regs,
                    }
            from_sources = sorted(
                from_sources_map.values(),
                key=lambda item: (-item["clicks"], -item["registrations"], item["source"]),
            )

            daily_uv_rows = conn.execute(
                f"SELECT event_date, COUNT(DISTINCT visitor_id) AS uv "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND {browser_filter} "
                f"GROUP BY event_date ORDER BY event_date ASC",
                date_params,
            ).fetchall()
            daily_uv = {str(r["event_date"]): int(r["uv"]) for r in daily_uv_rows}

            daily_dl_rows = conn.execute(
                f"SELECT event_date, COUNT(*) AS cnt "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND event = 'paper_download' AND source_kind = 'server' "
                f"AND COALESCE(mode, 'attachment') = 'attachment' "
                f"GROUP BY event_date ORDER BY event_date ASC",
                date_params,
            ).fetchall()
            daily_downloads = {str(r["event_date"]): int(r["cnt"]) for r in daily_dl_rows}

            course_rows = conn.execute(
                f"SELECT course, COUNT(*) AS downloads, "
                f"COUNT(DISTINCT CASE WHEN {browser_filter} THEN visitor_id END) AS uv "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND event = 'paper_download' AND source_kind = 'server' "
                f"AND COALESCE(mode, 'attachment') = 'attachment' "
                f"AND course IS NOT NULL AND course <> '' "
                f"GROUP BY course ORDER BY downloads DESC, uv DESC LIMIT 10",
                date_params,
            ).fetchall()
            top_downloaded_courses = [
                {
                    "course": str(r["course"]),
                    "downloads": int(r["downloads"]),
                    "uv": int(r["uv"]),
                }
                for r in course_rows
            ]

            zero_rows = conn.execute(
                f"SELECT query_text, COUNT(*) AS searches, COUNT(DISTINCT visitor_id) AS uv "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND event = 'paper_search' AND zero_hit = 1 "
                f"AND query_text IS NOT NULL AND query_text <> '' AND {browser_filter} "
                f"GROUP BY query_text ORDER BY searches DESC, uv DESC LIMIT 10",
                date_params,
            ).fetchall()
            top_zero_hit_queries = [
                {
                    "query": str(r["query_text"]),
                    "searches": int(r["searches"]),
                    "uv": int(r["uv"]),
                }
                for r in zero_rows
            ]

            client_rows = conn.execute(
                f"SELECT client_type, COUNT(DISTINCT visitor_id) AS uv "
                f"FROM analytics_events "
                f"WHERE {date_clause} AND {browser_filter} "
                f"GROUP BY client_type ORDER BY uv DESC",
                date_params,
            ).fetchall()
            client_breakdown = [
                {"client_type": str(r["client_type"]), "uv": int(r["uv"])}
                for r in client_rows
            ]

        return {
            "analytics_since": analytics_since,
            "visitor_uv": visitor_uv,
            "papers_uv": papers_uv,
            "download_uv": download_uv,
            "download_count": download_count,
            "preview_count": preview_count,
            "download_and_preview_uv": download_and_preview_uv,
            "auth_open_uv": auth_open_uv,
            "registered_from_auth_uv": registered_from_auth_uv,
            "from_sources": from_sources,
            "daily_uv": daily_uv,
            "daily_downloads": daily_downloads,
            "top_downloaded_courses": top_downloaded_courses,
            "top_zero_hit_queries": top_zero_hit_queries,
            "client_breakdown": client_breakdown,
        }

    # ------------------------------------------------------------------
    # Agent 评测快照（eval_runs）读写
    # ------------------------------------------------------------------

    def insert_eval_run(
        self,
        *,
        run_date: str,
        suite: str,
        mode: str,
        trigger_source: str,
        label: str | None,
        git_commit: str | None,
        status: str,
        total_cases: int,
        passed_cases: int,
        failed_cases: int,
        duration_ms: int,
        summary: dict[str, Any],
        results: list[dict[str, Any]],
        created_by: str | None,
    ) -> EvalRunDetail:
        run_id = str(uuid.uuid4())
        created_at = _now_iso()
        summary_json = json.dumps(summary, ensure_ascii=False)
        results_json = json.dumps(results, ensure_ascii=False)
        if len(results_json.encode("utf-8")) > MAX_EVAL_RESULTS_BYTES:
            raise ValueError("评测明细序列化体积超过上限。")
        with self._open(write=True) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    """
                    INSERT INTO eval_runs (
                        id, created_at, run_date, suite, mode, trigger_source,
                        label, git_commit, status, total_cases, passed_cases,
                        failed_cases, duration_ms, summary_json, results_json, created_by
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        created_at,
                        run_date,
                        suite,
                        mode,
                        trigger_source,
                        label,
                        git_commit,
                        status,
                        total_cases,
                        passed_cases,
                        failed_cases,
                        duration_ms,
                        summary_json,
                        results_json,
                        created_by,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        pass_rate = round(passed_cases / total_cases, 4) if total_cases > 0 else None
        return EvalRunDetail(
            id=run_id,
            created_at=created_at,
            run_date=run_date,
            suite=suite,  # type: ignore[arg-type]
            mode=mode,  # type: ignore[arg-type]
            trigger_source=trigger_source,  # type: ignore[arg-type]
            label=label,
            git_commit=git_commit,
            status=status,  # type: ignore[arg-type]
            total_cases=total_cases,
            passed_cases=passed_cases,
            failed_cases=failed_cases,
            pass_rate=pass_rate,
            duration_ms=duration_ms,
            summary=summary,
            results=results,
        )

    def list_eval_runs(
        self,
        *,
        suite: str | None = None,
        limit: int = 20,
    ) -> tuple[list[EvalRunSummary], int]:
        if not self._db_path.is_file():
            return [], 0
        where = "WHERE suite = ?" if suite else ""
        params: list[Any] = [suite] if suite else []
        with self._open(write=False) as conn:
            total = int(
                conn.execute(
                    f"SELECT COUNT(*) FROM eval_runs {where}", params
                ).fetchone()[0]
            )
            rows = conn.execute(
                f"SELECT * FROM eval_runs {where} ORDER BY created_at DESC LIMIT ?",
                [*params, limit],
            ).fetchall()
        return [self._row_to_summary(row) for row in rows], total

    def get_eval_run(self, run_id: str) -> EvalRunDetail | None:
        if not self._db_path.is_file():
            return None
        with self._open(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM eval_runs WHERE id = ?", (run_id,)
            ).fetchone()
        if row is None:
            return None
        summary_obj = self._row_to_summary(row)
        try:
            parsed = json.loads(row["results_json"])
            results = parsed if isinstance(parsed, list) else []
        except Exception:
            results = []
        return EvalRunDetail(**summary_obj.model_dump(), results=results)

    def latest_eval_runs(self, *, limit: int = 10) -> list[EvalRunSummary]:
        items, _ = self.list_eval_runs(limit=limit)
        return items

    @staticmethod
    def _row_to_summary(row: sqlite3.Row) -> EvalRunSummary:
        total = int(row["total_cases"])
        passed = int(row["passed_cases"])
        try:
            parsed_summary = json.loads(row["summary_json"])
            summary = parsed_summary if isinstance(parsed_summary, dict) else {}
        except Exception:
            summary = {}
        return EvalRunSummary(
            id=str(row["id"]),
            created_at=str(row["created_at"]),
            run_date=str(row["run_date"]),
            suite=row["suite"],
            mode=row["mode"],
            trigger_source=row["trigger_source"],
            label=row["label"],
            git_commit=row["git_commit"],
            status=row["status"],
            total_cases=total,
            passed_cases=passed,
            failed_cases=int(row["failed_cases"]),
            pass_rate=round(passed / total, 4) if total > 0 else None,
            duration_ms=int(row["duration_ms"]),
            summary=summary,
        )


# ---------------------------------------------------------------------------
# 有界后台异步写入队列（隔离 SQLite 写锁，绝不阻塞 FastAPI 事件循环）
# ---------------------------------------------------------------------------


class AnalyticsWriteQueue:
    """单工作线程 + 有界内存队列；队满静默丢弃，不反压主业务。"""

    def __init__(self, maxsize: int = 2048) -> None:
        self._queue: queue.Queue[tuple[Path, dict[str, Any]]] = queue.Queue(maxsize=maxsize)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _ensure_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(
                target=self._run,
                name="hhu-analytics-writer",
                daemon=True,
            )
            t.start()
            self._thread = t

    def enqueue(self, analytics_db_path: Path, event_kwargs: dict[str, Any]) -> bool:
        self._ensure_worker()
        try:
            self._queue.put_nowait((Path(analytics_db_path), event_kwargs))
            return True
        except queue.Full:
            return False

    def flush(self, timeout: float = 3.0) -> None:
        """等待当前队列中所有已入队事件完成落盘（供关闭钩子与测试使用）。"""

        deadline = time.monotonic() + timeout
        while self._queue.unfinished_tasks > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

    def _run(self) -> None:
        while True:
            db_path, kwargs = self._queue.get()
            try:
                AnalyticsRepository(db_path).insert_event(**kwargs)
            except Exception:
                logger.debug("后台写入 analytics_events 失败（静默忽略）", exc_info=True)
            finally:
                self._queue.task_done()


ANALYTICS_WRITE_QUEUE = AnalyticsWriteQueue(maxsize=2048)
