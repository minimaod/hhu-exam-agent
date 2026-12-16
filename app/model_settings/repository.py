"""个人模型配置的双库（SQLite / PostgreSQL）仓库。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.conversations.errors import ConversationStorageError
from app.db.backend import DatabaseError, advisory_lock_key
from app.db.runtime import StoreHandle, coerce_store_handle
from app.model_settings.models import BillingMode, UserModelSettingsRecord
from app.quota.errors import TurnInProgressError

CONNECT_TIMEOUT_SECONDS = 5.0
_BUSY_MESSAGE = "当前有正在执行的模型任务，请等待完成后再修改模型服务配置。"


def lock_account_settings_tx(conn: Any, owner_id: str) -> None:
    """PG 事务内按账号加事务级咨询锁，兼顾首行尚不存在时的并发写与按 owner 隔离。"""

    lk = advisory_lock_key("account:settings", owner_id)
    conn.execute("SELECT pg_advisory_xact_lock(%s)", (lk,))


class ModelSettingsRepository:
    def __init__(self, db_path: Path | StoreHandle) -> None:
        self._store = coerce_store_handle(db_path)
        self._db_path = self._store.db_path

    @property
    def store(self) -> StoreHandle:
        return self._store

    def _has_db_active_task(self, conn: Any, owner_id: str) -> bool:
        p = self._store.placeholder
        if conn.execute(
            f"SELECT 1 FROM user_active_turns WHERE owner_id = {p} LIMIT 1",
            (owner_id,),
        ).fetchone():
            return True
        if conn.execute(
            f"SELECT 1 FROM material_review_guides WHERE owner_id = {p} AND status = 'generating' LIMIT 1",
            (owner_id,),
        ).fetchone():
            return True
        if conn.execute(
            f"""
            SELECT 1 FROM material_artifacts
            WHERE owner_id = {p}
              AND (
                status = 'generating'
                OR notes_status = 'generating'
                OR quiz_status = 'generating'
                OR graph_status = 'generating'
              )
            LIMIT 1
            """,
            (owner_id,),
        ).fetchone():
            return True
        return False

    def has_active_task(self, owner_id: str) -> bool:
        try:
            with self._store.read_conn(timeout=CONNECT_TIMEOUT_SECONDS) as conn:
                return self._has_db_active_task(conn, owner_id)
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise ConversationStorageError("本地学习数据暂时不可用，请稍后再试。") from exc

    def release_orphan_turn_slots(self, tokens: list[str]) -> list[str]:
        if not tokens:
            return []
        p = self._store.placeholder

        def _op(conn: Any) -> list[str]:
            released: list[str] = []
            for token in tokens:
                cur = conn.execute(
                    f"DELETE FROM user_active_turns WHERE lease_token = {p}",
                    (token,),
                )
                if cur.rowcount:
                    released.append(token)
            return released

        try:
            return self._store.run_write_tx(_op, timeout=CONNECT_TIMEOUT_SECONDS)
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise ConversationStorageError("本地学习数据暂时不可用，请稍后再试。") from exc

    def get(self, owner_id: str) -> UserModelSettingsRecord:
        p = self._store.placeholder
        try:
            with self._store.read_conn(timeout=CONNECT_TIMEOUT_SECONDS) as conn:
                row = conn.execute(
                    f"""
                    SELECT owner_id, billing_mode, encrypted_api_key, key_id,
                           key_hint, credential_version, key_updated_at, updated_at
                    FROM user_model_settings
                    WHERE owner_id = {p}
                    """,
                    (owner_id,),
                ).fetchone()
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise ConversationStorageError("本地学习数据暂时不可用，请稍后再试。") from exc
        if row is None:
            return UserModelSettingsRecord(
                owner_id=owner_id,
                billing_mode="platform",
                encrypted_api_key=None,
                key_id=None,
                key_hint=None,
                credential_version=0,
                key_updated_at=None,
                updated_at=None,
            )
        mode: BillingMode = "personal" if row["billing_mode"] == "personal" else "platform"
        return UserModelSettingsRecord(
            owner_id=str(row["owner_id"]),
            billing_mode=mode,
            encrypted_api_key=row["encrypted_api_key"],
            key_id=row["key_id"],
            key_hint=row["key_hint"],
            credential_version=int(row["credential_version"]),
            key_updated_at=row["key_updated_at"],
            updated_at=row["updated_at"],
        )

    def save_encrypted_key(
        self,
        owner_id: str,
        *,
        encrypted_api_key: str,
        key_id: str,
        key_hint: str,
        expected_version: int | None = None,
        expected_updated_at: str | None = None,
        expected_billing_mode: BillingMode | None = None,
    ) -> UserModelSettingsRecord:
        """保存加密后的个人密钥；保持原 billing_mode 不变，credential_version + 1。

        若传入乐观锁参数，则仅在数据库状态未变更时落库，防止旧的验证请求晚到覆盖新设置。
        """

        from app.model_settings.errors import ModelSettingsConflictError

        now = datetime.now(timezone.utc).isoformat()
        p = self._store.placeholder
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""

        def _op(conn: Any) -> UserModelSettingsRecord:
            if self._store.is_postgres:
                lock_account_settings_tx(conn, owner_id)
            if self._has_db_active_task(conn, owner_id):
                raise TurnInProgressError(_BUSY_MESSAGE)
            existing = conn.execute(
                f"SELECT billing_mode, credential_version, updated_at "
                f"FROM user_model_settings WHERE owner_id = {p}{lock_suffix}",
                (owner_id,),
            ).fetchone()
            current_version = 0 if existing is None else int(existing["credential_version"])
            current_updated_at = None if existing is None else existing["updated_at"]
            current_mode: BillingMode = (
                "personal"
                if existing is not None and existing["billing_mode"] == "personal"
                else "platform"
            )
            if expected_version is not None and current_version != expected_version:
                raise ModelSettingsConflictError()
            if expected_updated_at is not None and current_updated_at != expected_updated_at:
                raise ModelSettingsConflictError()
            if expected_billing_mode is not None and current_mode != expected_billing_mode:
                raise ModelSettingsConflictError()

            if existing is None:
                mode: BillingMode = "platform"
                next_version = 1
                conn.execute(
                    f"""
                    INSERT INTO user_model_settings (
                        owner_id, billing_mode, encrypted_api_key, key_id,
                        key_hint, credential_version, key_updated_at, updated_at
                    ) VALUES ({p}, 'platform', {p}, {p}, {p}, 1, {p}, {p})
                    """,
                    (owner_id, encrypted_api_key, key_id, key_hint, now, now),
                )
            else:
                mode = current_mode
                next_version = current_version + 1
                conn.execute(
                    f"""
                    UPDATE user_model_settings
                    SET encrypted_api_key = {p},
                        key_id = {p},
                        key_hint = {p},
                        credential_version = {p},
                        key_updated_at = {p},
                        updated_at = {p}
                    WHERE owner_id = {p}
                    """,
                    (encrypted_api_key, key_id, key_hint, next_version, now, now, owner_id),
                )
            return UserModelSettingsRecord(
                owner_id=owner_id,
                billing_mode=mode,
                encrypted_api_key=encrypted_api_key,
                key_id=key_id,
                key_hint=key_hint,
                credential_version=next_version,
                key_updated_at=now,
                updated_at=now,
            )

        try:
            return self._store.run_write_tx(
                _op, timeout=CONNECT_TIMEOUT_SECONDS, read_committed=True
            )
        except (TurnInProgressError, ModelSettingsConflictError):
            raise
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise ConversationStorageError("保存个人密钥失败，请稍后重试。") from exc

    def set_billing_mode(
        self,
        owner_id: str,
        mode: BillingMode,
        *,
        require_key_for_personal: bool = True,
    ) -> UserModelSettingsRecord:
        now = datetime.now(timezone.utc).isoformat()
        p = self._store.placeholder
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""

        def _op(conn: Any) -> UserModelSettingsRecord:
            if self._store.is_postgres:
                lock_account_settings_tx(conn, owner_id)
            if self._has_db_active_task(conn, owner_id):
                raise TurnInProgressError(_BUSY_MESSAGE)
            existing = conn.execute(
                f"""
                SELECT billing_mode, encrypted_api_key, key_id, key_hint,
                       credential_version, key_updated_at
                FROM user_model_settings
                WHERE owner_id = {p}{lock_suffix}
                """,
                (owner_id,),
            ).fetchone()
            if mode == "personal" and require_key_for_personal:
                if existing is None or not existing["encrypted_api_key"]:
                    from app.model_settings.errors import PersonalKeyRequiredError

                    raise PersonalKeyRequiredError(
                        "请先配置并验证个人 DeepSeek API Key，再切换到个人 API 模式。"
                    )
            if existing is None:
                conn.execute(
                    f"""
                    INSERT INTO user_model_settings (
                        owner_id, billing_mode, encrypted_api_key, key_id,
                        key_hint, credential_version, key_updated_at, updated_at
                    ) VALUES ({p}, {p}, NULL, NULL, NULL, 0, NULL, {p})
                    """,
                    (owner_id, mode, now),
                )
                return UserModelSettingsRecord(
                    owner_id=owner_id,
                    billing_mode=mode,
                    encrypted_api_key=None,
                    key_id=None,
                    key_hint=None,
                    credential_version=0,
                    key_updated_at=None,
                    updated_at=now,
                )
            conn.execute(
                f"UPDATE user_model_settings SET billing_mode = {p}, updated_at = {p} WHERE owner_id = {p}",
                (mode, now, owner_id),
            )
            return UserModelSettingsRecord(
                owner_id=owner_id,
                billing_mode=mode,
                encrypted_api_key=existing["encrypted_api_key"],
                key_id=existing["key_id"],
                key_hint=existing["key_hint"],
                credential_version=int(existing["credential_version"]),
                key_updated_at=existing["key_updated_at"],
                updated_at=now,
            )

        try:
            return self._store.run_write_tx(
                _op, timeout=CONNECT_TIMEOUT_SECONDS, read_committed=True
            )
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise ConversationStorageError("切换模型计费模式失败，请稍后重试。") from exc

    def delete_personal_key(self, owner_id: str) -> UserModelSettingsRecord:
        """清除已保存密钥；若当前为 personal 模式，不自动回退 platform。"""

        now = datetime.now(timezone.utc).isoformat()
        p = self._store.placeholder
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""

        def _op(conn: Any) -> UserModelSettingsRecord:
            if self._store.is_postgres:
                lock_account_settings_tx(conn, owner_id)
            if self._has_db_active_task(conn, owner_id):
                raise TurnInProgressError(_BUSY_MESSAGE)
            existing = conn.execute(
                f"SELECT billing_mode, encrypted_api_key, credential_version "
                f"FROM user_model_settings WHERE owner_id = {p}{lock_suffix}",
                (owner_id,),
            ).fetchone()
            if existing is None:
                return UserModelSettingsRecord(
                    owner_id=owner_id,
                    billing_mode="platform",
                    encrypted_api_key=None,
                    key_id=None,
                    key_hint=None,
                    credential_version=0,
                    key_updated_at=None,
                    updated_at=None,
                )
            mode: BillingMode = "personal" if existing["billing_mode"] == "personal" else "platform"
            next_version = int(existing["credential_version"]) + (1 if existing["encrypted_api_key"] else 0)
            conn.execute(
                f"""
                UPDATE user_model_settings
                SET encrypted_api_key = NULL,
                    key_id = NULL,
                    key_hint = NULL,
                    credential_version = {p},
                    key_updated_at = NULL,
                    updated_at = {p}
                WHERE owner_id = {p}
                """,
                (next_version, now, owner_id),
            )
            return UserModelSettingsRecord(
                owner_id=owner_id,
                billing_mode=mode,
                encrypted_api_key=None,
                key_id=None,
                key_hint=None,
                credential_version=next_version,
                key_updated_at=None,
                updated_at=now,
            )

        try:
            return self._store.run_write_tx(
                _op, timeout=CONNECT_TIMEOUT_SECONDS, read_committed=True
            )
        except TurnInProgressError:
            raise
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise ConversationStorageError("删除个人密钥失败，请稍后重试。") from exc
