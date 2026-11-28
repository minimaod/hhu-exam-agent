"""共享的 DeepSeek 模型构造、错误映射与响应读取。

查询和辅导使用同一个供应商与同一个启动配置；这里集中处理：
- 关闭思考模式、max_tokens 放在 extra_body（DeepSeek 只声明 max_tokens）；
- 供应商异常映射成安全错误码，不把原始异常返回页面；
- 输出被 max_tokens 截断时按响应错误处理。
"""

import logging
from typing import Any

from langchain_openai import ChatOpenAI
from openai import (
    APIConnectionError,
    APIStatusError,
    APITimeoutError,
    AuthenticationError,
    RateLimitError,
)

from app.config import DeepSeekSettings
from app.querying.errors import QueryError
from app.quota.transport import current_billing_source

logger = logging.getLogger(__name__)

AUTH_MESSAGE = "模型服务认证失败，请检查后端本地配置。"
RATE_LIMIT_MESSAGE = "模型服务当前限流，请稍后重试。"
UNAVAILABLE_MESSAGE = "模型服务暂时不可用，请稍后重试。"
TIMEOUT_MESSAGE = "模型响应超时，请重试。"
INVALID_MESSAGE = "模型返回的内容不符合约定，请重试。"

PERSONAL_AUTH_MESSAGE = "个人 DeepSeek API Key 无效或已失效，已停止请求且不会切换至平台额度；请在「模型服务」中更换或切回平台体验额度。"
PERSONAL_BALANCE_MESSAGE = "个人 DeepSeek 账户余额不足，已停止请求且不会切换至平台额度；请充值后重试或主动切回平台体验额度。"
PERSONAL_RATE_LIMIT_MESSAGE = "个人 DeepSeek API 当前触发供应商限流，请稍后重试（不会自动切换至平台额度）。"
PERSONAL_TIMEOUT_MESSAGE = "个人 DeepSeek API 响应超时，请重试（不会自动切换至平台额度）。"
PERSONAL_UNAVAILABLE_MESSAGE = "个人 DeepSeek API 暂时不可用，请稍后重试（不会自动切换至平台额度）。"


def build_chat_model(
    settings: DeepSeekSettings,
    *,
    max_tokens: int,
    timeout: float,
    json_mode: bool = True,
    http_async_client: Any | None = None,
    stream_usage: bool = False,
    max_retries: int = 0,
) -> ChatOpenAI:
    extra_body: dict[str, Any] = {
        "thinking": {"type": "disabled"},
        "max_tokens": max_tokens,
    }
    if json_mode:
        extra_body["response_format"] = {"type": "json_object"}
    if stream_usage:
        # 流式响应默认不带 usage；最终回复需要按实际 token 记录调用量。
        extra_body["stream_options"] = {"include_usage": True}

    return ChatOpenAI(
        model=settings.model,
        api_key=settings.api_key,
        base_url=settings.base_url,
        timeout=timeout,
        max_retries=max_retries,
        temperature=0.0,
        extra_body=extra_body,
        # 仅测试注入 MockTransport；生产路径为 None。
        http_async_client=http_async_client,
    )


def map_provider_error(
    exc: Exception, *, billing_source: str | None = None
) -> QueryError | None:
    """把供应商异常转成安全业务错误；无法归类时返回 None。"""

    source = billing_source or current_billing_source()
    personal = source == "personal"

    if isinstance(exc, AuthenticationError):
        return QueryError(
            "MODEL_AUTH_FAILED",
            PERSONAL_AUTH_MESSAGE if personal else AUTH_MESSAGE,
        )
    if isinstance(exc, RateLimitError):
        return QueryError(
            "MODEL_RATE_LIMITED",
            PERSONAL_RATE_LIMIT_MESSAGE if personal else RATE_LIMIT_MESSAGE,
        )
    if isinstance(exc, APITimeoutError):
        return QueryError(
            "MODEL_TIMEOUT",
            PERSONAL_TIMEOUT_MESSAGE if personal else TIMEOUT_MESSAGE,
        )
    if isinstance(exc, APIConnectionError):
        return QueryError(
            "MODEL_UNAVAILABLE",
            PERSONAL_UNAVAILABLE_MESSAGE if personal else UNAVAILABLE_MESSAGE,
        )
    if isinstance(exc, APIStatusError):
        if exc.status_code == 401:
            return QueryError(
                "MODEL_AUTH_FAILED",
                PERSONAL_AUTH_MESSAGE if personal else AUTH_MESSAGE,
            )
        if exc.status_code == 402:
            return QueryError(
                "MODEL_BALANCE_INSUFFICIENT",
                PERSONAL_BALANCE_MESSAGE if personal else UNAVAILABLE_MESSAGE,
            )
        if exc.status_code == 429:
            return QueryError(
                "MODEL_RATE_LIMITED",
                PERSONAL_RATE_LIMIT_MESSAGE if personal else RATE_LIMIT_MESSAGE,
            )
        return QueryError(
            "MODEL_UNAVAILABLE",
            PERSONAL_UNAVAILABLE_MESSAGE if personal else UNAVAILABLE_MESSAGE,
        )
    return None


def log_usage(arg1: Any, arg2: Any = None, *, latency_ms: int | None = None) -> None:
    """记录模型调用 token 用量；支持 log_usage(response) 与 log_usage("action", response)。"""
    from app.tracing.context import current_trace_recorder, extract_token_usage

    if arg2 is not None:
        action, response = str(arg1), arg2
    else:
        action, response = "default", arg1
    record = extract_token_usage(response)
    recorder = current_trace_recorder()
    if recorder is not None:
        recorder.record_llm_call(action, record, latency_ms=latency_ms)
    if not record.usage_reported:
        return
    logger.info(
        "deepseek usage action=%s model=%s input_tokens=%s output_tokens=%s cache_hit=%s cache_miss=%s",
        action,
        record.model or "unknown",
        record.input_tokens,
        record.output_tokens,
        record.cache_hit_tokens,
        record.cache_miss_tokens,
    )


def response_text(response: Any) -> str:
    """读取文本输出；截断、非文本或空内容统一按响应错误处理。"""

    metadata = getattr(response, "response_metadata", None) or {}
    if metadata.get("finish_reason") == "length":
        raise QueryError("MODEL_RESPONSE_INVALID", INVALID_MESSAGE)

    content = response.content
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
        if parts:
            return "".join(parts)
    raise QueryError("MODEL_RESPONSE_INVALID", INVALID_MESSAGE)
