"""个人 API 配置与按账号凭据解析服务。"""

from __future__ import annotations

from typing import Callable

from app.config import (
    PERSONAL_DEEPSEEK_BASE_URL,
    PERSONAL_DEEPSEEK_MODEL,
    DeepSeekSettings,
    PersonalApiConfigState,
    QueryConfigState,
)
from app.conversations.errors import ConversationQueryUnavailableError
from app.model_settings.errors import (
    BillingSourceChangedError,
    PersonalApiConfigUnavailableError,
    PersonalKeyDecryptError,
    PersonalKeyInvalidError,
    PersonalKeyRequiredError,
)
from app.model_settings.models import (
    BillingMode,
    ModelSettingsView,
    ResolvedModelContext,
)
from app.model_settings.repository import ModelSettingsRepository
from app.model_settings.verifier import DeepSeekKeyVerifier
from app.quota.errors import TurnInProgressError
from app.quota.gate import UsageGate, acquire_personal_key_verify_async
from app.quota.lease import LeaseRegistry
from app.security.crypto import KeyCryptoError, mask_api_key

_BUSY_MESSAGE = "当前有正在执行的模型任务，请等待完成后再修改模型服务配置。"
_MIN_KEY_LEN = 10
_MAX_KEY_LEN = 256


class ModelSettingsService:
    """管理每个账号的模型调用模式、加密密钥与任务级凭据解析。"""

    def __init__(
        self,
        repository: ModelSettingsRepository,
        *,
        personal_config: PersonalApiConfigState,
        usage_gate: UsageGate | None = None,
        lease_registry: LeaseRegistry | None = None,
        verifier: DeepSeekKeyVerifier | None = None,
        active_task_checker: Callable[[str], bool] | None = None,
    ) -> None:
        self._repo = repository
        self._config = personal_config
        self._usage_gate = usage_gate
        self._lease_registry = lease_registry
        self._verifier = verifier or DeepSeekKeyVerifier()
        self._active_task_checker = active_task_checker

    def _sweep_orphans(self) -> None:
        if self._lease_registry is None:
            return
        tokens = self._lease_registry.orphans()
        if tokens:
            released = self._repo.release_orphan_turn_slots(tokens)
            for token in released:
                self._lease_registry.finish(token)

    def _is_busy(self, owner_id: str) -> bool:
        self._sweep_orphans()
        if self._active_task_checker is not None and self._active_task_checker(owner_id):
            return True
        return self._repo.has_active_task(owner_id)

    def _ensure_not_busy(self, owner_id: str) -> None:
        if self._is_busy(owner_id):
            raise TurnInProgressError(_BUSY_MESSAGE)

    def _build_view(self, owner_id: str) -> ModelSettingsView:
        record = self._repo.get(owner_id)
        verify_used = 0
        personal_limit = 0
        verify_limit = 0
        if self._usage_gate is not None:
            verify_used = self._usage_gate.personal_key_verify_used_today(owner_id)
            personal_limit = self._usage_gate.personal_model_limit
            verify_limit = self._usage_gate.personal_key_verify_limit
        return ModelSettingsView(
            billing_mode=record.billing_mode,
            has_personal_key=bool(record.encrypted_api_key),
            key_hint=record.key_hint,
            credential_version=record.credential_version,
            key_updated_at=record.key_updated_at,
            encryption_configured=self._config.cipher is not None and self._config.error is None,
            active_turn=self._is_busy(owner_id),
            personal_daily_limit=personal_limit,
            verify_daily_limit=verify_limit,
            verify_used_today=verify_used,
        )

    def get_settings(self, owner_id: str) -> ModelSettingsView:
        return self._build_view(owner_id)

    @staticmethod
    def _validate_raw_key(raw: str) -> str:
        text = raw.strip()
        if not text:
            raise PersonalKeyInvalidError("请输入个人 DeepSeek API Key。")
        if len(text) < _MIN_KEY_LEN or len(text) > _MAX_KEY_LEN:
            raise PersonalKeyInvalidError("个人 DeepSeek API Key 长度格式不正确。")
        if any(ch.isspace() or ord(ch) < 32 for ch in text):
            raise PersonalKeyInvalidError("个人 DeepSeek API Key 不能包含空白或控制字符。")
        return text

    async def save_personal_key(self, owner_id: str, raw_api_key: str) -> ModelSettingsView:
        api_key = self._validate_raw_key(raw_api_key)
        if self._config.cipher is None or self._config.error is not None:
            raise PersonalApiConfigUnavailableError(
                self._config.error or "服务端尚未配置个人 API 加密主密钥。"
            )
        if self._usage_gate is None:
            raise PersonalApiConfigUnavailableError(
                "用量限制尚未初始化，暂时无法验证个人 API 密钥。"
            )

        self._ensure_not_busy(owner_id)
        before = self._repo.get(owner_id)
        # 先在工作线程完成发送前限流记账，再发起出站验证。
        await acquire_personal_key_verify_async(self._usage_gate, owner_id)

        await self._verifier.verify(api_key, base_url=PERSONAL_DEEPSEEK_BASE_URL)

        # 验证网络请求结束后二次确认无活跃任务且配置未被其他并发请求改写。
        self._ensure_not_busy(owner_id)
        try:
            encrypted, key_id = self._config.cipher.encrypt(api_key, owner_id=owner_id)
        except KeyCryptoError as exc:
            raise PersonalApiConfigUnavailableError(str(exc)) from None
        self._repo.save_encrypted_key(
            owner_id,
            encrypted_api_key=encrypted,
            key_id=key_id,
            key_hint=mask_api_key(api_key),
            expected_version=before.credential_version,
            expected_updated_at=before.updated_at,
            expected_billing_mode=before.billing_mode,
        )
        return self._build_view(owner_id)

    def set_billing_mode(self, owner_id: str, mode: BillingMode) -> ModelSettingsView:
        self._ensure_not_busy(owner_id)
        if mode == "personal":
            if self._config.cipher is None or self._config.error is not None:
                raise PersonalApiConfigUnavailableError(
                    self._config.error or "服务端尚未配置个人 API 加密主密钥。"
                )
            if self._config.provider_error is not None:
                raise PersonalApiConfigUnavailableError(self._config.provider_error)
        self._repo.set_billing_mode(owner_id, mode, require_key_for_personal=True)
        return self._build_view(owner_id)

    def delete_personal_key(self, owner_id: str) -> ModelSettingsView:
        self._ensure_not_busy(owner_id)
        self._repo.delete_personal_key(owner_id)
        return self._build_view(owner_id)

    def resolve_for_user(
        self,
        owner_id: str,
        *,
        platform_config: QueryConfigState,
    ) -> ResolvedModelContext:
        """按账号当前配置解析本次任务的不可变模型凭据上下文。

        个人模式绝不读取或回退到平台 API Key。
        """

        record = self._repo.get(owner_id)
        if record.billing_mode == "platform":
            if platform_config.settings is None or platform_config.error is not None:
                raise ConversationQueryUnavailableError(
                    platform_config.error or "平台模型尚未配置。"
                )
            return ResolvedModelContext(
                billing_source="platform",
                credential_version=record.credential_version,
                settings=platform_config.settings,
            )

        # 个人模式：严禁回退平台密钥。
        if not record.encrypted_api_key:
            raise PersonalKeyRequiredError()
        if self._config.cipher is None or self._config.error is not None:
            raise PersonalApiConfigUnavailableError(
                self._config.error or "服务端加密配置缺失，已停止个人 API 请求且不会切换至平台额度。"
            )
        if self._config.provider_error is not None:
            raise PersonalApiConfigUnavailableError(self._config.provider_error)
        try:
            plaintext = self._config.cipher.decrypt(
                record.encrypted_api_key, owner_id=owner_id
            )
        except KeyCryptoError as exc:
            raise PersonalKeyDecryptError(str(exc)) from None
        return ResolvedModelContext(
            billing_source="personal",
            credential_version=record.credential_version,
            settings=DeepSeekSettings(
                api_key=plaintext,
                base_url=PERSONAL_DEEPSEEK_BASE_URL,
                model=PERSONAL_DEEPSEEK_MODEL,
            ),
        )

    def verify_recovery_billing(
        self,
        owner_id: str,
        *,
        expected_billing_source: str | None,
        expected_credential_version: int | None,
        platform_config: QueryConfigState,
    ) -> ResolvedModelContext:
        """恢复失败/中断任务或重生成正文前核对计费来源与凭据版本。"""

        target_source = expected_billing_source or "platform"
        current = self._repo.get(owner_id)
        if current.billing_mode != target_source:
            raise BillingSourceChangedError()
        if (
            target_source == "personal"
            and expected_credential_version is not None
            and current.credential_version != expected_credential_version
        ):
            raise BillingSourceChangedError()
        return self.resolve_for_user(owner_id, platform_config=platform_config)
