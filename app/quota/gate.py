"""模型与图片用量的双库（SQLite / PostgreSQL）记账门禁。

SQLite 下“检查 + 追加”在 ``BEGIN IMMEDIATE`` 事务内完成；
PostgreSQL 下通过 ``READ COMMITTED`` 短事务与固定顺序事务级咨询锁完成
（平台模式先全站日锁后账号日锁；个人模式仅账号日锁；图片与密钥验证各用账号日锁）。
用量记录只追加，不更新、不删除；日期按北京时间自然日计算。
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from app.db.backend import (
    DatabaseError,
    QuotaLimitExceeded,
    advisory_lock_key,
)
from app.db.runtime import StoreHandle, coerce_store_handle, first_col, is_storage_error
from app.quota.errors import (
    ImageQuotaExceeded,
    ModelQuotaExceeded,
    QuotaStorageError,
)

BEIJING = timezone(timedelta(hours=8))
CONNECT_TIMEOUT_SECONDS = 5.0


def beijing_now(now: datetime | None = None) -> datetime:
    return (now or datetime.now(timezone.utc)).astimezone(BEIJING)


def beijing_day(now: datetime | None = None) -> date:
    return beijing_now(now).date()


def next_reset_at(now: datetime | None = None) -> datetime:
    today = beijing_day(now)
    return datetime.combine(today + timedelta(days=1), time.min, tzinfo=BEIJING)


@dataclass(frozen=True)
class UsageLimits:
    model_requests: int
    site_requests: int
    images: int
    personal_model_requests: int = 300
    personal_key_verifications: int = 10
    standard_model_requests: int = 10


class UsageGate:
    """按登录账号与计费来源检查并记录用量（支持 SQLite 与 PostgreSQL）。"""

    def __init__(
        self,
        db_path: Path | StoreHandle,
        *,
        limits: UsageLimits,
        now_fn: Callable[[], datetime] | None = None,
        unlimited_owner_id: str | None = None,
    ) -> None:
        self._store = coerce_store_handle(db_path)
        self._db_path = self._store.db_path
        self._limits = limits
        self._unlimited_owner_id = unlimited_owner_id
        self._now = now_fn or (lambda: datetime.now(timezone.utc))

    @property
    def store(self) -> StoreHandle:
        return self._store

    @property
    def personal_model_limit(self) -> int:
        return self._limits.personal_model_requests

    @property
    def personal_key_verify_limit(self) -> int:
        return self._limits.personal_key_verifications

    # ------------------------------------------------------------------
    # 连接（保留 _open 兼容既有 SQLite 钩子与压测子类）
    # ------------------------------------------------------------------
    def _open(self) -> sqlite3.Connection:
        if self._store.db_path is None:
            raise QuotaStorageError()
        try:
            connection = sqlite3.connect(
                self._store.db_path, timeout=CONNECT_TIMEOUT_SECONDS
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
        except (sqlite3.Error, OSError) as exc:
            raise QuotaStorageError() from exc
        return connection

    def _user_limit(self, connection: Any, owner_id: str, day: str) -> int:
        p = self._store.placeholder
        row = connection.execute(
            f"SELECT daily_requests, expires_on FROM model_quota_overrides WHERE owner_id = {p}",
            (owner_id,),
        ).fetchone()
        if row is not None and row["daily_requests"] is not None:
            expires = row["expires_on"]
            if expires is None or str(expires) >= day:
                return int(row["daily_requests"])
        account = connection.execute(
            f"SELECT account_tier FROM users WHERE id = {p}", (owner_id,)
        ).fetchone()
        if account is not None and account["account_tier"] == "standard":
            return self._limits.standard_model_requests
        return self._limits.model_requests

    def _user_image_limit(self, connection: Any, owner_id: str, day: str) -> int:
        p = self._store.placeholder
        row = connection.execute(
            f"SELECT daily_images, expires_on FROM model_quota_overrides WHERE owner_id = {p}",
            (owner_id,),
        ).fetchone()
        if row is not None and row["daily_images"] is not None:
            expires = row["expires_on"]
            if expires is None or str(expires) >= day:
                return int(row["daily_images"])
        return self._limits.images

    # ------------------------------------------------------------------
    # 模型请求
    # ------------------------------------------------------------------
    def has_model_budget(
        self,
        owner_id: str,
        *,
        billing_source: str = "platform",
        min_remaining: int = 2,
    ) -> bool:
        """只读检查剩余模型请求额度是否满足最低余量（用于压缩前为主回答预留额度）。"""

        if owner_id == self._unlimited_owner_id:
            return True
        now = self._now()
        day = beijing_day(now).isoformat()
        p = self._store.placeholder

        def _check(connection: Any) -> bool:
            if billing_source == "personal":
                personal_used = self._count(
                    connection,
                    f"owner_id = {p} AND usage_date = {p} AND billing_source = 'personal'",
                    (owner_id, day),
                )
                return (self._limits.personal_model_requests - personal_used) >= min_remaining
            user_limit = self._user_limit(connection, owner_id, day)
            user_used = self._count(
                connection,
                f"owner_id = {p} AND usage_date = {p} AND billing_source = 'platform'",
                (owner_id, day),
            )
            if (user_limit - user_used) < min_remaining:
                return False
            site_used = self._site_count(connection, day)
            return (self._limits.site_requests - site_used) >= min_remaining

        try:
            if self._store.is_postgres:
                with self._store.read_conn() as connection:
                    return _check(connection)
            connection = self._open()
            try:
                return _check(connection)
            finally:
                connection.close()
        except (sqlite3.Error, DatabaseError, QuotaStorageError):
            # 额度库异常时保守跳过压缩，把后续判定交给主请求路径。
            return False

    def ensure_available(
        self, owner_id: str, *, billing_source: str = "platform"
    ) -> None:
        """只读预检；真正的封顶仍由 acquire_model_request 的事务决定。"""

        source = "personal" if billing_source == "personal" else "platform"
        now = self._now()
        day = beijing_day(now).isoformat()
        if self._store.is_postgres:
            try:
                with self._store.read_conn() as connection:
                    self._check_model_limits(
                        connection, owner_id, day, now, billing_source=source
                    )
            except ModelQuotaExceeded:
                raise
            except (DatabaseError, OSError) as exc:
                raise QuotaStorageError() from exc
            return

        connection = self._open()
        try:
            self._check_model_limits(
                connection, owner_id, day, now, billing_source=source
            )
        except sqlite3.Error as exc:
            raise QuotaStorageError() from exc
        finally:
            connection.close()

    async def ensure_available_async(
        self, owner_id: str, *, billing_source: str = "platform"
    ) -> None:
        """在工作线程中执行只读额度预检，避免阻塞 asyncio 事件循环。"""

        await asyncio.to_thread(
            self.ensure_available, owner_id, billing_source=billing_source
        )

    def _check_model_limits(
        self,
        connection: Any,
        owner_id: str,
        day: str,
        now: datetime,
        *,
        billing_source: str = "platform",
    ) -> None:
        p = self._store.placeholder
        if billing_source == "personal":
            if owner_id == self._unlimited_owner_id:
                return
            personal_limit = self._limits.personal_model_requests
            personal_used = self._count(
                connection,
                f"owner_id = {p} AND usage_date = {p} AND billing_source = 'personal'",
                (owner_id, day),
            )
            if personal_used >= personal_limit:
                raise ModelQuotaExceeded(
                    "personal", personal_limit, personal_used, next_reset_at(now)
                )
            return

        if owner_id == self._unlimited_owner_id:
            return
        user_limit = self._user_limit(connection, owner_id, day)
        user_used = self._count(
            connection,
            f"owner_id = {p} AND usage_date = {p} AND billing_source = 'platform'",
            (owner_id, day),
        )
        if user_used >= user_limit:
            raise ModelQuotaExceeded("user", user_limit, user_used, next_reset_at(now))
        site_limit = self._limits.site_requests
        site_used = self._site_count(connection, day)
        if site_used >= site_limit:
            raise ModelQuotaExceeded("site", site_limit, site_used, next_reset_at(now))

    def _site_count(self, connection: Any, day: str) -> int:
        owner_id = self._unlimited_owner_id
        if self._store.is_postgres:
            return self._count(
                connection,
                "usage_date = %s AND billing_source = 'platform' "
                "AND (%s::text IS NULL OR owner_id <> %s::text)",
                (day, owner_id, owner_id),
            )
        return self._count(
            connection,
            "usage_date = ? AND billing_source = 'platform' AND (? IS NULL OR owner_id <> ?)",
            (day, owner_id, owner_id),
        )

    @staticmethod
    def _count(connection: Any, where: str, params: tuple[object, ...]) -> int:
        row = connection.execute(
            f"SELECT COUNT(*) AS n FROM model_usage_events WHERE kind = 'model_request' AND {where}",
            params,
        ).fetchone()
        val = first_col(row)
        return int(val) if val is not None else 0

    def acquire_model_request(
        self,
        owner_id: str,
        *,
        conversation_id: str | None = None,
        request_id: str | None = None,
        billing_source: str = "platform",
    ) -> None:
        """发送前记账。事务失败时停止发送，不返回“放行”。"""

        source = "personal" if billing_source == "personal" else "platform"
        if self._store.is_postgres:
            assert self._store.backend is not None
            latest_now: list[datetime] = [self._now()]

            def _clock() -> tuple[str, str]:
                current = self._now()
                latest_now[0] = current
                return (
                    beijing_day(current).isoformat(),
                    current.astimezone(timezone.utc).isoformat(),
                )

            init_day, init_created_at = _clock()
            try:
                self._store.backend.acquire_model_request_tx(
                    owner_id=owner_id,
                    day=init_day,
                    created_at=init_created_at,
                    billing_source=source,
                    user_limit=self._limits.model_requests,
                    site_limit=self._limits.site_requests,
                    personal_limit=self._limits.personal_model_requests,
                    unlimited_owner_id=self._unlimited_owner_id,
                    conversation_id=conversation_id,
                    request_id=request_id,
                    user_limit_resolver=self._user_limit,
                    clock_fn=_clock,
                )
            except QuotaLimitExceeded as exc:
                raise ModelQuotaExceeded(
                    exc.scope, exc.limit, exc.used, next_reset_at(latest_now[0])
                ) from exc
            except DatabaseError as exc:
                raise QuotaStorageError() from exc
            return

        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            # 等锁期间可能已经跨过北京时间零点；在取得写锁后重新读取时间，
            # 避免用前一天已满的额度拒绝新一天的第一条请求。
            now = self._now()
            day = beijing_day(now).isoformat()
            self._check_model_limits(
                connection, owner_id, day, now, billing_source=source
            )
            connection.execute(
                """
                INSERT INTO model_usage_events (
                    owner_id, usage_date, created_at, kind,
                    conversation_id, request_id, billing_source
                ) VALUES (?, ?, ?, 'model_request', ?, ?, ?)
                """,
                (
                    owner_id,
                    day,
                    now.astimezone(timezone.utc).isoformat(),
                    conversation_id,
                    request_id,
                    source,
                ),
            )
            connection.commit()
        except (ModelQuotaExceeded, ImageQuotaExceeded):
            connection.rollback()
            raise
        except sqlite3.Error as exc:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            raise QuotaStorageError() from exc
        finally:
            connection.close()

    async def acquire_model_request_async(
        self,
        owner_id: str,
        *,
        conversation_id: str | None = None,
        request_id: str | None = None,
        billing_source: str = "platform",
    ) -> None:
        """在工作线程中执行发送前扣额短事务，避免阻塞事件循环。"""

        await asyncio.to_thread(
            self.acquire_model_request,
            owner_id,
            conversation_id=conversation_id,
            request_id=request_id,
            billing_source=billing_source,
        )

    def personal_key_verify_used_today(self, owner_id: str) -> int:
        now = self._now()
        day = beijing_day(now).isoformat()
        p = self._store.placeholder
        if self._store.is_postgres:
            try:
                with self._store.read_conn() as connection:
                    row = connection.execute(
                        f"SELECT COUNT(*) AS n FROM model_usage_events "
                        f"WHERE kind = 'personal_key_verify' AND owner_id = {p} AND usage_date = {p}",
                        (owner_id, day),
                    ).fetchone()
                    return int(first_col(row) or 0)
            except DatabaseError as exc:
                raise QuotaStorageError() from exc

        connection = self._open()
        try:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM model_usage_events "
                "WHERE kind = 'personal_key_verify' AND owner_id = ? AND usage_date = ?",
                (owner_id, day),
            ).fetchone()
            return int(first_col(row) or 0)
        except sqlite3.Error as exc:
            raise QuotaStorageError() from exc
        finally:
            connection.close()

    def acquire_personal_key_verify(self, owner_id: str) -> None:
        """发送个人 API Key 验证请求前检查每日验证限流并记录。"""

        if self._store.is_postgres:
            class _VerifyDayRolledOver(Exception):
                pass

            for _roll in range(2):
                init_day = beijing_day(self._now()).isoformat()

                def _op(connection: Any) -> None:
                    lock_key = advisory_lock_key("quota:verify", owner_id, init_day)
                    connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
                    now = self._now()
                    day = beijing_day(now).isoformat()
                    if day != init_day:
                        raise _VerifyDayRolledOver()
                    if owner_id != self._unlimited_owner_id:
                        limit = self._limits.personal_key_verifications
                        row = connection.execute(
                            "SELECT COUNT(*) AS n FROM model_usage_events "
                            "WHERE kind = 'personal_key_verify' AND owner_id = %s AND usage_date = %s",
                            (owner_id, day),
                        ).fetchone()
                        used = int(first_col(row) or 0)
                        if used >= limit:
                            raise ModelQuotaExceeded(
                                "personal_key_verify", limit, used, next_reset_at(now)
                            )
                    connection.execute(
                        """
                        INSERT INTO model_usage_events (
                            owner_id, usage_date, created_at, kind, billing_source
                        ) VALUES (%s, %s, %s, 'personal_key_verify', 'personal')
                        """,
                        (owner_id, day, now.astimezone(timezone.utc).isoformat()),
                    )

                try:
                    self._store.run_write_tx(_op, read_committed=True)
                    return
                except _VerifyDayRolledOver:
                    continue
                except ModelQuotaExceeded:
                    raise
                except DatabaseError as exc:
                    raise QuotaStorageError() from exc
            raise QuotaStorageError()

        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            now = self._now()
            day = beijing_day(now).isoformat()
            if owner_id != self._unlimited_owner_id:
                limit = self._limits.personal_key_verifications
                row = connection.execute(
                    "SELECT COUNT(*) AS n FROM model_usage_events "
                    "WHERE kind = 'personal_key_verify' AND owner_id = ? AND usage_date = ?",
                    (owner_id, day),
                ).fetchone()
                used = int(first_col(row) or 0)
                if used >= limit:
                    raise ModelQuotaExceeded(
                        "personal_key_verify", limit, used, next_reset_at(now)
                    )
            connection.execute(
                """
                INSERT INTO model_usage_events (
                    owner_id, usage_date, created_at, kind, billing_source
                ) VALUES (?, ?, ?, 'personal_key_verify', 'personal')
                """,
                (owner_id, day, now.astimezone(timezone.utc).isoformat()),
            )
            connection.commit()
        except ModelQuotaExceeded:
            connection.rollback()
            raise
        except sqlite3.Error as exc:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            raise QuotaStorageError() from exc
        finally:
            connection.close()

    async def acquire_personal_key_verify_async(self, owner_id: str) -> None:
        """在工作线程中执行个人 API Key 验证前限流记账。"""

        await asyncio.to_thread(self.acquire_personal_key_verify, owner_id)

    # ------------------------------------------------------------------
    # 图片（复用调用方已开启的外层写事务）
    # ------------------------------------------------------------------
    def check_and_insert_image(self, connection: Any, owner_id: str) -> None:
        """在调用方已经开启的写事务内检查并追加一张图片用量（失败随外层回滚）。"""

        self._store.assert_same_backend(connection)
        now = self._now()
        day = beijing_day(now).isoformat()
        p = self._store.placeholder
        if self._store.is_postgres:
            # 守界：若外层事务隔离级别非 READ COMMITTED，先尝试切换；
            # 若外层已取旧快照无法切换（25001），拒绝在旧快照上做不安全并发扣额。
            iso_row = connection.execute("SHOW transaction_isolation").fetchone()
            iso = str(first_col(iso_row) or "").lower()
            if iso != "read committed":
                try:
                    connection.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
                except Exception as exc:
                    raise QuotaStorageError() from exc

            lock_key = advisory_lock_key("quota:image", owner_id, day)
            connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))
            # 等锁期间若跨过北京时间零点，按新日追加取锁并用新日计数（同账号按日升序防死锁）
            post_now = self._now()
            post_day = beijing_day(post_now).isoformat()
            if post_day != day:
                day = post_day
                now = post_now
                new_lock_key = advisory_lock_key("quota:image", owner_id, day)
                connection.execute("SELECT pg_advisory_xact_lock(%s)", (new_lock_key,))
            else:
                now = post_now

        if owner_id != self._unlimited_owner_id:
            limit = self._user_image_limit(connection, owner_id, day)
            row = connection.execute(
                f"SELECT COUNT(*) AS n FROM model_usage_events "
                f"WHERE kind = 'image_upload' AND owner_id = {p} AND usage_date = {p}",
                (owner_id, day),
            ).fetchone()
            used = int(first_col(row) or 0)
            if used >= limit:
                raise ImageQuotaExceeded(limit, used, next_reset_at(now))
        connection.execute(
            f"""
            INSERT INTO model_usage_events (
                owner_id, usage_date, created_at, kind
            ) VALUES ({p}, {p}, {p}, 'image_upload')
            """,
            (owner_id, day, now.astimezone(timezone.utc).isoformat()),
        )

    # ------------------------------------------------------------------
    # 查询与运营
    # ------------------------------------------------------------------
    def snapshot(self, owner_id: str) -> dict[str, object]:
        now = self._now()
        day = beijing_day(now).isoformat()
        p = self._store.placeholder

        def _query(connection: Any) -> dict[str, object]:
            unlimited = owner_id == self._unlimited_owner_id
            user_limit = None if unlimited else self._user_limit(connection, owner_id, day)
            image_limit = None if unlimited else self._user_image_limit(connection, owner_id, day)
            personal_limit = None if unlimited else self._limits.personal_model_requests
            user_used = self._count(
                connection,
                f"owner_id = {p} AND usage_date = {p} AND billing_source = 'platform'",
                (owner_id, day),
            )
            personal_used = self._count(
                connection,
                f"owner_id = {p} AND usage_date = {p} AND billing_source = 'personal'",
                (owner_id, day),
            )
            site_exhausted = not unlimited and self._site_count(connection, day) >= self._limits.site_requests
            image_row = connection.execute(
                f"SELECT COUNT(*) AS n FROM model_usage_events "
                f"WHERE kind = 'image_upload' AND owner_id = {p} AND usage_date = {p}",
                (owner_id, day),
            ).fetchone()
            image_used = int(first_col(image_row) or 0)
            active = connection.execute(
                f"SELECT 1 FROM user_active_turns WHERE owner_id = {p} LIMIT 1",
                (owner_id,),
            ).fetchone()
            settings_row = connection.execute(
                f"SELECT billing_mode, encrypted_api_key FROM user_model_settings WHERE owner_id = {p}",
                (owner_id,),
            ).fetchone()
            billing_mode = (
                "personal"
                if settings_row is not None and settings_row["billing_mode"] == "personal"
                else "platform"
            )
            has_personal_key = bool(
                settings_row is not None and settings_row["encrypted_api_key"]
            )
            return {
                "date": day,
                "reset_at": next_reset_at(now).isoformat(),
                "billing_mode": billing_mode,
                "has_personal_key": has_personal_key,
                "requests": {
                    "limit": user_limit,
                    "used": user_used,
                    "remaining": None if user_limit is None else max(0, user_limit - user_used),
                },
                "personal_requests": {
                    "limit": personal_limit,
                    "used": personal_used,
                    "remaining": None if personal_limit is None else max(0, personal_limit - personal_used),
                },
                "site_exhausted": site_exhausted,
                "images": {
                    "limit": image_limit,
                    "used": image_used,
                    "remaining": None if image_limit is None else max(0, image_limit - image_used),
                },
                "active_turn": active is not None,
            }

        if self._store.is_postgres:
            try:
                with self._store.read_conn() as connection:
                    return _query(connection)
            except DatabaseError as exc:
                raise QuotaStorageError() from exc

        connection = self._open()
        try:
            return _query(connection)
        except sqlite3.Error as exc:
            raise QuotaStorageError() from exc
        finally:
            connection.close()

    def report(self, day: str | None = None) -> dict[str, object]:
        now = self._now()
        target = day or beijing_day(now).isoformat()
        p = self._store.placeholder

        def _query(connection: Any) -> tuple[list[Any], list[Any]]:
            rows = connection.execute(
                f"""
                SELECT owner_id, kind, billing_source, COUNT(*) AS used
                FROM model_usage_events
                WHERE usage_date = {p}
                GROUP BY owner_id, kind, billing_source
                ORDER BY owner_id, kind, billing_source
                """,
                (target,),
            ).fetchall()
            overrides = connection.execute(
                f"SELECT owner_id, daily_requests, daily_images, expires_on "
                f"FROM model_quota_overrides WHERE expires_on IS NULL OR expires_on >= {p}",
                (target,),
            ).fetchall()
            return rows, overrides

        if self._store.is_postgres:
            try:
                with self._store.read_conn() as connection:
                    rows, overrides = _query(connection)
            except DatabaseError as exc:
                raise QuotaStorageError() from exc
        else:
            connection = self._open()
            try:
                rows, overrides = _query(connection)
            except sqlite3.Error as exc:
                raise QuotaStorageError() from exc
            finally:
                connection.close()

        users: dict[str, dict[str, int]] = {}
        for row in rows:
            bucket = users.setdefault(
                str(row["owner_id"]),
                {
                    "platform_model_request": 0,
                    "personal_model_request": 0,
                    "image_upload": 0,
                    "personal_key_verify": 0,
                },
            )
            kind = str(row["kind"])
            source = str(row["billing_source"])
            if kind == "model_request":
                key = "personal_model_request" if source == "personal" else "platform_model_request"
                bucket[key] += int(row["used"])
            elif kind in bucket:
                bucket[kind] += int(row["used"])
        total_platform_models = sum(item["platform_model_request"] for item in users.values())
        total_personal_models = sum(item["personal_model_request"] for item in users.values())
        unlimited_models = users.get(self._unlimited_owner_id or "", {}).get("platform_model_request", 0)
        site_models = total_platform_models - unlimited_models
        site_images = sum(item["image_upload"] for item in users.values())
        return {
            "date": target,
            "reset_at": next_reset_at(now).isoformat(),
            "site": {
                "model_requests": {
                    "used": site_models,
                    "limit": self._limits.site_requests,
                    "remaining": max(0, self._limits.site_requests - site_models),
                },
                "unlimited_model_requests": unlimited_models,
                "images": site_images,
            },
            "personal": {
                "model_requests": total_personal_models,
                "daily_limit": self._limits.personal_model_requests,
            },
            "users": [
                {
                    "owner_id": owner_id,
                    "model_requests": item["platform_model_request"],
                    "personal_model_requests": item["personal_model_request"],
                    "personal_key_verifications": item["personal_key_verify"],
                    "images": item["image_upload"],
                    "limit": None if owner_id == self._unlimited_owner_id else self._limits.model_requests,
                    "personal_limit": None if owner_id == self._unlimited_owner_id else self._limits.personal_model_requests,
                    "image_limit": None if owner_id == self._unlimited_owner_id else self._limits.images,
                }
                for owner_id, item in sorted(users.items())
            ],
            "overrides": [dict(row) for row in overrides],
        }

    def set_override(
        self,
        owner_id: str,
        *,
        daily_requests: int | None,
        daily_images: int | None,
        expires_on: str,
    ) -> None:
        now = self._now().astimezone(timezone.utc).isoformat()
        p = self._store.placeholder

        def _op(connection: Any) -> None:
            connection.execute(
                f"""
                INSERT INTO model_quota_overrides (
                    owner_id, daily_requests, daily_images, expires_on, updated_at
                ) VALUES ({p}, {p}, {p}, {p}, {p})
                ON CONFLICT(owner_id) DO UPDATE SET
                    daily_requests = EXCLUDED.daily_requests,
                    daily_images = EXCLUDED.daily_images,
                    expires_on = EXCLUDED.expires_on,
                    updated_at = EXCLUDED.updated_at
                """,
                (owner_id, daily_requests, daily_images, expires_on, now),
            )

        if self._store.is_postgres:
            try:
                self._store.run_write_tx(_op)
            except DatabaseError as exc:
                raise QuotaStorageError() from exc
            return

        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            _op(connection)
            connection.commit()
        except sqlite3.Error as exc:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            raise QuotaStorageError() from exc
        finally:
            connection.close()

    def clear_override(self, owner_id: str) -> None:
        p = self._store.placeholder
        if self._store.is_postgres:
            try:
                self._store.run_write_tx(
                    lambda conn: conn.execute(
                        f"DELETE FROM model_quota_overrides WHERE owner_id = {p}",
                        (owner_id,),
                    )
                )
            except DatabaseError as exc:
                raise QuotaStorageError() from exc
            return

        connection = self._open()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "DELETE FROM model_quota_overrides WHERE owner_id = ?",
                (owner_id,),
            )
            connection.commit()
        except sqlite3.Error as exc:
            try:
                connection.rollback()
            except sqlite3.Error:
                pass
            raise QuotaStorageError() from exc
        finally:
            connection.close()


# ---------------------------------------------------------------------------
# 模块级异步兼容辅助函数（同时兼容真实 UsageGate 与仅实现同步方法的测试替身）
# ---------------------------------------------------------------------------


async def ensure_available_async(
    gate: object,
    owner_id: str,
    *,
    billing_source: str = "platform",
) -> None:
    """在工作线程中执行只读额度预检，兼容仅实现同步 ensure_available 的替身。"""

    async_fn = getattr(gate, "ensure_available_async", None)
    if billing_source == "personal":
        if callable(async_fn):
            await async_fn(owner_id, billing_source="personal")
        else:
            await asyncio.to_thread(
                getattr(gate, "ensure_available"),
                owner_id,
                billing_source="personal",
            )
    else:
        if callable(async_fn):
            await async_fn(owner_id)
        else:
            await asyncio.to_thread(getattr(gate, "ensure_available"), owner_id)


async def acquire_model_request_async(
    gate: object,
    owner_id: str,
    *,
    conversation_id: str | None = None,
    request_id: str | None = None,
    billing_source: str = "platform",
) -> None:
    """在工作线程中执行发送前扣额短事务，兼容同步替身。"""

    async_fn = getattr(gate, "acquire_model_request_async", None)
    if callable(async_fn):
        await async_fn(
            owner_id,
            conversation_id=conversation_id,
            request_id=request_id,
            billing_source=billing_source,
        )
    else:
        await asyncio.to_thread(
            getattr(gate, "acquire_model_request"),
            owner_id,
            conversation_id=conversation_id,
            request_id=request_id,
            billing_source=billing_source,
        )


async def acquire_personal_key_verify_async(
    gate: object,
    owner_id: str,
) -> None:
    """在工作线程中执行个人 API Key 验证前限流记账，兼容同步替身。"""

    async_fn = getattr(gate, "acquire_personal_key_verify_async", None)
    if callable(async_fn):
        await async_fn(owner_id)
    else:
        await asyncio.to_thread(
            getattr(gate, "acquire_personal_key_verify"), owner_id
        )
