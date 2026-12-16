"""R010 C 阶段集成验收测试（真实 Qdrant v1.16 + 真实 PostgreSQL 16 + 真实 Redis 7）：

覆盖：
1. 独立 Qdrant 服务发布、版本集合核对、多进程并发读取、版本切换与回退；
2. Qdrant 暂时不可用时自动降级 BM25 关键词查题（保留正文和原卷出处），服务恢复后自动切回混合检索；
3. 版本不一致集合被校验拦截并安全降级；
4. 多进程节点归属恢复：节点 A 启动/退出仅回收节点 A 自己的租约与轮次，绝不误伤节点 B 的在途任务；
5. ``GET /api/ready`` 就绪检查覆盖全就绪、Redis 故障降级与 PG 不可达 503。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any
from urllib.parse import urlparse, urlunparse
import uuid

from fastapi.testclient import TestClient
import pytest

from app.config import sanitize_database_url
from app.conversations.repository import ConversationRepository
from app.db.backend import DatabaseBackend
from app.db.pg_schema import initialize_pg_schema
from app.db.runtime import StoreHandle
from app.main import app
from app.question_bank.bm25 import Bm25Document, Bm25Index
from app.question_bank.config import SCHEMA_VERSION
from app.question_bank.models import SearchRequest
from app.question_bank.paths import BankPaths, atomic_write_json
from tools.question_bank import db as QDB
from app.question_bank.service import QuestionBankService
from app.question_bank.textbuild import build_retrieval_text, make_fragments
from app.question_bank.tokenization import tokenize
from app.question_bank.vector_store import VectorStore, collection_name_for_build
from app.quota.lease import make_node_lease_token
from tools.r010_qdrant_publish import publish_build_to_qdrant, switch_current_build


def _require_qdrant_url() -> str:
    url = os.environ.get("HHU_TEST_QDRANT_URL", "").strip()
    if not url:
        pytest.skip("未设置 HHU_TEST_QDRANT_URL，跳过真实 Qdrant 集成测试")
    parsed = urlparse(url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(f"仅允许 loopback Qdrant：{url}")
    return url.rstrip("/")


def _require_pg_dsn() -> str:
    dsn = os.environ.get("HHU_TEST_PG_URL", "").strip()
    if not dsn:
        pytest.skip("未设置 HHU_TEST_PG_URL，跳过真实 PostgreSQL 集成测试")
    parsed = urlparse(dsn)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        pytest.fail(f"仅允许 loopback PG：{sanitize_database_url(dsn)}")
    return dsn


def _replace_dsn_dbname(dsn: str, new_db: str) -> str:
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{new_db}"))


class _DeterministicEmbedder:
    """离线确定性 8 维向量器，零网络下载，保持与 build.json 模型指纹一致。"""

    def __init__(self, dim: int = 8) -> None:
        self.dim = dim
        self._fp = {
            "id": "stub-bge-test",
            "dim": dim,
            "sha256": "stub-model-sha256-r010c",
        }

    def fingerprint(self) -> dict[str, Any]:
        return dict(self._fp)

    def token_count_exact(self, text: str) -> int:
        return max(1, len(text) // 2)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        vec = [0.05] * self.dim
        if "极限" in text or "sin" in text:
            vec[0] = 1.0
        elif "导数" in text or "微积分" in text:
            vec[1] = 1.0
        elif "矩阵" in text or "特征值" in text:
            vec[2] = 1.0
        else:
            vec[3] = 1.0
        norm = sum(v * v for v in vec) ** 0.5
        return [v / norm for v in vec]


def _create_mini_bank_build(
    bank_root: Path,
    *,
    build_id: str,
    index_version: str,
    questions: list[dict[str, Any]],
    embedder: _DeterministicEmbedder,
) -> Path:
    """使用官方 QuestionRepository 契约创建一个含 SQLite 事实库 + BM25 + 本地 Qdrant 的题库 build。"""

    paths = BankPaths(bank_root)
    build_dir = paths.build_dir(build_id)
    (build_dir / "bm25").mkdir(parents=True, exist_ok=True)
    (build_dir / "qdrant").mkdir(parents=True, exist_ok=True)
    paths.taxonomy_dir.mkdir(parents=True, exist_ok=True)
    paths.stopwords_file.parent.mkdir(parents=True, exist_ok=True)
    paths.stopwords_file.write_text("# stop\n的\n了\n", encoding="utf-8")
    (paths.taxonomy_dir / "knowledge-points-math.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "course": "高等数学",
                "knowledge_points": [
                    {
                        "slug": "limit",
                        "name": "极限计算",
                        "definition": "极限与等价无穷小",
                        "aliases": ["极限"],
                        "patterns": ["极限", "lim"],
                        "priority": 10,
                    },
                    {
                        "slug": "deriv",
                        "name": "导数应用",
                        "definition": "导数与极值",
                        "aliases": ["导数", "极值"],
                        "patterns": ["导数", "极值"],
                        "priority": 10,
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    paper_rec = {
        "paper_id": "paper-math-2025",
        "course": "高等数学",
        "title": "2025年高等数学期末真题",
        "academic_year": "2024-2025",
        "exam_type": "final",
        "pdf_rel_path": "高数试卷/2025期末.pdf",
        "pdf_sha256": "abc123" + "0" * 58,
        "physical_pages": 4,
    }

    conn = sqlite3.connect(build_dir / "questions.sqlite3")
    try:
        QDB.create_schema(conn)
        QDB.insert_paper(conn, paper_rec)
        conn.execute(
            "INSERT INTO knowledge_points(slug,name,definition,aliases_json,sort_order) VALUES(?,?,?,?,?)",
            ("limit", "极限计算", "极限与等价无穷小", "[]", 1),
        )
        conn.execute(
            "INSERT INTO knowledge_points(slug,name,definition,aliases_json,sort_order) VALUES(?,?,?,?,?)",
            ("deriv", "导数应用", "导数与极值", "[]", 2),
        )

        flat: list[dict[str, Any]] = []
        vec_frags: list[dict[str, Any]] = []
        vectors: list[list[float]] = []
        decisions: dict[str, Any] = {}
        if paths.reviews_file.is_file():
            old_rev = json.loads(paths.reviews_file.read_text(encoding="utf-8"))
            decisions.update(old_rev.get("decisions") or {})

        for idx, q in enumerate(questions, start=1):
            qid = q["question_id"]
            stem = q["stem_text"]
            kp_slug = q["kp_slug"]
            kp_name = q["kp_name"]
            rec = {
                "question_id": qid,
                "paper_id": "paper-math-2025",
                "course": "高等数学",
                "section": {"code": "一", "title": "一、计算题"},
                "number_label": str(idx),
                "question_type": "solve",
                "statement": stem,
                "pages": {"statement": [1], "answer": [3]},
                "answer": {"state": "original", "text": q["answer"]},
            }
            label_rows = [
                {"slug": kp_slug, "basis": "keyword", "rule_id": "test", "status": "verified"}
            ]
            QDB.insert_question(conn, rec, labels=label_rows, asset_map={})
            text = build_retrieval_text(rec, [kp_name])
            frags = make_fragments(text, lambda s: len(s.split()))
            frag_dicts = [
                {
                    "fragment_id": f"{qid}#{f.fragment_id}",
                    "ordinal": f.ordinal,
                    "text": f.text,
                    "token_count": f.token_count,
                }
                for f in frags
            ]
            QDB.insert_fragments(conn, qid, text, frag_dicts)
            for item in frag_dicts:
                flat.append(
                    {"fragment_id": item["fragment_id"], "question_id": qid, "text": item["text"]}
                )
                vec_frags.append(
                    {
                        "fragment_id": item["fragment_id"],
                        "payload": {
                            "fragment_id": item["fragment_id"],
                            "question_id": qid,
                            "paper_id": "paper-math-2025",
                            "course": "高等数学",
                            "question_type": "solve",
                            "exam_type": "final",
                            "searchable": True,
                            "kp_slugs": [kp_slug],
                        },
                    }
                )
                vectors.append(embedder.embed_query(stem))
            decisions[qid] = {
                "action": "approve",
                "content_sha256": QDB.content_sha256(rec),
                "labels_verified": [kp_slug],
                "visual": "sampled",
            }
        conn.commit()
    finally:
        conn.close()

    bm25 = Bm25Index.build(
        [Bm25Document(it["fragment_id"], it["question_id"], tuple(tokenize(it["text"]))) for it in flat],
        k1=1.5,
        b=0.75,
    )
    bm25.save(build_dir / "bm25" / "index.json")

    local_vs = VectorStore(build_dir / "qdrant", "question_fragments", embedder.dim)
    local_vs.open(require_collection=False)
    try:
        local_vs.create()
        local_vs.upsert(vec_frags, vectors)
    finally:
        local_vs.close()

    atomic_write_json(
        build_dir / "build.json",
        {
            "schema_version": SCHEMA_VERSION,
            "build_id": build_id,
            "index_version": index_version,
            "source_version": "src-v1",
            "course": "高等数学",
            "courses": ["高等数学"],
            "kp_courses": {"limit": "高等数学", "deriv": "高等数学"},
            "collection": "question_fragments",
            "model": embedder.fingerprint(),
        },
    )
    atomic_write_json(paths.reviews_file, {"schema_version": 1, "decisions": decisions})
    return build_dir


# ---------------------------------------------------------------------------
# 一、Qdrant 服务化：发布校验、并发查题、版本切换/回退、故障降级与自动恢复
# ---------------------------------------------------------------------------


def test_remote_qdrant_publish_version_switch_degrade_and_auto_recover(
    tmp_path: Path,
) -> None:
    qdrant_url = _require_qdrant_url()
    prefix = f"hhu_r010c_{uuid.uuid4().hex[:8]}"
    bank_root = tmp_path / "qbank"
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True)
    (papers_root / "catalog.json").write_text(
        json.dumps(
            [
                {
                    "id": "paper-math-2025",
                    "title": "2025年高等数学期末真题",
                    "course": "高等数学",
                    "academic_year": "2024-2025",
                    "exam_type": "final",
                    "exam_date": "2025-01-12",
                    "file_path": "高数试卷/2025期末.pdf",
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    embedder = _DeterministicEmbedder(dim=8)
    build_v1 = "iv-0000000000000001"
    build_v2 = "iv-0000000000000002"
    _create_mini_bank_build(
        bank_root,
        build_id=build_v1,
        index_version=build_v1,
        questions=[
            {
                "question_id": "q-v1-limit",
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
                "question_id": "q-v2-deriv",
                "stem_text": "求函数导数 f(x) = x^3 + sin(x) 的极值",
                "kp_slug": "deriv",
                "kp_name": "导数应用",
                "answer": "f'(x)=3x^2+cos(x)",
            }
        ],
        embedder=embedder,
    )
    switch_current_build(bank_root, build_v1)

    col_v1 = collection_name_for_build(prefix, build_v1)
    col_v2 = collection_name_for_build(prefix, build_v2)
    try:
        # 1. 发布 v1 与 v2 到独立 Qdrant 服务，核对集合独立与全量校验通过
        rep_v1 = publish_build_to_qdrant(
            bank_root=bank_root,
            qdrant_url=qdrant_url,
            build_id=build_v1,
            collection_prefix=prefix,
        )
        rep_v2 = publish_build_to_qdrant(
            bank_root=bank_root,
            qdrant_url=qdrant_url,
            build_id=build_v2,
            collection_prefix=prefix,
        )
        assert rep_v1["verified"] is True and rep_v1["collection"] == col_v1
        assert rep_v2["verified"] is True and rep_v2["collection"] == col_v2

        # 2. 多客户端并发查询独立 Qdrant（打破本地目录单客户端锁限制！）
        svc_a = QuestionBankService(
            bank_root,
            embedder=embedder,
            catalog_path=papers_root / "catalog.json",
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=prefix,
            vector_recovery_interval_seconds=0.05,
        )
        svc_b = QuestionBankService(
            bank_root,
            embedder=embedder,
            catalog_path=papers_root / "catalog.json",
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=prefix,
            vector_recovery_interval_seconds=0.05,
        )
        try:
            def _do_search(svc: QuestionBankService) -> Any:
                return svc.search(SearchRequest(course="高等数学", query="求极限 sin(x)/x"))

            with ThreadPoolExecutor(max_workers=4) as pool:
                res_list = list(pool.map(_do_search, [svc_a, svc_b, svc_a, svc_b]))
            for r in res_list:
                assert r.degraded is False
                assert r.mode == "hybrid"
                assert r.items and r.items[0].question_id == "q-v1-limit"
                assert r.items[0].paper.paper_id == "paper-math-2025"

            # 3. 模拟 Qdrant 暂时不可用（删除 v1 集合）→ 自动降级关键词查题并保留出处！
            admin_vs = VectorStore(None, col_v1, embedder.dim, url=qdrant_url)
            admin_vs.open(require_collection=False)
            try:
                admin_vs.delete_collection()
            finally:
                admin_vs.close()

            degraded_res = svc_a.search(SearchRequest(course="高等数学", query="求极限"))
            assert degraded_res.degraded is True
            assert degraded_res.degradation is not None
            assert degraded_res.degradation.code == "vector_unavailable"
            assert degraded_res.mode == "keyword_only"
            assert degraded_res.items and degraded_res.items[0].question_id == "q-v1-limit"
            assert degraded_res.items[0].paper.paper_id == "paper-math-2025"
            assert svc_a.vector_health()["degraded_keyword_only"] is True

            # 4. Qdrant 恢复（重新发布 v1 集合）→ 冷却后自动无缝恢复混合检索！
            publish_build_to_qdrant(
                bank_root=bank_root,
                qdrant_url=qdrant_url,
                build_id=build_v1,
                collection_prefix=prefix,
            )
            time.sleep(0.08)
            recovered_res = svc_a.search(SearchRequest(course="高等数学", query="求极限 sin(x)/x"))
            assert recovered_res.degraded is False
            assert recovered_res.mode == "hybrid"
            assert recovered_res.items and recovered_res.items[0].question_id == "q-v1-limit"
            assert svc_a.vector_health()["vector_ready"] is True
        finally:
            svc_a.close()
            svc_b.close()

        # 5. 验证版本切换（v1 -> v2）与回退（v2 -> v1）
        switch_current_build(bank_root, build_v2)
        with QuestionBankService(
            bank_root,
            embedder=embedder,
            catalog_path=papers_root / "catalog.json",
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=prefix,
        ) as svc_v2:
            assert svc_v2.build_id == build_v2
            r_v2 = svc_v2.search(SearchRequest(course="高等数学", query="求函数导数"))
            assert r_v2.degraded is False
            assert r_v2.items and r_v2.items[0].question_id == "q-v2-deriv"

        # 6. 验证集合版本不一致时校验拒绝（不误用错版本向量）
        mismatch_vs = VectorStore(None, col_v2, embedder.dim, url=qdrant_url)
        mismatch_vs.open(require_collection=True)
        try:
            ok, reason = mismatch_vs.verify_collection_version(
                expected_build_id=build_v1,
                expected_dim=embedder.dim,
            )
            assert ok is False
            assert "版本不一致" in reason
        finally:
            mismatch_vs.close()

        switch_current_build(bank_root, build_v1)
        with QuestionBankService(
            bank_root,
            embedder=embedder,
            catalog_path=papers_root / "catalog.json",
            qdrant_url=qdrant_url,
            qdrant_collection_prefix=prefix,
        ) as svc_rb:
            assert svc_rb.build_id == build_v1
            r_rb = svc_rb.search(SearchRequest(course="高等数学", query="求极限"))
            assert r_rb.degraded is False
            assert r_rb.items and r_rb.items[0].question_id == "q-v1-limit"
    finally:
        for col in (col_v1, col_v2):
            vs = VectorStore(None, col, embedder.dim, url=qdrant_url)
            try:
                vs.open(require_collection=False)
                vs.delete_collection()
            except Exception:
                pass
            finally:
                vs.close()


# ---------------------------------------------------------------------------
# 二、多进程节点级启动/退出恢复隔离 & /api/ready 就绪检查
# ---------------------------------------------------------------------------


def test_pg_multiprocess_node_scoped_recovery_and_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import psycopg
    from psycopg import sql

    admin_dsn = _require_pg_dsn()
    db_name = f"r010_c_mp_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(admin_dsn, autocommit=True) as ac:
        ac.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(db_name)))
    case_dsn = _replace_dsn_dbname(admin_dsn, db_name)
    backend = DatabaseBackend(dsn=case_dsn, min_size=2, max_size=8, timeout=10.0)
    backend.open()
    try:
        with backend.transaction() as conn:
            initialize_pg_schema(conn)
        store = StoreHandle.for_postgres(backend)
        now = datetime.now(timezone.utc).isoformat()
        for uid, uname in (("u-na", "user_node_a"), ("u-nb", "user_node_b")):
            store.run_write_tx(
                lambda conn, _u=uid, _n=uname: conn.execute(
                    "INSERT INTO users (id, username, username_normalized, password_hash, created_at, account_tier) "
                    "VALUES (%s, %s, %s, 'fake', %s, 'invited')",
                    (_u, _n, _n, now),
                )
            )

        repo_a = ConversationRepository(store, owner_id="u-na")
        repo_b = ConversationRepository(store, owner_id="u-nb")
        conv_a = repo_a.create_conversation()
        conv_b = repo_b.create_conversation()

        req_a = str(uuid.uuid4())
        req_b = str(uuid.uuid4())
        tok_a = make_node_lease_token("api-node-a")
        tok_b = make_node_lease_token("api-node-b")
        repo_a.start_turn(conv_a.id, req_a, "A节点正在提问", lease_token=tok_a)
        repo_b.start_turn(conv_b.id, req_b, "B节点正在提问", lease_token=tok_b)

        # 模拟节点 A 重启：仅恢复 api-node-a 归属的占用与轮次，节点 B 毫发无损！
        stats = ConversationRepository.for_maintenance(store).recover_node_turns("api-node-a")
        assert stats["released_leases"] == 1
        assert stats["interrupted_turns"] == 1

        turn_a = repo_a.find_turn(conv_a.id, req_a)
        turn_b = repo_b.find_turn(conv_b.id, req_b)
        assert turn_a is not None and turn_a.status == "interrupted"
        assert repo_a.has_active_lease() is False
        assert turn_b is not None and turn_b.status == "running"
        assert repo_b.has_active_lease() is True

        # 验证 /api/ready：全正常 -> 200 ready；Redis 故障 -> 200 degraded；PG 不可达 -> 503 unavailable
        app.dependency_overrides.clear()
        monkeypatch.setenv("HHU_DATABASE_URL", case_dsn)
        monkeypatch.setenv("HHU_NODE_ID", "api-node-a")
        with TestClient(app) as client:
            r = client.get("/api/ready")
            assert r.status_code == 200
            body = r.json()
            assert body["node_id"] == "api-node-a"
            assert body["database"]["ready"] is True
            assert body["database"]["dialect"] == "postgres"
            # api-node-a 启动时仍未误杀 api-node-b 的在途任务！
            assert repo_b.has_active_lease() is True

        monkeypatch.setenv("HHU_REDIS_URL", "redis://127.0.0.1:1/0")
        monkeypatch.setenv("HHU_REDIS_SOCKET_TIMEOUT_SECONDS", "0.3")
        with TestClient(app) as client_deg:
            r_deg = client_deg.get("/api/ready")
            assert r_deg.status_code == 200
            assert r_deg.json()["status"] == "degraded"
            assert r_deg.json()["redis"]["ready"] is False

        monkeypatch.setenv("HHU_DATABASE_URL", "postgresql://postgres:bad@127.0.0.1:1/bad")
        monkeypatch.setenv("HHU_DB_POOL_TIMEOUT_SECONDS", "1")
        with TestClient(app) as client_down:
            assert client_down.get("/api/health").status_code == 200
            r_down = client_down.get("/api/ready")
            assert r_down.status_code == 503
            assert r_down.json()["status"] == "unavailable"
    finally:
        backend.close()
        with psycopg.connect(admin_dsn, autocommit=True) as ac:
            ac.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(db_name))
            )
