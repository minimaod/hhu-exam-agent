"""个人 DeepSeek API Key 最小化鉴权验证器。

向 DeepSeek 官方接口的 ``GET /models`` 发起短超时请求以验证密钥有效性。
该接口免费、不消耗 token，且异常与日志严格脱敏，绝不输出密钥。
"""

from __future__ import annotations

import logging

import httpx

from app.config import PERSONAL_DEEPSEEK_BASE_URL
from app.model_settings.errors import (
    PersonalApiConfigUnavailableError,
    PersonalKeyInvalidError,
    PersonalKeyVerifyFailedError,
)

logger = logging.getLogger(__name__)

DEFAULT_VERIFY_TIMEOUT_SECONDS = 10.0


class DeepSeekKeyVerifier:
    """使用官方 ``GET /models`` 验证个人 DeepSeek API Key。"""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = DEFAULT_VERIFY_TIMEOUT_SECONDS,
    ) -> None:
        self._transport = transport
        self._timeout = timeout

    async def verify(self, api_key: str, *, base_url: str = PERSONAL_DEEPSEEK_BASE_URL) -> None:
        normalized = base_url.rstrip("/")
        if normalized != PERSONAL_DEEPSEEK_BASE_URL:
            raise PersonalApiConfigUnavailableError(
                "个人 API 仅允许连接 DeepSeek 官方 HTTPS 接口。"
            )
        url = f"{normalized}/models"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Accept": "application/json",
        }
        try:
            async with httpx.AsyncClient(
                transport=self._transport,
                timeout=self._timeout,
                follow_redirects=False,
            ) as client:
                response = await client.get(url, headers=headers)
        except httpx.TimeoutException as exc:
            logger.warning("personal api key verification timed out")
            raise PersonalKeyVerifyFailedError(
                "连接 DeepSeek 验证密钥超时，请稍后重试。", status_code=504
            ) from None
        except httpx.HTTPError:
            logger.warning("personal api key verification network error")
            raise PersonalKeyVerifyFailedError(
                "暂时无法连接 DeepSeek 验证密钥，请稍后重试。", status_code=502
            ) from None

        status = response.status_code
        if status == 200:
            return
        if status in (401, 403):
            raise PersonalKeyInvalidError(
                "个人 DeepSeek API Key 无效或已失效，请检查后重试。"
            )
        if status == 402:
            raise PersonalKeyInvalidError(
                "个人 DeepSeek 账户余额不足，请充值后再保存。"
            )
        if status == 429:
            raise PersonalKeyVerifyFailedError(
                "DeepSeek 接口当前限流，请稍后再试。", status_code=503
            )
        logger.warning("personal api key verification unexpected status=%s", status)
        raise PersonalKeyVerifyFailedError(
            "DeepSeek 验证接口暂时不可用，请稍后重试。", status_code=502
        )
