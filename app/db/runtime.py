"""学习库运行时统一存储句柄（StoreHandle）与显式方言事务复用边界。

设计约束：
- 一个 StoreHandle 实例只能绑定单个 SQLite 文件路径或单个 PostgreSQL DatabaseBackend，
  结构上禁止跨库混用；
- 兼容既有 Path 构造入参（经 ``coerce_store_handle`` 统一封装）；
- 支持将外层连接/事务透传给同一后端的业务操作（校验同方言后以 SAVEPOINT 复用，不跨库）；
- 不做 SQL 全局正则改写、不造通用 ORM；各仓库显式区分 SQLite 与 PostgreSQL 方言差异。
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from typing import Any, Callable, Iterator, TypeVar
import uuid

from app.db.backend import (
    DatabaseBackend,
    DatabaseError,
    DatabaseIntegrityError,
    Dialect,
    classify_pg_error,
    classify_sqlite_error,
    run_with_pg_retry,
)

T = TypeVar("T")
StoreTarget = "StoreHandle | Path | str"
DEFAULT_SQLITE_TIMEOUT = 5.0


@dataclass(frozen=True)
class StoreHandle:
    """强约束的不可变学习库句柄：二选一绑定 SQLite 路径或 PostgreSQL 连接池。"""

    db_path: Path | None = None
    backend: DatabaseBackend | None = None

    def __post_init__(self) -> None:
        has_sqlite = self.db_path is not None
        has_pg = self.backend is not None
        if has_sqlite == has_pg:
            raise ValueError("StoreHandle 必须且只能绑定一个后端（db_path 或 backend）。")
        if has_sqlite and not isinstance(self.db_path, Path):
            object.__setattr__(self, "db_path", Path(self.db_path))

    @classmethod
    def for_sqlite(cls, db_path: Path | str) -> "StoreHandle":
        return cls(db_path=Path(db_path))

    @classmethod
    def for_postgres(cls, backend: DatabaseBackend) -> "StoreHandle":
        return cls(backend=backend)

    @property
    def dialect(self) -> Dialect:
        return "postgres" if self.backend is not None else "sqlite"

    @property
    def is_postgres(self) -> bool:
        return self.backend is not None

    @property
    def placeholder(self) -> str:
        return "%s" if self.backend is not None else "?"

    @property
    def scope_key(self) -> tuple[Any, ...]:
        """当前存储实例的唯一作用域标识，用于进程内幂等/任务表防跨库碰撞。"""

        if self.backend is not None:
            return ("postgres", id(self.backend), self.backend.safe_dsn)
        assert self.db_path is not None
        return ("sqlite", str(self.db_path.resolve()))

    def assert_same_backend(self, conn: Any) -> None:
        """校验外层传入连接属于当前 StoreHandle 绑定的同一数据库/连接池，防跨库混传。"""

        raw_conn = unwrap_conn(conn)
        if self.backend is not None:
            if not self.backend.owns_connection(raw_conn):
                raise TypeError("StoreHandle 绑定 PostgreSQL，拒绝复用非本池连接。")
            return

        if not isinstance(raw_conn, sqlite3.Connection):
            raise TypeError("StoreHandle 绑定 SQLite，拒绝复用非 SQLite 连接。")
        assert self.db_path is not None
        rows = raw_conn.execute("PRAGMA database_list").fetchall()
        main_file = ""
        for row in rows:
            name = row["name"] if isinstance(row, sqlite3.Row) else row[1]
            if name == "main":
                main_file = str((row["file"] if isinstance(row, sqlite3.Row) else row[2]) or "")
                break
        if not main_file:
            raise TypeError("外部 SQLite 连接不是文件库，拒绝跨库复用。")
        if Path(main_file).resolve() != self.db_path.resolve():
            raise TypeError("外部 SQLite 连接指向其他数据库文件，拒绝跨库复用。")

    def _open_sqlite(
        self,
        *,
        timeout: float = DEFAULT_SQLITE_TIMEOUT,
        require_file: bool = False,
    ) -> sqlite3.Connection:
        assert self.db_path is not None
        if require_file and not self.db_path.is_file():
            raise sqlite3.OperationalError("SQLite 数据库文件不存在。")
        conn = sqlite3.connect(self.db_path, timeout=timeout)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        return conn

    @contextmanager
    def read_conn(
        self,
        existing: Any | None = None,
        *,
        timeout: float = DEFAULT_SQLITE_TIMEOUT,
        require_sqlite_file: bool = False,
    ) -> Iterator[Any]:
        """获取只读/查询连接；传入 existing 时校验同后端并直接复用且不关闭。"""

        if existing is not None:
            self.assert_same_backend(existing)
            yield unwrap_conn(existing)
            return
        if self.backend is not None:
            with self.backend.connection() as conn:
                yield conn
            return
        conn = self._open_sqlite(timeout=timeout, require_file=require_sqlite_file)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_tx(
        self,
        existing: Any | None = None,
        *,
        timeout: float = DEFAULT_SQLITE_TIMEOUT,
        require_sqlite_file: bool = False,
        read_committed: bool = True,
    ) -> Iterator[Any]:
        """开启短写事务；若传入外层连接则以同后端 SAVEPOINT 嵌套复用。"""

        if existing is not None:
            self.assert_same_backend(existing)
            raw_existing = unwrap_conn(existing)
            if self.backend is not None:
                with self.backend.transaction(existing=raw_existing) as conn:
                    yield conn
                return
            sp_name = f"sp_{uuid.uuid4().hex[:12]}"
            raw_existing.execute(f"SAVEPOINT {sp_name}")
            try:
                yield raw_existing
            except BaseException:
                try:
                    raw_existing.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    raw_existing.execute(f"RELEASE SAVEPOINT {sp_name}")
                except sqlite3.Error:
                    pass
                raise
            else:
                raw_existing.execute(f"RELEASE SAVEPOINT {sp_name}")
            return

        if self.backend is not None:
            with self.backend.transaction() as conn:
                if read_committed:
                    conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                yield conn
            return

        conn = self._open_sqlite(timeout=timeout, require_file=require_sqlite_file)
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.commit()
            except BaseException:
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                raise
        finally:
            conn.close()

    def run_write_tx(
        self,
        fn: Callable[[Any], T],
        *,
        existing: Any | None = None,
        timeout: float = DEFAULT_SQLITE_TIMEOUT,
        require_sqlite_file: bool = False,
        read_committed: bool = True,
        retry: bool = True,
        max_retries: int = 3,
    ) -> T:
        """执行纯 DB 短写事务；仅在无外层连接的 PG 路径对 40001/40P01 有界重试。"""

        if existing is not None or not self.is_postgres or not retry:
            with self.write_tx(
                existing=existing,
                timeout=timeout,
                require_sqlite_file=require_sqlite_file,
                read_committed=read_committed,
            ) as conn:
                return fn(conn)

        def _once() -> T:
            with self.write_tx(read_committed=read_committed) as conn:
                return fn(conn)

        return run_with_pg_retry(_once, max_retries=max_retries)


def coerce_store_handle(target: StoreHandle | Path | str) -> StoreHandle:
    """兼容旧 Path/str 入参，统一收敛为不可变 StoreHandle。"""

    if isinstance(target, StoreHandle):
        return target
    return StoreHandle.for_sqlite(Path(target))


def first_col(row: Any) -> Any:
    """兼容 sqlite3.Row（下标访问）与 psycopg dict_row（字典访问）读取单列结果。"""

    if row is None:
        return None
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]


def is_integrity_error(exc: BaseException) -> bool:
    return isinstance(exc, (sqlite3.IntegrityError, DatabaseIntegrityError))


def normalize_integrity_error(exc: BaseException) -> DatabaseIntegrityError | None:
    if isinstance(exc, DatabaseIntegrityError):
        return exc
    if isinstance(exc, sqlite3.IntegrityError):
        mapped = classify_sqlite_error(exc)
        if isinstance(mapped, DatabaseIntegrityError):
            return mapped
    return None


def is_storage_error(exc: BaseException) -> bool:
    return isinstance(exc, (sqlite3.Error, DatabaseError, OSError))


def qmark_to_pyformat(sql: str) -> str:
    """按 SQL 词法将 DB-API qmark（?）参数占位符转为 psycopg pyformat（%s）。

    仅扫描词法状态（跳过单引号字面量、双引号标识符与 SQL 注释）：
    - 注释与引号外出现的 ``?`` 转为 ``%s``；
    - 任何位置出现的字面量 ``%`` 转为 ``%%``，防止 psycopg 对 ``LIKE '%x%'`` 误解析；
    - 不改写任何 SQL 语法或函数名。
    """

    out: list[str] = []
    n = len(sql)
    i = 0
    in_single = False
    in_double = False
    in_line_comment = False
    in_block_comment = False
    while i < n:
        ch = sql[i]
        if in_line_comment:
            if ch == "%":
                out.append("%%")
            else:
                out.append(ch)
            if ch == "\n":
                in_line_comment = False
            i += 1
            continue
        if in_block_comment:
            if ch == "*" and i + 1 < n and sql[i + 1] == "/":
                out.append("*/")
                in_block_comment = False
                i += 2
                continue
            out.append("%%" if ch == "%" else ch)
            i += 1
            continue
        if in_single:
            if ch == "'" and i + 1 < n and sql[i + 1] == "'":
                out.append("''")
                i += 2
                continue
            if ch == "'":
                in_single = False
                out.append(ch)
            elif ch == "%":
                out.append("%%")
            else:
                out.append(ch)
            i += 1
            continue
        if in_double:
            if ch == '"' and i + 1 < n and sql[i + 1] == '"':
                out.append('""')
                i += 2
                continue
            if ch == '"':
                in_double = False
                out.append(ch)
            elif ch == "%":
                out.append("%%")
            else:
                out.append(ch)
            i += 1
            continue

        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            in_line_comment = True
            out.append("--")
            i += 2
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            in_block_comment = True
            out.append("/*")
            i += 2
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue
        if ch == "?":
            out.append("%s")
            i += 1
            continue
        if ch == "%":
            out.append("%%")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


class DialectConn:
    """轻量 psycopg 连接适配器：仅适配 qmark 参数占位符，不隐藏事务边界。"""

    def __init__(self, raw: Any) -> None:
        self._raw = raw

    @property
    def raw(self) -> Any:
        return self._raw

    @property
    def is_postgres(self) -> bool:
        return True

    def execute(self, sql: str, params: Any = None) -> Any:
        pg_sql = qmark_to_pyformat(sql)
        try:
            if params is None:
                return self._raw.execute(pg_sql)
            return self._raw.execute(
                pg_sql, tuple(params) if isinstance(params, list) else params
            )
        except DatabaseError:
            raise
        except Exception as exc:
            mapped = classify_pg_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    def executemany(self, sql: str, seq_of_params: Any) -> Any:
        pg_sql = qmark_to_pyformat(sql)
        try:
            with self._raw.cursor() as cur:
                cur.executemany(pg_sql, seq_of_params)
                return cur
        except DatabaseError:
            raise
        except Exception as exc:
            mapped = classify_pg_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise

    def __getattr__(self, item: str) -> Any:
        return getattr(self._raw, item)


def unwrap_conn(conn: Any) -> Any:
    return conn._raw if isinstance(conn, DialectConn) else conn


def wrap_conn(conn: Any) -> Any:
    if isinstance(conn, (sqlite3.Connection, DialectConn)):
        return conn
    return DialectConn(conn)


def is_pg_conn(conn: Any) -> bool:
    return not isinstance(unwrap_conn(conn), sqlite3.Connection)
