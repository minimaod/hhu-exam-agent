"""R015：真题速通模式（doc_kind 判别与版本隔离）+ 馆藏试卷一键导入原子事务与权限测试。"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import fitz
import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.materials.exampass_llm import EXAMPASS_RULE_VERSION
from app.materials.models import (
    base_rule_version_for_doc_kind,
    detect_material_doc_kind,
    doc_kind_from_rule_version,
)

TEST_CSRF_HEADERS = {"X-HHU-CSRF": "1"}


def _make_pdf_bytes(pages_text: list[str]) -> bytes:
    doc = fitz.open()
    for text in pages_text:
        page = doc.new_page()
        if text.strip():
            page.insert_text((72, 72), text, fontsize=11)
    data = doc.tobytes()
    doc.close()
    return data


def _setup_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "r015.sqlite3"
    mat_root = tmp_path / "materials"
    mat_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HHU_STUDY_DB_PATH", str(db_path))
    monkeypatch.setenv("HHU_MATERIALS_ROOT", str(mat_root))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://mock.deepseek.local")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-chat")
    client, users = make_auth_client(tmp_path, monkeypatch, db_path=db_path)
    return client, users, mat_root


def test_detect_doc_kind_and_rule_version_isolation():
    assert detect_material_doc_kind("2025-2026-I《概率统计统考试A》试卷A卷.pdf") == "exam_paper"
    assert detect_material_doc_kind("大学物理期中真题.pdf") == "exam_paper"
    assert detect_material_doc_kind("高等数学第三章讲义.pdf") == "lecture"
    assert (
        detect_material_doc_kind(
            "扫描件01.pdf",
            ["河海大学期末考试试卷 本试卷共 4 页 满分 100 分 一、选择题（每题 3 分）"],
        )
        == "exam_paper"
    )
    assert base_rule_version_for_doc_kind("lecture", EXAMPASS_RULE_VERSION) == EXAMPASS_RULE_VERSION
    assert base_rule_version_for_doc_kind("exam_paper", EXAMPASS_RULE_VERSION) == f"{EXAMPASS_RULE_VERSION}:exam"
    assert doc_kind_from_rule_version(f"{EXAMPASS_RULE_VERSION}:exam:input:abc") == "exam_paper"
    assert doc_kind_from_rule_version(f"{EXAMPASS_RULE_VERSION}:input:abc") == "lecture"
    assert doc_kind_from_rule_version("exampass-v4:input:abc") == "lecture"


def test_catalog_import_atomic_idempotent_and_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    c_alice, c_bob, _ = _make_two_clients(tmp_path, monkeypatch)
    fake_pdf = tmp_path / "catalog_prob_2025.pdf"
    fake_pdf.write_bytes(
        _make_pdf_bytes(
            [
                "Probability Theory Final Exam Paper Page 1: Discrete random variable expectation and variance calculation.",
                "Probability Theory Final Exam Paper Page 2: Normal distribution and central limit theorem applications.",
            ]
        )
    )
    paper_item = SimpleNamespace(
        id="prob-2025-final-a",
        title="2025-2026 概率论与数理统计期末试卷A",
        course="概率论与数理统计",
    )
    download_target = SimpleNamespace(path=fake_pdf, filename="prob.pdf")

    class _FakePaperSvc:
        def get_paper(self, pid: str):
            return paper_item if pid == paper_item.id else None

        def get_download(self, pid: str):
            if pid != paper_item.id:
                from app.papers.errors import PaperUnavailableError
                raise PaperUnavailableError("未找到试卷")
            return download_target

    monkeypatch.setattr("app.api.conversations.get_paper_service", lambda: _FakePaperSvc())

    # 1. 未登录返回 401
    anon = TestClient(app)
    r_unauth = anon.post(
        "/api/conversations/00000000-0000-4000-8000-000000000001/materials/from-catalog",
        json={"paper_id": paper_item.id},
        headers=TEST_CSRF_HEADERS,
    )
    assert r_unauth.status_code == 401

    # 2. Alice 建会话并导入馆藏卷
    conv = c_alice.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()
    cid = conv["id"]

    # 不存在的 paper_id 返回 404
    r_404 = c_alice.post(
        f"/api/conversations/{cid}/materials/from-catalog",
        json={"paper_id": "non-existent-paper"},
        headers=TEST_CSRF_HEADERS,
    )
    assert r_404.status_code == 404

    # Bob 不能向 Alice 的会话导入（404）
    r_bob = c_bob.post(
        f"/api/conversations/{cid}/materials/from-catalog",
        json={"paper_id": paper_item.id},
        headers=TEST_CSRF_HEADERS,
    )
    assert r_bob.status_code == 404

    # 正常导入
    r_ok = c_alice.post(
        f"/api/conversations/{cid}/materials/from-catalog",
        json={"paper_id": paper_item.id},
        headers=TEST_CSRF_HEADERS,
    )
    assert r_ok.status_code == 201, r_ok.text
    body = r_ok.json()
    assert body["doc_kind"] == "exam_paper"
    assert body["paper_id"] == paper_item.id
    assert body["already_attached"] is False
    assert body["reused_material"] is False
    mid = body["item"]["material"]["id"]

    # 幂等重复导入同一会话
    r_again = c_alice.post(
        f"/api/conversations/{cid}/materials/from-catalog",
        json={"paper_id": paper_item.id},
        headers=TEST_CSRF_HEADERS,
    )
    assert r_again.status_code == 201, r_again.text
    body2 = r_again.json()
    assert body2["already_attached"] is True
    assert body2["reused_material"] is True
    assert body2["item"]["material"]["id"] == mid

    # 删除 Alice 的私有副本，绝不影响公共原卷
    r_del = c_alice.delete(f"/api/materials/pdfs/{mid}", headers=TEST_CSRF_HEADERS)
    assert r_del.status_code == 200
    assert fake_pdf.exists()


def test_exam_paper_and_lecture_artifacts_are_isolated_and_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://mock.deepseek.local")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-chat")
    c_alice, _, _ = _make_two_clients(tmp_path, monkeypatch)
    prev_http = getattr(app.state, "model_http_client", None)

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sys_prompt = body["messages"][0]["content"]
        if "考情分析专家" in sys_prompt or "课程知识架构师" in sys_prompt:
            is_exam = "考情分析专家" in sys_prompt
            payload = {
                "title": "概率论期末真题核心考点速通" if is_exam else "概率论复习",
                "doc_kind": "exam_paper" if is_exam else "lecture",
                "exam_profile": (
                    {
                        "summary": "整卷聚焦随机变量数字特征与正态分布。",
                        "question_types": ["选择题", "计算题"],
                        "strategy": "先保基础期望方差分，再攻综合密度函数。",
                    }
                    if is_exam
                    else None
                ),
                "chapters": [
                    {
                        "id": "ch1",
                        "label": "数字特征核心考点",
                        "summary": "考查期望与方差性质",
                        "kcs": [
                            {
                                "id": "kc1.1",
                                "label": "数学期望与方差计算",
                                "type": "procedure",
                                "importance": "key",
                                "tier": "foundation",
                                "deps": [],
                                "is_hub": True,
                                "source_refs": ["1"],
                                "question_refs": ["一(1)", "三、1"] if is_exam else [],
                            }
                        ],
                    }
                ],
            }
            content = json.dumps(payload, ensure_ascii=False)
        elif "审校" in body["messages"][-1]["content"]:
            content = json.dumps({"revisions": []})
        else:
            content = (
                '<h2>数字特征核心考点</h2>'
                '<h3 data-kc="kc1.1">数学期望与方差计算<span data-slides="1"></span></h3>'
                '<div class="tldr"><strong>速通拿分结论：</strong>熟练掌握线性性质。</div>'
            )
        return httpx.Response(
            200,
            json={
                "id": "mock",
                "object": "chat.completion",
                "created": 1700000000,
                "model": "deepseek-chat",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": content},
                    }
                ],
            },
        )

    try:
        app.state.model_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(_mock_handler)
        )
        conv = c_alice.post("/api/conversations", json={}, headers=TEST_CSRF_HEADERS).json()
        cid = conv["id"]
        pdf = _make_pdf_bytes(
            [
                "Probability Theory Final Exam Paper Page 1: Calculate expectation E(X) and variance D(X) of discrete random variables in detail. "
                "Given independent random variables X and Y with known probability mass functions, derive the joint distribution, marginal distribution, "
                "covariance Cov(X, Y), correlation coefficient, and normal distribution probability using standard tables and central limit theorem.",
            ]
        )
        up = c_alice.post(
            f"/api/conversations/{cid}/materials/upload",
            files={"file": ("概率论期末试卷A.pdf", pdf, "application/pdf")},
            headers=TEST_CSRF_HEADERS,
        )
        assert up.status_code == 201, up.text
        assert up.json()["doc_kind"] == "exam_paper"
        mid = up.json()["item"]["material"]["id"]

        # 生成 exam_paper 模式成果
        g_exam = c_alice.post(
            f"/api/conversations/{cid}/materials/{mid}/generate",
            json={"outputs": ["notes"], "start_page": 1, "end_page": 1, "doc_kind": "exam_paper"},
            headers=TEST_CSRF_HEADERS,
        )
        assert g_exam.status_code == 200, g_exam.text
        exam_art = g_exam.json()["artifact"]
        assert exam_art["doc_kind"] == "exam_paper"
        assert ":exam:" in exam_art["rule_version"]
        assert exam_art["kc_index"]["kc1.1"]["question_refs"] == ["一(1)", "三、1"]
        assert exam_art["kc_index"]["kc1.1"]["pages"] == [1]

        # 同页段切换到 lecture 模式：应新建独立产物，不串用 exam_paper 产物
        g_lec = c_alice.post(
            f"/api/conversations/{cid}/materials/{mid}/generate",
            json={"outputs": ["notes"], "start_page": 1, "end_page": 1, "doc_kind": "lecture"},
            headers=TEST_CSRF_HEADERS,
        )
        assert g_lec.status_code == 200, g_lec.text
        lec_art = g_lec.json()["artifact"]
        assert lec_art["doc_kind"] == "lecture"
        assert lec_art["id"] != exam_art["id"]

        # 成果列表两种模式均判定 matches_current_input=True（不会误判过期）
        mats = c_alice.get(f"/api/conversations/{cid}/materials").json()["items"]
        arts = mats[0]["artifacts"]
        by_id = {a["id"]: a for a in arts}
        assert by_id[exam_art["id"]]["matches_current_input"] is True
        assert by_id[exam_art["id"]]["doc_kind"] == "exam_paper"
        assert by_id[lec_art["id"]]["matches_current_input"] is True
        assert by_id[lec_art["id"]]["doc_kind"] == "lecture"
    finally:
        app.state.model_http_client = prev_http


def _make_two_clients(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from tests.test_f019_phase3_session_materials import _setup_clients

    alice, bob, _, _ = _setup_clients(tmp_path, monkeypatch)
    return alice, bob, tmp_path
