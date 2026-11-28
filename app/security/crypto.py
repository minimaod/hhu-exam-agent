"""个人 API 密钥的认证加密、脱敏与密钥轮换支持。

使用 AES-256-GCM（12 字节随机 nonce），并通过 AAD 绑定 ``owner_id`` 与 ``key_id``，
防止密文跨账号调包。存储格式：``v1:<key_id>:<base64url(nonce + ciphertext + tag)>``。
"""

from __future__ import annotations

import base64
import binascii
import os
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENVELOPE_VERSION = "v1"
_NONCE_BYTES = 12
_KEY_BYTES = 32


class KeyCryptoError(Exception):
    """加密配置非法或密文解密失败；消息绝不含密钥原文。"""


def decode_master_key(raw: str, *, name: str = "HHU_API_KEY_ENCRYPTION_KEY") -> bytes:
    """解析 32 字节 Base64url 编码的主密钥。"""

    text = raw.strip()
    if not text:
        raise KeyCryptoError(f"{name} 不能为空。")
    padded = text + "=" * (-len(text) % 4)
    try:
        key = base64.urlsafe_b64decode(padded.encode("ascii"))
    except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
        raise KeyCryptoError(f"{name} 必须是合法的 Base64url 编码。") from exc
    if len(key) != _KEY_BYTES:
        raise KeyCryptoError(f"{name} 解码后必须为 {_KEY_BYTES} 字节。")
    return key


def mask_api_key(api_key: str) -> str:
    """生成用于界面展示的脱敏标识，不暴露完整密钥。"""

    cleaned = api_key.strip()
    if len(cleaned) <= 8:
        return "****"
    prefix = cleaned[:3] if cleaned.startswith("sk-") else cleaned[:2]
    suffix = cleaned[-4:]
    return f"{prefix}****{suffix}"


@dataclass(frozen=True)
class ApiKeyCipher:
    """支持多密钥 ID 轮换的 AES-256-GCM 加解密器。"""

    primary_key_id: str
    keys: dict[str, bytes]

    def __post_init__(self) -> None:
        if not self.primary_key_id or ":" in self.primary_key_id:
            raise KeyCryptoError("加密主密钥 ID 格式无效。")
        if self.primary_key_id not in self.keys:
            raise KeyCryptoError("加密主密钥配置不完整。")
        for key_id, raw in self.keys.items():
            if not key_id or ":" in key_id or len(raw) != _KEY_BYTES:
                raise KeyCryptoError("加密密钥条目无效。")

    @staticmethod
    def _aad(owner_id: str, key_id: str) -> bytes:
        return f"{ENVELOPE_VERSION}:{owner_id}:{key_id}".encode("utf-8")

    def encrypt(self, plaintext: str, *, owner_id: str) -> tuple[str, str]:
        """返回 ``(ciphertext_envelope, key_id)``。"""

        if not plaintext or not owner_id:
            raise KeyCryptoError("待加密内容或账号标识为空。")
        key_id = self.primary_key_id
        nonce = os.urandom(_NONCE_BYTES)
        aes = AESGCM(self.keys[key_id])
        ct = aes.encrypt(nonce, plaintext.encode("utf-8"), self._aad(owner_id, key_id))
        payload = base64.urlsafe_b64encode(nonce + ct).decode("ascii")
        return f"{ENVELOPE_VERSION}:{key_id}:{payload}", key_id

    def decrypt(self, envelope: str, *, owner_id: str) -> str:
        """按 ``owner_id`` 与密文头中的 ``key_id`` 验证并解密。"""

        parts = envelope.split(":", 2)
        if len(parts) != 3 or parts[0] != ENVELOPE_VERSION:
            raise KeyCryptoError("已保存的个人密钥格式无法识别。")
        _, key_id, encoded = parts
        key = self.keys.get(key_id)
        if key is None:
            raise KeyCryptoError("当前服务缺少对应版本的解密主密钥。")
        try:
            padded = encoded + "=" * (-len(encoded) % 4)
            raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        except (UnicodeEncodeError, binascii.Error, ValueError) as exc:
            raise KeyCryptoError("已保存的个人密钥密文已损坏。") from exc
        if len(raw) <= _NONCE_BYTES:
            raise KeyCryptoError("已保存的个人密钥密文长度无效。")
        nonce, ct = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
        try:
            plaintext = AESGCM(key).decrypt(nonce, ct, self._aad(owner_id, key_id))
            return plaintext.decode("utf-8")
        except (InvalidTag, UnicodeDecodeError) as exc:
            raise KeyCryptoError("已保存的个人密钥解密失败，请重新配置。") from exc
