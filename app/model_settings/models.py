"""个人 API 配置数据模型。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from app.config import DeepSeekSettings

BillingMode = Literal["platform", "personal"]


@dataclass(frozen=True)
class UserModelSettingsRecord:
    """数据库中的账号模型配置行（仅内部使用，绝不直接序列化给前端）。"""

    owner_id: str
    billing_mode: BillingMode
    encrypted_api_key: str | None
    key_id: str | None
    key_hint: str | None
    credential_version: int
    key_updated_at: str | None
    updated_at: str | None


@dataclass(frozen=True)
class ModelSettingsView:
    """对外返回的脱敏模型服务视图。"""

    billing_mode: BillingMode
    has_personal_key: bool
    key_hint: str | None
    credential_version: int
    key_updated_at: str | None
    encryption_configured: bool
    active_turn: bool
    personal_daily_limit: int
    verify_daily_limit: int
    verify_used_today: int

    def to_dict(self) -> dict[str, object]:
        return {
            "billing_mode": self.billing_mode,
            "has_personal_key": self.has_personal_key,
            "key_hint": self.key_hint,
            "credential_version": self.credential_version,
            "key_updated_at": self.key_updated_at,
            "encryption_configured": self.encryption_configured,
            "active_turn": self.active_turn,
            "personal_daily_limit": self.personal_daily_limit,
            "verify_daily_limit": self.verify_daily_limit,
            "verify_used_today": self.verify_used_today,
        }


@dataclass(frozen=True)
class ResolvedModelContext:
    """一次任务开始时冻结的不可变模型凭据上下文。"""

    billing_source: BillingMode
    credential_version: int
    settings: DeepSeekSettings
