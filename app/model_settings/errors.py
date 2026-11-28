"""个人 API 凭据与计费来源隔离的领域异常。

所有异常文案均面向用户展示，严禁包含密钥明文、密文或原始认证头。
"""

from __future__ import annotations

from app.querying.errors import QueryError


class PersonalApiError(QueryError):
    """个人 API 相关业务异常，携带安全错误码与 HTTP 状态码。"""

    def __init__(self, code: str, message: str, *, status_code: int = 400) -> None:
        self.status_code = status_code
        super().__init__(code, message)


class PersonalApiConfigUnavailableError(PersonalApiError):
    def __init__(self, message: str = "个人 API 服务暂不可用，请联系维护者检查加密配置。") -> None:
        super().__init__("PERSONAL_API_ENCRYPTION_UNAVAILABLE", message, status_code=503)


class PersonalKeyRequiredError(PersonalApiError):
    def __init__(
        self,
        message: str = "当前已选择个人 API 模式，但尚未配置有效密钥。请在「模型服务」中配置个人密钥，或主动切回平台体验额度。",
    ) -> None:
        super().__init__("PERSONAL_KEY_REQUIRED", message, status_code=409)


class PersonalKeyInvalidError(PersonalApiError):
    def __init__(self, message: str = "个人 DeepSeek API Key 无效，请检查后重试。") -> None:
        super().__init__("PERSONAL_KEY_INVALID", message, status_code=422)


class PersonalKeyVerifyFailedError(PersonalApiError):
    def __init__(
        self,
        message: str = "暂时无法连接 DeepSeek 验证密钥，请稍后重试。",
        *,
        status_code: int = 502,
    ) -> None:
        super().__init__("PERSONAL_KEY_VERIFY_FAILED", message, status_code=status_code)


class PersonalKeyDecryptError(PersonalApiError):
    def __init__(
        self,
        message: str = "无法读取已保存的个人密钥，已停止请求且不会切换至平台额度。请重新配置个人密钥或主动切回平台体验额度。",
    ) -> None:
        super().__init__("PERSONAL_KEY_DECRYPT_FAILED", message, status_code=503)


class BillingSourceChangedError(PersonalApiError):
    def __init__(
        self,
        message: str = "原任务使用的模型计费来源或个人密钥已变更，为避免串用计费来源已停止恢复；请按当前设置发起新任务或切回原配置后重试。",
    ) -> None:
        super().__init__("BILLING_SOURCE_CHANGED", message, status_code=409)


class ModelSettingsConflictError(PersonalApiError):
    def __init__(
        self,
        message: str = "模型服务配置在验证期间已发生变更，为避免覆盖最新设置本次保存已取消，请刷新后重试。",
    ) -> None:
        super().__init__("MODEL_SETTINGS_CONFLICT", message, status_code=409)
