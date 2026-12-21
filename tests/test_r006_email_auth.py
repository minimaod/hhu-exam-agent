from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.auth import repository
from app.auth.email_verification import ResendTurnstileProvider
from app.auth.errors import EmailAuthUnavailableError, EmailCodeInvalidError, InvalidCredentialsError
from app.auth.migrate import migrate_database, restore_backup
from app.auth.passwords import hash_password
from app.auth.repository import AuthRepository
from app.config import EmailAuthConfigState, load_email_auth_config_state
from app.conversations import schema
from app.main import app
from tests.f012_support import TEST_CSRF_HEADERS, TEST_PASSWORD, create_invite, register


ADDRESS = "learner@example.com"
NEW_PASSWORD = "new-test-password-123"
SETTINGS = EmailAuthConfigState(
    enabled=True, code_secret="r006-test-only-secret-never-used-outside-fixture",
    resend_api_key="stub-resend", sender="verify@example.com", turnstile_site_key="public-test-site-key",
    turnstile_secret="stub-turnstile", turnstile_hostname="example.com",
    blocked_domains=("discard.example.com",),
)


class Mailbox:
    def __init__(self):
        self.sent = []
        self.used_tokens = set()
        self.fail = False

    def verify_human(self, token, purpose, client_ip):
        if not token.startswith("valid-") or token in self.used_tokens:
            return False
        self.used_tokens.add(token)
        return True

    def send_code(self, email, code, purpose, challenge_id):
        self.sent.append((email, code, purpose, challenge_id))
        if self.fail:
            raise EmailAuthUnavailableError("邮件暂时无法发送，请稍后重试。")

    def last_code(self):
        return self.sent[-1][1]


@pytest.fixture
def email_flow(monkeypatch, study_db_path):
    mailbox = Mailbox()
    clock = [1_800_000_000]
    monkeypatch.setattr(repository, "_now_seconds", lambda: clock[0])
    monkeypatch.setattr("app.main.load_email_auth_config_state", lambda: SETTINGS)
    monkeypatch.setattr("app.auth.service.ResendTurnstileProvider", lambda config: mailbox)
    monkeypatch.setenv("HHU_ADMIN_USERNAMES", "root-admin")
    monkeypatch.setenv("HHU_STANDARD_MODEL_DAILY_LIMIT", "10")
    monkeypatch.setenv("HHU_MODEL_DAILY_LIMIT", "30")
    monkeypatch.setenv("HHU_SITE_DAILY_LIMIT", "500")
    monkeypatch.setenv("HHU_COOKIE_SECURE", "false")
    app.dependency_overrides.clear()
    with TestClient(app) as client:
        yield client, mailbox, clock, study_db_path


def _send(client, email=ADDRESS, purpose="register", *, token=None):
    return client.post("/api/auth/email/code", headers=TEST_CSRF_HEADERS, json={
        "email": email, "purpose": purpose, "turnstile_token": token or f"valid-{uuid4()}",
    })


def _complete_registration(client, code, *, username="learner", email=ADDRESS):
    return client.post("/api/auth/email/register", headers=TEST_CSRF_HEADERS, json={
        "email": email, "username": username, "code": code, "password": TEST_PASSWORD,
    })


def _new_user(client, mailbox):
    assert _send(client).status_code == 202
    response = _complete_registration(client, mailbox.last_code())
    assert response.status_code == 201, response.text
    return response.json()


def _login(client, identifier, password=TEST_PASSWORD):
    return client.post("/api/auth/login", headers=TEST_CSRF_HEADERS, json={
        "username": identifier, "password": password,
    })


def test_email_is_closed_by_default_even_when_invite_signup_works(anon_client, study_db_path, monkeypatch):
    # Startup fixture has already loaded the default disabled config in the isolated repository.
    options = anon_client.get("/api/auth/options").json()
    assert options == {
        "email_auth_enabled": False,
        "turnstile_site_key": None,
        "turnstile_region": None,
        "standard_daily_limit": 50,
    }
    assert _send(anon_client).status_code == 503
    invited = register(anon_client, "invited", invite_code=create_invite(study_db_path))
    assert invited["account_tier"] == "invited" and invited["email"] is None
    monkeypatch.setenv("HHU_EMAIL_AUTH_ENABLED", "true")
    assert not load_email_auth_config_state().enabled


def test_register_normalizes_verified_email_and_keeps_invite_and_admin_identity(email_flow):
    client, mailbox, _, db_path = email_flow
    options = client.get("/api/auth/options").json()
    assert options == {
        "email_auth_enabled": True,
        "turnstile_site_key": SETTINGS.turnstile_site_key,
        "turnstile_region": "global",
        "standard_daily_limit": 10,
    }
    assert _send(client, " Learner@EXAMPLE.COM ").status_code == 202
    assert mailbox.sent[-1][0] == ADDRESS
    code = mailbox.last_code()
    assert _complete_registration(client, code, username="root-admin").status_code == 409
    created = _complete_registration(client, code, email="LEARNER@example.COM")
    assert created.status_code == 201
    data = created.json()
    assert data["email"] == ADDRESS and data["email_verified_at"]
    assert not data["is_admin"] and data["account_tier"] == "standard"
    assert "HttpOnly" in created.headers["set-cookie"]
    assert _complete_registration(client, code, username="duplicate").status_code == 400
    assert _login(client, "LEARNER@EXAMPLE.COM").status_code == 200
    assert _login(client, "Learner").status_code == 200
    with closing(sqlite3.connect(db_path)) as conn:
        digest, used_at = conn.execute("SELECT code_digest, used_at FROM email_verification_codes").fetchone()
        assert len(digest) == 64 and digest != code and used_at is not None
    assert client.get("/api/usage/today").json()["requests"]["limit"] == 10
    invited = register(client, "invited", invite_code=create_invite(db_path))
    assert invited["account_tier"] == "invited"
    assert client.get("/api/usage/today").json()["requests"]["limit"] == 30


def test_reset_rejects_old_password_and_every_session_including_a_stale_login(email_flow):
    client, mailbox, clock, _ = email_flow
    user = _new_user(client, mailbox)
    repo = app.state.auth_service.repository
    latest_password_hash = repo.get_password_hash(user["id"])
    current_session = client.cookies.get("hhu_session")
    alternate_session = repo.create_session(user["id"], ttl_days=14).token
    assert repo.resolve_session(current_session) and repo.resolve_session(alternate_session)
    clock[0] += 61
    assert _send(client, purpose="reset").status_code == 202
    payload = {"email": ADDRESS, "password": NEW_PASSWORD, "code": mailbox.last_code()}
    assert client.post("/api/auth/password/reset", json=payload, headers=TEST_CSRF_HEADERS).status_code == 204
    assert client.get("/api/me").status_code == 401
    assert repo.resolve_session(alternate_session) is None
    with pytest.raises(InvalidCredentialsError):
        repo.create_session(user["id"], ttl_days=14, verified_password_hash=latest_password_hash)
    assert _login(client, ADDRESS).status_code == 401
    assert _login(client, ADDRESS, NEW_PASSWORD).status_code == 200
    assert client.post("/api/auth/password/reset", json=payload, headers=TEST_CSRF_HEADERS).status_code == 400


def test_bind_uses_current_account_password_and_keeps_invited_tier(email_flow):
    client, mailbox, _, db_path = email_flow
    invite = create_invite(db_path)
    invited = register(client, "invited", invite_code=invite)
    payload = {"email": ADDRESS, "turnstile_token": "valid-bind"}
    assert client.post("/api/me/email/code", json=payload).status_code == 403
    assert client.post("/api/me/email/code", json=payload, headers=TEST_CSRF_HEADERS).status_code == 202
    code = mailbox.last_code()
    register(client, "another", invite_code=create_invite(db_path))
    bind_payload = {"email": ADDRESS, "password": TEST_PASSWORD, "code": code}
    assert client.post("/api/me/email", json=bind_payload, headers=TEST_CSRF_HEADERS).status_code == 400
    assert _login(client, "invited").status_code == 200
    wrong = client.post("/api/me/email", json={**bind_payload, "password": "wrong-password"}, headers=TEST_CSRF_HEADERS)
    assert wrong.status_code == 401
    result = client.post("/api/me/email", json=bind_payload, headers=TEST_CSRF_HEADERS)
    assert result.status_code == 200
    assert result.json()["email"] == ADDRESS and result.json()["id"] == invited["id"]
    assert result.json()["account_tier"] == "invited"
    assert _login(client, ADDRESS).status_code == 200


def test_email_checks_expiry_attempts_send_frequency_and_captcha(email_flow):
    client, mailbox, clock, _ = email_flow
    assert _send(client, "anyone@sub.discard.example.com").status_code == 422
    assert _send(client, "someone@sub.mailinator.com").status_code == 422
    assert _send(client, token="bad").status_code == 400
    assert not mailbox.sent
    assert _send(client, token="valid-one").status_code == 202
    assert _send(client, "second@example.com", token="valid-one").status_code == 400
    assert _send(client).status_code == 429
    code = mailbox.last_code()
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        assert _complete_registration(client, wrong).status_code == 400
    assert _complete_registration(client, code).status_code == 400
    clock[0] += 61
    assert _send(client).status_code == 202
    new_code = mailbox.last_code()
    clock[0] += 601
    assert _complete_registration(client, new_code).status_code == 400


def test_unknown_reset_is_generic_and_failed_delivery_never_activates_code(email_flow):
    client, mailbox, clock, _ = email_flow
    user = _new_user(client, mailbox)
    clock[0] += 61
    unknown = _send(client, "unknown@example.com", purpose="reset")
    sent_count = len(mailbox.sent)
    known = _send(client, purpose="reset")
    assert unknown.status_code == known.status_code == 202
    assert unknown.json() == known.json()
    assert len(mailbox.sent) == sent_count + 1
    clock[0] += 61
    mailbox.fail = True
    assert _send(client, purpose="reset").status_code == 503
    data = {"email": ADDRESS, "password": NEW_PASSWORD, "code": mailbox.last_code()}
    assert client.post("/api/auth/password/reset", json=data, headers=TEST_CSRF_HEADERS).status_code == 400
    assert app.state.auth_service.repository.find_user_by_email(ADDRESS).id == user["id"]


def test_login_limits_share_one_bucket_across_username_and_email(email_flow):
    client, mailbox, clock, _ = email_flow
    _new_user(client, mailbox)
    for index in range(10):
        identity = ADDRESS if index % 2 else "learner"
        assert _login(client, identity, "incorrect").status_code == 401
    blocked = _login(client, "LEARNER")
    assert blocked.status_code == 429 and int(blocked.headers["Retry-After"]) > 0
    clock[0] += 901
    assert _login(client, ADDRESS).status_code == 200


def test_send_and_login_ip_limits_also_cover_distinct_identities(email_flow, monkeypatch):
    client, mailbox, clock, _ = email_flow
    for index in range(20):
        assert _send(client, f"address-{index}@example.com").status_code == 202
    assert _send(client, "extra@example.com").status_code == 429
    assert len(mailbox.sent) == 20
    clock[0] += 3601
    assert _send(client, "extra@example.com").status_code == 202

    monkeypatch.setattr("app.auth.service.dummy_verify", lambda raw: None)
    for index in range(30):
        bad = client.post("/api/auth/login", json={"username": f"missing-{index}", "password": "incorrect"},
                          headers={**TEST_CSRF_HEADERS, "X-Forwarded-For": f"192.0.2.{index}"})
        assert bad.status_code == 401
    assert _login(client, "new-identity", "incorrect").status_code == 429


def test_concurrent_code_consumption_creates_one_account(email_flow):
    client, mailbox, _, _ = email_flow
    assert _send(client).status_code == 202
    repo = app.state.auth_service.repository
    password_hash = hash_password(TEST_PASSWORD)
    code = mailbox.last_code()
    barrier = Barrier(2)

    def consume(username):
        barrier.wait(timeout=5)
        try:
            return repo.register_with_email(email=ADDRESS, code=code, secret=SETTINGS.code_secret,
                                            username=username, password_hash=password_hash).username
        except EmailCodeInvalidError:
            return None

    with ThreadPoolExecutor(2) as executor:
        results = list(executor.map(consume, ["learner1", "learner2"]))
    assert sum(value is not None for value in results) == 1
    assert repo.find_user_by_email(ADDRESS).username in results


def test_standard_platform_limit_returns_429_and_personal_count_stays_separate(email_flow):
    client, mailbox, _, _ = email_flow
    user = _new_user(client, mailbox)
    gate = app.state.usage_gate
    for index in range(10):
        gate.acquire_model_request(user["id"], request_id=f"platform-{index}")
    made = client.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS)
    conversation_id = made.json()["id"]
    denied = client.post(f"/api/conversations/{conversation_id}/turns", headers=TEST_CSRF_HEADERS,
                         json={"request_id": str(uuid4()), "query": "复习高数"})
    assert denied.status_code == 429 and denied.json()["code"] == "MODEL_QUOTA_EXCEEDED"
    assert denied.json()["quota"]["limit"] == 10
    gate.acquire_model_request(user["id"], request_id="personal-0", billing_source="personal")
    snapshot = client.get("/api/usage/today").json()
    assert snapshot["requests"] == {"limit": 10, "used": 10, "remaining": 0}
    assert snapshot["personal_requests"]["used"] == 1


def test_invalid_auth_payload_does_not_echo_secrets(email_flow):
    client, _, _, _ = email_flow
    secret = "sentinel-secret-123"
    response = client.post("/api/auth/email/register", headers=TEST_CSRF_HEADERS, json={
        "email": ADDRESS, "username": "x", "code": secret, "password": secret,
    })
    assert response.status_code == 422 and secret not in response.text


def test_provider_verifies_action_and_hostname_and_uses_fixed_destinations():
    seen = []

    def respond(request):
        seen.append(request)
        if request.url.host == "api.resend.com":
            return httpx.Response(200, json={"id": "mock-email"})
        auth = json.loads(request.content)
        return httpx.Response(200, json={"success": True, "action": "email-register",
                                         "hostname": "example.com" if auth["response"] == "ok" else "elsewhere.example"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        provider = ResendTurnstileProvider(SETTINGS, client)
        assert provider.verify_human("ok", "register", "192.0.2.5")
        assert not provider.verify_human("ok", "reset", "192.0.2.5")
        assert not provider.verify_human("bad-host", "register", "192.0.2.5")
        provider.send_code(ADDRESS, "123456", "register", "mock-challenge")
    assert str(seen[0].url) == "https://challenges.cloudflare.com/turnstile/v0/siteverify"
    assert json.loads(seen[0].content)["remoteip"] == "192.0.2.5"
    assert str(seen[-1].url) == "https://api.resend.com/emails"
    assert seen[-1].headers["Idempotency-Key"] == "mock-challenge"
    assert json.loads(seen[-1].content)["to"] == [ADDRESS]


def test_v14_upgrade_and_restore_keep_invite_accounts_and_conversations(tmp_path):
    path = tmp_path / "previous.sqlite3"
    with closing(schema._open(path)) as conn:
        schema._create_v14(conn)
        conn.execute("INSERT INTO users(id,username,username_normalized,password_hash,created_at) "
                     "VALUES ('learner','learner','learner','unused','2026-11-29')")
        conn.execute("INSERT INTO conversations(id,owner_id,title,created_at,updated_at) "
                     "VALUES ('c-1','learner','高数复习','2026-11-29','2026-11-29')")
        conn.commit()
    result = migrate_database(path, backup_dir=tmp_path / "backups")
    assert result.version == 15 and result.conversations == 1
    with closing(schema._open(path)) as conn:
        assert schema._is_compatible_v15(conn)
        assert tuple(conn.execute("SELECT email,email_verified_at,account_tier FROM users").fetchone()) == (None, None, "invited")
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    assert migrate_database(path, backup_dir=tmp_path / "backups").already_migrated
    restore_backup(result.backup_path, path)
    with closing(schema._open(path)) as conn:
        assert schema._is_compatible_v14(conn)
        assert conn.execute("SELECT owner_id FROM conversations").fetchone()[0] == "learner"
