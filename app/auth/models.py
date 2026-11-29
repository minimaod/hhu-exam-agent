"""认证领域对象。"""

from dataclasses import dataclass
from typing import Literal


AccountTier = Literal["invited", "standard"]
EmailPurpose = Literal["register", "reset", "bind"]


@dataclass(frozen=True)
class User:
    id: str
    username: str
    created_at: str
    disabled_at: str | None = None
    email: str | None = None
    email_verified_at: str | None = None
    account_tier: AccountTier = "invited"

    @property
    def disabled(self) -> bool:
        return self.disabled_at is not None


@dataclass(frozen=True)
class IssuedSession:
    token: str
    expires_at: str
