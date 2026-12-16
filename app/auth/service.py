"""认证用例：注册、登录、退出和管理员命令共用。"""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.auth.email_verification import (
    EmailVerificationProvider, ResendTurnstileProvider, check_disposable_email, email_code_digest, normalize_email,
)
from app.auth.errors import (
    EmailAuthUnavailableError,
    EmailCodeInvalidError,
    EmailInvalidError,
    HumanVerificationError,
    InvalidCredentialsError,
    UsernameTakenError,
)
from app.auth.models import EmailPurpose, IssuedSession, User
from app.auth.passwords import (
    AuthPasswordError,
    dummy_verify,
    hash_password,
    normalize_username,
    validate_password,
    validate_username,
    verify_password,
)
from app.auth.repository import AuthRepository
from app.config import EmailAuthConfigState
from app.db.runtime import StoreHandle

_INVALID_CREDENTIALS = "用户名或密码错误。"


@dataclass(frozen=True)
class AuthSettings:
    cookie_name: str = "hhu_session"
    cookie_secure: bool = False
    session_ttl_days: int = 14
    allowed_origins: tuple[str, ...] = ()
    reserved_public_usernames: frozenset[str] = frozenset()


class AuthService:
    def __init__(
        self, db_path: Path | StoreHandle, settings: AuthSettings, *, email_config: EmailAuthConfigState | None = None,
        email_provider: EmailVerificationProvider | None = None,
    ) -> None:
        self._repository = AuthRepository(db_path)
        self._settings = settings
        self._email_config = email_config or EmailAuthConfigState()
        self._email_provider = (email_provider or ResendTurnstileProvider(self._email_config)) if self._email_config.enabled else None

    @property
    def settings(self) -> AuthSettings:
        return self._settings

    @property
    def repository(self) -> AuthRepository:
        return self._repository

    @property
    def email_site_key(self) -> str | None:
        return self._email_config.turnstile_site_key if self._email_provider is not None else None

    @property
    def email_region(self) -> str:
        return self._email_config.turnstile_region

    def _require_email_provider(self) -> EmailVerificationProvider:
        if self._email_provider is None:
            raise EmailAuthUnavailableError("邮箱认证暂未开放或当前不可用。")
        return self._email_provider

    def send_email_code(
        self, *, email: str, purpose: EmailPurpose, human_token: str, client_ip: str, user: User | None = None,
    ) -> None:
        provider = self._require_email_provider()
        normalized = normalize_email(email)
        if purpose in {"register", "bind"}:
            check_disposable_email(normalized, self._email_config.blocked_domains)
        self._repository.reserve_email_request(client_ip, sending=True)
        if not provider.verify_human(human_token, purpose, client_ip):
            raise HumanVerificationError("人机校验未通过，请重新验证。")
        challenge_id = str(uuid.uuid4())
        code = f"{secrets.randbelow(1_000_000):06d}"
        digest = email_code_digest(self._email_config.code_secret, challenge_id, normalized, purpose, code)
        if self._repository.reserve_email_code(
            challenge_id=challenge_id, email=normalized, purpose=purpose, digest=digest,
            client_ip=client_ip, bind_user_id=user.id if user is not None else None,
        ):
            provider.send_code(normalized, code, purpose, challenge_id)
            self._repository.activate_email_code(challenge_id)

    def register_email(
        self, *, email: str, code: str, username: str, password: str, client_ip: str,
    ) -> tuple[User, IssuedSession]:
        self._require_email_provider()
        normalized = normalize_email(email)
        check_disposable_email(normalized, self._email_config.blocked_domains)
        clean_username = validate_username(username)
        if normalize_username(clean_username) in self._settings.reserved_public_usernames:
            raise UsernameTakenError("用户名已被使用。")
        self._repository.reserve_email_request(client_ip, sending=False)
        user = self._repository.register_with_email(
            email=normalized, code=code, secret=self._email_config.code_secret, username=clean_username,
            password_hash=hash_password(password),
        )
        return user, self._issue(user)

    def reset_password(self, *, email: str, code: str, password: str, client_ip: str) -> None:
        self._require_email_provider()
        normalized = normalize_email(email)
        self._repository.reserve_email_request(client_ip, sending=False)
        user = self._repository.find_user_by_email(normalized)
        if user is None or user.disabled:
            raise EmailCodeInvalidError("验证码无效或已过期，请重新发送。")
        self._repository.reset_password_with_email(
            email=normalized, code=code, secret=self._email_config.code_secret, user_id=user.id,
            password_hash=hash_password(password),
        )

    def bind_email(self, *, user: User, email: str, code: str, password: str, client_ip: str) -> User:
        self._require_email_provider()
        normalized = normalize_email(email)
        check_disposable_email(normalized, self._email_config.blocked_domains)
        self._repository.reserve_email_request(client_ip, sending=False)
        stored = self._repository.get_password_hash(user.id)
        if stored is None or not verify_password(password, stored):
            raise InvalidCredentialsError(_INVALID_CREDENTIALS)
        return self._repository.bind_verified_email(
            email=normalized, code=code, secret=self._email_config.code_secret, user_id=user.id,
            verified_password_hash=stored,
        )

    # ------------------------------------------------------------------
    def register(
        self, *, invite_code: str, username: str, password: str
    ) -> tuple[User, IssuedSession]:
        clean_username = validate_username(username)
        validate_password(password)
        user = self._repository.register_with_invite(
            invite_code=invite_code,
            username=clean_username,
            password_hash=hash_password(password),
        )
        return user, self._issue(user)

    def login(self, *, username: str, password: str, client_ip: str = "local") -> tuple[User, IssuedSession]:
        identity = normalize_username(username)
        if "@" in identity:
            try:
                identity = normalize_email(username)
            except EmailInvalidError:
                user = None
            else:
                user = self._repository.find_user_by_email(identity)
        else:
            user = self._repository.find_user_by_username(username)
        rate_identity = f"user:{user.id}" if user is not None else f"identifier:{identity}"
        reservations = self._repository.reserve_login(rate_identity, client_ip)
        if user is None:
            dummy_verify(password)
            raise InvalidCredentialsError(_INVALID_CREDENTIALS)
        stored = self._repository.get_password_hash(user.id)
        if user.disabled or stored is None:
            dummy_verify(password)
            raise InvalidCredentialsError(_INVALID_CREDENTIALS)
        if not verify_password(password, stored):
            raise InvalidCredentialsError(_INVALID_CREDENTIALS)
        session = self._repository.create_session(
            user.id, ttl_days=self._settings.session_ttl_days,
            verified_password_hash=stored, rate_reservations=reservations,
        )
        return user, session

    def logout(self, token: str) -> None:
        self._repository.revoke_session(token)

    def current_user(self, token: str) -> User | None:
        return self._repository.resolve_session(token)

    def _issue(self, user: User) -> IssuedSession:
        return self._repository.create_session(
            user.id, ttl_days=self._settings.session_ttl_days
        )

    # ------------------------------------------------------------------
    # 管理员命令行
    # ------------------------------------------------------------------
    def create_invite(
        self,
        *,
        label: str | None = None,
        expires_in_days: int | None = None,
        created_by: str | None = None,
    ) -> tuple[str, str]:
        return self._repository.create_invite(
            label=label,
            expires_in_days=expires_in_days,
            created_by=created_by,
        )

    def list_users(self) -> list[User]:
        return self._repository.list_users()

    def disable_user(self, username: str) -> User | None:
        return self._repository.disable_user(username)

    def prune_sessions(self) -> int:
        return self._repository.prune_sessions()


__all__ = [
    "AuthService",
    "AuthSettings",
    "AuthPasswordError",
    "InvalidCredentialsError",
    "UsernameTakenError",
]
