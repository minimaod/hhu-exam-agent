"""R010 审阅返修专项复现回归测试（覆盖全部 6 项 P1 + 1 项 P2 审阅意见）。

1. P1-1：默认 SQLite inline 模式两次启动不建 material_jobs 且 v18 校验恒为 True；
         显式 queue 模式下建 material_jobs 后重启仍通过 v18 校验；
2. P1-2：旧 worker 创建 generating 成果并写入骨架断点后中断，新 worker 接管队列并轮换
         成果 generation_token，旧令牌写回被拒绝，新 worker 续跑完成使成果为 ready；
3. P1-3：取消已登记（request_cancel）后，complete_job() / fail_job() 在同一原子语句中
         拒绝覆盖取消意图，返回 False 且最终落盘为 cancelled；
4. P1-4：资料页与会话页在 queue 模式下共用队列入队（绝不把 job.id 填进 artifact.id），
         共享去重、进度查询、以及 worker 完成后自动落盘真实成果与会话记录；
5. P1-5：多进程节点恢复用精确前缀比对（api_1 绝不误清 api-1），未显式配置 HHU_NODE_ID
         时重启前后节点 ID 稳定，且错题纠正令牌同样携带 <node_id>: 前缀；
6. P1-6：PG 回退默认在存在 queued/running 任务时阻止静默丢弃；获准导出时完整迁出
         material_jobs 并纳入发布前及独立 verify_sqlite_and_pg 逐行核验；
7. P2-7：Qdrant 重发同一版本采用新代次物理集合 + Alias 原子切换，中途失败原服务集合
         毫发无损；switch_current_build 开启远端校验时拒绝切到远端集合缺失的版本。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any
from urllib.parse import urlparse, urlunparse
import uuid

from fastapi.testclient import TestClient
import pymupdf as fitz
import pytest

from app.auth.service import AuthService
from app.config import AuthConfigState, MaterialConfigState
from app.conversations import schema as sqlite_schema
from app.conversations.repository import ConversationRepository
from app.conversations.service import ConversationService
from app.db.backend import DatabaseBackend
from app.db.pg_schema import initialize_pg_schema
from app.db.runtime import StoreHandle
from app.main import app
from app.materials.job_queue import MaterialJobQueue
from app.materials.repository import MaterialRepository
from app.materials.service import MaterialService
from app.materials.worker import MaterialWorker
from app.question_bank.models import SearchRequest
from app.question_bank.paths import BankPaths, read_current
from app.question_bank.service import QuestionBankService
from app.question_bank.vector_store import VectorStore, collection_name_for_build
from app.quota.lease import LeaseRegistry, make_node_lease_token, resolve_node_id
from tests.test_r010_c_qdrant_and_multiprocess import (
    _DeterministicEmbedder,
    _create_mini_bank_build,
)
from tools.r010_pg_migrate import MigrationError, export_pg_to_sqlite, verify_sqlite_and_pg
from tools.r010_qdrant_publish import publish_build_to_qdrant, switch_current_build


def _require_pg_dsn() -> str:
    dsn = os.environ.get("HHU_TEST_PG_URL", "").strip()
    if not dsn:
        pytest.skip("未设置 HHU_TEST_PG_URL，跳过真实 PostgreSQL 回归测试")
    parsed = urlparse(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(f"仅允许 loopback PostgreSQL：{dsn}")
    return dsn


def _require_qdrant_url() -> str:
    url = os.environ.get("HHU_TEST_QDRANT_URL", "").strip()
    if not url:
        pytest.skip("未设置 HHU_TEST_QDRANT_URL，跳过真实 Qdrant 回归测试")
    parsed = urlparse(url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(f"仅允许 loopback Qdrant：{url}")
    return url.rstrip("/")


def _replace_dsn_dbname(dsn: str, dbname: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{dbname}"))


def _make_pdf_bytes() -> bytes:
    doc = fitz.open()
    for pno in (1, 2):
        page = doc.new_page()
        page.insert_text(
            (72, 72),
            f"Page {pno}: Higher Math Limit and Continuity.\n"
            "lim_{x->0} sin(x)/x = 1, Squeeze theorem, Discontinuity types.\n",
            fontsize=12,
        )
    data = doc.tobytes()
    doc.close()
    return data


# ---------------------------------------------------------------------------
# P1-1：默认 SQLite 启动不建队列表 & queue 模式重启兼容 v18
# ---------------------------------------------------------------------------


def test_p1_1_default_sqlite_restart_compatible_and_queue_mode_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_inline = tmp_path / "inline_study.sqlite3"
    app.dependency_overrides.clear()
    monkeypatch.delenv("HHU_DATABASE_URL", raising=False)
    monkeypatch.delenv("HHU_MATERIAL_WORKER_MODE", raising=False)
    monkeypatch.setenv("HHU_STUDY_DB", str(db_inline))
    monkeypatch.setenv("HHU_COOKIE_SECURE", "false")
    monkeypatch.setenv("HHU_EMAIL_AUTH_ENABLED", "false")

    # 第一次默认 inline 启动：不创建 material_jobs
    with TestClient(app) as c1:
        assert c1.get("/api/health").status_code == 200
    with sqlite3.connect(db_inline) as conn:
        conn.row_factory = sqlite3.Row
        has_mj = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='material_jobs'"
        ).fetchone()
        assert has_mj is None
        assert sqlite_schema._is_compatible_v18(conn) is True

    # 第二次默认 inline 重启：认证与会话接口完全正常
    with TestClient(app) as c2:
        auth = app.state.auth_service
        assert auth is not None
        _, code = auth.create_invite(label="p1_1")
        r = c2.post(
            "/api/auth/register",
            json={"invite_code": code, "username": "sqlite_restart_u", "password": "Password123!"},
            headers={"x-hhu-csrf": "1"},
        )
        assert r.status_code == 201

    # 显式 queue 模式启动两次 SQLite：建 material_jobs 后重启依然通过 v18 校验
    db_queue = tmp_path / "queue_study.sqlite3"
    monkeypatch.setenv("HHU_STUDY_DB", str(db_queue))
    monkeypatch.setenv("HHU_MATERIAL_WORKER_MODE", "queue")
    with TestClient(app) as cq1:
        assert cq1.get("/api/health").status_code == 200
    with sqlite3.connect(db_queue) as conn:
        conn.row_factory = sqlite3.Row
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='material_jobs'"
            ).fetchone()
            is not None
        )
        assert sqlite_schema._is_compatible_v18(conn) is True
    with TestClient(app) as cq2:
        assert app.state.conversation_store.error is None
        assert app.state.auth_service is not None
        assert cq2.get("/api/ready").status_code == 200


# ---------------------------------------------------------------------------
# P1-2 & P1-3：Worker 接管成果写入权轮换令牌 + 取消登记原子阻止完成覆盖
# ---------------------------------------------------------------------------


class _FakeExamPassGenerator:
    def __init__(self, *, crash_on_notes_once: bool = False) -> None:
        self.skeleton_calls = 0
        self.notes_calls = 0
        self._crash_on_notes_once = crash_on_notes_once

    async def generate_skeleton(self, pages: list[Any], **kwargs: Any) -> dict[str, Any]:
        self.skeleton_calls += 1
        return {
            "title": "高等数学极限专题",
            "chapters": [
                {
                    "id": "ch1",
                    "label": "极限核心",
                    "summary": "梳理重要极限与连续性。",
                    "kcs": [
                        {
                            "id": "kc1.1",
                            "label": "重要极限",
                            "type": "concept",
                            "importance": "key",
                            "deps": [],
                            "is_hub": True,
                            "source_refs": ["1"],
                        },
                        {
                            "id": "kc1.2",
                            "label": "连续性",
                            "type": "procedure",
                            "importance": "key",
                            "deps": ["kc1.1"],
                            "is_hub": False,
                            "source_refs": ["2"],
                        },
                    ],
                }
            ],
        }

    async def generate_notes(self, skeleton: dict[str, Any], pages: list[Any], **kwargs: Any) -> str:
        if self._crash_on_notes_once:
            self._crash_on_notes_once = False
            raise BaseException("模拟旧 worker 在骨架落盘后被强杀")
        self.notes_calls += 1
        return (
            "<h2>极限核心</h2>"
            '<h3 data-kc="kc1.1">重要极限<span data-slides="1"></span></h3>'
            '<div class="tldr"><strong>核心结论：</strong>lim sin(x)/x = 1。</div>'
            '<p><span class="kp">夹逼准则</span><span class="exp">放缩求极限。</span></p>'
            "<blockquote>易错：加减项慎用等价无穷小。</blockquote>"
            '<div class="checkpoint">求极限<details class="cp-answer"><summary>参考答案</summary>1</details></div>'
            '<h3 data-kc="kc1.2">连续性<span data-slides="2"></span></h3>'
            '<div class="tldr"><strong>核心结论：</strong>左右极限存在且相等。</div>'
            '<p><span class="kp">零点定理</span><span class="exp">闭区间异号必有零点。</span></p>'
            "<blockquote>易错：需核对端点连续性。</blockquote>"
            '<div class="checkpoint">判定？<details class="cp-answer"><summary>参考答案</summary>左右极限等于函数值。</details></div>'
        )

    async def review_notes(self, html: str, skeleton: dict[str, Any], pages: list[Any], **kwargs: Any) -> str:
        return html


def test_p1_2_and_p1_3_worker_artifact_takeover_and_cancel_atomicity(tmp_path: Path) -> None:
    import psycopg
    from psycopg import sql

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_fix_p12_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=6, timeout=10.0)
    backend.open()
    try:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
        store = StoreHandle.for_postgres(backend)
        queue = MaterialJobQueue(store)
        queue.ensure_schema()

        auth = AuthService(store, AuthConfigState(cookie_secure=False))
        _, code = auth.create_invite(label="p1_2")
        user, _ = auth.register(invite_code=code, username="takeover_u", password="Password123!")

        mat_root = tmp_path / "materials"
        att_root = tmp_path / "attachments"
        mat_root.mkdir()
        att_root.mkdir()

        fake_gen = _FakeExamPassGenerator()

        def _make_svc(owner_id: str) -> MaterialService:
            return MaterialService(
                MaterialRepository(store, owner_id=owner_id),
                config=MaterialConfigState(),
                materials_root=mat_root,
                attachments_root=att_root,
                exampass_generator_factory=lambda settings=None: fake_gen,
            )

        svc = _make_svc(user.id)
        uploaded = asyncio.run(svc.upload_pdf(filename="calc.pdf", data=_make_pdf_bytes()))
        mat_repo = MaterialRepository(store, owner_id=user.id)

        # ---- P1-3：取消已登记，complete_job / fail_job 原子拒绝覆盖 ----
        c_job, _ = queue.enqueue_or_reuse(
            owner_id=user.id,
            material_id=uploaded.id,
            job_type="artifact_generate",
            dedupe_key="cancel-atomicity-key",
            payload={"start_page": 1, "end_page": 2, "outputs": ["notes", "graph"]},
        )
        claimed_c = queue.claim_next(worker_id="w-cancel", lease_ttl_seconds=30.0)
        assert claimed_c is not None and claimed_c.lease_token is not None
        queue.request_cancel(user.id, c_job.id)
        # 紧接着旧 worker 试图 complete_job：必须返回 False 且最终落盘为 cancelled！
        assert (
            queue.complete_job(
                job_id=c_job.id,
                lease_token=claimed_c.lease_token,
                result={"status": "ready"},
            )
            is False
        )
        after_c = queue.get_job(user.id, c_job.id)
        assert after_c is not None and after_c.status == "cancelled"

        # ---- P1-2：旧 worker 创建 generating 成果并落盘骨架断点后崩溃 → 新 worker 接管并吊销旧令牌 ----
        t_job, _ = queue.enqueue_or_reuse(
            owner_id=user.id,
            material_id=uploaded.id,
            job_type="artifact_generate",
            dedupe_key="takeover-checkpoint-key",
            payload={"start_page": 1, "end_page": 2, "outputs": ["notes", "graph"]},
        )
        claimed_old = queue.claim_next(worker_id="old-worker", lease_ttl_seconds=30.0)
        assert claimed_old is not None and claimed_old.lease_token is not None

        # 模拟旧 worker 真正执行到骨架落盘，然后在笔记阶段强杀崩溃（不走常规异常处理），
        # 在数据库中留下一条真实 status='generating' 且带有骨架断点与 old_gen_token 的成果记录！
        crashing_gen = _FakeExamPassGenerator(crash_on_notes_once=True)
        crashing_svc = MaterialService(
            MaterialRepository(store, owner_id=user.id),
            config=MaterialConfigState(),
            materials_root=mat_root,
            attachments_root=att_root,
            exampass_generator_factory=lambda settings=None: crashing_gen,
        )
        with pytest.raises(BaseException, match="模拟旧 worker"):
            asyncio.run(
                crashing_svc.generate_or_get_artifact(
                    uploaded.id, start_page=1, end_page=2, outputs=["notes", "graph"]
                )
            )
        # 核实旧成果确实停留在 generating 并带有旧 generation_token 与骨架断点
        with store.read_conn() as rconn:
            old_art_row = rconn.execute(
                "SELECT id, status, generation_token, skeleton_json FROM material_artifacts WHERE material_id = %s",
                (uploaded.id,),
            ).fetchone()
        assert old_art_row is not None
        assert old_art_row["status"] == "generating"
        assert old_art_row["skeleton_json"]
        old_art_id = str(old_art_row["id"])
        old_gen_token = str(old_art_row["generation_token"])
        assert old_gen_token

        # 队列租约过期后，新 worker 抢占队列任务并接管同一条 generating 成果，沿用骨架断点完成生成！
        queue.expire_lease_for_test(t_job.id)
        fake_gen.skeleton_calls = 0

        worker = MaterialWorker(
            store,
            service_factory=_make_svc,
            worker_id="new-worker",
            lease_ttl_seconds=30.0,
            heartbeat_interval_seconds=5.0,
            poll_interval_seconds=0.1,
        )
        processed = asyncio.run(worker.run_once())
        assert processed is not None and processed.id == t_job.id

        # 验证队列完成且成果为 ready（绝非停在 generating），且骨架断点被复用（skeleton_calls == 0）
        final_job = queue.get_job(user.id, t_job.id)
        assert final_job is not None and final_job.status == "completed"
        assert final_job.artifact_id == old_art_id
        assert fake_gen.skeleton_calls == 0
        assert fake_gen.notes_calls == 1

        final_art = mat_repo.get_artifact_detail(old_art_id)
        assert final_art.status == "ready"
        assert final_art.notes_status == "ready"
        assert final_art.graph_status == "ready"

        # 旧 worker 醒来试图用 old_gen_token 覆写骨架或标记结果：必须全部被拒绝！
        assert (
            mat_repo.save_artifact_step_skeleton(
                artifact_id=old_art_id,
                generation_token=old_gen_token,
                title="旧 worker 试图破坏",
                skeleton={"title": "旧 worker 试图破坏", "chapters": []},
                graph_tree={"title": "旧 worker 试图破坏", "nodes": []},
            )
            is False
        )
        final_after_stale = mat_repo.get_artifact_detail(old_art_id)
        assert final_after_stale.status == "ready"
        assert final_after_stale.title == "高等数学极限专题"
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


# ---------------------------------------------------------------------------
# P1-4：资料页与会话页统一队列入队（绝不以 job.id 冒充 artifact.id）+ 进度 + 回写会话
# ---------------------------------------------------------------------------


def test_p1_4_unified_material_and_conversation_queue_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg
    from psycopg import sql

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_fix_p14_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    with psycopg.connect(case_dsn) as init_conn:
        initialize_pg_schema(init_conn)
        init_conn.commit()

    mat_root = tmp_path / "materials"
    att_root = tmp_path / "attachments"
    mat_root.mkdir()
    att_root.mkdir()

    app.dependency_overrides.clear()
    monkeypatch.setenv("HHU_DATABASE_URL", case_dsn)
    monkeypatch.setenv("HHU_MATERIAL_WORKER_MODE", "queue")
    monkeypatch.setenv("HHU_COOKIE_SECURE", "false")
    monkeypatch.setenv("HHU_EMAIL_AUTH_ENABLED", "false")
    monkeypatch.setattr("app.materials.storage.MATERIALS_ROOT", mat_root)
    monkeypatch.setattr("app.materials.service.MATERIALS_ROOT", mat_root)
    monkeypatch.setattr("app.images.ATTACHMENTS_ROOT", att_root)
    monkeypatch.setattr("app.materials.service.ATTACHMENTS_ROOT", att_root)

    try:
        with TestClient(app) as client:
            auth = app.state.auth_service
            _, code = auth.create_invite(label="p1_4")
            r_reg = client.post(
                "/api/auth/register",
                json={"invite_code": code, "username": "queue_uni_u", "password": "Password123!"},
                headers={"x-hhu-csrf": "1"},
            )
            assert r_reg.status_code == 201
            headers = {"x-hhu-csrf": "1"}

            conv_id = client.post("/api/conversations", json={}, headers=headers).json()["id"]
            up_r = client.post(
                f"/api/conversations/{conv_id}/materials/upload",
                files={"file": ("calc.pdf", _make_pdf_bytes(), "application/pdf")},
                headers=headers,
            )
            assert up_r.status_code == 201
            mid = up_r.json()["item"]["material"]["id"]

            # 1. 从会话内入口发起讲义生成：必须入队、不假冒 artifact.id，且会话进度可见
            r_conv_gen = client.post(
                f"/api/conversations/{conv_id}/materials/{mid}/generate",
                json={"start_page": 1, "end_page": 2, "outputs": ["notes", "graph"]},
                headers=headers,
            )
            assert r_conv_gen.status_code == 200
            conv_art = r_conv_gen.json()["artifact"]
            assert conv_art["id"] == ""
            assert conv_art["job_id"]
            assert conv_art["job_status"] == "queued"

            # 2. 从资料页发起同参数生成：自动复用同一 job_id！
            r_mat_gen = client.post(
                f"/api/materials/pdfs/{mid}/artifacts",
                json={"start_page": 1, "end_page": 2, "outputs": ["notes", "graph"]},
                headers=headers,
            )
            assert r_mat_gen.status_code == 200
            assert r_mat_gen.json()["job_id"] == conv_art["job_id"]
            assert r_mat_gen.json()["id"] == ""

            # 3. 会话进度接口能看到该队列任务
            r_cprog = client.get(f"/api/conversations/{conv_id}/materials/progress")
            assert r_cprog.status_code == 200
            assert any(it["task_id"] == conv_art["job_id"] for it in r_cprog.json()["items"])

            # 4. 独立 worker 消费该任务 → 完成后 job.artifact_id 指向真实成果且会话已记录卡片
            store = app.state.conversation_store.effective_store
            assert store is not None
            fake_gen = _FakeExamPassGenerator()
            worker = MaterialWorker(
                store,
                service_factory=lambda owner_id: MaterialService(
                    MaterialRepository(store, owner_id=owner_id),
                    config=MaterialConfigState(),
                    materials_root=mat_root,
                    attachments_root=att_root,
                    exampass_generator_factory=lambda settings=None: fake_gen,
                ),
                worker_id="w-p1-4",
            )
            asyncio.run(worker.run_once())

            r_job = client.get(f"/api/materials/jobs/{conv_art['job_id']}")
            assert r_job.status_code == 200
            job_body = r_job.json()
            assert job_body["status"] == "completed"
            assert job_body["artifact_id"]

            r_art = client.get(f"/api/materials/artifacts/{job_body['artifact_id']}")
            assert r_art.status_code == 200
            assert r_art.json()["status"] == "ready"

            r_conv = client.get(f"/api/conversations/{conv_id}")
            assert r_conv.status_code == 200
            assert len(r_conv.json().get("turns") or []) >= 1
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


# ---------------------------------------------------------------------------
# P1-5：多进程节点恢复精确前缀（api_1 不误清 api-1）+ 稳定节点 ID + 纠错令牌带节点前缀
# ---------------------------------------------------------------------------


def test_p1_5_node_recovery_exact_prefix_stable_node_id_and_correction_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg
    from psycopg import sql

    # 1. 未显式配置 HHU_NODE_ID 时，重启前后节点 ID 保持稳定
    monkeypatch.delenv("HHU_NODE_ID", raising=False)
    n1 = resolve_node_id()
    n2 = resolve_node_id()
    assert n1 == n2 and n1.startswith("host-")

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_fix_p15_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=6, timeout=10.0)
    backend.open()
    try:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
        store = StoreHandle.for_postgres(backend)
        now = datetime.now(timezone.utc).isoformat()
        for uid, uname in (("u-under", "u_under"), ("u-dash", "u_dash"), ("u-corr", "u_corr")):
            store.run_write_tx(
                lambda conn, _u=uid, _n=uname: conn.execute(
                    "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
                    "VALUES (%s, %s, %s, 'fake', %s, 'invited')",
                    (_u, _n, _n, now),
                )
            )

        repo_under = ConversationRepository(store, owner_id="u-under")
        repo_dash = ConversationRepository(store, owner_id="u-dash")
        repo_corr = ConversationRepository(store, owner_id="u-corr")

        conv_under = repo_under.create_conversation()
        conv_dash = repo_dash.create_conversation()

        req_under = str(uuid.uuid4())
        req_dash = str(uuid.uuid4())
        repo_under.start_turn(conv_under.id, req_under, "api_1 提问", lease_token=make_node_lease_token("api_1"))
        repo_dash.start_turn(conv_dash.id, req_dash, "api-1 提问", lease_token=make_node_lease_token("api-1"))

        # 错题纠正令牌也必须带 <node_id>: 前缀
        conv_corr = repo_corr.create_conversation()
        prob_id = str(uuid.uuid4())
        rec_id = str(uuid.uuid4())
        store.run_write_tx(
            lambda conn: (
                conn.execute(
                    "INSERT INTO problems (id, conversation_id, root_problem_id, source_type, version, active, status, clarity, statement_text, created_at, updated_at) "
                    "VALUES (%s, %s, %s, 'student_text', 1, 1, 'explained', 'clear', '求极限', %s, %s)",
                    (prob_id, conv_corr.id, prob_id, now, now),
                ),
                conn.execute(
                    "INSERT INTO mistake_records (id, conversation_id, problem_id, root_problem_id, problem_version, request_id, title, statement_text, source_json, created_at, updated_at) "
                    "VALUES (%s, %s, %s, %s, 1, %s, '极限错题', '求极限', '{}', %s, %s)",
                    (rec_id, conv_corr.id, prob_id, prob_id, str(uuid.uuid4()), now, now),
                ),
            )
        )
        svc_corr = ConversationService(
            repo_corr,
            make_query=None,
            query_error=None,
            lease_registry=LeaseRegistry(node_id="api-1"),
        )
        corr_token = svc_corr.prepare_record_correction(rec_id, str(uuid.uuid4()))
        assert corr_token.startswith("api-1:")

        # 恢复 api_1：绝不能误伤 api-1 的普通轮次和错题纠正占用！
        stats = ConversationRepository.for_maintenance(store).recover_node_turns("api_1")
        assert stats["released_leases"] == 1
        assert stats["interrupted_turns"] == 1

        assert repo_under.has_active_lease() is False
        assert repo_under.find_turn(conv_under.id, req_under).status == "interrupted"  # type: ignore[union-attr]
        assert repo_dash.has_active_lease() is True
        assert repo_dash.find_turn(conv_dash.id, req_dash).status == "running"  # type: ignore[union-attr]
        assert repo_corr.has_active_lease() is True

        # 再恢复 api-1：精准清理 api-1 自己的两条占用（含错题纠正）
        stats_dash = ConversationRepository.for_maintenance(store).recover_node_turns("api-1")
        assert stats_dash["released_leases"] == 2
        assert repo_dash.has_active_lease() is False
        assert repo_corr.has_active_lease() is False
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


# ---------------------------------------------------------------------------
# P1-6：PG 回退阻止静默丢弃活跃 material_jobs，并在获准时完整导出并核验
# ---------------------------------------------------------------------------


def test_p1_6_pg_rollback_preserves_and_verifies_material_jobs(tmp_path: Path) -> None:
    import psycopg
    from psycopg import sql

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_fix_p16_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=1, max_size=4, timeout=10.0)
    backend.open()
    try:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
        store = StoreHandle.for_postgres(backend)
        queue = MaterialJobQueue(store)
        queue.ensure_schema()

        auth = AuthService(store, AuthConfigState(cookie_secure=False))
        _, code = auth.create_invite(label="p1_6")
        user, _ = auth.register(invite_code=code, username="rollback_u", password="Password123!")

        mat_root = tmp_path / "materials"
        att_root = tmp_path / "attachments"
        mat_root.mkdir()
        att_root.mkdir()
        svc = MaterialService(
            MaterialRepository(store, owner_id=user.id),
            config=MaterialConfigState(),
            materials_root=mat_root,
            attachments_root=att_root,
        )
        uploaded = asyncio.run(svc.upload_pdf(filename="rb.pdf", data=_make_pdf_bytes()))

        job, _ = queue.enqueue_or_reuse(
            owner_id=user.id,
            material_id=uploaded.id,
            job_type="artifact_generate",
            dedupe_key="rb-active-job",
            payload={"start_page": 1, "end_page": 2, "outputs": ["notes"]},
        )

        # 1. 存在 queued 活跃任务且未允许时，必须阻止回退导出
        out_blocked = tmp_path / "blocked.sqlite3"
        with pytest.raises(MigrationError, match="未收尾的资料队列任务"):
            export_pg_to_sqlite(pg_dsn=case_dsn, sqlite_out=out_blocked)
        assert not out_blocked.exists()

        # 2. 显式允许导出时，完整迁出 material_jobs 并通过双向逐行核验
        out_ok = tmp_path / "exported.sqlite3"
        rep = export_pg_to_sqlite(
            pg_dsn=case_dsn,
            sqlite_out=out_ok,
            allow_active_jobs=True,
        )
        assert rep["verification"]["ok"] is True
        assert out_ok.is_file()

        ver = verify_sqlite_and_pg(
            sqlite_path=out_ok,
            pg_dsn=case_dsn,
        )
        assert ver["ok"] is True

        # 核对导出的 SQLite 确实保留了该任务行，且重启兼容 v18
        with sqlite3.connect(out_ok) as sconn:
            sconn.row_factory = sqlite3.Row
            assert sqlite_schema._is_compatible_v18(sconn) is True
            row = sconn.execute("SELECT id, status FROM material_jobs WHERE id = ?", (job.id,)).fetchone()
            assert row is not None and row["status"] == "queued"
            # 篡改 SQLite 中的任务状态后，verify 必须精准报不一致
            sconn.execute("UPDATE material_jobs SET status = 'cancelled' WHERE id = ?", (job.id,))
            sconn.commit()

        ver_bad = verify_sqlite_and_pg(
            sqlite_path=out_ok,
            pg_dsn=case_dsn,
        )
        assert ver_bad["ok"] is False
        assert any("material_jobs" in msg for msg in ver_bad["issues"])
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


# ---------------------------------------------------------------------------
# P2-7：Qdrant 重发中途失败不删正在服务的集合 + switch_current_build 远端集合校验
# ---------------------------------------------------------------------------


def test_p2_7_qdrant_atomic_republish_and_remote_switch_guard(tmp_path: Path) -> None:
    qdrant_url = _require_qdrant_url()
    prefix = f"hhu_p27_{uuid.uuid4().hex[:8]}"
    bank_root = tmp_path / "qbank"
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True)
    catalog_path = papers_root / "catalog.json"
    catalog_path.write_text(
        json.dumps([{"id": "paper-math-2025", "course": "高等数学"}], ensure_ascii=False),
        encoding="utf-8",
    )

    embedder = _DeterministicEmbedder(dim=8)
    build_v1 = "iv-0000000000000021"
    build_v2 = "iv-0000000000000022"
    _create_mini_bank_build(
        bank_root,
        build_id=build_v1,
        index_version=build_v1,
        questions=[
            {
                "question_id": "q-p27-v1",
                "stem_text": "求极限 lim x->0 sin(x)/x 的值",
                "kp_slug": "limit",
                "kp_name": "极限计算",
                "answer": "1",
            }
        ],
        embedder=embedder,
    )
    _create_mini_bank_build(
        bank_root,
        build_id=build_v2,
        index_version=build_v2,
        questions=[
            {
                "question_id": "q-p27-v2",
                "stem_text": "求导数极值",
                "kp_slug": "deriv",
                "kp_name": "导数应用",
                "answer": "0",
            }
        ],
        embedder=embedder,
    )

    col_v1 = collection_name_for_build(prefix, build_v1)
    try:
        # 1. 首次发布 v1 并校验切换成功
        rep1 = publish_build_to_qdrant(
            bank_root=bank_root,
            qdrant_url=qdrant_url,
            build_id=build_v1,
            collection_prefix=prefix,
        )
        assert rep1["verified"] is True
        sw1 = switch_current_build(
            bank_root, build_v1, qdrant_url=qdrant_url, collection_prefix=prefix
        )
        assert sw1["remote_verified"] is True

        # 2. 模拟重发同一版本 v1 中途失败：原正在服务的集合必须毫发无损！
        def _boom(_staging: VectorStore) -> None:
            raise RuntimeError("模拟发布中途网络故障")

        with pytest.raises(RuntimeError, match="模拟发布中途网络故障"):
            publish_build_to_qdrant(
                bank_root=bank_root,
                qdrant_url=qdrant_url,
                build_id=build_v1,
                collection_prefix=prefix,
                _before_switch_hook=_boom,
            )

        with QuestionBankService(
            bank_root,
            embedder=embedder,
            catalog_path=catalog_path,
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=prefix,
        ) as svc:
            res = svc.search(SearchRequest(course="高等数学", query="求极限 sin(x)/x"))
            assert res.degraded is False
            assert res.mode == "hybrid"
            assert res.items and res.items[0].question_id == "q-p27-v1"

        # 3. 正常重发 v1：原子切换 Alias 到新物理集合并清理旧物理集合
        rep2 = publish_build_to_qdrant(
            bank_root=bank_root,
            qdrant_url=qdrant_url,
            build_id=build_v1,
            collection_prefix=prefix,
        )
        assert rep2["physical_collection"] != rep1["physical_collection"]
        assert rep2["replaced_collection"] == rep1["physical_collection"]

        # 4. 试图切换到尚未发布远端集合的 build_v2：必须拒绝且保留 current.json 指向 v1
        with pytest.raises(RuntimeError, match="已拒绝切换"):
            switch_current_build(
                bank_root, build_v2, qdrant_url=qdrant_url, collection_prefix=prefix
            )
        cur = read_current(BankPaths(bank_root))
        assert cur is not None and cur["build_id"] == build_v1
    finally:
        vs = VectorStore(None, col_v1, embedder.dim, url=qdrant_url)
        try:
            vs.open(require_collection=False)
            vs.delete_collection()
        except Exception:
            pass
        finally:
            vs.close()


# ---------------------------------------------------------------------------
# 二轮复核 1：material_generate 待确认动作走队列 + 跨会话共享去重回显 + 防跨用户
# ---------------------------------------------------------------------------


def test_review2_pending_action_material_generate_queue_dedupe_multi_conv_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg
    from psycopg import sql
    from app.conversations.pending_actions import PendingActionService

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_r2_pa_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    with psycopg.connect(case_dsn) as init_conn:
        initialize_pg_schema(init_conn)
        init_conn.commit()

    mat_root = tmp_path / "materials"
    att_root = tmp_path / "attachments"
    mat_root.mkdir()
    att_root.mkdir()

    app.dependency_overrides.clear()
    monkeypatch.setenv("HHU_DATABASE_URL", case_dsn)
    monkeypatch.setenv("HHU_MATERIAL_WORKER_MODE", "queue")
    monkeypatch.setenv("HHU_COOKIE_SECURE", "false")
    monkeypatch.setenv("HHU_EMAIL_AUTH_ENABLED", "false")
    monkeypatch.setattr("app.materials.storage.MATERIALS_ROOT", mat_root)
    monkeypatch.setattr("app.materials.service.MATERIALS_ROOT", mat_root)
    monkeypatch.setattr("app.images.ATTACHMENTS_ROOT", att_root)
    monkeypatch.setattr("app.materials.service.ATTACHMENTS_ROOT", att_root)

    try:
        with TestClient(app) as client:
            auth = app.state.auth_service
            _, code_a = auth.create_invite(label="r2_a")
            _, code_b = auth.create_invite(label="r2_b")
            headers = {"x-hhu-csrf": "1"}

            r_reg_a = client.post(
                "/api/auth/register",
                json={"invite_code": code_a, "username": "r2_owner_a", "password": "Password123!"},
                headers=headers,
            )
            assert r_reg_a.status_code == 201
            reg_a_body = r_reg_a.json()
            user_a_id = reg_a_body["id"] if "id" in reg_a_body else reg_a_body["user"]["id"]

            conv_a = client.post("/api/conversations", json={}, headers=headers).json()["id"]
            conv_b = client.post("/api/conversations", json={}, headers=headers).json()["id"]

            def _make_rich_pdf_bytes() -> bytes:
                doc = fitz.open()
                for pno in (1, 2):
                    page = doc.new_page()
                    page.insert_text(
                        (72, 72),
                        f"Page {pno}: Higher Mathematics Chapter {pno} - Limit, Continuity and Derivatives.\n"
                        "Theorem 1 (Squeeze Theorem): If g(x) <= f(x) <= h(x) and lim g(x) = lim h(x) = L, then lim f(x) = L.\n"
                        "Important formula: lim_{x->0} sin(x)/x = 1, lim_{x->inf} (1 + 1/x)^x = e.\n"
                        "Common exam points: removable discontinuity, jump discontinuity, infinite discontinuity, L'Hopital rule.\n"
                        "Practice exercises and detailed proofs for Hohai University final examination preparation.\n",
                        fontsize=11,
                    )
                out = doc.tobytes()
                doc.close()
                return out

            up_r = client.post(
                f"/api/conversations/{conv_a}/materials/upload",
                files={"file": ("calc_r2.pdf", _make_rich_pdf_bytes(), "application/pdf")},
                headers=headers,
            )
            assert up_r.status_code == 201
            mat_obj = up_r.json()["item"]["material"]
            mid = mat_obj["id"]
            mat_ver = f"{mid}:{mat_obj['page_count']}:{mat_obj['file_sha256']}"

            # 在会话 A 创建自然语言 material_generate 待确认卡
            store = app.state.conversation_store.effective_store
            assert store is not None
            pa_svc = PendingActionService(store)
            action = pa_svc.create(
                owner_id=user_a_id,
                conversation_id=conv_a,
                turn_request_id="req-r2-nl-1",
                action_type="material_generate",
                title="确认生成讲义复习成果",
                consequence="将为所选页码生成章节笔记与图谱",
                target_ref=mid,
                target_version=mat_ver,
                defaults={
                    "material_id": mid,
                    "start_page": 1,
                    "end_page": 2,
                    "outputs": ["notes", "graph"],
                    "coverage_mode": "full",
                },
                editable_fields=["start_page", "end_page", "outputs", "coverage_mode"],
                extra_payload={"page_count": 2},
            )

            # 1. 确认待确认卡：必须立刻异步入队返回 job_id，不阻塞调用模型，不把 job_id 当 artifact_id
            r_confirm = client.post(
                f"/api/conversations/{conv_a}/pending-actions/{action.id}/confirm",
                json={"idempotency_key": "idem-r2-1", "overrides": {}},
                headers=headers,
            )
            assert r_confirm.status_code == 200
            confirm_res = r_confirm.json()["action"]["result"]
            assert confirm_res["queued"] is True
            assert confirm_res["job_id"]
            assert confirm_res["job_status"] == "queued"
            assert confirm_res["artifact_id"] is None
            job_id = confirm_res["job_id"]

            # 2. 同用户在会话 B 直接触发同范围生成：复用同一 job_id，且两会话进度均可见该 job
            r_conv_b_gen = client.post(
                f"/api/conversations/{conv_b}/materials/{mid}/generate",
                json={"start_page": 1, "end_page": 2, "outputs": ["notes", "graph"]},
                headers=headers,
            )
            assert r_conv_b_gen.status_code == 200
            assert r_conv_b_gen.json()["artifact"]["job_id"] == job_id
            assert r_conv_b_gen.json()["artifact"]["reused"] is True

            prog_a = client.get(f"/api/conversations/{conv_a}/materials/progress").json()["items"]
            prog_b = client.get(f"/api/conversations/{conv_b}/materials/progress").json()["items"]
            assert any(it["job_id"] == job_id for it in prog_a)
            assert any(it["job_id"] == job_id for it in prog_b)

            # 3. 独立 worker 消费任务：仅生成 1 次，完成后会话 A 和会话 B 均自动回写成果卡片
            fake_gen = _FakeExamPassGenerator()
            worker = MaterialWorker(
                store,
                service_factory=lambda owner_id: MaterialService(
                    MaterialRepository(store, owner_id=owner_id),
                    config=MaterialConfigState(),
                    materials_root=mat_root,
                    attachments_root=att_root,
                    exampass_generator_factory=lambda settings=None: fake_gen,
                ),
                worker_id="w-r2-pa",
            )
            processed = asyncio.run(worker.run_once())
            assert processed is not None and processed.id == job_id
            assert fake_gen.notes_calls == 1

            detail_a = client.get(f"/api/conversations/{conv_a}").json()
            detail_b = client.get(f"/api/conversations/{conv_b}").json()
            assert len(detail_a.get("turns") or []) >= 1
            assert len(detail_b.get("turns") or []) >= 1

            # 4. 跨用户隔离：注册用户 B，确认不能查看到用户 A 的队列任务或会话
            with TestClient(app) as client_b:
                r_reg_b = client_b.post(
                    "/api/auth/register",
                    json={"invite_code": code_b, "username": "r2_other_b", "password": "Password123!"},
                    headers=headers,
                )
                assert r_reg_b.status_code == 201
                assert client_b.get(f"/api/materials/jobs/{job_id}").status_code == 404
                assert client_b.get(f"/api/conversations/{conv_a}").status_code == 404
    finally:
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


# ---------------------------------------------------------------------------
# 二轮复核 2：正向迁移 migrate_sqlite_to_pg 完整保全 material_jobs 与 PG→SQLite→PG 往返
# ---------------------------------------------------------------------------


def test_review2_pg_sqlite_pg_roundtrip_with_material_jobs_and_active_guard(
    tmp_path: Path,
) -> None:
    import psycopg
    from psycopg import sql
    from app.auth.repository import AuthRepository
    from tools import r010_pg_migrate as migrate_tool

    admin_dsn = _require_pg_dsn()
    db_src = f"r010_r2_pg1_{uuid.uuid4().hex[:8]}"
    db_dst_active = f"r010_r2_pg2_{uuid.uuid4().hex[:8]}"
    db_dst_clean = f"r010_r2_pg3_{uuid.uuid4().hex[:8]}"
    for name in (db_src, db_dst_active, db_dst_clean):
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))

    dsn_src = _replace_dsn_dbname(admin_dsn, db_src)
    dsn_dst_active = _replace_dsn_dbname(admin_dsn, db_dst_active)
    dsn_dst_clean = _replace_dsn_dbname(admin_dsn, db_dst_clean)

    try:
        with psycopg.connect(dsn_src) as conn:
            initialize_pg_schema(conn)
            conn.commit()
        backend_src = DatabaseBackend(dsn=dsn_src, min_size=1, max_size=4, timeout=5.0)
        backend_src.open()
        try:
            store_src = StoreHandle.for_postgres(backend_src)
            queue_src = MaterialJobQueue(store_src)
            queue_src.ensure_schema()

            auth = AuthRepository(store_src)
            _, code = auth.create_invite(label="r2_mig")
            user = auth.register_with_invite(
                invite_code=code, username="r2_mig_u", password_hash="h"
            )
            mat_repo = MaterialRepository(store_src, owner_id=user.id)
            mat = mat_repo.create_material(
                material_id=str(uuid.uuid4()),
                display_name="roundtrip.pdf",
                stored_name="roundtrip.pdf",
                file_sha256="b" * 64,
                size_bytes=512,
                page_count=2,
                max_per_user=10,
            )

            # 写入 1 条已完成任务 + 1 条活跃 queued 任务
            done_job, _ = queue_src.enqueue_or_reuse(
                owner_id=user.id,
                material_id=mat.id,
                job_type="artifact_generate",
                dedupe_key="r2-done-key",
                payload={"start_page": 1, "end_page": 1, "outputs": ["notes"]},
            )
            claimed = queue_src.claim_next(worker_id="w-mig", lease_ttl_seconds=30.0)
            assert claimed is not None and claimed.id == done_job.id
            assert queue_src.complete_job(
                job_id=done_job.id,
                lease_token=claimed.lease_token or "",
                result={"ok": True},
                artifact_id=None,
            )

            active_job, _ = queue_src.enqueue_or_reuse(
                owner_id=user.id,
                material_id=mat.id,
                job_type="pdf_ocr",
                dedupe_key="r2-active-key",
                payload={"pages": [2]},
            )
        finally:
            backend_src.close()

        # 1. PG -> SQLite（含活跃任务，显式 allow_active_jobs=True 导出）
        sqlite_with_active = tmp_path / "with_active.sqlite3"
        migrate_tool.export_pg_to_sqlite(
            pg_dsn=dsn_src, sqlite_out=sqlite_with_active, allow_active_jobs=True
        )

        # 2. SQLite -> PG：默认拒绝活跃 queued/running 任务且目标 PG 保持零残留
        with pytest.raises(migrate_tool.MigrationError, match="未收尾的资料队列任务"):
            migrate_tool.migrate_sqlite_to_pg(
                sqlite_path=sqlite_with_active,
                pg_dsn=dsn_dst_active,
                work_dir=tmp_path / "work-reject",
            )
        with psycopg.connect(dsn_dst_active) as check_empty:
            cnt = check_empty.execute(
                "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public'"
            ).fetchone()[0]
            assert cnt == 0

        # 3. 显式 allow_active_jobs=True 正向迁入 PG：完整保全 2 条 material_jobs 并返回租约接管说明
        res_active = migrate_tool.migrate_sqlite_to_pg(
            sqlite_path=sqlite_with_active,
            pg_dsn=dsn_dst_active,
            work_dir=tmp_path / "work-allow",
            allow_active_jobs=True,
        )
        assert res_active["material_jobs_migrated"] is True
        assert res_active["material_jobs_rows"] == 2
        assert res_active["active_material_jobs"] == 1
        assert "lease_expires_at" in res_active["active_jobs_takeover_note"]
        assert res_active["verification"]["ok"] is True

        ver_active = migrate_tool.verify_sqlite_and_pg(
            sqlite_path=sqlite_with_active, pg_dsn=dsn_dst_active
        )
        assert ver_active["ok"] is True

        # 4. 取消活跃任务后验证完整 PG -> SQLite -> PG 默认无参数往返（0 丢数据）
        backend_src2 = DatabaseBackend(dsn=dsn_src, min_size=1, max_size=2, timeout=5.0)
        backend_src2.open()
        try:
            q2 = MaterialJobQueue(StoreHandle.for_postgres(backend_src2))
            q2.request_cancel(user.id, active_job.id)
        finally:
            backend_src2.close()

        sqlite_clean = tmp_path / "clean_roundtrip.sqlite3"
        migrate_tool.export_pg_to_sqlite(pg_dsn=dsn_src, sqlite_out=sqlite_clean)
        res_clean = migrate_tool.migrate_sqlite_to_pg(
            sqlite_path=sqlite_clean,
            pg_dsn=dsn_dst_clean,
            work_dir=tmp_path / "work-clean",
        )
        assert res_clean["material_jobs_migrated"] is True
        assert res_clean["material_jobs_rows"] == 2
        assert res_clean["active_material_jobs"] == 0
        assert res_clean["verification"]["ok"] is True
        ver_clean = migrate_tool.verify_sqlite_and_pg(
            sqlite_path=sqlite_clean, pg_dsn=dsn_dst_clean
        )
        assert ver_clean["ok"] is True
    finally:
        for name in (db_src, db_dst_active, db_dst_clean):
            with psycopg.connect(admin_dsn, autocommit=True) as ac:
                ac.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                    (name,),
                )
                ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(name)))


# ---------------------------------------------------------------------------
# 三轮复核 1：真 PG 取消/领取并发交错原子性 & 跨 owner / 终态 / 重复取消语义
# ---------------------------------------------------------------------------


def test_review3_pg_cancel_claim_race_atomic_and_owner_terminal_semantics() -> None:
    import threading
    import psycopg
    from psycopg import sql
    from app.auth.repository import AuthRepository
    from app.materials.errors import MaterialNotFoundError

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_r3_cancel_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)

    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=6, timeout=10.0)
    try:
        with psycopg.connect(case_dsn) as init_conn:
            initialize_pg_schema(init_conn)
            init_conn.commit()
        backend.open()
        store = StoreHandle.for_postgres(backend)
        queue = MaterialJobQueue(store)
        queue.ensure_schema()

        auth = AuthRepository(store)
        _, c1 = auth.create_invite(label="r3_a")
        _, c2 = auth.create_invite(label="r3_b")
        user_a = auth.register_with_invite(invite_code=c1, username="r3_owner_a", password_hash="h")
        user_b = auth.register_with_invite(invite_code=c2, username="r3_owner_b", password_hash="h")

        mat_repo = MaterialRepository(store, owner_id=user_a.id)
        mat = mat_repo.create_material(
            material_id=str(uuid.uuid4()),
            display_name="race.pdf",
            stored_name="race.pdf",
            file_sha256="c" * 64,
            size_bytes=512,
            page_count=2,
            max_per_user=10,
        )

        # 场景 A：复现导师窗口 — cancel 线程在读到 queued 后暂停，claim_next 尝试抢占；
        # PG 行锁 (FOR UPDATE) 序列化两者：
        # 1) cancel 先持行锁时，claim_next (FOR UPDATE SKIP LOCKED) 跳过并返回 None，任务直接 cancelled；
        job_a, _ = queue.enqueue_or_reuse(
            owner_id=user_a.id,
            material_id=mat.id,
            job_type="artifact_generate",
            dedupe_key="r3-race-a",
            payload={"start_page": 1, "end_page": 2, "outputs": ["notes"]},
        )

        locked_evt = threading.Event()
        release_evt = threading.Event()
        orig_write = queue._write

        from contextlib import contextmanager

        @contextmanager
        def _paused_write():
            with orig_write() as conn:
                orig_execute = conn.execute
                first_select_seen = {"done": False}

                def _wrapped_execute(query: str, params: Any = ()):
                    res = orig_execute(query, params)
                    if not first_select_seen["done"] and "SELECT * FROM material_jobs" in query:
                        first_select_seen["done"] = True
                        locked_evt.set()
                        release_evt.wait(timeout=5.0)
                    return res

                conn.execute = _wrapped_execute  # type: ignore[method-assign]
                yield conn

        cancel_result: dict[str, Any] = {}

        def _run_cancel() -> None:
            q_cancel = MaterialJobQueue(store)
            q_cancel._write = _paused_write  # type: ignore[method-assign]
            cancel_result["job"] = q_cancel.request_cancel(user_a.id, job_a.id)

        t_cancel = threading.Thread(target=_run_cancel)
        t_cancel.start()
        assert locked_evt.wait(timeout=5.0)
        # 在 cancel 持锁停顿期间，worker 尝试 claim_next：必须无法抢走该行
        claimed_during_cancel = queue.claim_next(worker_id="w-race-a", lease_ttl_seconds=30.0)
        release_evt.set()
        t_cancel.join(timeout=5.0)

        assert claimed_during_cancel is None
        assert cancel_result["job"].status == "cancelled"
        assert cancel_result["job"].cancel_requested_at is not None

        # 场景 B：多轮高频并发交错（cancel 与 claim_next 同刻竞争 queued 任务），
        # 绝不允许出现 {worker_claimed: True, api_returned: running, cancel_registered: False}！
        for idx in range(10):
            j, _ = queue.enqueue_or_reuse(
                owner_id=user_a.id,
                material_id=mat.id,
                job_type="pdf_ocr",
                dedupe_key=f"r3-race-b-{idx}",
                payload={"pages": [1]},
            )
            barrier = threading.Barrier(2)
            out: dict[str, Any] = {}

            def _do_claim() -> None:
                barrier.wait()
                out["claimed"] = queue.claim_next(worker_id=f"w-{idx}", lease_ttl_seconds=30.0)

            def _do_cancel() -> None:
                barrier.wait()
                out["cancelled"] = queue.request_cancel(user_a.id, j.id)

            tc = threading.Thread(target=_do_claim)
            tk = threading.Thread(target=_do_cancel)
            tc.start()
            tk.start()
            tc.join(timeout=5.0)
            tk.join(timeout=5.0)

            api_job = out["cancelled"]
            if out["claimed"] is not None:
                # worker 抢先领取：取消必须已原子登记 cancel_requested_at！
                assert api_job.status == "running"
                assert api_job.cancel_requested_at is not None
                # 清理本轮 running 任务，避免干扰下一轮 claim_next
                assert queue.mark_cancelled(job_id=j.id, lease_token=out["claimed"].lease_token or "")
            else:
                assert api_job.status == "cancelled"
                assert api_job.cancel_requested_at is not None

        # 场景 C：跨 owner 拒绝、重复取消幂等保留原时间戳、终态 completed 不被覆盖
        job_c, _ = queue.enqueue_or_reuse(
            owner_id=user_a.id,
            material_id=mat.id,
            job_type="pdf_ocr",
            dedupe_key="r3-terminal",
            payload={"pages": [2]},
        )
        with pytest.raises(MaterialNotFoundError):
            queue.request_cancel(user_b.id, job_c.id)

        claimed_c = queue.claim_next(worker_id="w-term", lease_ttl_seconds=30.0)
        assert claimed_c is not None and claimed_c.id == job_c.id
        first_cancel = queue.request_cancel(user_a.id, job_c.id)
        second_cancel = queue.request_cancel(user_a.id, job_c.id)
        assert first_cancel.cancel_requested_at is not None
        assert second_cancel.cancel_requested_at == first_cancel.cancel_requested_at
        assert queue.mark_cancelled(job_id=job_c.id, lease_token=claimed_c.lease_token or "")

        job_done, _ = queue.enqueue_or_reuse(
            owner_id=user_a.id,
            material_id=mat.id,
            job_type="pdf_ocr",
            dedupe_key="r3-done",
            payload={"pages": [1]},
        )
        claimed_done = queue.claim_next(worker_id="w-done", lease_ttl_seconds=30.0)
        assert claimed_done is not None and claimed_done.id == job_done.id
        assert queue.complete_job(
            job_id=job_done.id,
            lease_token=claimed_done.lease_token or "",
            result={"ok": True},
        )
        after_cancel_done = queue.request_cancel(user_a.id, job_done.id)
        assert after_cancel_done.status == "completed"
        assert after_cancel_done.cancel_requested_at is None
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))


# ---------------------------------------------------------------------------
# 三轮复核 2：Worker 会话成果与队列完成同事务原子发布（取消/失租绝不提前展示）
# ---------------------------------------------------------------------------


def test_review3_worker_publishes_conversation_turn_atomically_only_after_queue_accepts(
    tmp_path: Path,
) -> None:
    import psycopg
    from psycopg import sql
    from app.auth.repository import AuthRepository

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_r3_pub_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)

    mat_root = tmp_path / "materials"
    att_root = tmp_path / "attachments"
    mat_root.mkdir()
    att_root.mkdir()

    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=6, timeout=10.0)
    try:
        with psycopg.connect(case_dsn) as init_conn:
            initialize_pg_schema(init_conn)
            init_conn.commit()
        backend.open()
        store = StoreHandle.for_postgres(backend)
        queue = MaterialJobQueue(store)
        queue.ensure_schema()

        auth = AuthRepository(store)
        _, code = auth.create_invite(label="r3_pub")
        user = auth.register_with_invite(invite_code=code, username="r3_pub_u", password_hash="h")

        conv_repo = ConversationRepository(store, owner_id=user.id)
        conv_cancel = conv_repo.create_conversation()
        conv_ok_1 = conv_repo.create_conversation()
        conv_ok_2 = conv_repo.create_conversation()

        mat_svc = MaterialService(
            MaterialRepository(store, owner_id=user.id),
            config=MaterialConfigState(),
            materials_root=mat_root,
            attachments_root=att_root,
            exampass_generator_factory=lambda settings=None: _FakeExamPassGenerator(),
        )
        doc_rich = fitz.open()
        for pno in (1, 2):
            pg = doc_rich.new_page()
            pg.insert_text(
                (72, 72),
                f"Page {pno}: Higher Mathematics Chapter {pno} - Limit, Continuity and Derivatives.\n"
                "Theorem 1 (Squeeze Theorem): If g(x) <= f(x) <= h(x) and lim g(x) = lim h(x) = L, then lim f(x) = L.\n"
                "Important formula: lim_{x->0} sin(x)/x = 1, lim_{x->inf} (1 + 1/x)^x = e.\n"
                "Common exam points: removable discontinuity, jump discontinuity, infinite discontinuity, L'Hopital rule.\n"
                "Practice exercises and detailed proofs for Hohai University final examination preparation.\n",
                fontsize=11,
            )
        rich_pdf = doc_rich.tobytes()
        doc_rich.close()
        uploaded = asyncio.run(
            mat_svc.upload_pdf(filename="pub_test.pdf", data=rich_pdf)
        )

        # 1. 取消场景：生成进行中收到 request_cancel，complete_job 拒绝完成 -> 会话绝不能出现成果轮次！
        j_cancel, _ = queue.enqueue_or_reuse(
            owner_id=user.id,
            material_id=uploaded.id,
            job_type="artifact_generate",
            dedupe_key="r3-pub-cancel",
            payload={
                "start_page": 1,
                "end_page": 2,
                "outputs": ["notes"],
                "conversation_id": conv_cancel.id,
                "conversation_ids": [conv_cancel.id],
                "coverage_mode": "partial_confirmed",
            },
        )

        class _CancelDuringGenGenerator(_FakeExamPassGenerator):
            async def generate_notes(self, *args: Any, **kwargs: Any) -> str:
                # 模拟用户在生成快结束时点击取消（心跳尚未触发前就跑完生成进入 complete_job）
                queue.request_cancel(user.id, j_cancel.id)
                return await super().generate_notes(*args, **kwargs)

        w_cancel = MaterialWorker(
            store,
            service_factory=lambda oid: MaterialService(
                MaterialRepository(store, owner_id=oid),
                config=MaterialConfigState(),
                materials_root=mat_root,
                attachments_root=att_root,
                exampass_generator_factory=lambda settings=None: _CancelDuringGenGenerator(),
            ),
            worker_id="w-r3-cancel",
            heartbeat_interval_seconds=30.0,
        )
        res_cancel = asyncio.run(w_cancel.run_once())
        assert res_cancel is not None and res_cancel.status == "cancelled"
        def _turn_count(cid: str) -> int:
            with store.read_conn() as rconn:
                row = rconn.execute(
                    "SELECT COUNT(*) AS cnt FROM conversation_turns WHERE conversation_id = %s",
                    (cid,),
                ).fetchone()
                return int(row["cnt"])

        assert _turn_count(conv_cancel.id) == 0

        # 2. 正常完成 + 运行中途去重追加会话 2：
        #    complete_job 与两会话成果轮次在同一事务内原子提交，提交后立即可见零窗口！
        j_ok, _ = queue.enqueue_or_reuse(
            owner_id=user.id,
            material_id=uploaded.id,
            job_type="artifact_generate",
            dedupe_key="r3-pub-ok",
            payload={
                "start_page": 1,
                "end_page": 1,
                "outputs": ["notes", "graph"],
                "conversation_id": conv_ok_1.id,
                "conversation_ids": [conv_ok_1.id],
                "coverage_mode": "partial_confirmed",
            },
        )

        hook_called = {"ok": False}

        class _JoinConv2DuringGenGenerator(_FakeExamPassGenerator):
            async def generate_notes(self, *args: Any, **kwargs: Any) -> str:
                # 运行中途同用户在会话 2 触发同范围生成 -> 原子合并 conv_ok_2 进 payload
                reused_job, is_reused = queue.enqueue_or_reuse(
                    owner_id=user.id,
                    material_id=uploaded.id,
                    job_type="artifact_generate",
                    dedupe_key="r3-pub-ok",
                    payload={
                        "start_page": 1,
                        "end_page": 1,
                        "outputs": ["notes", "graph"],
                        "conversation_id": conv_ok_2.id,
                        "conversation_ids": [conv_ok_2.id],
                        "coverage_mode": "partial_confirmed",
                    },
                )
                assert is_reused is True and reused_job.id == j_ok.id
                hook_called["ok"] = True
                return await super().generate_notes(*args, **kwargs)

        w_ok = MaterialWorker(
            store,
            service_factory=lambda oid: MaterialService(
                MaterialRepository(store, owner_id=oid),
                config=MaterialConfigState(),
                materials_root=mat_root,
                attachments_root=att_root,
                exampass_generator_factory=lambda settings=None: _JoinConv2DuringGenGenerator(),
            ),
            worker_id="w-r3-ok",
            heartbeat_interval_seconds=30.0,
        )
        res_ok = asyncio.run(w_ok.run_once())
        assert hook_called["ok"] is True
        assert res_ok is not None and res_ok.status == "completed"
        assert _turn_count(conv_ok_1.id) == 1
        assert _turn_count(conv_ok_2.id) == 1

        # 3. 仅跳过已删除/无权限会话；若发生真实写回错误，必须回滚整个 complete_job 事务（绝不出现 job completed 但缺成果）
        j_missing_and_err, _ = queue.enqueue_or_reuse(
            owner_id=user.id,
            material_id=uploaded.id,
            job_type="artifact_generate",
            dedupe_key="r3-pub-err-rollback",
            payload={
                "start_page": 1,
                "end_page": 1,
                "outputs": ["notes"],
                "conversation_id": conv_ok_1.id,
                "conversation_ids": [conv_ok_1.id, "00000000-0000-4000-8000-000000000000"],
                "coverage_mode": "partial_confirmed",
            },
        )

        # 3a. 模拟写回真实异常 -> complete_job 事务回滚，job 最终落入 failed 而非 completed
        from app.conversations.service import ConversationService as _ConvSvc

        orig_record = _ConvSvc.record_material_artifact_turn

        def _boom_record(self_svc: Any, *args: Any, **kwargs: Any) -> str:
            raise RuntimeError("模拟会话写回数据库故障")

        _ConvSvc.record_material_artifact_turn = _boom_record  # type: ignore[method-assign]
        try:
            w_err = MaterialWorker(
                store,
                service_factory=lambda oid: MaterialService(
                    MaterialRepository(store, owner_id=oid),
                    config=MaterialConfigState(),
                    materials_root=mat_root,
                    attachments_root=att_root,
                    exampass_generator_factory=lambda settings=None: _FakeExamPassGenerator(),
                ),
                worker_id="w-r3-err",
                heartbeat_interval_seconds=30.0,
            )
            res_err = asyncio.run(w_err.run_once())
            assert res_err is not None and res_err.status == "failed"
            assert _turn_count(conv_ok_1.id) == 1  # 未新增
        finally:
            _ConvSvc.record_material_artifact_turn = orig_record  # type: ignore[method-assign]

        # 3b. 恢复正常写回：存在无效会话 ID 时仅跳过无效会话，合法会话与 job 完成同事务成功
        j_skip_deleted, _ = queue.enqueue_or_reuse(
            owner_id=user.id,
            material_id=uploaded.id,
            job_type="artifact_generate",
            dedupe_key="r3-pub-skip-deleted",
            payload={
                "start_page": 1,
                "end_page": 1,
                "outputs": ["notes"],
                "conversation_id": conv_ok_1.id,
                "conversation_ids": [conv_ok_1.id, "00000000-0000-4000-8000-000000000000"],
                "coverage_mode": "partial_confirmed",
            },
        )
        w_skip = MaterialWorker(
            store,
            service_factory=lambda oid: MaterialService(
                MaterialRepository(store, owner_id=oid),
                config=MaterialConfigState(),
                materials_root=mat_root,
                attachments_root=att_root,
                exampass_generator_factory=lambda settings=None: _FakeExamPassGenerator(),
            ),
            worker_id="w-r3-skip",
            heartbeat_interval_seconds=30.0,
        )
        res_skip = asyncio.run(w_skip.run_once())
        assert res_skip is not None and res_skip.status == "completed"
        assert _turn_count(conv_ok_1.id) == 2
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = %s AND pid <> pg_backend_pid()",
                (db_name,),
            )
            ac.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(db_name)))
