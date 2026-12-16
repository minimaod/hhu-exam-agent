"""学习库有界连接池、事务边界、固定锁顺序与 PG 冲突/重试原语。

设计约束：
- 有界连接池使用 ``psycopg_pool.ConnectionPool``，显式配置 ``min_size`` / ``max_size`` / ``timeout``；
  连接不可用时抛出明确的 ``DatabaseUnavailableError``（脱敏 DSN），绝不悄悄回退到其他库。
- 不做 SQL 宽泛正则转写；通过显式方言标记（``backend.dialect``）和集中事务原语处理差异。
- 发送前扣额锁顺序固定：平台模式先取全站自然日锁，再取账号自然日锁；个人模式只取账号自然日锁；
  锁均为事务级 ``pg_advisory_xact_lock``，提交或回滚自动释放，避免死锁与并发超卖。
- 短事务仅对 PostgreSQL 可重试冲突（``40001`` 序列化失败 / ``40P01`` 死锁）在事务外有界重试，
  回调内只允许包含确定性 DB 操作，不能包含模型或外部网络请求。
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import logging
import sqlite3
import struct
import threading
import time
from typing import Any, Callable, Iterator, Literal, TypeVar

from app.config import DatabaseConfigState, sanitize_database_url

logger = logging.getLogger(__name__)

Dialect = Literal["sqlite", "postgres"]
T = TypeVar("T")

_RETRYABLE_PG_SQLSTATES = frozenset({"40001", "40P01"})
_DEFAULT_MAX_RETRIES = 3
_DEFAULT_RETRY_BASE_SECONDS = 0.015


class DatabaseError(Exception):
    """存储层基础异常（不含敏感连接串）。"""


class DatabaseUnavailableError(DatabaseError):
    """连接池耗尽、数据库不可达或未配置。"""


class DatabaseIntegrityError(DatabaseError):
    """归一化的完整性约束冲突（唯一、外键、检查、非空）。"""

    def __init__(
        self,
        message: str,
        *,
        kind: Literal["unique", "foreign_key", "check", "not_null", "other"] = "other",
        constraint: str | None = None,
        sqlstate: str | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.constraint = constraint
        self.sqlstate = sqlstate


class DatabaseRetryExhaustedError(DatabaseError):
    """短事务重试耗尽仍遇序列化/死锁冲突。"""


def advisory_lock_key(namespace: str, *parts: str) -> int:
    """将确定性锁名映射为有符号 64 位整数，供 pg_advisory_xact_lock 使用。"""

    raw = "\x1f".join((namespace, *parts)).encode("utf-8")
    digest = hashlib.blake2b(raw, digest_size=8).digest()
    return struct.unpack(">q", digest)[0]


def acquire_quota_locks(
    conn: Any,
    *,
    day: str,
    owner_id: str,
    include_site: bool,
) -> None:
    """在当前 PostgreSQL 事务内按固定顺序获取发送前扣额锁。

    固定锁顺序：
    1. 平台模式（``include_site=True``）：先取 ``('quota:site', day)``，再取 ``('quota:user', owner_id, day)``；
    2. 个人模式（``include_site=False``）：只取 ``('quota:user', owner_id, day)``。
    """

    if include_site:
        site_key = advisory_lock_key("quota:site", day)
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (site_key,))
    user_key = advisory_lock_key("quota:user", owner_id, day)
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (user_key,))


def classify_pg_error(
    exc: BaseException, *, safe_dsn: str | None = None
) -> DatabaseError | None:
    """将 psycopg 异常归一化为内部存储异常，保留约束类型与 SQLSTATE。

    明确不吞掉 ``40001`` / ``40P01``（交由外层短事务重试），
    也不吞掉普通 Python 程序错误或业务异常。
    """

    sqlstate = getattr(exc, "sqlstate", None)
    if sqlstate in _RETRYABLE_PG_SQLSTATES:
        return None
    diag = getattr(exc, "diag", None)
    constraint = getattr(diag, "constraint_name", None) if diag is not None else None
    if sqlstate == "23505":
        return DatabaseIntegrityError(
            "唯一约束冲突。", kind="unique", constraint=constraint, sqlstate=sqlstate
        )
    if sqlstate == "23503":
        return DatabaseIntegrityError(
            "外键约束冲突。", kind="foreign_key", constraint=constraint, sqlstate=sqlstate
        )
    if sqlstate == "23514":
        return DatabaseIntegrityError(
            "检查约束冲突。", kind="check", constraint=constraint, sqlstate=sqlstate
        )
    if sqlstate == "23502":
        return DatabaseIntegrityError(
            "非空约束冲突。", kind="not_null", constraint=constraint, sqlstate=sqlstate
        )
    if sqlstate is not None and sqlstate.startswith("23"):
        return DatabaseIntegrityError(
            "数据库完整性约束冲突。", kind="other", constraint=constraint, sqlstate=sqlstate
        )
    if sqlstate is not None and sqlstate.startswith("08"):
        suffix = f"（{safe_dsn}）" if safe_dsn else ""
        return DatabaseUnavailableError(f"数据库连接不可用{suffix}。")

    try:
        import psycopg
    except ImportError:
        return None

    if isinstance(exc, (psycopg.OperationalError, psycopg.InterfaceError)):
        suffix = f"（{safe_dsn}）" if safe_dsn else ""
        return DatabaseUnavailableError(f"PostgreSQL 连接中断或不可用{suffix}。")
    if isinstance(exc, psycopg.Error):
        suffix = f"（{safe_dsn}）" if safe_dsn else ""
        return DatabaseError(f"PostgreSQL 执行失败{suffix}（{type(exc).__name__}）。")
    return None


def classify_sqlite_error(exc: sqlite3.Error) -> DatabaseError:
    if isinstance(exc, sqlite3.IntegrityError):
        msg = str(exc).lower()
        if "unique" in msg or "primary key" in msg:
            return DatabaseIntegrityError("唯一约束冲突。", kind="unique")
        if "foreign key" in msg:
            return DatabaseIntegrityError("外键约束冲突。", kind="foreign_key")
        if "check constraint" in msg:
            return DatabaseIntegrityError("检查约束冲突。", kind="check")
        if "not null" in msg:
            return DatabaseIntegrityError("非空约束冲突。", kind="not_null")
        return DatabaseIntegrityError("数据库完整性约束冲突。", kind="other")
    return DatabaseUnavailableError("SQLite 存储不可用。")


def run_with_pg_retry(
    fn: Callable[[], T],
    *,
    max_retries: int = _DEFAULT_MAX_RETRIES,
    base_delay_seconds: float = _DEFAULT_RETRY_BASE_SECONDS,
) -> T:
    """在事务外对 PostgreSQL 40001 / 40P01 冲突进行有界重试。

    ``fn`` 必须自行开启并提交/回滚完整短事务，且只包含确定性 DB 操作。
    """

    if max_retries < 1:
        raise ValueError("max_retries 必须大于等于 1。")
    last_exc: BaseException | None = None
    for attempt in range(1, max_retries + 1):
        try:
            return fn()
        except Exception as exc:
            sqlstate = getattr(exc, "sqlstate", None)
            if sqlstate not in _RETRYABLE_PG_SQLSTATES:
                raise
            last_exc = exc
            if attempt >= max_retries:
                break
            time.sleep(base_delay_seconds * attempt)
    raise DatabaseRetryExhaustedError(
        f"PostgreSQL 事务在重试 {max_retries} 次后仍遇并发冲突（SQLSTATE={getattr(last_exc, 'sqlstate', None)}）。"
    ) from last_exc


class DatabaseBackend:
    """有界 PostgreSQL 连接池封装（显式开关与连接复用）。"""

    def __init__(
        self,
        *,
        dsn: str,
        min_size: int = 2,
        max_size: int = 20,
        timeout: float = 5.0,
    ) -> None:
        if not dsn:
            raise DatabaseUnavailableError("缺少 PostgreSQL 连接地址（HHU_DATABASE_URL）。")
        if min_size < 1 or max_size < min_size or timeout <= 0:
            raise ValueError("PostgreSQL 连接池参数无效。")
        self._dsn = dsn
        self._safe_dsn = sanitize_database_url(dsn)
        self._min_size = min_size
        self._max_size = max_size
        self._timeout = timeout
        self._pool: Any | None = None
        self._checked_out_lock = threading.Lock()
        self._checked_out_conns: set[int] = set()

    def owns_connection(self, conn: Any) -> bool:
        """校验给定连接是否正由当前 DatabaseBackend 连接池借出。"""

        with self._checked_out_lock:
            return id(conn) in self._checked_out_conns

    @classmethod
    def from_config(cls, config: DatabaseConfigState) -> "DatabaseBackend":
        if config.error:
            raise DatabaseUnavailableError(config.error)
        if not config.database_url:
            raise DatabaseUnavailableError("未配置 PostgreSQL 连接地址（HHU_DATABASE_URL）。")
        return cls(
            dsn=config.database_url,
            min_size=config.pool_min_size,
            max_size=config.pool_max_size,
            timeout=config.pool_timeout_seconds,
        )

    @property
    def dialect(self) -> Dialect:
        return "postgres"

    @property
    def safe_dsn(self) -> str:
        return self._safe_dsn

    @property
    def pool_limits(self) -> dict[str, int | float]:
        return {
            "min_size": self._min_size,
            "max_size": self._max_size,
            "timeout": self._timeout,
        }

    def open(self) -> None:
        if self._pool is not None:
            return
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool, PoolTimeout
        except ImportError as exc:
            raise DatabaseUnavailableError(
                "未安装 psycopg[binary,pool]，无法连接 PostgreSQL。"
            ) from exc

        pool: Any | None = None
        try:
            pool = ConnectionPool(
                conninfo=self._dsn,
                min_size=self._min_size,
                max_size=self._max_size,
                timeout=self._timeout,
                kwargs={"row_factory": dict_row, "autocommit": False},
                open=True,
            )
            pool.wait(timeout=self._timeout)
        except PoolTimeout as exc:
            if pool is not None:
                try:
                    pool.close()
                except Exception:
                    pass
            raise DatabaseUnavailableError(
                f"连接 PostgreSQL 超时（{self._safe_dsn}）。"
            ) from exc
        except Exception as exc:
            if pool is not None:
                try:
                    pool.close()
                except Exception:
                    pass
            raise DatabaseUnavailableError(
                f"无法连接 PostgreSQL（{self._safe_dsn}）：{type(exc).__name__}"
            ) from exc
        self._pool = pool

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.close()
            finally:
                self._pool = None
                with self._checked_out_lock:
                    self._checked_out_conns.clear()

    def __enter__(self) -> "DatabaseBackend":
        self.open()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    @contextmanager
    def connection(self, existing: Any | None = None) -> Iterator[Any]:
        """借用池连接；若传入 ``existing`` 则校验归属后直接复用且不关闭。"""

        if existing is not None:
            if not self.owns_connection(existing):
                raise TypeError("外部 PostgreSQL 连接不属于当前 DatabaseBackend 实例。")
            yield existing
            return
        if self._pool is None:
            self.open()
        assert self._pool is not None
        from psycopg_pool import PoolTimeout

        try:
            with self._pool.connection(timeout=self._timeout) as conn:
                conn_id = id(conn)
                with self._checked_out_lock:
                    self._checked_out_conns.add(conn_id)
                try:
                    yield conn
                finally:
                    with self._checked_out_lock:
                        self._checked_out_conns.discard(conn_id)
        except PoolTimeout as exc:
            raise DatabaseUnavailableError(
                f"PostgreSQL 连接池已满，借用超时（{self._safe_dsn}）。"
            ) from exc
        except DatabaseError:
            raise
        except Exception as exc:
            mapped = classify_pg_error(exc, safe_dsn=self._safe_dsn)
            if mapped is not None:
                raise mapped from exc
            raise

    @contextmanager
    def transaction(self, existing: Any | None = None) -> Iterator[Any]:
        """开启短事务；若传入外层连接则在同一事务内以 SAVEPOINT 嵌套复用。"""

        with self.connection(existing=existing) as conn:
            try:
                with conn.transaction():
                    yield conn
            except DatabaseError:
                raise
            except Exception as exc:
                mapped = classify_pg_error(exc, safe_dsn=self._safe_dsn)
                if mapped is not None:
                    raise mapped from exc
                raise

    def run_tx(
        self,
        fn: Callable[[Any], T],
        *,
        existing: Any | None = None,
        retry: bool = True,
        max_retries: int = _DEFAULT_MAX_RETRIES,
    ) -> T:
        """执行短事务；外层连接复用时不重试（交由最外层事务决策）。"""

        if existing is not None or not retry:
            with self.transaction(existing=existing) as conn:
                return fn(conn)

        def _once() -> T:
            with self.transaction() as conn:
                return fn(conn)

        return run_with_pg_retry(_once, max_retries=max_retries)

    def acquire_model_request_tx(
        self,
        *,
        owner_id: str,
        day: str,
        created_at: str,
        billing_source: str,
        user_limit: int,
        site_limit: int,
        personal_limit: int,
        unlimited_owner_id: str | None = None,
        conversation_id: str | None = None,
        request_id: str | None = None,
        user_limit_resolver: Callable[[Any, str, str], int] | None = None,
        clock_fn: Callable[[], tuple[str, str]] | None = None,
    ) -> int:
        """在 PostgreSQL 单事务内执行固定锁顺序的发送前扣额记账，返回新记录 ID。

        平台模式先取全站日锁再取账号日锁；个人模式仅取账号日锁。
        若传入 ``clock_fn``（返回 ``(beijing_day_iso, utc_created_at_iso)``），则在取锁后
        重新确认自然日；若等锁期间跨过北京时间午夜，释放旧事务并按新日重锁记账（最多重锁 1 次）。
        超限时抛出 ``QuotaLimitExceeded`` 并回滚。
        """

        class _DayRolledOver(Exception):
            def __init__(self, next_day: str, next_created_at: str) -> None:
                self.next_day = next_day
                self.next_created_at = next_created_at

        source = "personal" if billing_source == "personal" else "platform"
        include_site = source == "platform" and owner_id != unlimited_owner_id

        cur_day = day
        cur_created_at = created_at
        for _roll in range(2):
            target_day = cur_day
            target_created_at = cur_created_at

            def _op(conn: Any) -> int:
                # 显式锁定 READ COMMITTED，避免 DB 默认 REPEATABLE READ 时在等待锁后读到旧快照
                conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                acquire_quota_locks(
                    conn, day=target_day, owner_id=owner_id, include_site=include_site
                )
                effective_created_at = target_created_at
                if clock_fn is not None:
                    post_day, post_created_at = clock_fn()
                    if post_day != target_day:
                        raise _DayRolledOver(post_day, post_created_at)
                    effective_created_at = post_created_at

                if owner_id != unlimited_owner_id:
                    if source == "personal":
                        row = conn.execute(
                            "SELECT COUNT(*) AS n FROM model_usage_events "
                            "WHERE kind = 'model_request' AND owner_id = %s "
                            "AND usage_date = %s AND billing_source = 'personal'",
                            (owner_id, target_day),
                        ).fetchone()
                        used = int(row["n"]) if row else 0
                        if used >= personal_limit:
                            raise QuotaLimitExceeded("personal", personal_limit, used)
                    else:
                        effective_user_limit = (
                            user_limit_resolver(conn, owner_id, target_day)
                            if user_limit_resolver is not None
                            else user_limit
                        )
                        u_row = conn.execute(
                            "SELECT COUNT(*) AS n FROM model_usage_events "
                            "WHERE kind = 'model_request' AND owner_id = %s "
                            "AND usage_date = %s AND billing_source = 'platform'",
                            (owner_id, target_day),
                        ).fetchone()
                        u_used = int(u_row["n"]) if u_row else 0
                        if u_used >= effective_user_limit:
                            raise QuotaLimitExceeded("user", effective_user_limit, u_used)
                        s_row = conn.execute(
                            "SELECT COUNT(*) AS n FROM model_usage_events "
                            "WHERE kind = 'model_request' AND usage_date = %s "
                            "AND billing_source = 'platform' "
                            "AND (%s::text IS NULL OR owner_id <> %s::text)",
                            (target_day, unlimited_owner_id, unlimited_owner_id),
                        ).fetchone()
                        s_used = int(s_row["n"]) if s_row else 0
                        if s_used >= site_limit:
                            raise QuotaLimitExceeded("site", site_limit, s_used)

                inserted = conn.execute(
                    """
                    INSERT INTO model_usage_events (
                        owner_id, usage_date, created_at, kind,
                        conversation_id, request_id, billing_source
                    ) VALUES (%s, %s, %s, 'model_request', %s, %s, %s)
                    RETURNING id
                    """,
                    (owner_id, target_day, effective_created_at, conversation_id, request_id, source),
                ).fetchone()
                return int(inserted["id"])

            try:
                return self.run_tx(_op)
            except _DayRolledOver as rolled:
                cur_day = rolled.next_day
                cur_created_at = rolled.next_created_at

        raise DatabaseError("扣额事务连续跨日重锁失败，请重试。")


class QuotaLimitExceeded(DatabaseError):
    """PG 扣额事务内触达个人/全站/个人 API 上限。"""

    def __init__(self, scope: str, limit: int, used: int) -> None:
        super().__init__(f"额度超限：{scope} ({used}/{limit})")
        self.scope = scope
        self.limit = limit
        self.used = used
