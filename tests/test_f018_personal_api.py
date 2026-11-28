"""F018 个人 API 接入与计费来源隔离专项验证。

覆盖：
1. 加密存储、密钥脱敏、主密钥轮换、AAD 防跨账号调包、无明文落库；
2. 双账号独立密钥隔离，互不可读/改对方配置，且模型请求分别携带各自凭据；
3. 保存密钥不自动切换模式；删除个人密钥后不静默回退平台；
4. 个人 API 失效/余额不足/超时/解密失败/主密钥缺失均停止请求，禁止回退平台密钥；
5. 平台与个人用量完全分离；平台个人/全站额度耗尽不阻止个人模式；个人保护上限与验证限流生效；
6. 覆盖会话主链、/reply 重生成、错题纠正、个人资料指南/成果/OCR/试卷解答及 /api/query；
7. 任务执行中阻止切换模式、替换或删除密钥；
8. 失败恢复与 /reply 核对原计费来源与凭据版本，变更后明确拦截不串用；
9. v12 → v13 迁移兼容保留既有数据并正确回填 billing_source='platform'。
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth.migrate import migrate_database
from app.auth.service import AuthService, AuthSettings
from app.config import (
    DeepSeekSettings,
    PersonalApiConfigState,
    QueryConfigState,
)
from app.conversations import schema
from app.conversations.repository import ConversationRepository
from app.conversations.service import ConversationService
from app.main import app
from app.model_settings.errors import (
    BillingSourceChangedError,
    PersonalApiConfigUnavailableError,
    PersonalKeyDecryptError,
    PersonalKeyRequiredError,
)
from app.model_settings.repository import ModelSettingsRepository
from app.model_settings.service import ModelSettingsService
from app.model_settings.verifier import DeepSeekKeyVerifier
from app.quota.gate import UsageGate, UsageLimits
from app.quota.transport import QuotaTransport
from app.security.crypto import ApiKeyCipher, KeyCryptoError, decode_master_key, mask_api_key


from app.security.csrf import CSRF_HEADER

TEST_CSRF_HEADERS = {"Origin": "http://127.0.0.1:5173", CSRF_HEADER: "1"}


def _master_key(seed: bytes) -> str:
    return base64.urlsafe_b64encode((seed * 32)[:32]).decode("ascii")


def _register_and_login(
    client: TestClient, auth: AuthService, username: str, password: str = "Pass12345!"
) -> str:
    _, code = auth.create_invite(label=username)
    resp = client.post(
        "/api/auth/register",
        json={"invite_code": code, "username": username, "password": password},
        headers=TEST_CSRF_HEADERS,
    )
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _csrf_headers(client: TestClient) -> dict[str, str]:
    return dict(TEST_CSRF_HEADERS)


def _deepseek_ok_response(content: str = '{"ok": true}') -> httpx.Response:
    body = {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "model": "deepseek-flash",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 5, "total_tokens": 10},
    }
    return httpx.Response(200, json=body)


# ---------------------------------------------------------------------------
# 1. 加密、AAD 绑定、脱敏与密钥轮换
# ---------------------------------------------------------------------------


def test_crypto_aes_gcm_aad_and_rotation() -> None:
    k1 = decode_master_key(_master_key(b"A"))
    k2 = decode_master_key(_master_key(b"B"))
    cipher_v1 = ApiKeyCipher(primary_key_id="k1", keys={"k1": k1})
    secret = "sk-personal-secret-1234567890"
    envelope, key_id = cipher_v1.encrypt(secret, owner_id="user-a")
    assert key_id == "k1"
    assert secret not in envelope
    assert mask_api_key(secret) == "sk-****7890"
    assert cipher_v1.decrypt(envelope, owner_id="user-a") == secret

    # AAD 绑定 owner_id，跨账号无法解密
    with pytest.raises(KeyCryptoError):
        cipher_v1.decrypt(envelope, owner_id="user-b")

    # 轮换到 k2 并保留 k1 作为回退，旧密文仍可解密，新密文使用 k2
    cipher_v2 = ApiKeyCipher(primary_key_id="k2", keys={"k2": k2, "k1": k1})
    assert cipher_v2.decrypt(envelope, owner_id="user-a") == secret
    envelope_v2, key_id_v2 = cipher_v2.encrypt(secret, owner_id="user-a")
    assert key_id_v2 == "k2"
    assert cipher_v2.decrypt(envelope_v2, owner_id="user-a") == secret


# ---------------------------------------------------------------------------
# 2. 端到端配置接口、双账号隔离、用量分离与禁止回退平台
# ---------------------------------------------------------------------------


def test_two_accounts_isolated_keys_usage_and_no_platform_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)

    # 记录所有发往模拟供应商的 Authorization 头
    seen_auth_headers: list[tuple[str, str]] = []
    verify_statuses: dict[str, int] = {
        "sk-alice-key-11111111": 200,
        "sk-bob-key-22222222": 200,
        "sk-invalid-key-00000": 401,
        "sk-empty-balance-999": 200,
    }
    chat_statuses: dict[str, int] = {
        "sk-empty-balance-999": 402,
    }

    def verify_handler(request: httpx.Request) -> httpx.Response:
        auth_val = request.headers.get("authorization", "")
        token = auth_val.removeprefix("Bearer ").strip()
        status = verify_statuses.get(token, 401)
        return httpx.Response(status, json={"data": []} if status == 200 else {"error": "bad"})

    def chat_handler(request: httpx.Request) -> httpx.Response:
        auth_val = request.headers.get("authorization", "")
        token = auth_val.removeprefix("Bearer ").strip()
        seen_auth_headers.append((str(request.url.path), token))
        if token in chat_statuses:
            return httpx.Response(chat_statuses[token], json={"error": {"message": "insufficient balance"}})
        return _deepseek_ok_response('{"course": "高等数学", "exam_type": null, "unsupported_requirements": []}')

    from app.auth.dependencies import require_user

    monkeypatch.setenv("HHU_API_KEY_ENCRYPTION_KEY", _master_key(b"K"))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-platform-secret-999999")
    monkeypatch.setenv("HHU_MODEL_DAILY_LIMIT", "1")
    monkeypatch.setenv("HHU_SITE_DAILY_LIMIT", "1")
    monkeypatch.setenv("HHU_PERSONAL_MODEL_DAILY_LIMIT", "2")
    monkeypatch.setenv("HHU_PERSONAL_KEY_VERIFY_DAILY_LIMIT", "3")
    monkeypatch.setitem(app.dependency_overrides, require_user, require_user)
    app.dependency_overrides.pop(require_user, None)

    with TestClient(app) as client_a, TestClient(app) as client_b:
        # 替换验证器与模型传输层为本地 Mock
        gate: UsageGate = app.state.usage_gate
        app.state.model_http_client = httpx.AsyncClient(
            transport=QuotaTransport(gate, httpx.MockTransport(chat_handler)),
            timeout=None,
        )
        app.state.model_settings_service._verifier = DeepSeekKeyVerifier(
            transport=httpx.MockTransport(verify_handler)
        )
        auth: AuthService = app.state.auth_service
        alice_id = _register_and_login(client_a, auth, "alice")
        bob_id = _register_and_login(client_b, auth, "bob")

        # 初始模式为 platform
        r = client_a.get("/api/model-settings")
        assert r.status_code == 200
        assert r.json()["billing_mode"] == "platform"
        assert r.json()["has_personal_key"] is False

        # 未配置密钥不能切换到 personal
        r = client_a.patch("/api/model-settings/mode", json={"mode": "personal"}, headers=_csrf_headers(client_a))
        assert r.status_code == 409
        assert r.json()["code"] == "PERSONAL_KEY_REQUIRED"

        # 无效密钥验证被拒，且计入 verify 次数
        r = client_a.put(
            "/api/model-settings/personal-key",
            json={"api_key": "sk-invalid-key-00000"},
            headers=_csrf_headers(client_a),
        )
        assert r.status_code == 422
        assert r.json()["code"] == "PERSONAL_KEY_INVALID"
        assert "sk-invalid-key-00000" not in r.text

        # Alice 和 Bob 分别保存各自有效密钥；保存后不自动切换模式
        r = client_a.put(
            "/api/model-settings/personal-key",
            json={"api_key": "sk-alice-key-11111111"},
            headers=_csrf_headers(client_a),
        )
        assert r.status_code == 200
        body_a = r.json()
        assert body_a["billing_mode"] == "platform"
        assert body_a["has_personal_key"] is True
        assert body_a["key_hint"] == "sk-****1111"
        assert "sk-alice-key-11111111" not in r.text

        r = client_b.put(
            "/api/model-settings/personal-key",
            json={"api_key": "sk-bob-key-22222222"},
            headers=_csrf_headers(client_b),
        )
        assert r.status_code == 200
        assert r.json()["key_hint"] == "sk-****2222"

        # 数据库中绝不出现明文密钥
        with sqlite3.connect(db_path) as conn:
            raw_rows = conn.execute("SELECT owner_id, encrypted_api_key, key_hint FROM user_model_settings").fetchall()
        assert len(raw_rows) == 2
        for _owner, enc, _hint in raw_rows:
            assert "sk-alice-key-11111111" not in (enc or "")
            assert "sk-bob-key-22222222" not in (enc or "")

        # Alice 先在平台模式消耗掉唯一的平台 & 全站额度（limit=1）
        r = client_a.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_a))
        assert r.status_code == 200
        assert seen_auth_headers[-1][1] == "sk-platform-secret-999999"

        # 平台额度已满，Bob 在平台模式被 429 拦截
        r = client_b.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_b))
        assert r.status_code == 429
        assert r.json()["code"] == "MODEL_QUOTA_EXCEEDED"

        # Alice 和 Bob 主动切换到个人 API 模式
        assert client_a.patch("/api/model-settings/mode", json={"mode": "personal"}, headers=_csrf_headers(client_a)).status_code == 200
        assert client_b.patch("/api/model-settings/mode", json={"mode": "personal"}, headers=_csrf_headers(client_b)).status_code == 200

        # 平台全站已耗尽，但 Alice 和 Bob 的个人模式不受阻，且各自使用自己的密钥！
        r = client_a.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_a))
        assert r.status_code == 200
        assert seen_auth_headers[-1][1] == "sk-alice-key-11111111"

        r = client_b.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_b))
        assert r.status_code == 200
        assert seen_auth_headers[-1][1] == "sk-bob-key-22222222"

        # 验证用量严格分离：Alice 平台=1、个人=1；Bob 平台=0、个人=1
        snap_a = client_a.get("/api/usage/today").json()
        assert snap_a["billing_mode"] == "personal"
        assert snap_a["requests"]["used"] == 1
        assert snap_a["personal_requests"]["used"] == 1
        assert snap_a["personal_requests"]["limit"] == 2

        snap_b = client_b.get("/api/usage/today").json()
        assert snap_b["requests"]["used"] == 0
        assert snap_b["personal_requests"]["used"] == 1

        # Alice 再请求 1 次达到个人保护上限（2/2），第 3 次被 429 拦截且不触发供应商调用
        assert client_a.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_a)).status_code == 200
        before_count = len(seen_auth_headers)
        r = client_a.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_a))
        assert r.status_code == 429
        assert r.json()["code"] == "PERSONAL_MODEL_QUOTA_EXCEEDED"
        assert len(seen_auth_headers) == before_count

        # Bob 更换为余额不足的密钥（402），触发错误且绝不回退平台密钥
        assert client_b.put(
            "/api/model-settings/personal-key",
            json={"api_key": "sk-empty-balance-999"},
            headers=_csrf_headers(client_b),
        ).status_code == 200
        before_len = len(seen_auth_headers)
        r = client_b.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_b))
        assert r.status_code == 200
        assert "MODEL_BALANCE_INSUFFICIENT" in r.text or "余额不足" in r.text
        # 只发了一次使用 Bob 个人 Key 的请求，绝无平台 Key 请求
        new_calls = seen_auth_headers[before_len:]
        assert len(new_calls) == 1
        assert new_calls[0][1] == "sk-empty-balance-999"

        # Bob 删除个人密钥：不静默回退 platform，后续请求直接被 409 拦截
        del_r = client_b.delete("/api/model-settings/personal-key", headers=_csrf_headers(client_b))
        assert del_r.status_code == 200
        assert del_r.json()["billing_mode"] == "personal"
        assert del_r.json()["has_personal_key"] is False

        before_len = len(seen_auth_headers)
        r = client_b.post("/api/query", json={"query": "我要复习高数"}, headers=_csrf_headers(client_b))
        assert r.status_code == 409
        assert r.json()["code"] == "PERSONAL_KEY_REQUIRED"
        assert len(seen_auth_headers) == before_len

        # 切换模式或删除密钥后历史用量保留不清零
        assert client_b.patch("/api/model-settings/mode", json={"mode": "platform"}, headers=_csrf_headers(client_b)).status_code == 200
        assert client_b.get("/api/usage/today").json()["personal_requests"]["used"] == 2
        assert alice_id != bob_id


# ---------------------------------------------------------------------------
# 3. 并发保护：执行中阻止修改配置
# ---------------------------------------------------------------------------


def test_active_turn_blocks_settings_mutation(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    auth = AuthService(db_path, AuthSettings())
    _, code = auth.create_invite(label="user1")
    user, _ = auth.register(invite_code=code, username="user1", password="Password123!")

    cipher = ApiKeyCipher(primary_key_id="k1", keys={"k1": decode_master_key(_master_key(b"Z"))})
    repo = ModelSettingsRepository(db_path)
    svc = ModelSettingsService(
        repo,
        personal_config=PersonalApiConfigState(cipher=cipher),
    )
    enc, kid = cipher.encrypt("sk-test-key-12345678", owner_id=user.id)
    repo.save_encrypted_key(user.id, encrypted_api_key=enc, key_id=kid, key_hint="sk-****5678")

    # 模拟该账号正在执行一轮会话（写入 user_active_turns）
    conv_repo = ConversationRepository(db_path).scoped(user.id)
    conv = conv_repo.create_conversation()
    conv_repo.start_turn(
        conv.id,
        str(uuid.uuid4()),
        "测试提问",
        lease_token="lease-active-1",
    )

    from app.quota.errors import TurnInProgressError

    with pytest.raises(TurnInProgressError):
        svc.set_billing_mode(user.id, "personal")
    with pytest.raises(TurnInProgressError):
        svc.delete_personal_key(user.id)

    # 释放后恢复可操作
    conv_repo.release_turn_slot("lease-active-1")
    view = svc.set_billing_mode(user.id, "personal")
    assert view.billing_mode == "personal"


# ---------------------------------------------------------------------------
# 4. 失败恢复计费来源一致性校验 & 加密配置缺失不回退平台
# ---------------------------------------------------------------------------


def test_recovery_billing_check_and_missing_encryption_blocks_personal(tmp_path: Path) -> None:
    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    auth = AuthService(db_path, AuthSettings())
    _, code = auth.create_invite(label="user2")
    user, _ = auth.register(invite_code=code, username="user2", password="Password123!")

    cipher = ApiKeyCipher(primary_key_id="k1", keys={"k1": decode_master_key(_master_key(b"M"))})
    repo = ModelSettingsRepository(db_path)
    platform_cfg = QueryConfigState(
        settings=DeepSeekSettings(api_key="sk-platform-only", base_url="https://api.deepseek.com", model="deepseek-flash"),
        error=None,
    )
    svc = ModelSettingsService(repo, personal_config=PersonalApiConfigState(cipher=cipher))

    enc, kid = cipher.encrypt("sk-user-v1-12345678", owner_id=user.id)
    repo.save_encrypted_key(user.id, encrypted_api_key=enc, key_id=kid, key_hint="sk-****5678")
    svc.set_billing_mode(user.id, "personal")

    # 原轮次使用 personal v1，当前匹配 → 通过
    ctx = svc.verify_recovery_billing(
        user.id,
        expected_billing_source="personal",
        expected_credential_version=1,
        platform_config=platform_cfg,
    )
    assert ctx.billing_source == "personal"
    assert ctx.settings.api_key == "sk-user-v1-12345678"

    # 替换密钥后 version=2 → 恢复原 v1 轮次被拒绝
    enc2, kid2 = cipher.encrypt("sk-user-v2-87654321", owner_id=user.id)
    repo.save_encrypted_key(user.id, encrypted_api_key=enc2, key_id=kid2, key_hint="sk-****4321")
    with pytest.raises(BillingSourceChangedError):
        svc.verify_recovery_billing(
            user.id,
            expected_billing_source="personal",
            expected_credential_version=1,
            platform_config=platform_cfg,
        )

    # 切回 platform → 恢复原 personal 轮次被拒绝
    svc.set_billing_mode(user.id, "platform")
    with pytest.raises(BillingSourceChangedError):
        svc.verify_recovery_billing(
            user.id,
            expected_billing_source="personal",
            expected_credential_version=2,
            platform_config=platform_cfg,
        )

    # 服务端缺少加密主密钥或主密钥更换无法解密时，个人模式直接失败，绝不回退平台密钥
    svc.set_billing_mode(user.id, "personal")
    no_key_svc = ModelSettingsService(
        repo,
        personal_config=PersonalApiConfigState(cipher=None, error="缺少主密钥"),
    )
    with pytest.raises(PersonalApiConfigUnavailableError):
        no_key_svc.resolve_for_user(user.id, platform_config=platform_cfg)

    wrong_cipher = ApiKeyCipher(primary_key_id="k1", keys={"k1": decode_master_key(_master_key(b"X"))})
    wrong_svc = ModelSettingsService(repo, personal_config=PersonalApiConfigState(cipher=wrong_cipher))
    with pytest.raises(PersonalKeyDecryptError):
        wrong_svc.resolve_for_user(user.id, platform_config=platform_cfg)


# ---------------------------------------------------------------------------
# 5. v12 → v13 迁移保留历史数据并回填 billing_source='platform'
# ---------------------------------------------------------------------------


def test_v12_to_v13_migration_preserves_usage_and_turns(tmp_path: Path) -> None:
    db_path = tmp_path / "v12.sqlite3"
    conn = schema._open(db_path)
    try:
        schema._create_v12(conn)
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u1', 'alice', 'alice', 'hash', '2026-11-20T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at, owner_id) "
            "VALUES ('c1', '高数复习', '2026-11-20T00:00:00+00:00', '2026-11-20T00:00:00+00:00', 'u1')"
        )
        conn.execute(
            "INSERT INTO conversation_turns (conversation_id, request_id, seq, query, status, started_at) "
            "VALUES ('c1', 'r1', 1, '我要复习高数', 'completed', '2026-11-20T00:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO model_usage_events (owner_id, usage_date, created_at, kind, conversation_id, request_id) "
            "VALUES ('u1', '2026-11-20', '2026-11-20T00:00:00+00:00', 'model_request', 'c1', 'r1')"
        )
        conn.commit()
    finally:
        conn.close()

    report = migrate_database(db_path, backup_dir=tmp_path / "backups")
    assert report.version == schema.SCHEMA_VERSION
    assert report.already_migrated is False
    assert report.conversations == 1

    with sqlite3.connect(db_path) as check:
        check.row_factory = sqlite3.Row
        assert check.execute("PRAGMA user_version").fetchone()[0] == schema.SCHEMA_VERSION
        usage_row = check.execute("SELECT kind, billing_source FROM model_usage_events").fetchone()
        assert usage_row["kind"] == "model_request"
        assert usage_row["billing_source"] == "platform"
        turn_row = check.execute("SELECT query, billing_source, credential_version FROM conversation_turns").fetchone()
        assert turn_row["query"] == "我要复习高数"
        assert turn_row["billing_source"] is None
        assert turn_row["credential_version"] is None


# ---------------------------------------------------------------------------
# 6. 会话主链在无平台密钥时使用个人 API 并持久化计费来源
# ---------------------------------------------------------------------------


def test_conversation_turn_uses_personal_key_without_platform_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen_tokens: list[str] = []

    def verify_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": []})

    def chat_handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        seen_tokens.append(token)
        return _deepseek_ok_response(
            '{"course": "高等数学", "exam_type": null, "unsupported_requirements": []}'
        )

    from app.auth.dependencies import require_user

    monkeypatch.setenv("HHU_API_KEY_ENCRYPTION_KEY", _master_key(b"P"))
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    app.dependency_overrides.pop(require_user, None)

    with TestClient(app) as client:
        gate: UsageGate = app.state.usage_gate
        app.state.model_http_client = httpx.AsyncClient(
            transport=QuotaTransport(gate, httpx.MockTransport(chat_handler)),
            timeout=None,
        )
        app.state.model_settings_service._verifier = DeepSeekKeyVerifier(
            transport=httpx.MockTransport(verify_handler)
        )
        _register_and_login(client, app.state.auth_service, "carol")

        # 保存个人密钥并切换个人模式
        assert (
            client.put(
                "/api/model-settings/personal-key",
                json={"api_key": "sk-carol-personal-7777"},
                headers=TEST_CSRF_HEADERS,
            ).status_code
            == 200
        )
        assert (
            client.patch(
                "/api/model-settings/mode",
                json={"mode": "personal"},
                headers=TEST_CSRF_HEADERS,
            ).status_code
            == 200
        )

        # 创建会话并发起旧版查询轮次（无平台密钥也能正常完成）
        conv_resp = client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS)
        assert conv_resp.status_code == 201, conv_resp.text
        conv_id = conv_resp.json()["id"]
        req_id = str(uuid.uuid4())
        resp = client.post(
            f"/api/conversations/{conv_id}/turns",
            json={"request_id": req_id, "query": "我要复习高数"},
            headers=TEST_CSRF_HEADERS,
        )
        assert resp.status_code == 200, resp.text
        assert seen_tokens == ["sk-carol-personal-7777"]

        # 确认轮次表已记录计费来源与凭据版本，且无明文密钥
        db_path = app.state.conversation_store.db_path
        with sqlite3.connect(db_path) as conn:
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT billing_source, credential_version, input_json, output_json "
                "FROM conversation_turns WHERE conversation_id = ? AND request_id = ?",
                (conv_id, req_id),
            ).fetchone()
            assert row["billing_source"] == "personal"
            assert row["credential_version"] == 1
            assert "sk-carol-personal-7777" not in (row["input_json"] or "")
            assert "sk-carol-personal-7777" not in (row["output_json"] or "")


# ---------------------------------------------------------------------------
# 7. 返修项 1：锁定官方 HTTPS 地址、封住 422 响应与日志密钥泄漏
# ---------------------------------------------------------------------------


def test_personal_api_locks_official_https_endpoint_and_blocks_422_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from app.auth.dependencies import require_user
    from app.config import PERSONAL_DEEPSEEK_BASE_URL, PERSONAL_DEEPSEEK_MODEL

    seen_urls: list[str] = []
    seen_models: list[str] = []

    def verify_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if token == "sk-official-only-88888":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(401, json={"error": "invalid"})

    def chat_handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        body = json.loads(request.content.decode("utf-8"))
        seen_models.append(str(body.get("model")))
        return _deepseek_ok_response(
            '{"course": "高等数学", "exam_type": null, "unsupported_requirements": []}'
        )

    # 故意配置非官方 HTTP 地址和非法模型名，个人模式绝不能继承！
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "http://evil-proxy.local:9999")
    monkeypatch.setenv("DEEPSEEK_MODEL", "evil-unverified-model")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-platform-key-123456")
    monkeypatch.setenv("HHU_API_KEY_ENCRYPTION_KEY", _master_key(b"S"))
    app.dependency_overrides.pop(require_user, None)

    secret_marker = "sk-never-echo-this-secret-987654321"
    with caplog.at_level("DEBUG"):
        with TestClient(app) as client:
            gate: UsageGate = app.state.usage_gate
            app.state.model_http_client = httpx.AsyncClient(
                transport=QuotaTransport(gate, httpx.MockTransport(chat_handler)),
                timeout=None,
            )
            app.state.model_settings_service._verifier = DeepSeekKeyVerifier(
                transport=httpx.MockTransport(verify_handler)
            )
            _register_and_login(client, app.state.auth_service, "dave")

            # 422 额外字段与错误类型：绝不回显密钥
            r_extra = client.put(
                "/api/model-settings/personal-key",
                json={"api_key": secret_marker, "extra_field": "x"},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_extra.status_code == 422
            assert secret_marker not in r_extra.text
            assert r_extra.json()["code"] == "PERSONAL_KEY_INVALID"

            r_type = client.put(
                "/api/model-settings/personal-key",
                json={"api_key": [secret_marker]},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_type.status_code == 422
            assert secret_marker not in r_type.text

            # 供应商 401 失败：响应和日志均不含完整密钥
            r_bad = client.put(
                "/api/model-settings/personal-key",
                json={"api_key": secret_marker},
                headers=TEST_CSRF_HEADERS,
            )
            assert r_bad.status_code == 422
            assert secret_marker not in r_bad.text
            assert secret_marker not in caplog.text

            # 保存合法密钥并切换个人模式，核对出站地址和模型
            assert (
                client.put(
                    "/api/model-settings/personal-key",
                    json={"api_key": "sk-official-only-88888"},
                    headers=TEST_CSRF_HEADERS,
                ).status_code
                == 200
            )
            assert (
                client.patch(
                    "/api/model-settings/mode",
                    json={"mode": "personal"},
                    headers=TEST_CSRF_HEADERS,
                ).status_code
                == 200
            )
            resp = client.post(
                "/api/query", json={"query": "我要复习高数"}, headers=TEST_CSRF_HEADERS
            )
            assert resp.status_code == 200

    assert all(url.startswith(PERSONAL_DEEPSEEK_BASE_URL + "/") for url in seen_urls)
    assert seen_models == [PERSONAL_DEEPSEEK_MODEL]

    # 验证器本身也拒绝非官方地址
    verifier = DeepSeekKeyVerifier(transport=httpx.MockTransport(verify_handler))
    import asyncio

    with pytest.raises(PersonalApiConfigUnavailableError):
        asyncio.run(verifier.verify("sk-official-only-88888", base_url="http://evil-proxy.local:9999"))


# ---------------------------------------------------------------------------
# 8. 返修项 2 & 4：统一账号占用、晚到保存冲突、验证强制限流与 SDK 重试计次
# ---------------------------------------------------------------------------


def test_stale_save_conflict_missing_gate_and_sdk_retry_metering(tmp_path: Path) -> None:
    import asyncio
    from app.llm import build_chat_model
    from app.model_settings.errors import ModelSettingsConflictError
    from app.quota.lease import LeaseRegistry
    from app.quota.transport import bind_actor

    db_path = tmp_path / "study.sqlite3"
    schema.initialize_database(db_path)
    auth = AuthService(db_path, AuthSettings())
    _, code = auth.create_invite(label="eve")
    user, _ = auth.register(invite_code=code, username="eve", password="Password123!")

    cipher = ApiKeyCipher(primary_key_id="k1", keys={"k1": decode_master_key(_master_key(b"E"))})
    repo = ModelSettingsRepository(db_path)
    gate = UsageGate(
        db_path,
        limits=UsageLimits(model_requests=1, site_requests=1, images=1, personal_model_requests=5, personal_key_verifications=2),
    )
    leases = LeaseRegistry()

    # 1) usage_gate 未初始化时，禁止绕过限流出站验证
    verify_hits = 0

    def counting_verify(request: httpx.Request) -> httpx.Response:
        nonlocal verify_hits
        verify_hits += 1
        return httpx.Response(200, json={"data": []})

    no_gate_svc = ModelSettingsService(
        repo,
        personal_config=PersonalApiConfigState(cipher=cipher),
        usage_gate=None,
        verifier=DeepSeekKeyVerifier(transport=httpx.MockTransport(counting_verify)),
    )
    with pytest.raises(PersonalApiConfigUnavailableError):
        asyncio.run(no_gate_svc.save_personal_key(user.id, "sk-should-not-send-12345"))
    assert verify_hits == 0

    # 2) 旧保存验证晚到（期间已有另一操作改了配置）触发 409 冲突，不覆盖新设置
    svc = ModelSettingsService(
        repo,
        personal_config=PersonalApiConfigState(cipher=cipher),
        usage_gate=gate,
        lease_registry=leases,
        active_task_checker=leases.has_active_account_task,
        verifier=DeepSeekKeyVerifier(transport=httpx.MockTransport(counting_verify)),
    )
    asyncio.run(svc.save_personal_key(user.id, "sk-first-key-11111111"))

    def racing_verify(request: httpx.Request) -> httpx.Response:
        # 模拟在本次验证出站期间，另一标签页切换了模式
        repo.set_billing_mode(user.id, "personal")
        return httpx.Response(200, json={"data": []})

    svc._verifier = DeepSeekKeyVerifier(transport=httpx.MockTransport(racing_verify))
    with pytest.raises(ModelSettingsConflictError):
        asyncio.run(svc.save_personal_key(user.id, "sk-stale-key-22222222"))
    # 数据库中仍保留先前的密钥，未被晚到的旧请求覆盖
    assert repo.get(user.id).key_hint == "sk-****1111"

    # 3) 账号级任务占用期间阻止修改配置，释放后恢复
    from app.quota.errors import TurnInProgressError

    leases.acquire_account_task(user.id, "query:t1")
    with pytest.raises(TurnInProgressError):
        svc.set_billing_mode(user.id, "platform")
    leases.release_account_task(user.id, "query:t1")
    assert svc.set_billing_mode(user.id, "platform").billing_mode == "platform"

    # 4) SDK 重试（1 次 500 + 1 次 200）全部使用个人密钥且在个人用量计 2 次，平台计 0 次
    attempts: list[str] = []

    def flaky_chat(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        attempts.append(token)
        if len(attempts) == 1:
            return httpx.Response(500, json={"error": {"message": "temp error"}})
        return _deepseek_ok_response('{"ok": true}')

    async def _run_retry() -> None:
        async with httpx.AsyncClient(
            transport=QuotaTransport(gate, httpx.MockTransport(flaky_chat)),
            timeout=None,
        ) as http_client:
            model = build_chat_model(
                DeepSeekSettings(
                    api_key="sk-personal-retry-9999",
                    base_url="https://api.deepseek.com",
                    model="deepseek-flash",
                ),
                max_tokens=64,
                timeout=10.0,
                max_retries=1,
                http_async_client=http_client,
            )
            with bind_actor(user.id, billing_source="personal"):
                await model.ainvoke([("human", "hi")])

    asyncio.run(_run_retry())
    assert attempts == ["sk-personal-retry-9999", "sk-personal-retry-9999"]
    snap = gate.snapshot(user.id)
    assert snap["requests"]["used"] == 0
    assert snap["personal_requests"]["used"] == 2


# ---------------------------------------------------------------------------
# 9. 返修项 3 & 4：正文流 401/402 安全映射、资料恢复换源拦截与 v12 备份恢复演练
# ---------------------------------------------------------------------------


def test_reply_stream_maps_personal_auth_and_balance_errors() -> None:
    import asyncio
    from openai import APIStatusError, AuthenticationError
    from app.conversations.reply import StreamingReply
    from app.querying.errors import QueryError
    from app.quota.transport import bind_actor

    class _FakeModel:
        def __init__(self, exc: Exception) -> None:
            self._exc = exc

        async def astream(self, _messages):
            raise self._exc
            yield  # pragma: no cover

    req = httpx.Request("POST", "https://api.deepseek.com/chat/completions")
    auth_exc = AuthenticationError(
        "bad key", response=httpx.Response(401, request=req), body=None
    )
    balance_exc = APIStatusError(
        "insufficient balance", response=httpx.Response(402, request=req), body=None
    )

    async def _collect(exc: Exception) -> None:
        reply = StreamingReply(model=_FakeModel(exc))
        with bind_actor("u1", billing_source="personal"):
            async for _ in reply.stream_messages([{"role": "user", "content": "hi"}]):
                pass

    with pytest.raises(QueryError) as e1:
        asyncio.run(_collect(auth_exc))
    assert e1.value.code == "MODEL_AUTH_FAILED"
    assert "不会切换至平台额度" in e1.value.message

    with pytest.raises(QueryError) as e2:
        asyncio.run(_collect(balance_exc))
    assert e2.value.code == "MODEL_BALANCE_INSUFFICIENT"
    assert "余额不足" in e2.value.message


def test_v12_backup_migrate_and_restore_drill(tmp_path: Path) -> None:
    from app.auth.migrate import restore_backup

    db_path = tmp_path / "drill.sqlite3"
    conn = schema._open(db_path)
    try:
        schema._create_v12(conn)
        conn.execute(
            "INSERT INTO users (id, username, username_normalized, password_hash, created_at) "
            "VALUES ('u1', 'frank', 'frank', 'hash', '2026-11-20T00:00:00+00:00')"
        )
        conn.commit()
    finally:
        conn.close()

    report = migrate_database(db_path, backup_dir=tmp_path / "backups")
    assert report.version == schema.SCHEMA_VERSION
    assert report.backup_path is not None and report.backup_path.is_file()

    # 恢复到迁移前的 v12 备份并核对完整性与版本
    restore_backup(report.backup_path, db_path)
    with sqlite3.connect(db_path) as check:
        assert check.execute("PRAGMA user_version").fetchone()[0] == 12
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert check.execute("SELECT username FROM users WHERE id = 'u1'").fetchone()[0] == "frank"


def test_material_recovery_billing_check_and_ocr_stops_on_auth_error(tmp_path: Path) -> None:
    import asyncio
    from app.config import MaterialConfigState
    from app.materials.ocr import FailedOcrPage, OcrPage
    from app.materials.pdf_parser import ParsedPage
    from app.materials.repository import MaterialRepository
    from app.materials.service import MaterialService
    from app.model_settings.models import ResolvedModelContext
    from app.querying.errors import QueryError
    from app.quota.lease import LeaseRegistry

    db_path = tmp_path / "mat.sqlite3"
    schema.initialize_database(db_path)
    auth = AuthService(db_path, AuthSettings())
    _, code = auth.create_invite(label="grace")
    user, _ = auth.register(invite_code=code, username="grace", password="Password123!")

    # 生成 2 页真实最小 PDF
    import pymupdf

    mat_root = tmp_path / "materials"
    mat_root.mkdir()
    pdf_path = mat_root / "sample.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.new_page()
    doc.save(pdf_path)
    doc.close()

    repo = MaterialRepository(db_path, owner_id=user.id)
    summary = repo.create_material(
        material_id=str(uuid.uuid4()),
        display_name="scan.pdf",
        stored_name="sample.pdf",
        file_sha256="a" * 64,
        size_bytes=pdf_path.stat().st_size,
        page_count=2,
        max_per_user=20,
    )
    # 预先写入 2 页待 OCR（scanned_suspect=True）
    repo.save_parsed_pages(
        summary.id,
        [
            ParsedPage(
                page_no=1,
                extracted_text="",
                char_count=0,
                scanned_suspect=True,
                garbled_ratio=0.0,
                formula_warning=False,
            ),
            ParsedPage(
                page_no=2,
                extracted_text="",
                char_count=0,
                scanned_suspect=True,
                garbled_ratio=0.0,
                formula_warning=False,
            ),
        ],
    )

    gate = UsageGate(db_path, limits=UsageLimits(10, 10, 10, personal_model_requests=10))
    leases = LeaseRegistry()

    current_ctx = ResolvedModelContext(
        billing_source="personal",
        credential_version=1,
        settings=DeepSeekSettings("sk-grace-v1-123456", "https://api.deepseek.com", "deepseek-flash"),
    )

    ocr_calls: list[int] = []

    class _AuthFailOcr:
        async def transcribe(self, image: bytes, page_no: int):
            ocr_calls.append(page_no)
            raise QueryError("MODEL_AUTH_FAILED", "个人密钥无效")

    svc = MaterialService(
        repo,
        config=MaterialConfigState(),
        materials_root=mat_root,
        usage_gate=gate,
        lease_registry=leases,
        ocr_factory=lambda _s=None: _AuthFailOcr(),
        resolve_model_context=lambda: current_ctx,
    )

    # 1) OCR 第 1 页遇 401 立即中止，绝不继续识别第 2 页，且释放账号占用
    with pytest.raises(QueryError) as exc_info:
        asyncio.run(svc.recognize_pages(summary.id, [1, 2]))
    assert exc_info.value.code == "MODEL_AUTH_FAILED"
    assert ocr_calls == [1]
    assert not leases.has_active_account_task(user.id)

    # 2) 切换为 platform 或升级凭据版本后重试失败页 1 → 被 BillingSourceChangedError 拦截
    current_ctx = ResolvedModelContext(
        billing_source="personal",
        credential_version=2,
        settings=DeepSeekSettings("sk-grace-v2-654321", "https://api.deepseek.com", "deepseek-flash"),
    )
    with pytest.raises(BillingSourceChangedError):
        asyncio.run(svc.recognize_pages(summary.id, [1]))

    # 3) 切回原来源 v1 同源重试成功，再次调用直接复用不重复调用模型
    current_ctx = ResolvedModelContext(
        billing_source="personal",
        credential_version=1,
        settings=DeepSeekSettings("sk-grace-v1-123456", "https://api.deepseek.com", "deepseek-flash"),
    )
    ok_calls: list[int] = []

    class _OkOcr:
        async def transcribe(self, image: bytes, page_no: int):
            ok_calls.append(page_no)
            text = "高等数学极限定义与连续性、洛必达法则、泰勒公式展开及积分中值定理复习讲义正文。" * 6
            return OcrPage(
                page_no=page_no,
                extracted_text=text,
                char_count=len(text),
                scanned_suspect=False,
                garbled_ratio=0.0,
                formula_warning=False,
            )

    svc._ocr_factory = lambda _s=None: _OkOcr()
    res1 = asyncio.run(svc.recognize_pages(summary.id, [1]))
    assert res1.recognized_pages == [1]
    assert ok_calls == [1]
    res2 = asyncio.run(svc.recognize_pages(summary.id, [1]))
    assert res2.reused_pages == [1]
    assert ok_calls == [1]

    # OCR 调用被取消后，待识别页仍保留已开始的计费来源。
    class _CancelledOcr:
        async def transcribe(self, image: bytes, page_no: int):
            raise asyncio.CancelledError

    svc._ocr_factory = lambda _s=None: _CancelledOcr()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(svc.recognize_pages(summary.id, [2]))
    current_ctx = ResolvedModelContext(
        "platform", 0, DeepSeekSettings("sk-fake-platform", "https://api.deepseek.com", "deepseek-flash")
    )
    with pytest.raises(BillingSourceChangedError):
        asyncio.run(svc.recognize_pages(summary.id, [2]))
    current_ctx = ResolvedModelContext(
        "personal", 1, DeepSeekSettings("sk-fake-personal", "https://api.deepseek.com", "deepseek-flash")
    )

    # 4) 资料指南失败后：换源拦截，同源可恢复
    class _TimeoutGuideGen:
        async def generate(self, **_kwargs):
            raise QueryError("MODEL_TIMEOUT", "timeout")

    svc._guide_generator_factory = lambda _s=None: _TimeoutGuideGen()
    failed_guide = asyncio.run(
        svc.generate_or_get_guide(
            summary.id, start_page=1, end_page=1, course_hint=None
        )
    )
    assert failed_guide.status == "failed"

    # 切到 platform 尝试恢复该失败指南 → 抛 BillingSourceChangedError
    current_ctx = ResolvedModelContext(
        billing_source="platform",
        credential_version=1,
        settings=DeepSeekSettings("sk-platform", "https://api.deepseek.com", "deepseek-flash"),
    )
    with pytest.raises(BillingSourceChangedError):
        asyncio.run(
            svc.generate_or_get_guide(
                summary.id, start_page=1, end_page=1, course_hint=None
            )
        )
    assert not leases.has_active_account_task(user.id)



@pytest.mark.anyio
async def test_artifact_billing_applies_to_the_failed_output_only(tmp_path: Path) -> None:
    from app.model_settings.models import ResolvedModelContext
    from app.querying.errors import QueryError
    from app.quota.transport import current_billing_source
    from tests.test_r003_online_fixes import (
        _CountingGenerator, _make_pdf_bytes, _make_service, _setup_user_and_conv,
    )

    db = tmp_path / "study.db"
    conversation_id = _setup_user_and_conv(db, "user-a", "alice")
    model_calls = []

    class Generator(_CountingGenerator):
        async def generate_questions(self, **kwargs):
            model_calls.append(current_billing_source())
            if current_billing_source() == "personal":
                raise QueryError("MODEL_TIMEOUT", "章节测试待重试")
            return await super().generate_questions(**kwargs)

    service = _make_service(
        db, tmp_path / "materials", owner_id="user-a", generator=Generator(),
    )
    settings = DeepSeekSettings("sk-fake-model", "https://api.deepseek.com", "deepseek-flash")
    context = ResolvedModelContext("platform", 0, settings)
    service._resolve_model_context = lambda: context
    material = await service.upload_pdf(
        filename="计费分项.pdf", data=_make_pdf_bytes("Independent artifact output billing"),
    )

    async def generate(output):
        return await service.generate_or_get_artifact(
            material.id, start_page=1, end_page=2, outputs=[output],
            conversation_id=conversation_id,
        )

    assert (await generate("notes")).notes_status == "ready"
    gate = UsageGate(db, limits=UsageLimits(1, 10, 10, personal_model_requests=10))
    gate.acquire_model_request("user-a")
    service._usage_gate = gate
    assert (await generate("quiz")).quiz_status == "failed"
    assert model_calls == []

    context = ResolvedModelContext("personal", 1, settings)
    assert (await generate("quiz")).quiz_status == "failed"
    assert model_calls == ["personal"]

    context = ResolvedModelContext("platform", 0, settings)
    assert (await generate("notes")).reused
    assert (await generate("graph")).graph_status == "ready"
    with pytest.raises(BillingSourceChangedError):
        await generate("quiz")
    assert model_calls == ["personal"]

    context = ResolvedModelContext("personal", 1, settings)
    assert (await generate("quiz")).quiz_status == "failed"
    assert model_calls == ["personal", "personal"]


@pytest.mark.anyio
async def test_personal_reply_preserves_auth_hint_after_partial_output() -> None:
    from app.conversations.narration import NarrationMixin
    from app.querying.errors import QueryError
    from app.quota.transport import bind_actor

    class Narration(NarrationMixin):
        def _restrict_reply_material(self, material):
            return material

        def _selection_reply(self, material):
            return None

    class Reply:
        async def stream(self, material):
            yield "已保存的解题结果"
            raise QueryError("MODEL_AUTH_FAILED", "请在模型服务中更新个人密钥")

    with bind_actor("owner", billing_source="personal"):
        text, result = await Narration()._stream_reply(Reply(), None)
    assert result["mode"] == "incomplete"
    assert result["reason"] == "MODEL_AUTH_FAILED"
    assert "已保存的解题结果" in text
    assert "更新个人密钥" in text
