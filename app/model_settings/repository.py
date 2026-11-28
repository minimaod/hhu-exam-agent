"""个人模型配置的 SQLite 仓库。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from app.conversations.errors import ConversationStorageError
from app.model_settings.models import BillingMode, UserModelSettingsRecord
from app.quota.errors import TurnInProgressError

CONNECT_TIMEOUT_SECONDS = 5.0
_BUSY_MESSAGE = "当前有正在执行的模型任务，请等待完成后再修改模型服务配置。"


class ModelSettingsRepository:
    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)

    def _open(self) -> sqlite3.Connection:
        try:
            conn = sqlite3.connect(self._db_path, timeout=CONNECT_TIMEOUT_SECONDS)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            return conn
        except (sqlite3.Error, OSError) as exc:
            raise ConversationStorageError("本地学习数据暂时不可用，请稍后再试。") from exc

    @staticmethod
    def _has_db_active_task(conn: sqlite3.Connection, owner_id: str) -> bool:
        if conn.execute(
            "SELECT 1 FROM user_active_turns WHERE owner_id = ? LIMIT 1",
            (owner_id,),
        ).fetchone():
            return True
        if conn.execute(
            "SELECT 1 FROM material_review_guides WHERE owner_id = ? AND status = 'generating' LIMIT 1",
            (owner_id,),
        ).fetchone():
            return True
        if conn.execute(
            """
            SELECT 1 FROM material_artifacts
            WHERE owner_id = ?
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
        conn = self._open()
        try:
            return self._has_db_active_task(conn, owner_id)
        except sqlite3.Error as exc:
            raise ConversationStorageError("本地学习数据暂时不可用，请稍后再试。") from exc
        finally:
            conn.close()

    def release_orphan_turn_slots(self, tokens: list[str]) -> list[str]:
        if not tokens:
            return []
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            released: list[str] = []
            for token in tokens:
                cur = conn.execute(
                    "DELETE FROM user_active_turns WHERE lease_token = ?",
                    (token,),
                )
                if cur.rowcount:
                    released.append(token)
            conn.commit()
            return released
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise ConversationStorageError("本地学习数据暂时不可用，请稍后再试。") from exc
        finally:
            conn.close()

    def get(self, owner_id: str) -> UserModelSettingsRecord:
        conn = self._open()
        try:
            row = conn.execute(
                """
                SELECT owner_id, billing_mode, encrypted_api_key, key_id,
                       key_hint, credential_version, key_updated_at, updated_at
                FROM user_model_settings
                WHERE owner_id = ?
                """,
                (owner_id,),
            ).fetchone()
        except sqlite3.Error as exc:
            raise ConversationStorageError("本地学习数据暂时不可用，请稍后再试。") from exc
        finally:
            conn.close()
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
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if self._has_db_active_task(conn, owner_id):
                raise TurnInProgressError(_BUSY_MESSAGE)
            existing = conn.execute(
                "SELECT billing_mode, credential_version, updated_at FROM user_model_settings WHERE owner_id = ?",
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
                    """
                    INSERT INTO user_model_settings (
                        owner_id, billing_mode, encrypted_api_key, key_id,
                        key_hint, credential_version, key_updated_at, updated_at
                    ) VALUES (?, 'platform', ?, ?, ?, 1, ?, ?)
                    """,
                    (owner_id, encrypted_api_key, key_id, key_hint, now, now),
                )
            else:
                mode = current_mode
                next_version = current_version + 1
                conn.execute(
                    """
                    UPDATE user_model_settings
                    SET encrypted_api_key = ?,
                        key_id = ?,
                        key_hint = ?,
                        credential_version = ?,
                        key_updated_at = ?,
                        updated_at = ?
                    WHERE owner_id = ?
                    """,
                    (encrypted_api_key, key_id, key_hint, next_version, now, now, owner_id),
                )
            conn.commit()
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
        except (TurnInProgressError, ModelSettingsConflictError):
            conn.rollback()
            raise
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise ConversationStorageError("保存个人密钥失败，请稍后重试。") from exc
        finally:
            conn.close()

    def set_billing_mode(
        self,
        owner_id: str,
        mode: BillingMode,
        *,
        require_key_for_personal: bool = True,
    ) -> UserModelSettingsRecord:
        now = datetime.now(timezone.utc).isoformat()
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if self._has_db_active_task(conn, owner_id):
                raise TurnInProgressError(_BUSY_MESSAGE)
            existing = conn.execute(
                """
                SELECT billing_mode, encrypted_api_key, key_id, key_hint,
                       credential_version, key_updated_at
                FROM user_model_settings
                WHERE owner_id = ?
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
                    """
                    INSERT INTO user_model_settings (
                        owner_id, billing_mode, encrypted_api_key, key_id,
                        key_hint, credential_version, key_updated_at, updated_at
                    ) VALUES (?, ?, NULL, NULL, NULL, 0, NULL, ?)
                    """,
                    (owner_id, mode, now),
                )
                record = UserModelSettingsRecord(
                    owner_id=owner_id,
                    billing_mode=mode,
                    encrypted_api_key=None,
                    key_id=None,
                    key_hint=None,
                    credential_version=0,
                    key_updated_at=None,
                    updated_at=now,
                )
            else:
                conn.execute(
                    "UPDATE user_model_settings SET billing_mode = ?, updated_at = ? WHERE owner_id = ?",
                    (mode, now, owner_id),
                )
                record = UserModelSettingsRecord(
                    owner_id=owner_id,
                    billing_mode=mode,
                    encrypted_api_key=existing["encrypted_api_key"],
                    key_id=existing["key_id"],
                    key_hint=existing["key_hint"],
                    credential_version=int(existing["credential_version"]),
                    key_updated_at=existing["key_updated_at"],
                    updated_at=now,
                )
            conn.commit()
            return record
        except (TurnInProgressError, ConversationStorageError):
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def delete_personal_key(self, owner_id: str) -> UserModelSettingsRecord:
        """清除已保存密钥；若当前为 personal 模式，不自动回退 platform。"""

        now = datetime.now(timezone.utc).isoformat()
        conn = self._open()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if self._has_db_active_task(conn, owner_id):
                raise TurnInProgressError(_BUSY_MESSAGE)
            existing = conn.execute(
                "SELECT billing_mode, encrypted_api_key, credential_version FROM user_model_settings WHERE owner_id = ?",
                (owner_id,),
            ).fetchone()
            if existing is None:
                conn.commit()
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
                """
                UPDATE user_model_settings
                SET encrypted_api_key = NULL,
                    key_id = NULL,
                    key_hint = NULL,
                    credential_version = ?,
                    key_updated_at = NULL,
                    updated_at = ?
                WHERE owner_id = ?
                """,
                (next_version, now, owner_id),
            )
            conn.commit()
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
        except TurnInProgressError:
            conn.rollback()
            raise
        except sqlite3.Error as exc:
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            raise ConversationStorageError("删除个人密钥失败，请稍后重试。") from exc
        finally:
            conn.close()
