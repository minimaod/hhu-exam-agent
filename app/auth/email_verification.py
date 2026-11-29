"""邮箱规范化、验证码摘要与外发服务适配器。"""

from __future__ import annotations

import hmac
import json
import re
from ipaddress import ip_address
from typing import Protocol

import httpx

from app.auth.errors import EmailAuthUnavailableError, EmailInvalidError
from app.auth.models import EmailPurpose
from app.config import EmailAuthConfigState

_LOCAL = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}", re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_DISPOSABLE_DOMAINS = frozenset({
    "10minutemail.com", "guerrillamail.com", "maildrop.cc", "mailinator.com", "tempmail.com", "yopmail.com",
})
_PURPOSE_LABELS: dict[EmailPurpose, str] = {
    "register": "注册账号", "reset": "重置密码", "bind": "绑定邮箱",
}


def normalize_email(raw: str) -> str:
    local, separator, domain = raw.strip().lower().rpartition("@")
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise EmailInvalidError("请输入有效邮箱地址。") from exc
    labels = domain.split(".")
    if (
        not separator or not _LOCAL.fullmatch(local) or local.startswith(".")
        or local.endswith(".") or ".." in local or len(labels) < 2
        or not all(_LABEL.fullmatch(label) for label in labels)
        or len(local) + len(domain) + 1 > 254
    ):
        raise EmailInvalidError("请输入有效邮箱地址。")
    return f"{local}@{domain}"


def check_disposable_email(email: str, extra_domains: tuple[str, ...]) -> None:
    domain = email.rsplit("@", 1)[1]
    if any(domain == item or domain.endswith("." + item) for item in (*_DISPOSABLE_DOMAINS, *extra_domains)):
        raise EmailInvalidError("请使用长期使用的邮箱地址。")


def email_code_digest(secret: str, challenge_id: str, email: str, purpose: EmailPurpose, code: str) -> str:
    payload = json.dumps([challenge_id, email, purpose, code], separators=(",", ":"))
    return hmac.digest(secret.encode("utf-8"), payload.encode("utf-8"), "sha256").hex()


class EmailVerificationProvider(Protocol):
    def verify_human(self, token: str, purpose: EmailPurpose, client_ip: str) -> bool: ...

    def send_code(self, email: str, code: str, purpose: EmailPurpose, challenge_id: str) -> None: ...


class ResendTurnstileProvider:
    def __init__(self, config: EmailAuthConfigState, client: httpx.Client | None = None) -> None:
        self._config = config
        self._post = client.post if client is not None else httpx.post

    def verify_human(self, token: str, purpose: EmailPurpose, client_ip: str) -> bool:
        host = "challenges.cloudflare-cn.com" if self._config.turnstile_region == "china" else "challenges.cloudflare.com"
        payload = {"secret": self._config.turnstile_secret, "response": token}
        try:
            payload["remoteip"] = str(ip_address(client_ip))
        except ValueError:
            pass
        try:
            response = self._post(f"https://{host}/turnstile/v0/siteverify", json=payload, timeout=8.0)
            response.raise_for_status()
            result = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise EmailAuthUnavailableError("人机校验服务暂不可用，请稍后重试。") from exc
        if not isinstance(result, dict):
            raise EmailAuthUnavailableError("人机校验服务暂不可用，请稍后重试。")
        return (
            result.get("success") is True
            and result.get("hostname") == self._config.turnstile_hostname
            and result.get("action") == f"email-{purpose}"
        )

    def send_code(self, email: str, code: str, purpose: EmailPurpose, challenge_id: str) -> None:
        label = _PURPOSE_LABELS[purpose]
        try:
            response = self._post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {self._config.resend_api_key}", "Idempotency-Key": challenge_id},
                json={
                    "from": self._config.sender,
                    "to": [email],
                    "subject": f"河海大学考试复习助手 · {label}验证码",
                    "text": f"你的{label}验证码为 {code}，10 分钟内有效。请勿将验证码告知他人。",
                },
                timeout=8.0,
            )
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]:
                raise ValueError("missing email delivery id")
        except (httpx.HTTPError, ValueError) as exc:
            raise EmailAuthUnavailableError("邮件暂时无法发送，请稍后重试。") from exc
