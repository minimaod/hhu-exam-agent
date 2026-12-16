"""用户、邀请码和登录会话的双库（SQLite / PostgreSQL）读写。

注册事务顺序（F012 导师意见）：先验证并锁定邀请码，再插入用户，最后条件更新
邀请码为已使用。这样 ``used_by`` 外键指向的用户已经存在；用户名冲突时
回滚，邀请码仍可使用。
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, cast

from app.auth.email_verification import email_code_digest
from app.auth.errors import (
    AuthRateLimitedError,
    AuthStorageError,
    EmailCodeInvalidError,
    EmailConflictError,
    InvalidCredentialsError,
    InviteInvalidError,
    UsernameTakenError,
)
from app.auth.models import AccountTier, EmailPurpose, IssuedSession, User
from app.auth.passwords import normalize_username
from app.db.backend import DatabaseError, DatabaseIntegrityError, advisory_lock_key
from app.db.runtime import (
    StoreHandle,
    coerce_store_handle,
    first_col,
    normalize_integrity_error,
)

_STORAGE_MESSAGE = "账号数据暂时不可用，请稍后再试。"
_USER_COLUMNS = "id, username, created_at, disabled_at, email, email_verified_at, account_tier"
_INVALID_CODE = "验证码无效或已过期，请重新发送。"
EMAIL_CODE_TTL_SECONDS = 600
EMAIL_CODE_ATTEMPTS = 5


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _now_seconds() -> int:
    return int(time.time())


def _hash_secret(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _map_user_unique_error(exc: BaseException) -> BaseException | None:
    """将 SQLite / PG 的用户名或邮箱唯一约束冲突映射为既有业务异常。"""

    norm = normalize_integrity_error(exc)
    if norm is None or norm.kind != "unique":
        return None
    constraint = (norm.constraint or "").lower()
    raw_msg = str(exc).lower()
    if "users_username" in constraint or "username_normalized" in raw_msg or "users.username" in raw_msg:
        return UsernameTakenError("用户名已被使用。")
    if "users_email" in constraint or "users.email" in raw_msg or "(email)" in raw_msg:
        return EmailConflictError("该邮箱已被使用。")
    return None


class AuthRepository:
    def __init__(self, db_path: Path | StoreHandle) -> None:
        self._store = coerce_store_handle(db_path)
        self._db_path = self._store.db_path

    @property
    def db_path(self) -> Path | None:
        return self._db_path

    @property
    def store(self) -> StoreHandle:
        return self._store

    @contextmanager
    def _read(self) -> Iterator[Any]:
        try:
            with self._store.read_conn(require_sqlite_file=True) as conn:
                yield conn
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise AuthStorageError(_STORAGE_MESSAGE) from exc

    @contextmanager
    def _write(
        self, *, read_committed: bool = True, map_user_unique: bool = False
    ) -> Iterator[Any]:
        try:
            with self._store.write_tx(
                require_sqlite_file=True, read_committed=read_committed
            ) as conn:
                yield conn
        except (
            AuthRateLimitedError,
            EmailCodeInvalidError,
            EmailConflictError,
            InvalidCredentialsError,
            InviteInvalidError,
            UsernameTakenError,
            AuthStorageError,
        ):
            raise
        except (sqlite3.IntegrityError, DatabaseIntegrityError) as exc:
            if map_user_unique:
                mapped = _map_user_unique_error(exc)
                if mapped is not None:
                    raise mapped from exc
            raise AuthStorageError(_STORAGE_MESSAGE) from exc
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise AuthStorageError(_STORAGE_MESSAGE) from exc

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def find_user_by_username(self, username: str) -> User | None:
        normalized = normalize_username(username)
        p = self._store.placeholder
        with self._read() as connection:
            row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE username_normalized = {p}",
                (normalized,),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def find_user_by_id(self, user_id: str) -> User | None:
        p = self._store.placeholder
        with self._read() as connection:
            row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = {p}",
                (user_id,),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def list_users(self) -> list[User]:
        with self._read() as connection:
            rows = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [self._row_to_user(row) for row in rows]

    def find_user_by_email(self, email: str) -> User | None:
        p = self._store.placeholder
        with self._read() as connection:
            row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE email = {p} AND email_verified_at IS NOT NULL",
                (email,),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def _password_hash(self, user_id: str) -> str | None:
        p = self._store.placeholder
        with self._read() as connection:
            row = connection.execute(
                f"SELECT password_hash FROM users WHERE id = {p}", (user_id,)
            ).fetchone()
        return None if row is None else str(row["password_hash"])

    def get_password_hash(self, user_id: str) -> str | None:
        return self._password_hash(user_id)

    def _reserve_rates(
        self,
        connection: Any,
        now: int,
        rules: tuple[tuple[str, str, int, int], ...],
    ) -> tuple[int, ...]:
        p = self._store.placeholder
        rows = [(bucket, _hash_secret(key), limit, window) for bucket, key, limit, window in rules]
        if self._store.is_postgres:
            # 固定顺序加事务级咨询锁，防止多连接并发突破同一限流桶
            for bucket, key_digest, _, _ in sorted(rows, key=lambda x: (x[0], x[1])):
                lk = advisory_lock_key("auth:rate", bucket, key_digest)
                connection.execute("SELECT pg_advisory_xact_lock(%s)", (lk,))

        retry_after = 0
        for bucket, key_digest, limit, window in rows:
            row = connection.execute(
                f"SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM auth_rate_events "
                f"WHERE bucket = {p} AND key_digest = {p} AND created_at > {p}",
                (bucket, key_digest, now - window),
            ).fetchone()
            if int(row["n"]) >= limit:
                retry_after = max(retry_after, int(row["oldest"]) + window - now)
        if retry_after:
            raise AuthRateLimitedError(retry_after)
        connection.execute(
            f"DELETE FROM auth_rate_events WHERE created_at <= {p}", (now - 86400,)
        )
        ids: list[int] = []
        for bucket, key_digest, _, _ in rows:
            if self._store.is_postgres:
                inserted = connection.execute(
                    "INSERT INTO auth_rate_events(bucket, key_digest, created_at) "
                    "VALUES (%s, %s, %s) RETURNING id",
                    (bucket, key_digest, now),
                ).fetchone()
                ids.append(int(inserted["id"]))
            else:
                inserted = connection.execute(
                    "INSERT INTO auth_rate_events(bucket, key_digest, created_at) VALUES (?, ?, ?)",
                    (bucket, key_digest, now),
                )
                ids.append(int(inserted.lastrowid))
        return tuple(ids)

    def reserve_login(self, identifier: str, client_ip: str) -> tuple[int, ...]:
        with self._write(read_committed=True) as connection:
            return self._reserve_rates(
                connection,
                _now_seconds(),
                (
                    ("login-identity", identifier, 10, 900),
                    ("login-ip", client_ip, 30, 900),
                ),
            )

    def reserve_email_request(self, client_ip: str, *, sending: bool) -> None:
        rule = (
            ("email-human-ip", client_ip, 60, 3600)
            if sending
            else ("email-submit-ip", client_ip, 30, 900)
        )
        with self._write(read_committed=True) as connection:
            self._reserve_rates(connection, _now_seconds(), (rule,))

    def reserve_email_code(
        self,
        *,
        challenge_id: str,
        email: str,
        purpose: EmailPurpose,
        digest: str,
        client_ip: str,
        bind_user_id: str | None = None,
    ) -> bool:
        now = _now_seconds()
        p = self._store.placeholder
        user_id_match = (
            "user_id IS NOT DISTINCT FROM %s" if self._store.is_postgres else "user_id IS ?"
        )
        with self._write(read_committed=True) as connection:
            self._reserve_rates(
                connection,
                now,
                (
                    ("email-send-gap", email, 1, 60),
                    ("email-send-address", email, 5, 86400),
                    ("email-send-ip", client_ip, 20, 3600),
                ),
            )
            known = connection.execute(
                f"SELECT id, disabled_at, email_verified_at FROM users WHERE email = {p}",
                (email,),
            ).fetchone()
            user_id = None
            if purpose == "register" and known is not None:
                return False
            if purpose == "reset":
                if known is None or known["disabled_at"] is not None or not known["email_verified_at"]:
                    return False
                user_id = known["id"]
            if purpose == "bind":
                user = connection.execute(
                    f"SELECT email FROM users WHERE id = {p} AND disabled_at IS NULL",
                    (bind_user_id,),
                ).fetchone()
                if user is None or user["email"] is not None:
                    raise EmailConflictError("当前账号已有邮箱或不可绑定邮箱。")
                if known is not None:
                    return False
                user_id = bind_user_id
            connection.execute(
                f"DELETE FROM email_verification_codes WHERE expires_at <= {p}", (now,)
            )
            connection.execute(
                f"UPDATE email_verification_codes SET used_at = {p} "
                f"WHERE email = {p} AND purpose = {p} AND {user_id_match} AND used_at IS NULL",
                (now, email, purpose, user_id),
            )
            connection.execute(
                f"INSERT INTO email_verification_codes "
                f"(id, email, purpose, user_id, code_digest, created_at, expires_at) "
                f"VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p})",
                (challenge_id, email, purpose, user_id, digest, now, now + EMAIL_CODE_TTL_SECONDS),
            )
            return True

    def activate_email_code(self, challenge_id: str) -> None:
        now = _now_seconds()
        p = self._store.placeholder
        with self._write() as connection:
            connection.execute(
                f"UPDATE email_verification_codes SET sent_at = {p} "
                f"WHERE id = {p} AND expires_at > {p} AND used_at IS NULL AND sent_at IS NULL",
                (now, challenge_id, now),
            )

    @contextmanager
    def _consume_email_code(
        self,
        *,
        email: str,
        purpose: EmailPurpose,
        code: str,
        secret: str,
        user_id: str | None,
        map_user_unique: bool = False,
    ) -> Iterator[Any]:
        p = self._store.placeholder
        user_id_match = (
            "user_id IS NOT DISTINCT FROM %s" if self._store.is_postgres else "user_id IS ?"
        )
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""
        invalid_code = False

        with self._write(
            read_committed=True, map_user_unique=map_user_unique
        ) as connection:
            now = _now_seconds()
            challenge = connection.execute(
                f"SELECT id, code_digest FROM email_verification_codes WHERE email = {p} AND purpose = {p} "
                f"AND {user_id_match} AND sent_at IS NOT NULL AND expires_at > {p} AND used_at IS NULL "
                f"AND failed_attempts < {p} ORDER BY created_at DESC LIMIT 1{lock_suffix}",
                (email, purpose, user_id, now, EMAIL_CODE_ATTEMPTS),
            ).fetchone()
            if challenge is None:
                raise EmailCodeInvalidError(_INVALID_CODE)
            digest = email_code_digest(secret, challenge["id"], email, purpose, code)
            if not hmac.compare_digest(digest, challenge["code_digest"]):
                # 仍在持有当前写锁/行锁的同一事务内递增失败次数并随块退出原子提交
                connection.execute(
                    f"UPDATE email_verification_codes SET failed_attempts = failed_attempts + 1 WHERE id = {p}",
                    (challenge["id"],),
                )
                invalid_code = True
            else:
                yield connection
                connection.execute(
                    f"UPDATE email_verification_codes SET used_at = {p} WHERE id = {p}",
                    (now, challenge["id"]),
                )

        if invalid_code:
            raise EmailCodeInvalidError(_INVALID_CODE)

    def register_with_email(
        self, *, email: str, code: str, secret: str, username: str, password_hash: str
    ) -> User:
        timestamp = _now()
        user_id = str(uuid.uuid4())
        p = self._store.placeholder
        with self._consume_email_code(
            email=email,
            purpose="register",
            code=code,
            secret=secret,
            user_id=None,
            map_user_unique=True,
        ) as conn:
            normalized = normalize_username(username)
            if conn.execute(
                f"SELECT 1 FROM users WHERE username_normalized = {p}", (normalized,)
            ).fetchone():
                raise UsernameTakenError("用户名已被使用。")
            if conn.execute(
                f"SELECT 1 FROM users WHERE email = {p}", (email,)
            ).fetchone():
                raise EmailConflictError("该邮箱无法用于注册。")
            conn.execute(
                f"INSERT INTO users (id, username, username_normalized, password_hash, created_at, "
                f"email, email_verified_at, account_tier) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, 'standard')",
                (user_id, username, normalized, password_hash, timestamp, email, timestamp),
            )
        return User(
            user_id, username, timestamp, email=email, email_verified_at=timestamp, account_tier="standard"
        )

    def reset_password_with_email(
        self, *, email: str, code: str, secret: str, user_id: str, password_hash: str
    ) -> None:
        p = self._store.placeholder
        with self._consume_email_code(
            email=email, purpose="reset", code=code, secret=secret, user_id=user_id
        ) as conn:
            updated = conn.execute(
                f"UPDATE users SET password_hash = {p} WHERE id = {p} AND email = {p} "
                "AND email_verified_at IS NOT NULL AND disabled_at IS NULL",
                (password_hash, user_id, email),
            )
            if updated.rowcount != 1:
                raise EmailCodeInvalidError(_INVALID_CODE)
            conn.execute(
                f"UPDATE login_sessions SET revoked_at = {p} WHERE user_id = {p} AND revoked_at IS NULL",
                (_now(), user_id),
            )

    def bind_verified_email(
        self, *, email: str, code: str, secret: str, user_id: str, verified_password_hash: str
    ) -> User:
        p = self._store.placeholder
        with self._consume_email_code(
            email=email,
            purpose="bind",
            code=code,
            secret=secret,
            user_id=user_id,
            map_user_unique=True,
        ) as conn:
            if conn.execute(f"SELECT 1 FROM users WHERE email = {p}", (email,)).fetchone():
                raise EmailConflictError("该邮箱已绑定。")
            updated = conn.execute(
                f"UPDATE users SET email = {p}, email_verified_at = {p} WHERE id = {p} "
                f"AND disabled_at IS NULL AND email IS NULL AND password_hash = {p}",
                (email, _now(), user_id, verified_password_hash),
            )
            if updated.rowcount != 1:
                raise EmailConflictError("账号状态已变化，请重新登录后重试。")
            row = conn.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = {p}", (user_id,)
            ).fetchone()
            return self._row_to_user(row)

    # ------------------------------------------------------------------
    # 注册（邀请码原子消费）
    # ------------------------------------------------------------------
    def register_with_invite(
        self,
        *,
        invite_code: str,
        username: str,
        password_hash: str,
        user_id: str | None = None,
    ) -> User:
        """验证并锁定邀请码 → 插入用户 → 条件更新邀请码；任一步失败回滚。"""

        now = _now()
        code_digest = _hash_secret(invite_code.strip())
        normalized = normalize_username(username)
        new_id = user_id or str(uuid.uuid4())
        p = self._store.placeholder
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""

        with self._write(read_committed=True, map_user_unique=True) as connection:
            invite = connection.execute(
                f"SELECT id, used_at, expires_at FROM invite_codes "
                f"WHERE code_sha256 = {p}{lock_suffix}",
                (code_digest,),
            ).fetchone()
            if invite is None or invite["used_at"] is not None:
                raise InviteInvalidError("邀请码无效、已使用或已过期。")
            if invite["expires_at"] is not None and str(invite["expires_at"]) <= now:
                raise InviteInvalidError("邀请码无效、已使用或已过期。")

            exists = connection.execute(
                f"SELECT 1 FROM users WHERE username_normalized = {p}",
                (normalized,),
            ).fetchone()
            if exists is not None:
                raise UsernameTakenError("用户名已被使用。")

            connection.execute(
                f"""
                INSERT INTO users (
                    id, username, username_normalized, password_hash,
                    created_at, disabled_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, NULL)
                """,
                (new_id, username.strip(), normalized, password_hash, now),
            )

            cursor = connection.execute(
                f"""
                UPDATE invite_codes
                SET used_at = {p}, used_by = {p}
                WHERE id = {p}
                  AND used_at IS NULL
                  AND (expires_at IS NULL OR expires_at > {p})
                """,
                (now, new_id, invite["id"], now),
            )
            if cursor.rowcount != 1:
                raise InviteInvalidError("邀请码无效、已使用或已过期。")

            created_row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = {p}", (new_id,)
            ).fetchone()
            if created_row is None:
                raise AuthStorageError(_STORAGE_MESSAGE)
            return self._row_to_user(created_row)

    # ------------------------------------------------------------------
    # 邀请码
    # ------------------------------------------------------------------
    def create_invite(
        self,
        *,
        label: str | None = None,
        expires_in_days: int | None = None,
        created_by: str | None = None,
    ) -> tuple[str, str]:
        raw = secrets.token_urlsafe(24)
        invite_id = str(uuid.uuid4())
        now = _now()
        expires_at = None
        if expires_in_days is not None:
            expires_at = (
                datetime.now(timezone.utc) + timedelta(days=expires_in_days)
            ).isoformat()
        p = self._store.placeholder
        with self._write() as connection:
            connection.execute(
                f"""
                INSERT INTO invite_codes (
                    id, code_sha256, label, created_by, created_at,
                    expires_at, used_at, used_by
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, NULL, NULL)
                """,
                (
                    invite_id,
                    _hash_secret(raw),
                    label,
                    created_by,
                    now,
                    expires_at,
                ),
            )
        return invite_id, raw

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    def create_session(
        self,
        user_id: str,
        *,
        ttl_days: int,
        verified_password_hash: str | None = None,
        rate_reservations: tuple[int, ...] = (),
    ) -> IssuedSession:
        raw = secrets.token_urlsafe(32)
        now_dt = datetime.now(timezone.utc)
        expires_at = (now_dt + timedelta(days=ttl_days)).isoformat()
        p = self._store.placeholder
        pw_clause = (
            "(%s::text IS NULL OR password_hash = %s::text)"
            if self._store.is_postgres
            else "(? IS NULL OR password_hash = ?)"
        )
        with self._write() as connection:
            inserted = connection.execute(
                f"""
                INSERT INTO login_sessions (
                    id, user_id, token_sha256, created_at, expires_at,
                    revoked_at
                ) SELECT {p}, id, {p}, {p}, {p}, NULL FROM users
                  WHERE id = {p} AND disabled_at IS NULL AND {pw_clause}
                """,
                (
                    str(uuid.uuid4()),
                    _hash_secret(raw),
                    now_dt.isoformat(),
                    expires_at,
                    user_id,
                    verified_password_hash,
                    verified_password_hash,
                ),
            )
            if inserted.rowcount != 1:
                raise InvalidCredentialsError("用户名或密码错误。")
            if rate_reservations:
                for item in rate_reservations:
                    connection.execute(
                        f"DELETE FROM auth_rate_events WHERE id = {p} "
                        "AND bucket IN ('login-identity', 'login-ip')",
                        (item,),
                    )
        return IssuedSession(token=raw, expires_at=expires_at)

    def resolve_session(self, token: str) -> User | None:
        digest = _hash_secret(token)
        now = _now()
        p = self._store.placeholder
        with self._read() as connection:
            row = connection.execute(
                f"""
                SELECT u.id, u.username, u.created_at, u.disabled_at, u.email, u.email_verified_at, u.account_tier
                FROM login_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_sha256 = {p}
                  AND s.revoked_at IS NULL
                  AND s.expires_at > {p}
                  AND u.disabled_at IS NULL
                """,
                (digest, now),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def revoke_session(self, token: str) -> bool:
        digest = _hash_secret(token)
        now = _now()
        p = self._store.placeholder
        with self._write() as connection:
            cursor = connection.execute(
                f"UPDATE login_sessions SET revoked_at = {p} "
                f"WHERE token_sha256 = {p} AND revoked_at IS NULL",
                (now, digest),
            )
            return cursor.rowcount > 0

    def disable_user(self, username: str) -> User | None:
        normalized = normalize_username(username)
        now = _now()
        p = self._store.placeholder
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""
        with self._write() as connection:
            row = connection.execute(
                f"SELECT id FROM users WHERE username_normalized = {p}{lock_suffix}",
                (normalized,),
            ).fetchone()
            if row is None:
                return None
            uid = str(row["id"])
            connection.execute(
                f"UPDATE users SET disabled_at = {p} WHERE id = {p}",
                (now, uid),
            )
            connection.execute(
                f"UPDATE login_sessions SET revoked_at = {p} "
                f"WHERE user_id = {p} AND revoked_at IS NULL",
                (now, uid),
            )
            updated = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE id = {p}", (uid,)
            ).fetchone()
        return None if updated is None else self._row_to_user(updated)

    def prune_sessions(self, *, keep_days: int = 30) -> int:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=keep_days)
        ).isoformat()
        p = self._store.placeholder
        with self._write() as connection:
            cursor = connection.execute(
                f"DELETE FROM login_sessions WHERE expires_at < {p}", (cutoff,)
            )
            return int(cursor.rowcount)

    @staticmethod
    def _row_to_user(row: Any) -> User:
        return User(
            id=str(row["id"]),
            username=str(row["username"]),
            created_at=str(row["created_at"]),
            disabled_at=(
                str(row["disabled_at"]) if row["disabled_at"] is not None else None
            ),
            email=row["email"],
            email_verified_at=row["email_verified_at"],
            account_tier=cast(AccountTier, row["account_tier"]),
        )
