"""用户、邀请码和登录会话的 SQLite 读写。

注册事务顺序（F012 导师意见）：先验证邀请码，再插入用户，最后条件更新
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
from typing import Iterator, cast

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


class AuthRepository:
    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        if not self._db_path.is_file():
            raise AuthStorageError(_STORAGE_MESSAGE)
        try:
            connection = sqlite3.connect(self._db_path, timeout=5.0)
        except (sqlite3.Error, OSError) as exc:
            raise AuthStorageError(_STORAGE_MESSAGE) from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            yield connection
        except sqlite3.Error as exc:
            raise AuthStorageError(_STORAGE_MESSAGE) from exc
        finally:
            connection.close()

    @contextmanager
    def _write(self) -> Iterator[sqlite3.Connection]:
        with self._open() as connection:
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    # ------------------------------------------------------------------
    # 查询
    # ------------------------------------------------------------------
    def find_user_by_username(self, username: str) -> User | None:
        normalized = normalize_username(username)
        with self._open() as connection:
            row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users "
                "WHERE username_normalized = ?",
                (normalized,),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def find_user_by_id(self, user_id: str) -> User | None:
        with self._open() as connection:
            row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users "
                "WHERE id = ?",
                (user_id,),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def list_users(self) -> list[User]:
        with self._open() as connection:
            rows = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users "
                "ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [self._row_to_user(row) for row in rows]

    def find_user_by_email(self, email: str) -> User | None:
        with self._open() as connection:
            row = connection.execute(
                f"SELECT {_USER_COLUMNS} FROM users WHERE email = ? AND email_verified_at IS NOT NULL",
                (email,),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def _password_hash(self, user_id: str) -> str | None:
        with self._open() as connection:
            row = connection.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()
        return None if row is None else str(row["password_hash"])

    def get_password_hash(self, user_id: str) -> str | None:
        return self._password_hash(user_id)

    @staticmethod
    def _reserve_rates(
        connection: sqlite3.Connection,
        now: int,
        rules: tuple[tuple[str, str, int, int], ...],
    ) -> tuple[int, ...]:
        rows = [(bucket, _hash_secret(key), limit, window) for bucket, key, limit, window in rules]
        retry_after = 0
        for bucket, key_digest, limit, window in rows:
            row = connection.execute(
                "SELECT COUNT(*) AS n, MIN(created_at) AS oldest FROM auth_rate_events "
                "WHERE bucket = ? AND key_digest = ? AND created_at > ?",
                (bucket, key_digest, now - window),
            ).fetchone()
            if int(row["n"]) >= limit:
                retry_after = max(retry_after, int(row["oldest"]) + window - now)
        if retry_after:
            raise AuthRateLimitedError(retry_after)
        connection.execute("DELETE FROM auth_rate_events WHERE created_at <= ?", (now - 86400,))
        ids = []
        for bucket, key_digest, _, _ in rows:
            inserted = connection.execute(
                "INSERT INTO auth_rate_events(bucket, key_digest, created_at) VALUES (?, ?, ?)",
                (bucket, key_digest, now),
            )
            ids.append(int(inserted.lastrowid))
        return tuple(ids)

    def reserve_login(self, identifier: str, client_ip: str) -> tuple[int, ...]:
        with self._write() as connection:
            return self._reserve_rates(connection, _now_seconds(), (
                ("login-identity", identifier, 10, 900),
                ("login-ip", client_ip, 30, 900),
            ))

    def reserve_email_request(self, client_ip: str, *, sending: bool) -> None:
        rule = ("email-human-ip", client_ip, 60, 3600) if sending else ("email-submit-ip", client_ip, 30, 900)
        with self._write() as connection:
            self._reserve_rates(connection, _now_seconds(), (rule,))

    def reserve_email_code(
        self, *, challenge_id: str, email: str, purpose: EmailPurpose,
        digest: str, client_ip: str, bind_user_id: str | None = None,
    ) -> bool:
        now = _now_seconds()
        with self._write() as connection:
            self._reserve_rates(connection, now, (
                ("email-send-gap", email, 1, 60),
                ("email-send-address", email, 5, 86400),
                ("email-send-ip", client_ip, 20, 3600),
            ))
            known = connection.execute(
                "SELECT id, disabled_at, email_verified_at FROM users WHERE email = ?", (email,),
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
                    "SELECT email FROM users WHERE id = ? AND disabled_at IS NULL", (bind_user_id,),
                ).fetchone()
                if user is None or user["email"] is not None:
                    raise EmailConflictError("当前账号已有邮箱或不可绑定邮箱。")
                if known is not None:
                    return False
                user_id = bind_user_id
            connection.execute("DELETE FROM email_verification_codes WHERE expires_at <= ?", (now,))
            connection.execute(
                "UPDATE email_verification_codes SET used_at = ? "
                "WHERE email = ? AND purpose = ? AND user_id IS ? AND used_at IS NULL",
                (now, email, purpose, user_id),
            )
            connection.execute(
                "INSERT INTO email_verification_codes "
                "(id, email, purpose, user_id, code_digest, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (challenge_id, email, purpose, user_id, digest, now, now + EMAIL_CODE_TTL_SECONDS),
            )
            return True

    def activate_email_code(self, challenge_id: str) -> None:
        now = _now_seconds()
        with self._write() as connection:
            connection.execute(
                "UPDATE email_verification_codes SET sent_at = ? "
                "WHERE id = ? AND expires_at > ? AND used_at IS NULL AND sent_at IS NULL",
                (now, challenge_id, now),
            )

    @contextmanager
    def _consume_email_code(
        self, *, email: str, purpose: EmailPurpose, code: str, secret: str, user_id: str | None,
    ) -> Iterator[sqlite3.Connection]:
        with self._write() as connection:
            now = _now_seconds()
            challenge = connection.execute(
                "SELECT id, code_digest FROM email_verification_codes WHERE email = ? AND purpose = ? "
                "AND user_id IS ? AND sent_at IS NOT NULL AND expires_at > ? AND used_at IS NULL "
                "AND failed_attempts < ? ORDER BY created_at DESC LIMIT 1",
                (email, purpose, user_id, now, EMAIL_CODE_ATTEMPTS),
            ).fetchone()
            if challenge is None:
                raise EmailCodeInvalidError(_INVALID_CODE)
            digest = email_code_digest(secret, challenge["id"], email, purpose, code)
            if not hmac.compare_digest(digest, challenge["code_digest"]):
                connection.execute(
                    "UPDATE email_verification_codes SET failed_attempts = failed_attempts + 1 WHERE id = ?",
                    (challenge["id"],),
                )
                connection.commit()
                raise EmailCodeInvalidError(_INVALID_CODE)
            yield connection
            connection.execute(
                "UPDATE email_verification_codes SET used_at = ? WHERE id = ?", (now, challenge["id"]),
            )

    def register_with_email(
        self, *, email: str, code: str, secret: str, username: str, password_hash: str,
    ) -> User:
        timestamp = _now()
        user_id = str(uuid.uuid4())
        with self._consume_email_code(email=email, purpose="register", code=code, secret=secret, user_id=None) as conn:
            normalized = normalize_username(username)
            if conn.execute("SELECT 1 FROM users WHERE username_normalized = ?", (normalized,)).fetchone():
                raise UsernameTakenError("用户名已被使用。")
            if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                raise EmailConflictError("该邮箱无法用于注册。")
            conn.execute(
                "INSERT INTO users (id, username, username_normalized, password_hash, created_at, "
                "email, email_verified_at, account_tier) VALUES (?, ?, ?, ?, ?, ?, ?, 'standard')",
                (user_id, username, normalized, password_hash, timestamp, email, timestamp),
            )
        return User(user_id, username, timestamp, email=email, email_verified_at=timestamp, account_tier="standard")

    def reset_password_with_email(
        self, *, email: str, code: str, secret: str, user_id: str, password_hash: str,
    ) -> None:
        with self._consume_email_code(email=email, purpose="reset", code=code, secret=secret, user_id=user_id) as conn:
            updated = conn.execute(
                "UPDATE users SET password_hash = ? WHERE id = ? AND email = ? "
                "AND email_verified_at IS NOT NULL AND disabled_at IS NULL",
                (password_hash, user_id, email),
            )
            if updated.rowcount != 1:
                raise EmailCodeInvalidError(_INVALID_CODE)
            conn.execute(
                "UPDATE login_sessions SET revoked_at = ? WHERE user_id = ? AND revoked_at IS NULL",
                (_now(), user_id),
            )

    def bind_verified_email(
        self, *, email: str, code: str, secret: str, user_id: str, verified_password_hash: str,
    ) -> User:
        with self._consume_email_code(email=email, purpose="bind", code=code, secret=secret, user_id=user_id) as conn:
            if conn.execute("SELECT 1 FROM users WHERE email = ?", (email,)).fetchone():
                raise EmailConflictError("该邮箱已绑定。")
            updated = conn.execute(
                "UPDATE users SET email = ?, email_verified_at = ? WHERE id = ? "
                "AND disabled_at IS NULL AND email IS NULL AND password_hash = ?",
                (email, _now(), user_id, verified_password_hash),
            )
            if updated.rowcount != 1:
                raise EmailConflictError("账号状态已变化，请重新登录后重试。")
            row = conn.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE id = ?", (user_id,)).fetchone()
            return self._row_to_user(row)

    # ------------------------------------------------------------------
    # 注册
    # ------------------------------------------------------------------
    def register_with_invite(
        self,
        *,
        invite_code: str,
        username: str,
        password_hash: str,
        user_id: str | None = None,
    ) -> User:
        """验证邀请码 → 插入用户 → 条件更新邀请码；任一步失败回滚。"""

        now = _now()
        code_digest = _hash_secret(invite_code.strip())
        normalized = normalize_username(username)
        new_id = user_id or str(uuid.uuid4())

        with self._open() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                invite = connection.execute(
                    "SELECT id, used_at, expires_at FROM invite_codes "
                    "WHERE code_sha256 = ?",
                    (code_digest,),
                ).fetchone()
                if invite is None or invite["used_at"] is not None:
                    raise InviteInvalidError("邀请码无效、已使用或已过期。")
                if invite["expires_at"] is not None and str(
                    invite["expires_at"]
                ) <= now:
                    raise InviteInvalidError("邀请码无效、已使用或已过期。")

                exists = connection.execute(
                    "SELECT 1 FROM users WHERE username_normalized = ?",
                    (normalized,),
                ).fetchone()
                if exists is not None:
                    raise UsernameTakenError("用户名已被使用。")

                connection.execute(
                    """
                    INSERT INTO users (
                        id, username, username_normalized, password_hash,
                        created_at, disabled_at
                    ) VALUES (?, ?, ?, ?, ?, NULL)
                    """,
                    (new_id, username.strip(), normalized, password_hash, now),
                )
                cursor = connection.execute(
                    """
                    UPDATE invite_codes
                    SET used_at = ?, used_by = ?
                    WHERE id = ?
                      AND used_at IS NULL
                      AND (expires_at IS NULL OR expires_at > ?)
                    """,
                    (now, new_id, invite["id"], now),
                )
                if cursor.rowcount != 1:
                    raise InviteInvalidError("邀请码无效、已使用或已过期。")
                connection.commit()
            except (InviteInvalidError, UsernameTakenError):
                connection.rollback()
                raise
            except sqlite3.IntegrityError as exc:
                connection.rollback()
                message = str(exc).lower()
                if "username_normalized" in message or "users.username" in message:
                    raise UsernameTakenError("用户名已被使用。") from exc
                raise AuthStorageError(_STORAGE_MESSAGE) from exc
            except sqlite3.Error as exc:
                connection.rollback()
                raise AuthStorageError(_STORAGE_MESSAGE) from exc

        user = self.find_user_by_id(new_id)
        if user is None:
            raise AuthStorageError(_STORAGE_MESSAGE)
        return user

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
        with self._open() as connection:
            try:
                connection.execute(
                    """
                    INSERT INTO invite_codes (
                        id, code_sha256, label, created_by, created_at,
                        expires_at, used_at, used_by
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)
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
                connection.commit()
            except sqlite3.Error as exc:
                connection.rollback()
                raise AuthStorageError(_STORAGE_MESSAGE) from exc
        return invite_id, raw

    # ------------------------------------------------------------------
    # 会话
    # ------------------------------------------------------------------
    def create_session(
        self, user_id: str, *, ttl_days: int, verified_password_hash: str | None = None,
        rate_reservations: tuple[int, ...] = (),
    ) -> IssuedSession:
        raw = secrets.token_urlsafe(32)
        now_dt = datetime.now(timezone.utc)
        expires_at = (now_dt + timedelta(days=ttl_days)).isoformat()
        with self._open() as connection:
            try:
                inserted = connection.execute(
                    """
                    INSERT INTO login_sessions (
                        id, user_id, token_sha256, created_at, expires_at,
                        revoked_at
                    ) SELECT ?, id, ?, ?, ?, NULL FROM users
                      WHERE id = ? AND disabled_at IS NULL AND (? IS NULL OR password_hash = ?)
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
                    connection.executemany(
                        "DELETE FROM auth_rate_events WHERE id = ? AND bucket IN ('login-identity', 'login-ip')",
                        ((item,) for item in rate_reservations),
                    )
                connection.commit()
            except sqlite3.Error as exc:
                connection.rollback()
                raise AuthStorageError(_STORAGE_MESSAGE) from exc
        return IssuedSession(token=raw, expires_at=expires_at)

    def resolve_session(self, token: str) -> User | None:
        digest = _hash_secret(token)
        now = _now()
        with self._open() as connection:
            row = connection.execute(
                """
                SELECT u.id, u.username, u.created_at, u.disabled_at, u.email, u.email_verified_at, u.account_tier
                FROM login_sessions s
                JOIN users u ON u.id = s.user_id
                WHERE s.token_sha256 = ?
                  AND s.revoked_at IS NULL
                  AND s.expires_at > ?
                  AND u.disabled_at IS NULL
                """,
                (digest, now),
            ).fetchone()
        return None if row is None else self._row_to_user(row)

    def revoke_session(self, token: str) -> bool:
        digest = _hash_secret(token)
        now = _now()
        with self._open() as connection:
            try:
                cursor = connection.execute(
                    "UPDATE login_sessions SET revoked_at = ? "
                    "WHERE token_sha256 = ? AND revoked_at IS NULL",
                    (now, digest),
                )
                connection.commit()
            except sqlite3.Error as exc:
                connection.rollback()
                raise AuthStorageError(_STORAGE_MESSAGE) from exc
        return cursor.rowcount > 0

    def disable_user(self, username: str) -> User | None:
        user = self.find_user_by_username(username)
        if user is None:
            return None
        now = _now()
        with self._open() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    "UPDATE users SET disabled_at = ? WHERE id = ?",
                    (now, user.id),
                )
                connection.execute(
                    "UPDATE login_sessions SET revoked_at = ? "
                    "WHERE user_id = ? AND revoked_at IS NULL",
                    (now, user.id),
                )
                connection.commit()
            except sqlite3.Error as exc:
                connection.rollback()
                raise AuthStorageError(_STORAGE_MESSAGE) from exc
        return self.find_user_by_id(user.id)

    def prune_sessions(self, *, keep_days: int = 30) -> int:
        cutoff = (
            datetime.now(timezone.utc) - timedelta(days=keep_days)
        ).isoformat()
        with self._open() as connection:
            try:
                cursor = connection.execute(
                    "DELETE FROM login_sessions WHERE expires_at < ?", (cutoff,)
                )
                connection.commit()
            except sqlite3.Error as exc:
                connection.rollback()
                raise AuthStorageError(_STORAGE_MESSAGE) from exc
        return int(cursor.rowcount)

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> User:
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
