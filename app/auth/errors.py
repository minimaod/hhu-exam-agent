"""认证领域错误；接口层统一映射。"""


class AuthError(Exception):
    """认证相关错误基类。"""


class InvalidCredentialsError(AuthError):
    """用户名/密码错误或账号已禁用；对外使用统一文案。"""


class UsernameTakenError(AuthError):
    """用户名已存在。"""


class InviteInvalidError(AuthError):
    """邀请码不存在、已使用或已过期。"""


class AuthStorageError(AuthError):
    """认证数据库不可用或损坏。"""


class EmailInvalidError(AuthError):
    """邮箱格式无效或使用了被限制的域名。"""


class EmailConflictError(AuthError):
    """邮箱已绑定或账号已有验证邮箱。"""


class EmailCodeInvalidError(AuthError):
    """验证码错误、过期、已用或与当前操作不匹配。"""


class EmailAuthUnavailableError(AuthError):
    """邮箱功能关闭或供应商暂不可用。"""


class HumanVerificationError(AuthError):
    """人机校验未通过。"""


class AuthRateLimitedError(AuthError):
    """发信或登录达到当前窗口上限。"""

    def __init__(self, retry_after: int) -> None:
        super().__init__("操作过于频繁，请稍后再试。")
        self.retry_after = retry_after
