"""F012 认证接口：注册、登录、退出与当前用户。"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from app.analytics.service import enqueue_server_event
from app.auth.dependencies import (
    get_auth_config,
    get_auth_service,
    get_session_token,
    require_public_csrf,
    require_user,
)
from app.auth.errors import (
    AuthError,
    AuthRateLimitedError,
    AuthStorageError,
    EmailAuthUnavailableError,
    EmailCodeInvalidError,
    EmailConflictError,
    EmailInvalidError,
    HumanVerificationError,
    InvalidCredentialsError,
    InviteInvalidError,
    UsernameTakenError,
)
from app.auth.models import AccountTier, User
from app.auth.passwords import AuthPasswordError
from app.auth.service import AuthService
from app.config import AuthConfigState

router = APIRouter(tags=["auth"])


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    invite_code: str = Field(min_length=6, max_length=200)
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=256)


class UserView(BaseModel):
    id: str
    username: str
    created_at: str
    is_admin: bool = False
    email: str | None = None
    email_verified_at: str | None = None
    account_tier: AccountTier = "invited"


def _view(user: User, config: AuthConfigState | None = None) -> UserView:
    is_admin = (
        config.is_admin(user_id=user.id, username=user.username)
        if config is not None
        else False
    )
    return UserView(
        id=user.id,
        username=user.username,
        created_at=user.created_at,
        is_admin=is_admin,
        email=user.email,
        email_verified_at=user.email_verified_at,
        account_tier=user.account_tier,
    )


class AuthOptions(BaseModel):
    email_auth_enabled: bool
    turnstile_site_key: str | None = None
    turnstile_region: str | None = None
    standard_daily_limit: int | None = None


class SendEmailCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    turnstile_token: str = Field(min_length=1, max_length=2048)


class SendPublicEmailCodeRequest(SendEmailCodeRequest):
    purpose: Literal["register", "reset"]


class EmailCodeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=6, max_length=6, pattern=r"^[0-9]{6}$")
    password: str = Field(min_length=1, max_length=256)


class EmailRegisterRequest(EmailCodeRequest):
    username: str = Field(min_length=1, max_length=64)


class EmailCodeAccepted(BaseModel):
    message: str = "如果邮箱符合条件，验证码将发送到该地址。"


def _email_http_error(exc: AuthError | AuthPasswordError) -> HTTPException:
    if isinstance(exc, AuthRateLimitedError):
        return HTTPException(status_code=429, detail=str(exc), headers={"Retry-After": str(exc.retry_after)})
    if isinstance(exc, InvalidCredentialsError):
        return HTTPException(status_code=401, detail=str(exc))
    if isinstance(exc, (UsernameTakenError, EmailConflictError)):
        return HTTPException(status_code=409, detail=str(exc))
    if isinstance(exc, (EmailCodeInvalidError, HumanVerificationError)):
        return HTTPException(status_code=400, detail=str(exc))
    if isinstance(exc, (EmailInvalidError, AuthPasswordError)):
        return HTTPException(status_code=422, detail=str(exc))
    if isinstance(exc, (AuthStorageError, EmailAuthUnavailableError)):
        return HTTPException(status_code=503, detail=str(exc))
    return HTTPException(status_code=503, detail="账号服务暂时不可用，请稍后重试。")


def _client_ip(request: Request) -> str:
    return request.client.host if request.client is not None else "unknown"


def _set_cookie(
    response: Response,
    config: AuthConfigState,
    token: str,
    *,
    max_age: int,
) -> None:
    response.set_cookie(
        key=config.cookie_name,
        value=token,
        max_age=max_age,
        httponly=True,
        samesite="lax",
        secure=config.cookie_secure,
        path="/",
    )


@router.post(
    "/auth/register",
    status_code=201,
    response_model=UserView,
    dependencies=[Depends(require_public_csrf)],
    summary="凭一次性邀请码注册",
)
def register(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    service: Annotated[AuthService, Depends(get_auth_service)],
    config: Annotated[AuthConfigState, Depends(get_auth_config)],
) -> UserView:
    try:
        user, session = service.register(
            invite_code=payload.invite_code,
            username=payload.username,
            password=payload.password,
        )
    except AuthPasswordError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except UsernameTakenError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except InviteInvalidError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except AuthStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    store = getattr(request.app.state, "conversation_store", None)
    db_path = getattr(store, "db_path", None)
    if db_path is not None and getattr(store, "error", None) is None:
        enqueue_server_event(
            db_path,
            event="register_success",
            visitor_id=request.headers.get("x-hhu-visitor-id") or request.cookies.get("hhu_vid"),
            user_agent=request.headers.get("user-agent"),
            from_source=request.headers.get("x-hhu-from-source"),
        )
    _set_cookie(
        response,
        config,
        session.token,
        max_age=config.session_ttl_days * 24 * 3600,
    )
    return _view(user, config)


@router.post(
    "/auth/login",
    response_model=UserView,
    dependencies=[Depends(require_public_csrf)],
    summary="用户名密码登录",
)
def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    service: Annotated[AuthService, Depends(get_auth_service)],
    config: Annotated[AuthConfigState, Depends(get_auth_config)],
) -> UserView:
    try:
        user, session = service.login(
            username=payload.username,
            password=payload.password,
            client_ip=_client_ip(request),
        )
    except AuthPasswordError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except InvalidCredentialsError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    except AuthRateLimitedError as exc:
        raise _email_http_error(exc) from exc
    except AuthStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    _set_cookie(
        response,
        config,
        session.token,
        max_age=config.session_ttl_days * 24 * 3600,
    )
    return _view(user, config)


@router.post(
    "/auth/logout",
    status_code=204,
    summary="退出当前会话",
)
def logout(
    request: Request,
    response: Response,
    service: Annotated[AuthService, Depends(get_auth_service)],
    config: Annotated[AuthConfigState, Depends(get_auth_config)],
    _user: Annotated[User, Depends(require_user)],
) -> Response:
    token = get_session_token(request)
    if token:
        service.logout(token)
    response.delete_cookie(
        key=config.cookie_name,
        path="/",
        httponly=True,
        samesite="lax",
        secure=config.cookie_secure,
    )
    response.status_code = 204
    return response


@router.get("/me", response_model=UserView, summary="当前登录用户")
def me(
    user: Annotated[User, Depends(require_user)],
    config: Annotated[AuthConfigState, Depends(get_auth_config)],
) -> UserView:
    return _view(user, config)


@router.get("/auth/options", response_model=AuthOptions, summary="公开登录与注册选项")
def auth_options(
    request: Request,
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> AuthOptions:
    site_key = service.email_site_key
    usage_config = getattr(request.app.state, "usage_config", None)
    standard_daily_limit = (
        usage_config.standard_model_requests
        if usage_config is not None and getattr(usage_config, "error", None) is None
        else None
    )
    return AuthOptions(
        email_auth_enabled=site_key is not None,
        turnstile_site_key=site_key,
        turnstile_region=service.email_region if site_key is not None else None,
        standard_daily_limit=standard_daily_limit,
    )


@router.post(
    "/auth/email/code", status_code=202, response_model=EmailCodeAccepted,
    dependencies=[Depends(require_public_csrf)], summary="请求注册或重置验证码",
)
def send_public_email_code(
    payload: SendPublicEmailCodeRequest, request: Request,
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> EmailCodeAccepted:
    try:
        service.send_email_code(
            email=payload.email, purpose=payload.purpose, human_token=payload.turnstile_token,
            client_ip=_client_ip(request),
        )
    except AuthError as exc:
        raise _email_http_error(exc) from exc
    return EmailCodeAccepted()


@router.post(
    "/auth/email/register", status_code=201, response_model=UserView,
    dependencies=[Depends(require_public_csrf)], summary="凭邮箱验证码注册",
)
def register_email(
    payload: EmailRegisterRequest, request: Request, response: Response,
    service: Annotated[AuthService, Depends(get_auth_service)],
    config: Annotated[AuthConfigState, Depends(get_auth_config)],
) -> UserView:
    try:
        user, session = service.register_email(
            email=payload.email, username=payload.username, password=payload.password,
            code=payload.code, client_ip=_client_ip(request),
        )
    except (AuthError, AuthPasswordError) as exc:
        raise _email_http_error(exc) from exc
    store = getattr(request.app.state, "conversation_store", None)
    db_path = getattr(store, "db_path", None)
    if db_path is not None and getattr(store, "error", None) is None:
        enqueue_server_event(
            db_path,
            event="register_success",
            visitor_id=request.headers.get("x-hhu-visitor-id") or request.cookies.get("hhu_vid"),
            user_agent=request.headers.get("user-agent"),
            from_source=request.headers.get("x-hhu-from-source"),
        )
    _set_cookie(response, config, session.token, max_age=config.session_ttl_days * 24 * 3600)
    return _view(user, config)


@router.post(
    "/auth/password/reset", status_code=204, dependencies=[Depends(require_public_csrf)],
    summary="凭邮箱验证码重置密码",
)
def reset_password(
    payload: EmailCodeRequest, request: Request,
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> Response:
    try:
        service.reset_password(email=payload.email, code=payload.code, password=payload.password, client_ip=_client_ip(request))
    except (AuthError, AuthPasswordError) as exc:
        raise _email_http_error(exc) from exc
    return Response(status_code=204)


@router.post("/me/email/code", status_code=202, response_model=EmailCodeAccepted, summary="请求补绑邮箱验证码")
def send_bind_email_code(
    payload: SendEmailCodeRequest, request: Request,
    user: Annotated[User, Depends(require_user)],
    service: Annotated[AuthService, Depends(get_auth_service)],
) -> EmailCodeAccepted:
    try:
        service.send_email_code(
            email=payload.email, purpose="bind", human_token=payload.turnstile_token,
            client_ip=_client_ip(request), user=user,
        )
    except AuthError as exc:
        raise _email_http_error(exc) from exc
    return EmailCodeAccepted()


@router.post("/me/email", response_model=UserView, summary="使用当前密码和验证码补绑邮箱")
def bind_email(
    payload: EmailCodeRequest, request: Request,
    user: Annotated[User, Depends(require_user)],
    service: Annotated[AuthService, Depends(get_auth_service)],
    config: Annotated[AuthConfigState, Depends(get_auth_config)],
) -> UserView:
    try:
        updated = service.bind_email(
            user=user, email=payload.email, code=payload.code, password=payload.password,
            client_ip=_client_ip(request),
        )
    except AuthError as exc:
        raise _email_http_error(exc) from exc
    return _view(updated, config)
