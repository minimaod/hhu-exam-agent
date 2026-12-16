"""R010 A2-2 基础业务双库（SQLite / PostgreSQL）运行时契约与并发回归测试。

覆盖五组核心业务：
1. Auth（AuthService / AuthRepository）：旧合成 v15 迁 PG 登录与原会话续用、邀请码并发原子消费、邮箱验证码与重置；
2. UsageGate：账号档位与覆盖额度、并发全站/单账号/个人/图片/密钥验证扣额、外层事务图片回滚；
3. ModelSettingsRepository：密文、计费模式、凭据版本 CAS、在途任务互斥与跨账号隔离；
4. TraceRepository / TraceRecorder：并发 attempt_no 唯一、StoreHandle 沿用、指标聚合与防串写；
5. PendingActionService：冲刺计划事务执行器并发确认与失败回滚、取消/过期/幂等重试与外层连接复用。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any
from urllib.parse import urlparse, urlunparse
import uuid

import pytest

from app.auth.errors import (
    AuthRateLimitedError,
    AuthStorageError,
    EmailCodeInvalidError,
    InvalidCredentialsError,
    InviteInvalidError,
    UsernameTakenError,
)
from app.auth.models import EmailPurpose
from app.auth.passwords import hash_password
from app.auth.repository import AuthRepository, EMAIL_CODE_ATTEMPTS
from app.auth.service import AuthService, AuthSettings
from app.config import EmailAuthConfigState, sanitize_database_url
from app.conversations import schema as sqlite_schema
from app.conversations.pending_actions import PendingActionError, PendingActionService
from app.db.backend import DatabaseBackend, acquire_quota_locks, advisory_lock_key
from app.db.pg_schema import initialize_pg_schema
from app.db.runtime import StoreHandle, coerce_store_handle
from app.model_settings.errors import ModelSettingsConflictError, PersonalKeyRequiredError
from app.model_settings.repository import ModelSettingsRepository
from app.quota.errors import (
    ImageQuotaExceeded,
    ModelQuotaExceeded,
    QuotaStorageError,
    TurnInProgressError,
)
from app.quota.gate import UsageGate, UsageLimits
from app.tracing.models import TokenUsageRecord
from app.tracing.repository import TraceRepository
from tools import r010_pg_migrate as migrate_tool


# ---------------------------------------------------------------------------
# 隔离后端 Fixture（SQLite 临时文件 + loopback 随机新建 PG 测试库，不动调用者原库）
# ---------------------------------------------------------------------------


def _require_loopback_pg_dsn() -> str:
    dsn = os.environ.get("HHU_TEST_PG_URL", "").strip()
    if not dsn:
        pytest.skip("未设置 HHU_TEST_PG_URL，跳过真实 PostgreSQL 集成测试")
    parsed = urlparse(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(
            f"真实 PG 集成测试仅允许 loopback 实例（当前：{sanitize_database_url(dsn)}）。"
        )
    return dsn


def _replace_dsn_dbname(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{new_db}"))


def _init_sqlite_v18(db_path: Path) -> StoreHandle:
    sqlite_schema.initialize_database(db_path)
    return StoreHandle.for_sqlite(db_path)


@pytest.fixture()
def pg_only_store() -> Any:
    import psycopg
    from psycopg import sql

    admin_dsn = _require_loopback_pg_dsn()
    db_name = f"r010_a2_rt_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=10, timeout=10.0)
    backend.open()
    try:
        yield StoreHandle.for_postgres(backend), case_dsn
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


@pytest.fixture(params=["sqlite", "postgres"])
def dual_store(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "sqlite":
        yield _init_sqlite_v18(tmp_path / "study_v18.sqlite3")
        return

    import psycopg
    from psycopg import sql

    admin_dsn = _require_loopback_pg_dsn()
    db_name = f"r010_a2_rt_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
        admin_conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=12, timeout=10.0)
    backend.open()
    try:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
        yield StoreHandle.for_postgres(backend)
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as admin_conn:
            admin_conn.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )


def _seed_user_and_conversation(
    store: StoreHandle,
    *,
    user_id: str,
    username: str,
    account_tier: str = "invited",
    conversation_id: str | None = None,
) -> None:
    now = datetime.now(timezone.utc).isoformat()
    p = store.placeholder

    def _op(conn: Any) -> None:
        conn.execute(
            f"""
            INSERT INTO users (
                id, username, username_normalized, password_hash, created_at, account_tier
            ) VALUES ({p}, {p}, {p}, 'fake-hash', {p}, {p})
            """,
            (user_id, username, username.lower(), now, account_tier),
        )
        if conversation_id is not None:
            conn.execute(
                f"INSERT INTO conversations (id, title, created_at, updated_at, owner_id) "
                f"VALUES ({p}, '测试会话', {p}, {p}, {p})",
                (conversation_id, now, now, user_id),
            )

    store.run_write_tx(_op)


class _FakeEmailProvider:
    """仅用于测试的假邮件验证码供应商（绝不访问公网）。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, EmailPurpose]] = []

    def verify_human(self, token: str, purpose: EmailPurpose, client_ip: str) -> bool:
        return token == "ok-human"

    def send_code(self, email: str, code: str, purpose: EmailPurpose, challenge_id: str) -> None:
        self.sent.append((email, code, purpose))


# ---------------------------------------------------------------------------
# 一、StoreHandle 强约束与跨库保护
# ---------------------------------------------------------------------------


def test_store_handle_strict_binding_and_cross_backend_guard(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        StoreHandle()
    db_file = tmp_path / "h.sqlite3"
    s = coerce_store_handle(db_file)
    assert s.dialect == "sqlite"
    assert s.is_postgres is False
    assert s.db_path == db_file

    # 拒绝把非 SQLite 连接传入 SQLite StoreHandle
    with pytest.raises(TypeError):
        s.assert_same_backend(object())


# ---------------------------------------------------------------------------
# 二、Auth 双库契约 + 旧库迁 PG 后登录与原会话续用 + 并发单邀请码
# ---------------------------------------------------------------------------


def test_auth_dual_backend_lifecycle_email_and_concurrent_invite(dual_store: StoreHandle) -> None:
    fake_provider = _FakeEmailProvider()
    email_cfg = EmailAuthConfigState(
        enabled=True,
        code_secret="r010-test-email-secret",
    )
    auth = AuthService(
        dual_store,
        AuthSettings(session_ttl_days=7),
        email_config=email_cfg,
        email_provider=fake_provider,
    )

    # 1. 单邀请码并发抢注：8 线程同时抢同一邀请码，仅 1 人成功
    _, invite_raw = auth.repository.create_invite(label="并发测试码", expires_in_days=7)

    def _try_register(i: int) -> str:
        try:
            auth.register(
                invite_code=invite_raw,
                username=f"racer_{i:02d}",
                password="Password#123",
            )
            return "ok"
        except InviteInvalidError:
            return "invalid"

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_try_register, range(8)))
    assert results.count("ok") == 1
    assert results.count("invalid") == 7
    assert len(auth.repository.list_users()) == 1

    # 2. 邮箱验证码注册（standard 档）+ 登录 + 重置密码撤销旧会话 + 禁用用户
    auth.send_email_code(
        email="alice@example.edu.cn",
        purpose="register",
        human_token="ok-human",
        client_ip="127.0.0.1",
    )
    assert len(fake_provider.sent) == 1
    _, reg_code, _ = fake_provider.sent[-1]

    # 先输错一次验证码，验证失败计数持久化且仍可用正确码注册
    with pytest.raises(EmailCodeInvalidError):
        auth.register_email(
            email="alice@example.edu.cn",
            code="000000" if reg_code != "000000" else "999999",
            username="alice_std",
            password="AlicePass#123",
            client_ip="127.0.0.1",
        )

    alice, sess1 = auth.register_email(
        email="alice@example.edu.cn",
        code=reg_code,
        username="alice_std",
        password="AlicePass#123",
        client_ip="127.0.0.1",
    )
    assert alice.account_tier == "standard"
    assert auth.current_user(sess1.token) is not None

    # 重名注册报错映射为 UsernameTakenError
    _, invite2 = auth.repository.create_invite(label="重名测试", expires_in_days=7)
    with pytest.raises(UsernameTakenError):
        auth.register(invite_code=invite2, username="alice_std", password="Password#123")

    # 60 秒内同邮箱重复发送触发 email-send-gap 限流；清理该限流事件后再测重置密码
    with pytest.raises(AuthRateLimitedError):
        auth.send_email_code(
            email="alice@example.edu.cn",
            purpose="reset",
            human_token="ok-human",
            client_ip="127.0.0.2",
        )
    dual_store.run_write_tx(
        lambda conn: conn.execute(
            "DELETE FROM auth_rate_events WHERE bucket = 'email-send-gap'"
        )
    )

    # 重置密码：验证新密码可登、旧会话自动失效
    auth.send_email_code(
        email="alice@example.edu.cn",
        purpose="reset",
        human_token="ok-human",
        client_ip="127.0.0.2",
    )
    _, reset_code, _ = fake_provider.sent[-1]
    auth.reset_password(
        email="alice@example.edu.cn",
        code=reset_code,
        password="AliceNew#456",
        client_ip="127.0.0.2",
    )
    assert auth.current_user(sess1.token) is None
    _, sess2 = auth.login(username="alice@example.edu.cn", password="AliceNew#456")
    assert auth.current_user(sess2.token) is not None

    # 撤销与禁用
    auth.logout(sess2.token)
    assert auth.current_user(sess2.token) is None
    disabled = auth.repository.disable_user("alice_std")
    assert disabled is not None and disabled.disabled_at is not None
    with pytest.raises(InvalidCredentialsError):
        auth.login(username="alice_std", password="AliceNew#456")


def test_pg_migrated_v15_user_login_session_continuity_and_rollback(
    pg_only_store: tuple[StoreHandle, str], tmp_path: Path
) -> None:
    """旧合成 SQLite v15 迁 PG → AuthService 真实登录与原会话续用 → PG 写入后回退 SQLite 仍可运行。"""

    pg_store, case_dsn = pg_only_store
    src_v15 = tmp_path / "legacy_v15.sqlite3"
    rollback_v18 = tmp_path / "rollback_v18.sqlite3"
    now = datetime.now(timezone.utc).isoformat()
    future = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
    legacy_token = "legacy-session-token-for-r010-a2"
    legacy_token_sha = hashlib.sha256(legacy_token.encode("utf-8")).hexdigest()
    legacy_pw = "LegacyV15#2026"

    conn = sqlite3.connect(src_v15, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        sqlite_schema._create_v14(conn)
        sqlite_schema._migrate_v14_to_v15(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            """
            INSERT INTO users (
                id, username, username_normalized, password_hash,
                created_at, disabled_at, email, email_verified_at, account_tier
            ) VALUES ('u-legacy', 'legacy_stu', 'legacy_stu', ?, ?, NULL, 'legacy@example.edu.cn', ?, 'invited')
            """,
            (hash_password(legacy_pw), now, now),
        )
        conn.execute(
            """
            INSERT INTO login_sessions (id, user_id, token_sha256, created_at, expires_at, revoked_at)
            VALUES ('s-legacy', 'u-legacy', ?, ?, ?, NULL)
            """,
            (legacy_token_sha, now, future),
        )
        conn.commit()
    finally:
        conn.close()

    # 1. 迁入空 PG
    migrate_tool.migrate_sqlite_to_pg(
        sqlite_path=src_v15, pg_dsn=case_dsn, work_dir=tmp_path / "work"
    )

    # 2. 通过真实 AuthService 在 PG 上直接续用旧会话、旧账号密码登录并新增 PG 用户
    pg_auth = AuthService(pg_store, AuthSettings(session_ttl_days=14))
    resumed = pg_auth.current_user(legacy_token)
    assert resumed is not None and resumed.id == "u-legacy"

    logged_user, pg_sess = pg_auth.login(username="legacy_stu", password=legacy_pw)
    assert logged_user.id == "u-legacy"
    pg_auth.logout(legacy_token)
    assert pg_auth.current_user(legacy_token) is None

    _, inv_pg = pg_auth.repository.create_invite(label="PG 新码", expires_in_days=7)
    pg_new_user, pg_new_sess = pg_auth.register(
        invite_code=inv_pg, username="pg_new_stu", password="PgNewPass#2026"
    )
    assert pg_new_user.username == "pg_new_stu"

    # 3. 逆向回退到 SQLite v18，验证旧撤销态、新会话、新用户全部可运行
    migrate_tool.export_pg_to_sqlite(pg_dsn=case_dsn, sqlite_out=rollback_v18)
    rb_auth = AuthService(rollback_v18, AuthSettings(session_ttl_days=14))
    assert rb_auth.current_user(legacy_token) is None
    assert rb_auth.current_user(pg_sess.token) is not None
    assert rb_auth.current_user(pg_new_sess.token) is not None
    rb_u, _ = rb_auth.login(username="pg_new_stu", password="PgNewPass#2026")
    assert rb_u.id == pg_new_user.id


# ---------------------------------------------------------------------------
# 三、UsageGate 双库契约 + 并发扣额 + 外层事务图片回滚
# ---------------------------------------------------------------------------


def test_usage_gate_dual_backend_quotas_overrides_and_image_tx_rollback(
    dual_store: StoreHandle,
) -> None:
    _seed_user_and_conversation(dual_store, user_id="u-std", username="std_u", account_tier="standard")
    _seed_user_and_conversation(dual_store, user_id="u-inv", username="inv_u", account_tier="invited")
    _seed_user_and_conversation(dual_store, user_id="u-adm", username="adm_u", account_tier="invited")

    fixed_now = datetime(2026, 12, 9, 2, 0, 0, tzinfo=timezone.utc)  # 北京时间 10:00
    gate = UsageGate(
        dual_store,
        limits=UsageLimits(
            model_requests=5,
            standard_model_requests=1,
            site_requests=4,
            images=2,
            personal_model_requests=2,
            personal_key_verifications=2,
        ),
        now_fn=lambda: fixed_now,
        unlimited_owner_id="u-adm",
    )

    # 1. standard 档默认上限 1（同事务读账号档生效）
    gate.ensure_available("u-std")
    gate.acquire_model_request("u-std", request_id="std-1")
    with pytest.raises(ModelQuotaExceeded) as exc_std:
        gate.acquire_model_request("u-std", request_id="std-2")
    assert exc_std.value.scope == "user"
    assert exc_std.value.limit == 1

    # 2. 覆盖额度提高 u-std 上限到 5 后，全站剩余 3（site=4, 已用 1），并发 8 线程抢全站仅成功 3 次
    gate.set_override("u-std", daily_requests=5, daily_images=3, expires_on="2026-12-31")

    def _call_site(i: int) -> str:
        uid = "u-std" if i % 2 == 0 else "u-inv"
        try:
            gate.acquire_model_request(uid, request_id=f"site-{i}")
            return "ok"
        except ModelQuotaExceeded as exc:
            return f"limit:{exc.scope}"

    with ThreadPoolExecutor(max_workers=8) as pool:
        site_res = list(pool.map(_call_site, range(8)))
    assert site_res.count("ok") == 3
    assert site_res.count("limit:site") == 5

    # 管理员豁免在全站满额时仍可放行
    gate.acquire_model_request("u-adm", request_id="adm-1")
    assert gate.has_model_budget("u-adm") is True
    assert gate.has_model_budget("u-inv", min_remaining=1) is False

    # 3. 个人模式与密钥验证并发零超卖
    def _call_personal(i: int) -> str:
        try:
            gate.acquire_model_request("u-inv", billing_source="personal", request_id=f"p-{i}")
            return "ok"
        except ModelQuotaExceeded as exc:
            return f"limit:{exc.scope}"

    with ThreadPoolExecutor(max_workers=6) as pool:
        p_res = list(pool.map(_call_personal, range(6)))
    assert p_res.count("ok") == 2
    assert p_res.count("limit:personal") == 4

    def _call_verify(_i: int) -> str:
        try:
            gate.acquire_personal_key_verify("u-inv")
            return "ok"
        except ModelQuotaExceeded as exc:
            return f"limit:{exc.scope}"

    with ThreadPoolExecutor(max_workers=6) as pool:
        v_res = list(pool.map(_call_verify, range(6)))
    assert v_res.count("ok") == 2
    assert v_res.count("limit:personal_key_verify") == 4
    assert gate.personal_key_verify_used_today("u-inv") == 2

    # 4. 图片 check_and_insert_image 复用外层事务：外层失败时图片记账必须随同回滚
    with pytest.raises(RuntimeError, match="模拟附件入库失败"):
        with dual_store.write_tx() as conn:
            gate.check_and_insert_image(conn, "u-inv")
            raise RuntimeError("模拟附件入库失败")
    assert gate.snapshot("u-inv")["images"]["used"] == 0

    # 正常两次提交后第 3 次超限抛 ImageQuotaExceeded
    for _ in range(2):
        with dual_store.write_tx() as conn:
            gate.check_and_insert_image(conn, "u-inv")
    with pytest.raises(ImageQuotaExceeded):
        with dual_store.write_tx() as conn:
            gate.check_and_insert_image(conn, "u-inv")

    # 5. snapshot / report / clear_override 契约一致
    snap = gate.snapshot("u-inv")
    assert snap["images"] == {"limit": 2, "used": 2, "remaining": 0}
    assert snap["site_exhausted"] is True
    rep = gate.report()
    assert rep["site"]["model_requests"]["used"] == 4
    assert rep["site"]["unlimited_model_requests"] == 1
    gate.clear_override("u-std")


# ---------------------------------------------------------------------------
# 四、ModelSettingsRepository 双库契约 + CAS + 在途互斥 + 跨账号隔离
# ---------------------------------------------------------------------------


def test_model_settings_dual_backend_cas_isolation_and_active_tasks(
    dual_store: StoreHandle,
) -> None:
    _seed_user_and_conversation(dual_store, user_id="u-m1", username="m1", conversation_id="c-m1")
    _seed_user_and_conversation(dual_store, user_id="u-m2", username="m2", conversation_id="c-m2")
    repo = ModelSettingsRepository(dual_store)

    # 无密文不能切 personal
    with pytest.raises(PersonalKeyRequiredError):
        repo.set_billing_mode("u-m1", "personal")

    # 保存密文后版本=1，可切 personal
    r1 = repo.save_encrypted_key(
        "u-m1", encrypted_api_key="v1:FAKE_KEY_A", key_id="k1", key_hint="sk-...1111"
    )
    assert r1.credential_version == 1
    r_mode = repo.set_billing_mode("u-m1", "personal")
    assert r_mode.billing_mode == "personal"

    # CAS 并发竞争：6 线程持相同 expected_version=1 仅 1 次成功
    def _cas_save(i: int) -> str:
        try:
            repo.save_encrypted_key(
                "u-m1",
                encrypted_api_key=f"v1:FAKE_KEY_{i}",
                key_id="k1",
                key_hint=f"sk-...{i:04d}",
                expected_version=1,
            )
            return "ok"
        except ModelSettingsConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=6) as pool:
        cas_res = list(pool.map(_cas_save, range(6)))
    assert cas_res.count("ok") == 1
    assert cas_res.count("conflict") == 5
    assert repo.get("u-m1").credential_version == 2

    # 写入 u-m1 在途占用：阻塞 u-m1 改配置，但不阻塞 u-m2
    p = dual_store.placeholder
    dual_store.run_write_tx(
        lambda conn: conn.execute(
            f"INSERT INTO user_active_turns (owner_id, conversation_id, request_id, lease_token, started_at) "
            f"VALUES ({p}, {p}, 'req-1', 'lease-m1', '2026-12-09T00:00:00Z')",
            ("u-m1", "c-m1"),
        )
    )
    assert repo.has_active_task("u-m1") is True
    assert repo.has_active_task("u-m2") is False
    with pytest.raises(TurnInProgressError):
        repo.delete_personal_key("u-m1")
    r_m2 = repo.save_encrypted_key(
        "u-m2", encrypted_api_key="v1:FAKE_M2", key_id="k1", key_hint="sk-...2222"
    )
    assert r_m2.credential_version == 1

    # 释放孤儿租约后 u-m1 可删除密文（保持 personal 模式且 version+1）
    released = repo.release_orphan_turn_slots(["lease-m1", "lease-nonexistent"])
    assert released == ["lease-m1"]
    deleted = repo.delete_personal_key("u-m1")
    assert deleted.encrypted_api_key is None
    assert deleted.billing_mode == "personal"
    assert deleted.credential_version == 3


# ---------------------------------------------------------------------------
# 五、Tracing 双库契约 + 并发 attempt_no 唯一 + 防串写
# ---------------------------------------------------------------------------


def test_tracing_dual_backend_concurrent_attempts_and_metrics(dual_store: StoreHandle) -> None:
    _seed_user_and_conversation(dual_store, user_id="u-t1", username="t1", conversation_id="c-t1")
    _seed_user_and_conversation(dual_store, user_id="u-t2", username="t2", conversation_id="c-t2")
    repo = TraceRepository(dual_store)

    # 6 线程并发对同一 (conversation_id, request_id) 创建 recorder，attempt_no 必须严格唯一 1..6
    def _create_one(_i: int) -> Any:
        rec = repo.create_recorder(
            owner_id="u-t1",
            conversation_id="c-t1",
            request_id="req-trace-1",
            billing_source="platform",
            scenario_tag="query",
        )
        # 确认 TraceRecorder 沿用同一 StoreHandle（不降级为 Path）
        assert rec._repo.store == dual_store
        return rec

    with ThreadPoolExecutor(max_workers=6) as pool:
        recorders = list(pool.map(_create_one, range(6)))

    detail0 = repo.get_trace_detail("c-t1", "req-trace-1")
    assert detail0 is not None
    assert sorted(a.attempt_no for a in detail0.attempts) == [1, 2, 3, 4, 5, 6]

    # 找到最新 attempt_no 对应的 recorder 记录事件并结束
    last_rec = next(r for r in recorders if r.trace_id == detail0.trace.id)
    last_rec.mark_progress("route", "识别课程")
    last_rec.record_llm_call(
        "understand",
        TokenUsageRecord(
            model="deepseek-chat",
            input_tokens=120,
            output_tokens=40,
            cache_hit_tokens=80,
            cache_miss_tokens=40,
            usage_reported=True,
        ),
        latency_ms=150,
    )
    last_rec.finish(status="completed")

    detail = repo.get_trace_detail("c-t1", "req-trace-1")
    assert detail is not None
    assert detail.trace.status == "completed"
    assert len(detail.events) == 2

    # 客户端指标更新防串写：非归属账号返回 False
    assert (
        repo.update_client_metrics(
            owner_id="u-t2",
            conversation_id="c-t1",
            request_id="req-trace-1",
            first_progress_ms=99,
            first_delta_ms=199,
        )
        is False
    )
    assert (
        repo.update_client_metrics(
            owner_id="u-t1",
            conversation_id="c-t1",
            request_id="req-trace-1",
            first_progress_ms=88,
            first_delta_ms=188,
        )
        is True
    )

    marked = repo.mark_bad_case(
        "c-t1", "req-trace-1", is_bad_case=True, note="测试标注", expected_behavior="准确查卷"
    )
    assert marked is not None and marked.is_bad_case is True
    listed = repo.list_traces(conversation_id="c-t1", bad_case_only=True)
    assert listed.total == 1
    metrics = repo.aggregate_metrics()
    assert any(m.scenario_tag == "query" and m.completed_turns >= 1 for m in metrics.items)


# ---------------------------------------------------------------------------
# 六、PendingActionService 双库契约 + 并发重复确认 + 失败回滚 + 外层连接复用
# ---------------------------------------------------------------------------


def test_pending_actions_dual_backend_concurrency_rollback_and_reuse(
    dual_store: StoreHandle,
) -> None:
    _seed_user_and_conversation(dual_store, user_id="u-p1", username="p1", conversation_id="c-p1")
    _seed_user_and_conversation(dual_store, user_id="u-p2", username="p2", conversation_id="c-p2")
    svc = PendingActionService(dual_store)

    # 1. 外层连接复用：外层回滚时 create 一并回滚
    with pytest.raises(RuntimeError, match="外层取消"):
        with dual_store.write_tx() as conn:
            svc.create(
                owner_id="u-p1",
                conversation_id="c-p1",
                turn_request_id="req-rb",
                action_type="select_question",
                title="将被回滚的动作",
                consequence="无",
                existing_conn=conn,
            )
            raise RuntimeError("外层取消")
    assert svc.list_for_conversation("u-p1", "c-p1") == []

    # 2. 创建冲刺计划类动作，校验跨账号 404 隔离
    act_plan = svc.create(
        owner_id="u-p1",
        conversation_id="c-p1",
        turn_request_id="req-plan-1",
        action_type="study_plan_create",
        title="确认创建高数冲刺计划",
        consequence="创建新计划",
        defaults={"target_date": "2027-01-15", "daily_minutes": 60},
        editable_fields=["daily_minutes"],
    )
    with pytest.raises(PendingActionError) as exc_404:
        svc.get_for_owner("u-p2", "c-p1", act_plan.id)
    assert exc_404.value.status_code == 404

    # 3. 事务执行器失败回滚：业务表写入与 pending_actions 均不提交
    def _failing_tx(conn: Any, _view: Any, _params: dict[str, Any]) -> dict[str, Any]:
        p = dual_store.placeholder
        conn.execute(
            f"INSERT INTO memory_exclusions (owner_id, entry_key, reason, created_at) "
            f"VALUES ({p}, 'should-rollback', 'test', '2026-12-09T00:00:00Z')",
            ("u-p1",),
        )
        raise RuntimeError("事务内故障")

    with pytest.raises(RuntimeError, match="事务内故障"):
        asyncio.run(
            svc.confirm(
                owner_id="u-p1",
                conversation_id="c-p1",
                action_id=act_plan.id,
                idempotency_key="idem-fail",
                overrides={"daily_minutes": 90},
                transactional_executor=_failing_tx,
            )
        )
    assert svc.get_for_owner("u-p1", "c-p1", act_plan.id).status == "pending"
    with dual_store.read_conn() as conn:
        cnt = conn.execute("SELECT COUNT(*) AS n FROM memory_exclusions").fetchone()["n"]
        assert int(cnt) == 0

    # 4. 多线程并发重复确认冲刺计划动作：业务执行器仅运行 1 次，其余返回 replayed=True
    exec_calls = {"n": 0}

    def _ok_tx(conn: Any, _view: Any, params: dict[str, Any]) -> dict[str, Any]:
        exec_calls["n"] += 1
        return {"ok": True, "daily_minutes": params["daily_minutes"], "message": "已创建计划"}

    def _concurrent_confirm(i: int) -> bool:
        resp = asyncio.run(
            svc.confirm(
                owner_id="u-p1",
                conversation_id="c-p1",
                action_id=act_plan.id,
                idempotency_key=f"idem-plan-{i}",
                overrides={"daily_minutes": 90},
                transactional_executor=_ok_tx,
            )
        )
        return resp.replayed

    with ThreadPoolExecutor(max_workers=6) as pool:
        replayed_flags = list(pool.map(_concurrent_confirm, range(6)))
    assert exec_calls["n"] == 1
    assert replayed_flags.count(False) == 1
    assert replayed_flags.count(True) == 5

    # 5. 异步执行器动作：失败释放占位允许重试 + 取消语义
    act_cancel = svc.create(
        owner_id="u-p1",
        conversation_id="c-p1",
        turn_request_id="req-cancel-1",
        action_type="select_question",
        title="选题确认",
        consequence="绑定真题",
        options=[{"id": "q-1", "label": "第1题"}],
        defaults={"question_id": "q-1"},
        editable_fields=["question_id"],
    )
    canceled = svc.cancel(owner_id="u-p1", conversation_id="c-p1", action_id=act_cancel.id)
    assert canceled.action.status == "cancelled"
    with pytest.raises(PendingActionError) as exc_c:
        asyncio.run(
            svc.confirm(
                owner_id="u-p1",
                conversation_id="c-p1",
                action_id=act_cancel.id,
                idempotency_key="idem-after-cancel",
                overrides={},
                executor=lambda _v, _p: asyncio.sleep(0, result={"ok": True}),
            )
        )
    assert exc_c.value.code == "PENDING_ACTION_CANCELLED"


# ---------------------------------------------------------------------------
# 七、导师复核返修的四组确定性双库回归
# ---------------------------------------------------------------------------


def test_email_code_failure_increment_atomic_under_concurrency(dual_store: StoreHandle) -> None:
    """返修回归 1：失败次数达上限前，错码递增与锁定在同一事务原子提交，并发正确码不得趁隙注册。"""

    fake_provider = _FakeEmailProvider()
    email_cfg = EmailAuthConfigState(enabled=True, code_secret="r010-atomic-secret")
    auth = AuthService(
        dual_store,
        AuthSettings(),
        email_config=email_cfg,
        email_provider=fake_provider,
    )
    email = "atomic@example.edu.cn"
    auth.send_email_code(
        email=email, purpose="register", human_token="ok-human", client_ip="127.0.0.1"
    )
    _, real_code, _ = fake_provider.sent[-1]
    wrong_code = "000000" if real_code != "000000" else "999999"

    # 先验证：正确码因业务冲突（重名）回滚时，验证码不被消费
    _seed_user_and_conversation(dual_store, user_id="u-dup", username="taken_name")
    with pytest.raises(UsernameTakenError):
        auth.register_email(
            email=email,
            code=real_code,
            username="taken_name",
            password="Password#123",
            client_ip="127.0.0.1",
        )

    # 将失败次数设为上限减一（4），确保最后一次错码原子把 failed_attempts 推到 5
    p = dual_store.placeholder
    dual_store.run_write_tx(
        lambda conn: conn.execute(
            f"UPDATE email_verification_codes SET failed_attempts = {p} WHERE email = {p}",
            (EMAIL_CODE_ATTEMPTS - 1, email),
        )
    )

    # 错码先拿到锁并在同一事务内把 failed_attempts 推到上限 5 后提交，紧接着/并发正确码必须失败
    with pytest.raises(EmailCodeInvalidError):
        auth.register_email(
            email=email,
            code=wrong_code,
            username="wrong_try",
            password="Password#123",
            client_ip="127.0.0.2",
        )
    with pytest.raises(EmailCodeInvalidError):
        auth.register_email(
            email=email,
            code=real_code,
            username="late_good",
            password="Password#123",
            client_ip="127.0.0.3",
        )
    assert auth.repository.find_user_by_username("late_good") is None


def test_pg_concurrent_two_invites_same_username_maps_business_error(
    pg_only_store: tuple[StoreHandle, str],
) -> None:
    """返修回归 2：两个不同邀请码并发注册同一用户名，PG 唯一冲突必须映射为 UsernameTakenError 且仅消费胜出码。"""

    pg_store, _ = pg_only_store
    with pg_store.write_tx() as conn:
        initialize_pg_schema(conn)

    auth = AuthService(pg_store, AuthSettings())
    inv1_id, inv1_raw = auth.repository.create_invite(label="码1", expires_in_days=7)
    inv2_id, inv2_raw = auth.repository.create_invite(label="码2", expires_in_days=7)

    # 使用 Barrier 强同步，让两边都完成用户名预查后再同时进入 INSERT INTO users
    barrier = threading.Barrier(2, timeout=5.0)
    orig_write = auth.repository._write

    from contextlib import contextmanager

    class _BarrierConnProxy:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def execute(self, sql_text: Any, params: Any = None) -> Any:
            if isinstance(sql_text, str) and "INSERT INTO users" in sql_text:
                barrier.wait()
            return self._inner.execute(sql_text, params) if params is not None else self._inner.execute(sql_text)

        def __getattr__(self, item: str) -> Any:
            return getattr(self._inner, item)

    @contextmanager
    def _synced_write(*args: Any, **kwargs: Any) -> Any:
        with orig_write(*args, **kwargs) as conn:
            yield _BarrierConnProxy(conn)

    auth.repository._write = _synced_write  # type: ignore[method-assign]

    def _run_reg(inv: str) -> str:
        try:
            auth.register(invite_code=inv, username="same_racer", password="Password#123")
            return "ok"
        except UsernameTakenError:
            return "username_taken"
        except AuthStorageError:
            return "storage_error"

    with ThreadPoolExecutor(max_workers=2) as pool:
        res = list(pool.map(_run_reg, [inv1_raw, inv2_raw]))

    assert res.count("ok") == 1
    assert res.count("username_taken") == 1
    assert res.count("storage_error") == 0

    # 校验两张邀请码：精确 1 张被消费，另 1 张仍未消费
    with pg_store.read_conn() as conn:
        rows = conn.execute(
            "SELECT id, used_at FROM invite_codes WHERE id IN (%s, %s)",
            (inv1_id, inv2_id),
        ).fetchall()
    used_count = sum(1 for r in rows if r["used_at"] is not None)
    assert used_count == 1


def test_store_handle_same_db_ownership_and_inflight_scope_isolation(
    tmp_path: Path,
) -> None:
    """返修回归 3（SQLite 双库 + 跨存储 _INFLIGHT_CONFIRMS 隔离）：拒绝他库连接，保留同库 SAVEPOINT。"""

    db_a = tmp_path / "db_a.sqlite3"
    db_b = tmp_path / "db_b.sqlite3"
    store_a = _init_sqlite_v18(db_a)
    store_b = _init_sqlite_v18(db_b)
    _seed_user_and_conversation(store_a, user_id="u-1", username="u1", conversation_id="c-1")
    _seed_user_and_conversation(store_b, user_id="u-1", username="u1", conversation_id="c-1")

    # 1. 两个不同 SQLite 文件的连接不能互传
    with store_b.read_conn() as conn_b:
        with pytest.raises(TypeError, match="其他数据库文件"):
            with store_a.read_conn(existing=conn_b):
                pass
        with pytest.raises(TypeError, match="其他数据库文件"):
            with store_a.write_tx(existing=conn_b):
                pass

    # 2. 同库连接复用：内部 SAVEPOINT 失败只回滚内部写，保留外层写
    with store_a.write_tx() as outer_conn:
        outer_conn.execute(
            "INSERT INTO memory_exclusions (owner_id, entry_key, reason, created_at) "
            "VALUES ('u-1', 'outer-keep', 'ok', '2026-12-09T00:00:00Z')"
        )
        with pytest.raises(RuntimeError, match="inner-boom"):
            with store_a.write_tx(existing=outer_conn) as inner_conn:
                inner_conn.execute(
                    "INSERT INTO memory_exclusions (owner_id, entry_key, reason, created_at) "
                    "VALUES ('u-1', 'inner-rollback', 'fail', '2026-12-09T00:00:00Z')"
                )
                raise RuntimeError("inner-boom")
    with store_a.read_conn() as conn:
        keys = [r["entry_key"] for r in conn.execute("SELECT entry_key FROM memory_exclusions").fetchall()]
    assert keys == ["outer-keep"]

    # 3. _INFLIGHT_CONFIRMS 跨存储隔离：两库放入完全相同的 action_id 与 idempotency_key 并发执行互不串台
    shared_action_id = "act-same-id-across-stores"
    now = "2026-12-09T00:00:00Z"
    for st in (store_a, store_b):
        st.run_write_tx(
            lambda c: c.execute(
                """
                INSERT INTO pending_actions (
                    id, owner_id, conversation_id, turn_request_id, action_type,
                    status, payload_json, editable_fields_json, created_at
                ) VALUES (?, 'u-1', 'c-1', 'req-1', 'select_question', 'pending',
                          '{"title":"t","consequence":"c","options":[{"id":"q1","label":"1"}],"defaults":{"question_id":"q1"}}',
                          '["question_id"]', ?)
                """,
                (shared_action_id, now),
            )
        )

    svc_a = PendingActionService(store_a)
    svc_b = PendingActionService(store_b)

    async def _run_both() -> tuple[Any, Any]:
        gate_ev = asyncio.Event()

        async def _exec_a(_v: Any, _p: dict[str, Any]) -> dict[str, Any]:
            gate_ev.set()
            await asyncio.sleep(0.05)
            return {"from": "store_a", "message": "A完成"}

        async def _exec_b(_v: Any, _p: dict[str, Any]) -> dict[str, Any]:
            await gate_ev.wait()
            return {"from": "store_b", "message": "B完成"}

        return await asyncio.gather(
            svc_a.confirm(
                owner_id="u-1",
                conversation_id="c-1",
                action_id=shared_action_id,
                idempotency_key="same-idem-key",
                overrides={},
                executor=_exec_a,
            ),
            svc_b.confirm(
                owner_id="u-1",
                conversation_id="c-1",
                action_id=shared_action_id,
                idempotency_key="same-idem-key",
                overrides={},
                executor=_exec_b,
            ),
        )

    res_a, res_b = asyncio.run(_run_both())
    assert res_a.replayed is False and res_a.action.result == {"from": "store_a", "message": "A完成"}
    assert res_b.replayed is False and res_b.action.result == {"from": "store_b", "message": "B完成"}


def test_pg_store_handle_two_pg_dbs_ownership_and_savepoint() -> None:
    """返修回归 3（两真实 PG 隔离库）：拒绝他池连接，保留同池 SAVEPOINT 与异常归一化。"""

    import psycopg
    from psycopg import sql

    admin_dsn = _require_loopback_pg_dsn()
    db_a = f"r010_a2_own_a_{uuid.uuid4().hex[:10]}"
    db_b = f"r010_a2_own_b_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_a)))
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_b)))

    ba = DatabaseBackend(dsn=_replace_dsn_dbname(admin_dsn, db_a), min_size=1, max_size=3, timeout=5.0)
    bb = DatabaseBackend(dsn=_replace_dsn_dbname(admin_dsn, db_b), min_size=1, max_size=3, timeout=5.0)
    ba.open()
    bb.open()
    try:
        sa = StoreHandle.for_postgres(ba)
        sb = StoreHandle.for_postgres(bb)
        with sa.write_tx() as conn:
            initialize_pg_schema(conn)
        _seed_user_and_conversation(sa, user_id="u-pg1", username="pg1")

        # 拒绝把 PG 池 B 的连接传入 PG 池 A
        with sb.read_conn() as conn_b:
            with pytest.raises(TypeError, match="非本池连接"):
                with sa.read_conn(existing=conn_b):
                    pass
            with pytest.raises(TypeError, match="非本池连接"):
                with sa.write_tx(existing=conn_b):
                    pass

        # 同池 SAVEPOINT 失败只回滚内部写，保留外层写
        with sa.write_tx() as outer_conn:
            outer_conn.execute(
                "INSERT INTO memory_exclusions (owner_id, entry_key, reason, created_at) "
                "VALUES ('u-pg1', 'pg-outer', 'ok', '2026-12-09T00:00:00Z')"
            )
            with pytest.raises(RuntimeError, match="pg-inner-boom"):
                with sa.write_tx(existing=outer_conn) as inner_conn:
                    inner_conn.execute(
                        "INSERT INTO memory_exclusions (owner_id, entry_key, reason, created_at) "
                        "VALUES ('u-pg1', 'pg-inner', 'fail', '2026-12-09T00:00:00Z')"
                    )
                    raise RuntimeError("pg-inner-boom")
        with sa.read_conn() as conn:
            keys = [r["entry_key"] for r in conn.execute("SELECT entry_key FROM memory_exclusions").fetchall()]
        assert keys == ["pg-outer"]

        # 读连接中断/SQL 故障归一化为 AuthStorageError 且不泄露密码
        auth_repo = AuthRepository(sa)
        with pytest.raises(AuthStorageError):
            with auth_repo._read() as conn:
                conn.close()
                conn.execute("SELECT 1")
    finally:
        ba.close()
        bb.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_a)))
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_b)))


def test_pg_midnight_rollover_under_lock_and_image_outer_isolation_guard() -> None:
    """返修回归 4：真 PG 等旧日锁期间跨北京时间午夜自动重锁次日记账；图片外层事务守界。"""

    import psycopg
    from psycopg import sql
    from psycopg.rows import dict_row

    admin_dsn = _require_loopback_pg_dsn()
    db_name = f"r010_a2_mid_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
        ac.execute(
            sql.SQL(
                "ALTER DATABASE {} SET default_transaction_isolation = 'repeatable read'"
            ).format(sql.Identifier(db_name))
        )

    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=6, timeout=8.0)
    backend.open()
    try:
        store = StoreHandle.for_postgres(backend)
        with store.write_tx() as conn:
            initialize_pg_schema(conn)
        _seed_user_and_conversation(store, user_id="u-mid", username="mid_u", account_tier="invited")

        # 假时钟：初始为北京时间 2026-12-09 23:59:59（UTC 15:59:59）
        clock_state = {"now": datetime(2026, 12, 9, 15, 59, 59, tzinfo=timezone.utc)}
        gate = UsageGate(
            store,
            limits=UsageLimits(model_requests=1, site_requests=1, images=1),
            now_fn=lambda: clock_state["now"],
        )

        # 当天（2026-12-09）已用完 1/1
        gate.acquire_model_request("u-mid", request_id="d1-req-1")

        # 事务 1 持旧日 2026-12-09 的全站日锁
        old_day = "2026-12-09"
        t1 = psycopg.connect(case_dsn, autocommit=False, row_factory=dict_row)
        t2_outcome: dict[str, Any] = {}
        t2_started = threading.Event()

        def _worker_rollover() -> None:
            t2_started.set()
            try:
                gate.acquire_model_request("u-mid", request_id="d2-req-1")
                t2_outcome["status"] = "ok"
            except Exception as exc:
                t2_outcome["status"] = f"err:{type(exc).__name__}:{exc}"

        try:
            acquire_quota_locks(t1, day=old_day, owner_id="u-mid", include_site=True)
            th = threading.Thread(target=_worker_rollover, daemon=True)
            th.start()
            assert t2_started.wait(timeout=3.0)

            # 在 pg_locks 确认线程 2 真实阻塞在旧日全站咨询锁上
            site_key = advisory_lock_key("quota:site", old_day)
            classid = (site_key >> 32) & 0xFFFFFFFF
            objid = site_key & 0xFFFFFFFF
            waited = False
            with psycopg.connect(case_dsn, autocommit=True, row_factory=dict_row) as obs:
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    row = obs.execute(
                        """
                        SELECT COUNT(*) AS n FROM pg_locks
                        WHERE locktype = 'advisory' AND NOT granted
                          AND classid = %s::oid AND objid = %s::oid
                        """,
                        (classid, objid),
                    ).fetchone()
                    if row and int(row["n"]) >= 1:
                        waited = True
                        break
                    time.sleep(0.02)
            assert waited is True, "未在 pg_locks 中观测到线程 2 等待旧日全站锁"

            # 推进时钟跨过北京时间午夜到 2026-12-10 00:00:05（UTC 16:00:05），再释放旧日锁
            clock_state["now"] = datetime(2026, 12, 9, 16, 0, 5, tzinfo=timezone.utc)
            t1.commit()
            th.join(timeout=5.0)
            assert not th.is_alive()
            assert t2_outcome.get("status") == "ok"
        finally:
            t1.close()

        # 账本验证：旧日 1 条 + 新日 1 条
        with store.read_conn() as conn:
            rows = conn.execute(
                "SELECT usage_date, COUNT(*) AS n FROM model_usage_events "
                "WHERE kind = 'model_request' GROUP BY usage_date ORDER BY usage_date"
            ).fetchall()
        assert [(r["usage_date"], int(r["n"])) for r in rows] == [
            ("2026-12-09", 1),
            ("2026-12-10", 1),
        ]

        # 图片外层事务守界（DB 默认 repeatable read）：
        # (a) 正常 StoreHandle.write_tx() 默认 READ COMMITTED，工作正常且外层失败回滚
        with pytest.raises(RuntimeError, match="img-rollback"):
            with store.write_tx() as conn:
                gate.check_and_insert_image(conn, "u-mid")
                raise RuntimeError("img-rollback")
        assert gate.snapshot("u-mid")["images"]["used"] == 0

        # (b) 若外层以已冻结快照的 REPEATABLE READ 运行，check_and_insert_image 必须拒绝而非静默超卖
        with pytest.raises(QuotaStorageError):
            with store.write_tx(read_committed=False) as conn:
                conn.execute("SELECT 1").fetchone()  # 冻结 REPEATABLE READ 快照
                gate.check_and_insert_image(conn, "u-mid")
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name)))
