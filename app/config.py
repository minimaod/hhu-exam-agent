"""自然语言查询的本地配置。

配置在应用启动时读取一次并保存为快照；修改 .env 后需要重启后端。
读取时环境变量优先；.env 的值不会写回 os.environ。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from uuid import UUID

from dotenv import dotenv_values

if TYPE_CHECKING:
    from app.security.crypto import ApiKeyCipher

PROJECT_ROOT = Path(__file__).resolve().parents[1]

# 只认项目根目录这一处；测试会把它替换成临时路径。
ENV_FILE = PROJECT_ROOT / ".env"

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"

_BASE_URL_ERROR = "自然语言查询配置无效：DEEPSEEK_BASE_URL 必须是合法的 http(s) 地址。"
_ENV_FILE_ERROR = "无法读取 .env 配置文件，请检查文件编码或访问权限。"


class QueryConfigError(Exception):
    """配置缺失或非法。

    启动时由 load_config_state 转成错误状态；接口层在建立 SSE 流之前
    返回 503。消息里不包含密钥。
    """


@dataclass(frozen=True)
class DeepSeekSettings:
    """一次查询需要的 DeepSeek 配置；不含超时等实现参数。"""

    api_key: str
    base_url: str
    model: str


@dataclass(frozen=True)
class QueryConfigState:
    """启动时固定的配置结果；error 只含可展示文案，不含密钥。"""

    settings: DeepSeekSettings | None
    error: str | None


class _SettingsSource:
    """一次配置读取的值来源：环境变量优先，缺失项才读取 .env。"""

    def __init__(self, env_file: Path) -> None:
        self._env_file = env_file
        self._file_values: dict[str, str] | None = None

    def get(self, name: str, default: str = "") -> str:
        if name in os.environ:
            return os.environ[name].strip()
        self._ensure_file_loaded()
        assert self._file_values is not None
        return self._file_values.get(name, default).strip()

    def _ensure_file_loaded(self) -> None:
        if self._file_values is not None:
            return
        try:
            values = dotenv_values(self._env_file, encoding="utf-8")
        except (OSError, ValueError) as exc:
            # UnicodeDecodeError 是 ValueError 的子类；权限问题属于 OSError。
            raise QueryConfigError(_ENV_FILE_ERROR) from exc
        self._file_values = {
            key: value for key, value in values.items() if value is not None
        }


def _normalize_base_url(raw: str) -> str:
    """校验并去掉末尾斜杠；畸形 URL 统一转成配置错误。"""

    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise QueryConfigError(_BASE_URL_ERROR)

    try:
        parsed = urlparse(raw)
        hostname = parsed.hostname
        parsed.port  # 触发端口数字/范围校验
    except ValueError as exc:
        raise QueryConfigError(_BASE_URL_ERROR) from exc

    if parsed.scheme not in {"http", "https"} or not hostname:
        raise QueryConfigError(_BASE_URL_ERROR)

    return raw.rstrip("/")


def load_query_settings() -> DeepSeekSettings:
    """读取并校验一次配置。

    正常运行时由启动快照调用一次；测试可以直接调用，用来检查环境变量
    优先、文件内容或畸形值。每次调用都会重新读取文件。
    """

    source = _SettingsSource(ENV_FILE)

    api_key = source.get("DEEPSEEK_API_KEY")
    if not api_key:
        raise QueryConfigError("自然语言查询尚未配置：缺少 DEEPSEEK_API_KEY。")

    base_url = _normalize_base_url(
        source.get("DEEPSEEK_BASE_URL", DEFAULT_BASE_URL) or DEFAULT_BASE_URL
    )
    model = source.get("DEEPSEEK_MODEL", DEFAULT_MODEL) or DEFAULT_MODEL

    return DeepSeekSettings(api_key=api_key, base_url=base_url, model=model)


def load_config_state() -> QueryConfigState:
    """启动时调用：把成功配置或可展示错误固定成快照。"""

    try:
        return QueryConfigState(settings=load_query_settings(), error=None)
    except QueryConfigError as exc:
        return QueryConfigState(settings=None, error=str(exc))


# ---------------------------------------------------------------------------
# F012：登录会话与 CSRF 配置
# ---------------------------------------------------------------------------

DEFAULT_SESSION_TTL_DAYS = 14
DEFAULT_ALLOWED_ORIGINS = (
    "http://127.0.0.1:18080",
    "http://localhost:18080",
    "http://127.0.0.1:5173",
    "http://localhost:5173",
)


@dataclass(frozen=True)
class AuthConfigState:
    cookie_name: str = "hhu_session"
    cookie_secure: bool = False
    session_ttl_days: int = DEFAULT_SESSION_TTL_DAYS
    allowed_origins: tuple[str, ...] = DEFAULT_ALLOWED_ORIGINS
    admin_owner_ids: frozenset[str] = frozenset()
    admin_usernames: frozenset[str] = frozenset()
    error: str | None = None

    def is_admin(self, *, user_id: str, username: str) -> bool:
        if user_id and user_id in self.admin_owner_ids:
            return True
        norm = username.strip().lower()
        return bool(norm and norm in self.admin_usernames)


def _parse_bool(raw: str | None, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ValueError("HHU_COOKIE_SECURE 只接受 true/false。")


def load_short_teaching_reply() -> bool:
    return _load_review_flag("HHU_R006_SHORT_TEACHING_REPLY")


def load_single_card_hint() -> bool:
    return _load_review_flag("HHU_R006_SINGLE_CARD_HINT")


def load_light_followup() -> bool:
    return _load_review_flag("HHU_R006_LIGHT_FOLLOWUP")


def load_fixed_tool_profiles() -> bool:
    return _load_review_flag("HHU_R006_FIXED_TOOL_PROFILES")


def _load_review_flag(name: str) -> bool:
    try:
        raw = _SettingsSource(ENV_FILE).get(name)
        return _parse_bool(raw, False)
    except (QueryConfigError, ValueError):
        return False


def load_auth_config_state() -> AuthConfigState:
    """读取登录 Cookie 配置；非法值不阻止健康检查/试卷，但认证返回 503。"""

    source = _SettingsSource(ENV_FILE)
    try:
        cookie_secure = _parse_bool(source.get("HHU_COOKIE_SECURE"), False)
        ttl_raw = source.get("HHU_SESSION_TTL_DAYS")
        ttl = DEFAULT_SESSION_TTL_DAYS if not ttl_raw else int(ttl_raw)
        if not 1 <= ttl <= 365:
            raise ValueError("HHU_SESSION_TTL_DAYS 必须在 1–365 之间。")
        origins_raw = source.get("HHU_ALLOWED_ORIGINS")
        origins = (
            tuple(
                item.strip().rstrip("/")
                for item in origins_raw.split(",")
                if item.strip()
            )
            if origins_raw
            else DEFAULT_ALLOWED_ORIGINS
        )
        admin_ids_raw = source.get("HHU_ADMIN_OWNER_IDS")
        admin_owner_ids = frozenset(
            item.strip() for item in admin_ids_raw.split(",") if item.strip()
        )
        admin_users_raw = source.get("HHU_ADMIN_USERNAMES")
        admin_usernames = frozenset(
            item.strip().lower() for item in admin_users_raw.split(",") if item.strip()
        )
        return AuthConfigState(
            cookie_secure=cookie_secure,
            session_ttl_days=ttl,
            allowed_origins=origins,
            admin_owner_ids=admin_owner_ids,
            admin_usernames=admin_usernames,
        )
    except (ValueError, QueryConfigError) as exc:
        return AuthConfigState(error=f"登录配置无效：{exc}")


@dataclass(frozen=True)
class EmailAuthConfigState:
    enabled: bool = False
    code_secret: str = field(default="", repr=False)
    resend_api_key: str = field(default="", repr=False)
    sender: str = ""
    turnstile_site_key: str = ""
    turnstile_secret: str = field(default="", repr=False)
    turnstile_hostname: str = ""
    turnstile_region: str = "global"
    blocked_domains: tuple[str, ...] = ()
    error: str | None = None


def load_email_auth_config_state() -> EmailAuthConfigState:
    """独立读取邮箱配置，配置缺失时保留邀请码和已有账号的登录。"""

    source = _SettingsSource(ENV_FILE)
    try:
        if not _parse_bool(source.get("HHU_EMAIL_AUTH_ENABLED"), False):
            return EmailAuthConfigState()
        secret = source.get("HHU_EMAIL_CODE_SECRET")
        api_key = source.get("HHU_RESEND_API_KEY")
        sender = source.get("HHU_EMAIL_FROM")
        site_key = source.get("HHU_TURNSTILE_SITE_KEY")
        turnstile_secret = source.get("HHU_TURNSTILE_SECRET")
        hostname = source.get("HHU_TURNSTILE_HOSTNAME").lower()
        region = source.get("HHU_TURNSTILE_REGION", "global").lower()
        if (
            len(secret.encode("utf-8")) < 32 or not api_key or not sender or not site_key
            or not turnstile_secret or not re.fullmatch(r"[a-z0-9.-]+", hostname)
            or region not in {"global", "china"}
        ):
            raise ValueError("邮箱配置缺少必需字段或字段格式无效")
        domains = tuple(filter(None, (
            value.strip().lower().strip(".")
            for value in source.get("HHU_EMAIL_BLOCKED_DOMAINS").split(",")
        )))
        return EmailAuthConfigState(
            enabled=True, code_secret=secret, resend_api_key=api_key, sender=sender,
            turnstile_site_key=site_key, turnstile_secret=turnstile_secret,
            turnstile_hostname=hostname, turnstile_region=region, blocked_domains=domains,
        )
    except (ValueError, QueryConfigError):
        return EmailAuthConfigState(error="邮箱认证配置暂不可用。")


# ---------------------------------------------------------------------------
# F013：模型与图片用量配置
# ---------------------------------------------------------------------------

DEFAULT_MODEL_DAILY_LIMIT = 30
DEFAULT_SITE_DAILY_LIMIT = 500
DEFAULT_IMAGE_DAILY_LIMIT = 20
DEFAULT_PERSONAL_MODEL_DAILY_LIMIT = 300
DEFAULT_PERSONAL_KEY_VERIFY_DAILY_LIMIT = 10
DEFAULT_STANDARD_MODEL_DAILY_LIMIT = 10


@dataclass(frozen=True)
class UsageConfigState:
    model_requests: int = DEFAULT_MODEL_DAILY_LIMIT
    site_requests: int = DEFAULT_SITE_DAILY_LIMIT
    images: int = DEFAULT_IMAGE_DAILY_LIMIT
    personal_model_requests: int = DEFAULT_PERSONAL_MODEL_DAILY_LIMIT
    personal_key_verifications: int = DEFAULT_PERSONAL_KEY_VERIFY_DAILY_LIMIT
    unlimited_owner_id: str | None = None
    error: str | None = None
    standard_model_requests: int = DEFAULT_STANDARD_MODEL_DAILY_LIMIT


def _parse_limit(raw: str | None, name: str, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} 必须是非负整数。") from exc
    if value < 0:
        raise ValueError(f"{name} 必须是非负整数。")
    return value


def load_usage_config_state() -> UsageConfigState:
    """读取额度配置；非法值不阻止健康检查和试卷，但模型入口返回 503。"""

    source = _SettingsSource(ENV_FILE)
    try:
        owner_id = (source.get("HHU_UNLIMITED_OWNER_ID") or "").strip()
        return UsageConfigState(
            unlimited_owner_id=str(UUID(owner_id)) if owner_id else None,
            model_requests=_parse_limit(
                source.get("HHU_MODEL_DAILY_LIMIT"),
                "HHU_MODEL_DAILY_LIMIT",
                DEFAULT_MODEL_DAILY_LIMIT,
            ),
            site_requests=_parse_limit(
                source.get("HHU_SITE_DAILY_LIMIT"),
                "HHU_SITE_DAILY_LIMIT",
                DEFAULT_SITE_DAILY_LIMIT,
            ),
            images=_parse_limit(
                source.get("HHU_IMAGE_DAILY_LIMIT"),
                "HHU_IMAGE_DAILY_LIMIT",
                DEFAULT_IMAGE_DAILY_LIMIT,
            ),
            personal_model_requests=_parse_limit(
                source.get("HHU_PERSONAL_MODEL_DAILY_LIMIT"),
                "HHU_PERSONAL_MODEL_DAILY_LIMIT",
                DEFAULT_PERSONAL_MODEL_DAILY_LIMIT,
            ),
            personal_key_verifications=_parse_limit(
                source.get("HHU_PERSONAL_KEY_VERIFY_DAILY_LIMIT"),
                "HHU_PERSONAL_KEY_VERIFY_DAILY_LIMIT",
                DEFAULT_PERSONAL_KEY_VERIFY_DAILY_LIMIT,
            ),
            standard_model_requests=_parse_limit(
                source.get("HHU_STANDARD_MODEL_DAILY_LIMIT"),
                "HHU_STANDARD_MODEL_DAILY_LIMIT",
                DEFAULT_STANDARD_MODEL_DAILY_LIMIT,
            ),
        )
    except (ValueError, QueryConfigError) as exc:
        return UsageConfigState(error=f"用量配置无效：{exc}")


# ---------------------------------------------------------------------------
# F018：个人 API 加密与模型基础配置
# ---------------------------------------------------------------------------

DEFAULT_ENCRYPTION_KEY_ID = "k1"
PERSONAL_DEEPSEEK_BASE_URL = "https://api.deepseek.com"
PERSONAL_DEEPSEEK_MODEL = "deepseek-flash"


@dataclass(frozen=True)
class PersonalApiConfigState:
    """个人 API 所需的加密主密钥与锁定的官方 DeepSeek 接口地址/已验证模型。

    个人密钥绝不继承平台的 DEEPSEEK_BASE_URL / DEEPSEEK_MODEL，避免将学生密钥
    发送至非官方或非 HTTPS 地址。
    """

    cipher: ApiKeyCipher | None = None
    base_url: str = PERSONAL_DEEPSEEK_BASE_URL
    model: str = PERSONAL_DEEPSEEK_MODEL
    error: str | None = None
    provider_error: str | None = None


def load_personal_api_config_state() -> PersonalApiConfigState:
    """读取个人 API 加密配置；个人模式固定走官方 HTTPS 地址与已验证模型。"""

    from app.security.crypto import ApiKeyCipher, KeyCryptoError, decode_master_key

    source = _SettingsSource(ENV_FILE)

    try:
        raw_primary = source.get("HHU_API_KEY_ENCRYPTION_KEY")
        if not raw_primary:
            return PersonalApiConfigState(
                cipher=None,
                base_url=PERSONAL_DEEPSEEK_BASE_URL,
                model=PERSONAL_DEEPSEEK_MODEL,
                error="服务端尚未配置个人 API 加密主密钥（HHU_API_KEY_ENCRYPTION_KEY）。",
                provider_error=None,
            )
        key_id = source.get("HHU_API_KEY_ENCRYPTION_KEY_ID", DEFAULT_ENCRYPTION_KEY_ID) or DEFAULT_ENCRYPTION_KEY_ID
        keys: dict[str, bytes] = {
            key_id: decode_master_key(raw_primary, name="HHU_API_KEY_ENCRYPTION_KEY")
        }
        fallback_raw = source.get("HHU_API_KEY_ENCRYPTION_FALLBACK_KEYS")
        if fallback_raw:
            for item in fallback_raw.split(","):
                entry = item.strip()
                if not entry:
                    continue
                if ":" not in entry:
                    raise KeyCryptoError(
                        "HHU_API_KEY_ENCRYPTION_FALLBACK_KEYS 条目必须为 key_id:base64key 格式。"
                    )
                fb_id, fb_key = entry.split(":", 1)
                fb_id = fb_id.strip()
                if not fb_id or fb_id in keys:
                    raise KeyCryptoError("HHU_API_KEY_ENCRYPTION_FALLBACK_KEYS 中存在空或重复的 key_id。")
                keys[fb_id] = decode_master_key(
                    fb_key, name=f"HHU_API_KEY_ENCRYPTION_FALLBACK_KEYS[{fb_id}]"
                )
        return PersonalApiConfigState(
            cipher=ApiKeyCipher(primary_key_id=key_id, keys=keys),
            base_url=PERSONAL_DEEPSEEK_BASE_URL,
            model=PERSONAL_DEEPSEEK_MODEL,
            error=None,
            provider_error=None,
        )
    except (KeyCryptoError, QueryConfigError) as exc:
        return PersonalApiConfigState(
            cipher=None,
            base_url=PERSONAL_DEEPSEEK_BASE_URL,
            model=PERSONAL_DEEPSEEK_MODEL,
            error=f"个人 API 加密配置无效：{exc}",
            provider_error=None,
        )


# ---------------------------------------------------------------------------
# F019 第二阶段：个人资料 PDF 上传与隔离解析配置
# ---------------------------------------------------------------------------

DEFAULT_MATERIAL_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_MATERIAL_MAX_PAGES = 80
DEFAULT_MATERIAL_MAX_RANGE_PAGES = 40
DEFAULT_MATERIAL_PARSE_TIMEOUT_SECONDS = 20.0
DEFAULT_MATERIAL_MAX_PER_USER = 20


@dataclass(frozen=True)
class MaterialConfigState:
    max_bytes: int = DEFAULT_MATERIAL_MAX_BYTES
    max_pages: int = DEFAULT_MATERIAL_MAX_PAGES
    max_range_pages: int = DEFAULT_MATERIAL_MAX_RANGE_PAGES
    parse_timeout_seconds: float = DEFAULT_MATERIAL_PARSE_TIMEOUT_SECONDS
    max_per_user: int = DEFAULT_MATERIAL_MAX_PER_USER


# ---------------------------------------------------------------------------
# F020：资料自愿贡献与公共题库审核配置
# ---------------------------------------------------------------------------

DEFAULT_CONTRIBUTION_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_CONTRIBUTION_MAX_PAGES = 200
DEFAULT_CONTRIBUTION_PARSE_TIMEOUT_SECONDS = 20.0


@dataclass(frozen=True)
class ContributionConfigState:
    max_bytes: int = DEFAULT_CONTRIBUTION_MAX_BYTES
    max_pages: int = DEFAULT_CONTRIBUTION_MAX_PAGES
    parse_timeout_seconds: float = DEFAULT_CONTRIBUTION_PARSE_TIMEOUT_SECONDS
    storage_dir: str | None = None


def load_contribution_config_state() -> ContributionConfigState:
    """读取自愿贡献资料存储配置（支持 CONTRIBUTION_STORAGE_DIR 覆盖）。"""

    storage_dir = os.environ.get("CONTRIBUTION_STORAGE_DIR", "").strip() or None
    return ContributionConfigState(storage_dir=storage_dir)


# ---------------------------------------------------------------------------
# R010 A1：模型并发上限与排队等待配置（普通聊天 / 资料生成独立通道）
# ---------------------------------------------------------------------------

DEFAULT_CHAT_MODEL_CONCURRENCY = 8
DEFAULT_MATERIAL_MODEL_CONCURRENCY = 2
DEFAULT_CHAT_MODEL_WAIT_SECONDS = 10.0
DEFAULT_MATERIAL_MODEL_WAIT_SECONDS = 15.0


@dataclass(frozen=True)
class ModelConcurrencyConfigState:
    chat_limit: int = DEFAULT_CHAT_MODEL_CONCURRENCY
    material_limit: int = DEFAULT_MATERIAL_MODEL_CONCURRENCY
    chat_wait_seconds: float = DEFAULT_CHAT_MODEL_WAIT_SECONDS
    material_wait_seconds: float = DEFAULT_MATERIAL_MODEL_WAIT_SECONDS
    error: str | None = None


def _parse_positive_int(raw: str | None, name: str, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} 必须是正整数。") from exc
    if value < 1:
        raise ValueError(f"{name} 必须是正整数。")
    return value


def _parse_non_negative_float(raw: str | None, name: str, default: float) -> float:
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} 必须是非负数字。") from exc
    if value < 0 or value != value or value == float("inf"):
        raise ValueError(f"{name} 必须是非负有限数字。")
    return value


def load_model_concurrency_config_state() -> ModelConcurrencyConfigState:
    """读取聊天与资料生成的独立并发上限与等待时长（启动快照）。"""

    source = _SettingsSource(ENV_FILE)
    try:
        return ModelConcurrencyConfigState(
            chat_limit=_parse_positive_int(
                source.get("HHU_CHAT_MODEL_CONCURRENCY"),
                "HHU_CHAT_MODEL_CONCURRENCY",
                DEFAULT_CHAT_MODEL_CONCURRENCY,
            ),
            material_limit=_parse_positive_int(
                source.get("HHU_MATERIAL_MODEL_CONCURRENCY"),
                "HHU_MATERIAL_MODEL_CONCURRENCY",
                DEFAULT_MATERIAL_MODEL_CONCURRENCY,
            ),
            chat_wait_seconds=_parse_non_negative_float(
                source.get("HHU_CHAT_MODEL_WAIT_SECONDS"),
                "HHU_CHAT_MODEL_WAIT_SECONDS",
                DEFAULT_CHAT_MODEL_WAIT_SECONDS,
            ),
            material_wait_seconds=_parse_non_negative_float(
                source.get("HHU_MATERIAL_MODEL_WAIT_SECONDS"),
                "HHU_MATERIAL_MODEL_WAIT_SECONDS",
                DEFAULT_MATERIAL_MODEL_WAIT_SECONDS,
            ),
        )
    except (ValueError, QueryConfigError) as exc:
        return ModelConcurrencyConfigState(error=f"模型并发配置无效：{exc}")


# ---------------------------------------------------------------------------
# R010 A2：PostgreSQL 学习库连接与有界连接池配置（启动快照）
# ---------------------------------------------------------------------------

DEFAULT_DB_POOL_MIN_SIZE = 2
DEFAULT_DB_POOL_MAX_SIZE = 20
DEFAULT_DB_POOL_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True)
class DatabaseConfigState:
    """学习库存储后端配置；database_url 为空时沿用 SQLite。

    database_url 标记 repr=False 防止日志或异常回显凭据。
    """

    database_url: str | None = field(default=None, repr=False)
    pool_min_size: int = DEFAULT_DB_POOL_MIN_SIZE
    pool_max_size: int = DEFAULT_DB_POOL_MAX_SIZE
    pool_timeout_seconds: float = DEFAULT_DB_POOL_TIMEOUT_SECONDS
    error: str | None = None

    @property
    def backend(self) -> str:
        return "postgres" if self.database_url else "sqlite"

    @property
    def is_postgres(self) -> bool:
        return bool(self.database_url and self.error is None)


def sanitize_database_url(raw: str | None) -> str:
    """脱敏 PostgreSQL DSN，用于诊断与日志，绝不输出密码或查询参数中的凭据。"""

    if not raw:
        return "<unset>"
    try:
        parsed = urlparse(raw)
        scheme = parsed.scheme or "postgresql"
        host = parsed.hostname or "unknown"
        port = f":{parsed.port}" if parsed.port else ""
        dbname = parsed.path or ""
        user = f"{parsed.username}:***@" if parsed.username else ""
        return f"{scheme}://{user}{host}{port}{dbname}"
    except ValueError:
        return "<invalid-dsn>"


def _validate_postgres_dsn(raw: str) -> str:
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise ValueError("HHU_DATABASE_URL 不能包含空白或控制字符。")
    try:
        parsed = urlparse(raw)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise ValueError("HHU_DATABASE_URL 格式无效。") from exc
    if parsed.scheme not in {"postgresql", "postgres"} or not hostname:
        raise ValueError("HHU_DATABASE_URL 必须是合法的 postgresql:// 连接地址。")
    if not (parsed.path or "").strip("/"):
        raise ValueError("HHU_DATABASE_URL 必须指定目标数据库名。")
    return raw


def load_database_config_state() -> DatabaseConfigState:
    """读取学习库 PostgreSQL 连接池配置；非法值写入 error，不阻止应用启动。"""

    source = _SettingsSource(ENV_FILE)
    try:
        raw_url = source.get("HHU_DATABASE_URL")
        database_url = _validate_postgres_dsn(raw_url) if raw_url else None
        pool_min = _parse_positive_int(
            source.get("HHU_DB_POOL_MIN_SIZE"),
            "HHU_DB_POOL_MIN_SIZE",
            DEFAULT_DB_POOL_MIN_SIZE,
        )
        pool_max = _parse_positive_int(
            source.get("HHU_DB_POOL_MAX_SIZE"),
            "HHU_DB_POOL_MAX_SIZE",
            DEFAULT_DB_POOL_MAX_SIZE,
        )
        if pool_min > pool_max:
            raise ValueError("HHU_DB_POOL_MIN_SIZE 不能大于 HHU_DB_POOL_MAX_SIZE。")
        pool_timeout = _parse_non_negative_float(
            source.get("HHU_DB_POOL_TIMEOUT_SECONDS"),
            "HHU_DB_POOL_TIMEOUT_SECONDS",
            DEFAULT_DB_POOL_TIMEOUT_SECONDS,
        )
        if pool_timeout <= 0:
            raise ValueError("HHU_DB_POOL_TIMEOUT_SECONDS 必须大于 0。")
        return DatabaseConfigState(
            database_url=database_url,
            pool_min_size=pool_min,
            pool_max_size=pool_max,
            pool_timeout_seconds=pool_timeout,
        )
    except (ValueError, QueryConfigError) as exc:
        return DatabaseConfigState(error=f"数据库配置无效：{exc}")


# ---------------------------------------------------------------------------
# R010 B：独立资料 Worker 与 Redis 跨进程模型限流配置（启动快照）
# ---------------------------------------------------------------------------

DEFAULT_MATERIAL_WORKER_MODE = "inline"
DEFAULT_MATERIAL_JOB_LEASE_SECONDS = 60.0
DEFAULT_MATERIAL_JOB_HEARTBEAT_SECONDS = 15.0
DEFAULT_MATERIAL_JOB_POLL_SECONDS = 0.5
DEFAULT_MATERIAL_JOB_MAX_ATTEMPTS = 3


@dataclass(frozen=True)
class MaterialWorkerConfigState:
    mode: str = DEFAULT_MATERIAL_WORKER_MODE  # inline | queue
    lease_seconds: float = DEFAULT_MATERIAL_JOB_LEASE_SECONDS
    heartbeat_seconds: float = DEFAULT_MATERIAL_JOB_HEARTBEAT_SECONDS
    poll_seconds: float = DEFAULT_MATERIAL_JOB_POLL_SECONDS
    max_attempts: int = DEFAULT_MATERIAL_JOB_MAX_ATTEMPTS
    error: str | None = None

    @property
    def use_queue(self) -> bool:
        return self.mode == "queue" and self.error is None


def load_material_worker_config_state() -> MaterialWorkerConfigState:
    source = _SettingsSource(ENV_FILE)
    try:
        raw_mode = (source.get("HHU_MATERIAL_WORKER_MODE") or DEFAULT_MATERIAL_WORKER_MODE).strip().lower()
        if raw_mode not in {"inline", "queue"}:
            raise ValueError("HHU_MATERIAL_WORKER_MODE 仅支持 inline 或 queue。")
        lease_seconds = _parse_non_negative_float(
            source.get("HHU_MATERIAL_JOB_LEASE_SECONDS"),
            "HHU_MATERIAL_JOB_LEASE_SECONDS",
            DEFAULT_MATERIAL_JOB_LEASE_SECONDS,
        )
        heartbeat_seconds = _parse_non_negative_float(
            source.get("HHU_MATERIAL_JOB_HEARTBEAT_SECONDS"),
            "HHU_MATERIAL_JOB_HEARTBEAT_SECONDS",
            DEFAULT_MATERIAL_JOB_HEARTBEAT_SECONDS,
        )
        poll_seconds = _parse_non_negative_float(
            source.get("HHU_MATERIAL_JOB_POLL_SECONDS"),
            "HHU_MATERIAL_JOB_POLL_SECONDS",
            DEFAULT_MATERIAL_JOB_POLL_SECONDS,
        )
        max_attempts = _parse_positive_int(
            source.get("HHU_MATERIAL_JOB_MAX_ATTEMPTS"),
            "HHU_MATERIAL_JOB_MAX_ATTEMPTS",
            DEFAULT_MATERIAL_JOB_MAX_ATTEMPTS,
        )
        if lease_seconds <= 0 or heartbeat_seconds <= 0 or poll_seconds <= 0:
            raise ValueError("资料 worker 租约/心跳/轮询时长必须大于 0。")
        return MaterialWorkerConfigState(
            mode=raw_mode,
            lease_seconds=lease_seconds,
            heartbeat_seconds=heartbeat_seconds,
            poll_seconds=poll_seconds,
            max_attempts=max_attempts,
        )
    except (ValueError, QueryConfigError) as exc:
        return MaterialWorkerConfigState(error=f"资料 worker 配置无效：{exc}")


DEFAULT_REDIS_CHAT_RPM = 120
DEFAULT_REDIS_MATERIAL_RPM = 30
DEFAULT_REDIS_RPM_WINDOW_SECONDS = 60.0
DEFAULT_REDIS_LEASE_TTL_SECONDS = 60.0
DEFAULT_REDIS_KEY_PREFIX = "hhu:r010"
DEFAULT_REDIS_SOCKET_TIMEOUT_SECONDS = 2.0


@dataclass(frozen=True)
class RedisConfigState:
    redis_url: str | None = field(default=None, repr=False)
    chat_rpm: int = DEFAULT_REDIS_CHAT_RPM
    material_rpm: int = DEFAULT_REDIS_MATERIAL_RPM
    rpm_window_seconds: float = DEFAULT_REDIS_RPM_WINDOW_SECONDS
    lease_ttl_seconds: float = DEFAULT_REDIS_LEASE_TTL_SECONDS
    key_prefix: str = DEFAULT_REDIS_KEY_PREFIX
    socket_timeout_seconds: float = DEFAULT_REDIS_SOCKET_TIMEOUT_SECONDS
    error: str | None = None

    @property
    def is_enabled(self) -> bool:
        return bool(self.redis_url or self.error)


def _validate_redis_url(raw: str) -> str:
    try:
        parsed = urlparse(raw)
        hostname = parsed.hostname
        parsed.port
    except ValueError as exc:
        raise ValueError("HHU_REDIS_URL 格式无效。") from exc
    if parsed.scheme not in {"redis", "rediss"} or not hostname:
        raise ValueError("HHU_REDIS_URL 必须是合法的 redis:// 或 rediss:// 地址。")
    return raw


def load_redis_config_state() -> RedisConfigState:
    source = _SettingsSource(ENV_FILE)
    try:
        raw_url = source.get("HHU_REDIS_URL")
        redis_url = _validate_redis_url(raw_url) if raw_url else None
        chat_rpm = _parse_positive_int(
            source.get("HHU_MODEL_RPM_CHAT"),
            "HHU_MODEL_RPM_CHAT",
            DEFAULT_REDIS_CHAT_RPM,
        )
        material_rpm = _parse_positive_int(
            source.get("HHU_MODEL_RPM_MATERIAL"),
            "HHU_MODEL_RPM_MATERIAL",
            DEFAULT_REDIS_MATERIAL_RPM,
        )
        rpm_window = _parse_non_negative_float(
            source.get("HHU_MODEL_RPM_WINDOW_SECONDS"),
            "HHU_MODEL_RPM_WINDOW_SECONDS",
            DEFAULT_REDIS_RPM_WINDOW_SECONDS,
        )
        lease_ttl = _parse_non_negative_float(
            source.get("HHU_REDIS_LEASE_TTL_SECONDS"),
            "HHU_REDIS_LEASE_TTL_SECONDS",
            DEFAULT_REDIS_LEASE_TTL_SECONDS,
        )
        socket_timeout = _parse_non_negative_float(
            source.get("HHU_REDIS_SOCKET_TIMEOUT_SECONDS"),
            "HHU_REDIS_SOCKET_TIMEOUT_SECONDS",
            DEFAULT_REDIS_SOCKET_TIMEOUT_SECONDS,
        )
        prefix = (source.get("HHU_REDIS_KEY_PREFIX") or DEFAULT_REDIS_KEY_PREFIX).strip()
        if rpm_window <= 0 or lease_ttl <= 0 or socket_timeout <= 0:
            raise ValueError("Redis 时间窗、租约和超时必须大于 0。")
        return RedisConfigState(
            redis_url=redis_url,
            chat_rpm=chat_rpm,
            material_rpm=material_rpm,
            rpm_window_seconds=rpm_window,
            lease_ttl_seconds=lease_ttl,
            key_prefix=prefix or DEFAULT_REDIS_KEY_PREFIX,
            socket_timeout_seconds=socket_timeout,
        )
    except (ValueError, QueryConfigError) as exc:
        return RedisConfigState(error=f"Redis 限流配置无效：{exc}")


# ---------------------------------------------------------------------------
# R010 C：Qdrant 向量服务化与多进程节点标识配置（启动快照）
# ---------------------------------------------------------------------------

DEFAULT_QDRANT_TIMEOUT_SECONDS = 3.0
DEFAULT_QDRANT_COLLECTION_PREFIX = "hhu_qbank"


@dataclass(frozen=True)
class QdrantConfigState:
    qdrant_url: str | None = field(default=None, repr=False)
    api_key: str | None = field(default=None, repr=False)
    collection_prefix: str = DEFAULT_QDRANT_COLLECTION_PREFIX
    timeout_seconds: float = DEFAULT_QDRANT_TIMEOUT_SECONDS
    error: str | None = None

    @property
    def is_remote(self) -> bool:
        return bool(self.qdrant_url and self.error is None)


def load_qdrant_config_state() -> QdrantConfigState:
    source = _SettingsSource(ENV_FILE)
    try:
        raw_url = source.get("HHU_QDRANT_URL")
        qdrant_url: str | None = None
        if raw_url:
            parsed = urlparse(raw_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("HHU_QDRANT_URL 必须是合法的 http:// 或 https:// 地址。")
            qdrant_url = raw_url.rstrip("/")
        api_key = source.get("HHU_QDRANT_API_KEY") or None
        prefix = (source.get("HHU_QDRANT_COLLECTION_PREFIX") or DEFAULT_QDRANT_COLLECTION_PREFIX).strip()
        timeout = _parse_non_negative_float(
            source.get("HHU_QDRANT_TIMEOUT_SECONDS"),
            "HHU_QDRANT_TIMEOUT_SECONDS",
            DEFAULT_QDRANT_TIMEOUT_SECONDS,
        )
        if timeout <= 0:
            raise ValueError("HHU_QDRANT_TIMEOUT_SECONDS 必须大于 0。")
        return QdrantConfigState(
            qdrant_url=qdrant_url,
            api_key=api_key,
            collection_prefix=prefix or DEFAULT_QDRANT_COLLECTION_PREFIX,
            timeout_seconds=timeout,
        )
    except (ValueError, QueryConfigError) as exc:
        return QdrantConfigState(error=f"Qdrant 配置无效：{exc}")
