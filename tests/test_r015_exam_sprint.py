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
from app.materials.exampass_adapter import (
    merge_notes_kc_revisions,
    sanitize_notes_html,
    validate_exam_origin_and_pages,
)
from app.materials.exampass_llm import (
    EXAMPASS_EXAM_RULE_VERSION,
    EXAMPASS_RULE_VERSION,
    DeepSeekExamPassGenerator,
    _clamp_notes_slide_refs,
    _ensure_exam_origin_and_slides,
    _merge_exam_skeleton_batches,
    _select_notes_batch_pages,
    build_notes_batches,
)
from app.materials.models import (
    base_rule_version_for_doc_kind,
    detect_material_doc_kind,
    doc_kind_from_rule_version,
    extract_base_rule_version,
)
from app.materials.pdf_parser import ParsedPage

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
    assert detect_material_doc_kind("2024-2025学年第二学期《高等数学AⅡ》期末考试试题.pdf") == "exam_paper"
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
    assert base_rule_version_for_doc_kind("exam_paper", EXAMPASS_RULE_VERSION) == EXAMPASS_EXAM_RULE_VERSION
    assert EXAMPASS_EXAM_RULE_VERSION == "exampass-v6:exam"
    assert base_rule_version_for_doc_kind("exam_paper", "exampass-v5:exam") == "exampass-v5:exam"
    assert extract_base_rule_version("exampass-v5:exam:input:abc") == "exampass-v5:exam"
    assert extract_base_rule_version("exampass-v6:exam:input:abc") == "exampass-v6:exam"
    assert extract_base_rule_version("exampass-v5:input:abc") == "exampass-v5"
    assert doc_kind_from_rule_version(f"{EXAMPASS_RULE_VERSION}:exam:input:abc") == "exam_paper"
    assert doc_kind_from_rule_version(f"{EXAMPASS_EXAM_RULE_VERSION}:input:abc") == "exam_paper"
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
    c_alice, _, db_path = _make_two_clients(tmp_path, monkeypatch)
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

        # 生成 exam_paper 模式成果（应走新版 exampass-v6:exam）
        g_exam = c_alice.post(
            f"/api/conversations/{cid}/materials/{mid}/generate",
            json={"outputs": ["notes"], "start_page": 1, "end_page": 1, "doc_kind": "exam_paper"},
            headers=TEST_CSRF_HEADERS,
        )
        assert g_exam.status_code == 200, g_exam.text
        exam_art = g_exam.json()["artifact"]
        assert exam_art["doc_kind"] == "exam_paper"
        assert exam_art["rule_version"].startswith("exampass-v6:exam:input:")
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

    alice, bob, db_path, _ = _setup_clients(tmp_path, monkeypatch)
    return alice, bob, db_path


def test_sanitize_notes_html_preserves_angle_brackets_and_blocks_xss():
    raw = (
        '<div class="exam-origin">'
        '<div class="exam-origin-head"><strong>本卷原题示例</strong></div>'
        '<pre><code>#include &lt;stdio.h&gt;\n#include <stdio.h>\nint f(int a,int b){return a<b && b>0;}</code></pre>'
        '<p>判断条件 a<b && b>c，以及循环 for(i=0;i<n;i++) 均需保留。</p>'
        '<p>代码内比较 <code>a<b</code></p>'
        '</div>'
    )
    cleaned = sanitize_notes_html(raw)
    assert 'class="exam-origin"' in cleaned
    assert 'class="exam-origin-head"' in cleaned
    assert "&lt;stdio.h&gt;" in cleaned
    assert "a&lt;b &amp;&amp; b&gt;0" in cleaned
    assert "a&lt;b &amp;&amp; b&gt;c" in cleaned
    assert "i&lt;n" in cleaned
    assert "<code>a&lt;b</code>" in cleaned

    # XSS 防护：带空白的闭合标签逃逸、未闭合 code、事件属性、实体二次解码
    xss_escape = sanitize_notes_html('<code>hi</code ><script>alert(1)</script><p>ok</p>')
    assert "<script" not in xss_escape.lower()
    assert "alert(1)" not in xss_escape
    assert "<p>ok</p>" in xss_escape

    xss_unclosed = sanitize_notes_html('<code><script>alert(1)')
    assert "<script>" not in xss_unclosed.lower()
    assert "&lt;script&gt;" in xss_unclosed
    assert xss_unclosed.endswith("</code>")

    xss_img = sanitize_notes_html('<p>x<img onerror="alert(1)" src=x>y</p>')
    assert "onerror=" not in xss_img.lower()
    assert "<img " not in xss_img.lower()

    xss_entity = sanitize_notes_html('<p>&lt;script&gt;alert(1)&lt;/script&gt;</p>')
    assert "<script>" not in xss_entity.lower()
    assert "&lt;script&gt;" in xss_entity

    # 数学式 $a<b>c$ 不得被误拆成 <b> 标签
    math_cmp = sanitize_notes_html("<p>当 $a<b>c$ 时成立</p>")
    assert "<b>" not in math_cmp
    assert "$a&lt;b&gt;c$" in math_cmp

    # 代码块内 <!-- c --> 必须保留为转义文本，不得被丢弃
    code_comment = sanitize_notes_html("<pre><code><!-- c -->\nint x=1;</code></pre>")
    assert "&lt;!-- c --&gt;" in code_comment
    assert "int x=1;" in code_comment

    # 合法代码内的 <h2>/<h3>（含带 data-kc 的示例代码）必须完整保留在 <code> 内，不被拆成小节
    code_h2 = sanitize_notes_html("<code><h2>Hello</h2></code>")
    assert code_h2 == "<code>&lt;h2&gt;Hello&lt;/h2&gt;</code>"

    code_h3_kc = sanitize_notes_html('<code><h3 data-kc="demo">Title</h3></code>')
    assert code_h3_kc == '<code>&lt;h3 data-kc="demo"&gt;Title&lt;/h3&gt;</code>'

    # <pre><code><h2>Title</h2></pre> 共享栈规则闭合，<h2> 保留为转义代码文本
    pre_code_h2 = sanitize_notes_html("<pre><code><h2>Title</h2></pre>")
    assert "&lt;h2&gt;Title&lt;/h2&gt;" in pre_code_h2
    assert "<h2>" not in pre_code_h2
    assert pre_code_h2.endswith("</pre>")

    # 未闭合 <code></code demo><h3 data-kc="kc2">Next</h3> 不被 </code demo> 骗过
    fake_close = sanitize_notes_html('<code></code demo><h3 data-kc="kc2">Next</h3>')
    assert '</code><h3 data-kc="kc2">Next</h3>' in fake_close

    # 上一节漏写 </code> 且下一节含正常 <code>ok</code> 时，不得把下节 <code>ok</code> 当成旧栈闭合
    nested_next_code = sanitize_notes_html('<code>未闭合<h3 data-kc="kc2">下节含 <code>ok</code></h3>')
    assert '<code>未闭合</code><h3 data-kc="kc2">下节含 <code>ok</code></h3>' in nested_next_code

    # 上一节漏关 <pre><code> 且下一节有完整 <pre><code>ok</code></pre> 时，kc2 不得被吞进旧代码块
    nested_next_pre = sanitize_notes_html(
        '<pre><code>未闭合<h3 data-kc="kc2">下节</h3><pre><code>ok</code></pre>'
    )
    assert '<pre><code>未闭合</code></pre><h3 data-kc="kc2">下节</h3><pre><code>ok</code></pre>' in nested_next_pre

    # 未闭合 <code> 遇下一节 <h3 data-kc=...> 自动闭合，不吃掉后续小节
    unclosed_before_h3 = sanitize_notes_html(
        '<h3 data-kc="k1">节1</h3><code>a<b<h3 data-kc="k2">节2</h3><p>正文</p>'
    )
    assert '</code><h3 data-kc="k2">节2</h3>' in unclosed_before_h3
    assert "<p>正文</p>" in unclosed_before_h3


    # 6. 验证 _count_mathtype_garbled_chars 对 MathType 乱码页的高置信度识别及对代码/英语的零误伤
    from app.materials.pdf_parser import _analyze_page_text

    mathtype_p1 = (
        "2024-2025学年第二学期《高等数学AⅡ》期末考试试题\n"
        "一、选择题\n"
        '!"#$% & !!= !!!" +!<<!"=#!\n'
        '!"# $$!"#"! !"# $$ !"#!!\n'
        '!"#$ %% !"#$ ++= !"#$#"%!\n'
        '!!""##$$%% && !!"#$$!!\n'
    )
    parsed_mt = _analyze_page_text(1, mathtype_p1)
    assert parsed_mt.garbled_ratio > 0.15
    assert parsed_mt.formula_warning is True

    c_code = (
        "#include <stdio.h>\n"
        "int main() {\n"
        "    int a = 1, b = 2;\n"
        '    if (a != b && a <= b) printf("%d\\n", a + b);\n'
        "    return 0;\n"
        "}\n"
    )
    parsed_c = _analyze_page_text(1, c_code)
    assert parsed_c.garbled_ratio <= 0.03
    assert parsed_c.formula_warning is False

    english_reading = (
        "Reading Comprehension: In modern engineering education, students are expected to "
        "combine mathematical modeling with practical problem solving. When $a+b=c$, "
        "the result holds across all standard assumptions (see Section 2.1)."
    )
    parsed_en = _analyze_page_text(1, english_reading)
    assert parsed_en.garbled_ratio <= 0.03
    assert parsed_en.formula_warning is False


def test_dedupe_consecutive_h2_and_wrap_book_title():
    from app.materials.exampass_llm import _dedupe_consecutive_h2
    from app.materials.service import _wrap_book_title

    raw_html = (
        '<h2>多元函数微分学</h2>'
        '<h3 data-kc="k1">偏导数</h3><p>内容1</p>'
        '<h2>多元函数微分学</h2>'
        '<h3 data-kc="k2">全微分</h3><p>内容2</p>'
        '<h2>重积分</h2>'
        '<h3 data-kc="k3">二重积分</h3><p>内容3</p>'
        '<h2>多元函数微分学</h2>'
        '<h3 data-kc="k4">复习回顾</h3><p>内容4</p>'
    )
    deduped = _dedupe_consecutive_h2(raw_html)
    assert deduped.count("<h2>多元函数微分学</h2>") == 2
    assert '<h2>重积分</h2>' in deduped
    assert 'data-kc="k2"' in deduped
    assert 'data-kc="k4"' in deduped

    assert _wrap_book_title("2024-2025学年第二学期《高等数学AⅡ》期末考试试题") == "2024-2025学年第二学期《高等数学AⅡ》期末考试试题"
    assert _wrap_book_title("高等数学讲义") == "《高等数学讲义》"


def test_merge_notes_kc_revisions_protects_exam_origin_block():
    orig = (
        '<h2>模块一</h2>'
        '<h3 data-kc="kc1">考点一<span data-slides="1,2"></span></h3>'
        '<div class="exam-origin"><div class="exam-origin-head"><strong>本卷原题示例</strong></div><p>原题</p></div>'
        '<p>讲解内容</p>'
    )
    dropped_rev = (
        '<h3 data-kc="kc1">考点一<span data-slides="1,2"></span></h3>'
        '<p>审校误删了原题块</p>'
    )
    merged = merge_notes_kc_revisions(
        orig,
        expected_kc_ids={"kc1"},
        revisions=[("kc1", dropped_rev)],
        sanitize_and_clamp=sanitize_notes_html,
    )
    assert 'class="exam-origin"' in merged
    assert "原题" in merged
    assert "审校误删了原题块" not in merged

    # 空原题块或清空 data-slides 页码同样被拒绝
    empty_origin_rev = (
        '<h3 data-kc="kc1">考点一<span data-slides="1,2"></span></h3>'
        '<div class="exam-origin">   </div><p>改写</p>'
    )
    ok_empty, reason_empty = validate_exam_origin_and_pages(orig, empty_origin_rev)
    assert ok_empty is False and reason_empty == "dropped_exam_origin"

    dropped_pages_rev = (
        '<h3 data-kc="kc1">考点一</h3>'
        '<div class="exam-origin"><p>保留原题</p></div><p>改写</p>'
    )
    ok_pages, reason_pages = validate_exam_origin_and_pages(orig, dropped_pages_rev)
    assert ok_pages is False and reason_pages == "dropped_slide_pages"

    # 页码从 3,4 缩水成 3 也必须被拒绝
    orig_34 = (
        '<h3 data-kc="kc1">考点一<span data-slides="3,4"></span></h3>'
        '<div class="exam-origin"><p>原题</p></div><p>讲解</p>'
    )
    shrunk_3 = (
        '<h3 data-kc="kc1">考点一<span data-slides="3"></span></h3>'
        '<div class="exam-origin"><p>原题</p></div><p>改写</p>'
    )
    ok_shrink, reason_shrink = validate_exam_origin_and_pages(
        orig_34, shrunk_3, required_pages={3, 4}, require_exam_origin=True
    )
    assert ok_shrink is False and reason_shrink == "dropped_slide_pages"

    # 极端情况：草稿和审校都缺 .exam-origin 且缺必需页码时，最终保底自动补全诚实定位块与必需页码
    bare_html = '<h2>模块一</h2><h3 data-kc="kc1">考点一<span data-slides="3"></span></h3><p>讲解</p>'
    healed = _ensure_exam_origin_and_slides(bare_html, {"kc1"}, {"kc1": {3, 4}})
    assert 'data-slides="3,4"' in healed
    assert 'class="exam-origin"' in healed
    assert "本卷原题定位" in healed
    assert "对应原卷第 3、4 页" in healed

    # 标题无 data-slides 但正文有 <span data-slides="9"> 时，仅补齐 h3 内页码，不改动正文
    body_slide_html = (
        '<h2>模块一</h2><h3 data-kc="kc1">考点一</h3>'
        '<div class="exam-origin"><div class="exam-origin-head"><strong>本卷原题示例</strong></div><p>原题</p></div>'
        '<p>参见 <span data-slides="9"></span></p>'
    )
    healed_body_slide = _ensure_exam_origin_and_slides(body_slide_html, {"kc1"}, {"kc1": {3, 4}})
    assert '<h3 data-kc="kc1">考点一<span data-slides="3,4"></span></h3>' in healed_body_slide
    assert '<p>参见 <span data-slides="9"></span></p>' in healed_body_slide

    # 仅含 .exam-origin-head 标题的空壳被判定为无效，触发审校拒绝与诚实定位提示兜底
    head_only_rev = (
        '<h3 data-kc="kc1">考点一<span data-slides="1,2"></span></h3>'
        '<div class="exam-origin"><div class="exam-origin-head"><strong>本卷原题示例</strong></div></div>'
    )
    ok_head_only, reason_head_only = validate_exam_origin_and_pages(
        orig, head_only_rev, require_exam_origin=True
    )
    assert ok_head_only is False and reason_head_only == "dropped_exam_origin"

    healed_head_only = _ensure_exam_origin_and_slides(
        f"<h2>模块一</h2>{head_only_rev}", {"kc1"}, {"kc1": {1, 2}}
    )
    assert "本卷原题定位" in healed_head_only
    assert "对应原卷第 1、2 页" in healed_head_only

    # <h3> 自身带 data-slides="3" 时，补齐 required_pages={4} 得到 data-slides="3,4" 且不丢失 3
    h3_attr_html = (
        '<h2>模块一</h2><h3 data-kc="kc1" data-slides="3">考点</h3>'
        '<div class="exam-origin"><div class="exam-origin-head"><strong>本卷原题示例</strong></div><p>原题</p></div>'
    )
    healed_h3_attr = _ensure_exam_origin_and_slides(h3_attr_html, {"kc1"}, {"kc1": {4}})
    assert 'data-slides="3,4"' in healed_h3_attr
    assert 'data-slides="3"' not in healed_h3_attr

    # 标题文本 <code>data-slides="3"</code> 不得被误当成页码属性读出或删掉
    h3_code_text = (
        '<h2>模块一</h2><h3 data-kc="kc1">解析 <code>data-slides="3"</code> 属性</h3>'
        '<div class="exam-origin"><div class="exam-origin-head"><strong>本卷原题示例</strong></div><p>原题</p></div>'
    )
    healed_h3_code_text = _ensure_exam_origin_and_slides(h3_code_text, {"kc1"}, {"kc1": {4}})
    assert '<code>data-slides="3"</code>' in healed_h3_code_text
    assert '<span data-slides="4"></span></h3>' in healed_h3_code_text
    assert 'data-slides="3,4"' not in healed_h3_code_text

    # 串联验证：_clamp_notes_slide_refs + _ensure_exam_origin_and_slides + workbench.build_kc_index
    from app.materials.workbench import build_kc_index

    chain_html = (
        '<h2>模块一</h2>'
        '<h3 data-kc="kc1">解析 <code>data-slides="3"</code> 属性<span data-slides="4"></span></h3>'
        '<div class="exam-origin"><div class="exam-origin-head"><strong>本卷原题示例</strong></div><p>原题</p></div>'
    )
    clamped_chain = _clamp_notes_slide_refs(chain_html, 1, 5, {1, 2, 4, 5})
    healed_chain = _ensure_exam_origin_and_slides(clamped_chain, {"kc1"}, {"kc1": {4}})
    assert '<code>data-slides="3"</code>' in healed_chain
    skel_chain = {
        "chapters": [
            {"id": "c1", "label": "模块一", "kcs": [{"id": "kc1", "label": "属性解析", "source_refs": []}]}
        ]
    }
    kc_idx, _ = build_kc_index(skel_chain, healed_chain, None, [], 1, 5)
    assert kc_idx["kc1"].pages == [4]


def test_merge_exam_skeleton_batches_and_v6_packing():
    chapters = [
        {
            "id": "p1-ch1",
            "label": "线性代数 · 矩阵",
            "summary": "s1",
            "kcs": [
                {
                    "id": "p1-kc1",
                    "label": "矩阵求逆",
                    "type": "procedure",
                    "importance": "key",
                    "deps": [],
                    "is_hub": False,
                    "source_refs": ["1"],
                    "question_refs": ["一(1)", "二(2)"],
                },
                {
                    "id": "p1-kc2",
                    "label": "这是一个非常非常非常非常非常非常非常非常非常非常非常长的考点展示标题需要截断",
                    "type": "concept",
                    "importance": "info",
                    "deps": ["p1-kc1"],
                    "is_hub": False,
                    "source_refs": ["2"],
                    "question_refs": ["二(3)"],
                },
            ],
        },
        {
            "id": "p9-ch1",
            "label": "线性代数矩阵",
            "summary": "s2",
            "kcs": [
                {
                    "id": "p9-kc1",
                    "label": "矩阵求逆",
                    "type": "procedure",
                    "importance": "key",
                    "deps": ["p9-kc1", "missing-id"],
                    "is_hub": True,
                    "source_refs": ["1", "2", "3"],
                    "question_refs": ["二(2)", "三(1)"],
                },
                {
                    "id": "p9-kc3",
                    "label": "特征值",
                    "type": "procedure",
                    "importance": "key",
                    "deps": ["p9-kc1", "p9-kc1", "p9-kc3"],
                    "is_hub": False,
                    "source_refs": ["4"],
                    "question_refs": ["三(2)"],
                },
            ],
        },
    ]
    merged = _merge_exam_skeleton_batches(chapters)
    assert len(merged) == 1
    kcs = {kc["id"]: kc for kc in merged[0]["kcs"]}
    assert "p1-kc1" in kcs
    assert "p9-kc1" not in kcs
    assert set(kcs["p1-kc1"]["question_refs"]) == {"一(1)", "二(2)", "三(1)"}
    assert kcs["p1-kc1"]["source_refs"] == ["1-3"]
    assert kcs["p1-kc1"]["is_hub"] is True
    # p9-kc3 的 deps 应重映射到保留 ID p1-kc1，且无自依赖、无重复依赖
    assert kcs["p9-kc3"]["deps"] == ["p1-kc1"]
    assert len(kcs["p1-kc2"]["label"]) <= 36

    # 新版 v6 真题装箱上限 3 个考点，旧版仍为 5 个考点
    skel = {
        "title": "模拟卷",
        "doc_kind": "exam_paper",
        "chapters": [
            {
                "id": "c1",
                "label": "综合",
                "kcs": [
                    {"id": f"k{i}", "label": f"考点{i}", "source_refs": [str(i)]}
                    for i in range(1, 6)
                ],
            }
        ],
    }
    legacy_batches = build_notes_batches(skel, is_v6=False)
    assert len(legacy_batches) == 1
    assert len(legacy_batches[0]["chapters"][0]["kcs"]) == 5

    v6_batches = build_notes_batches(skel, is_v6=True)
    assert len(v6_batches) == 2
    assert len(v6_batches[0]["chapters"][0]["kcs"]) == 4
    assert len(v6_batches[1]["chapters"][0]["kcs"]) == 1

    # 长中文跨页卷（>6000 等效字）自动降载装箱
    long_pages = [
        ParsedPage(
            page_no=i,
            extracted_text="测" * 3500,
            char_count=3500,
            scanned_suspect=False,
            garbled_ratio=0.0,
            formula_warning=False,
        )
        for i in range(1, 6)
    ]
    v6_long_batches = build_notes_batches(skel, pages=long_pages, is_v6=True)
    assert len(v6_long_batches) >= 3
    assert all(len(b["chapters"][0]["kcs"]) == 1 for b in v6_long_batches)

    # 跨页补齐仅向后补 1 页延续页 (max(refs) + 1)，避免无脑前后扩页
    selected_mid = _select_notes_batch_pages(
        {"chapters": [{"kcs": [{"id": "k3", "source_refs": ["3"]}]}]},
        long_pages,
        end_page=5,
        doc_kind="exam_paper",
    )
    assert [p.page_no for p in selected_mid] == [3, 4]

    # 同页高密度英文卷（如第 8 页 4 个考点，每页 2700 英文字符）绝对合为 1 批，绝不炸成 4 批
    english_pages = [
        ParsedPage(
            page_no=i,
            extracted_text=("Reading passage vocabulary choice question text. " * 56)[:2700],
            char_count=2700,
            scanned_suspect=False,
            garbled_ratio=0.0,
            formula_warning=False,
        )
        for i in range(1, 13)
    ]
    same_page_skel = {
        "title": "大学英语I期末A卷",
        "doc_kind": "exam_paper",
        "chapters": [
            {
                "id": "ch_vocab",
                "label": "词汇辨析",
                "kcs": [
                    {"id": f"v{i}", "label": f"词汇考点{i}", "source_refs": ["8"]}
                    for i in range(1, 5)
                ],
            }
        ],
    }
    same_page_batches = build_notes_batches(same_page_skel, pages=english_pages, is_v6=True)
    assert len(same_page_batches) == 1
    assert len(same_page_batches[0]["chapters"][0]["kcs"]) == 4

    # 12 页英文卷 18 个考点（跨页分布）批次数压回 <= 6 批
    en_full_skel = {
        "title": "大学英语I完整卷",
        "doc_kind": "exam_paper",
        "chapters": [
            {
                "id": f"c{idx}",
                "label": f"模块{idx}",
                "kcs": [
                    {"id": f"k{idx}_{j}", "label": f"考点{idx}-{j}", "source_refs": [str(min(12, idx * 2 + j))]}
                    for j in range(1, 4)
                ],
            }
            for idx in range(6)
        ],
    }
    en_full_batches = build_notes_batches(en_full_skel, pages=english_pages, is_v6=True)
    assert len(en_full_batches) <= 6

    # 无 source_refs 引用时回退到全部 pages 并在超阈值时自动降载
    noref_skel = {
        "title": "无引用长卷",
        "doc_kind": "exam_paper",
        "chapters": [
            {
                "id": "c1",
                "label": "综合",
                "kcs": [{"id": f"n{i}", "label": f"考点{i}", "source_refs": []} for i in range(1, 5)],
            }
        ],
    }
    noref_batches = build_notes_batches(noref_skel, pages=long_pages, is_v6=True)
    assert len(noref_batches) == 4
    assert all(len(b["chapters"][0]["kcs"]) == 1 for b in noref_batches)

    # 同卷混合有引用+无引用考点时，无引用考点单独装批
    mixed_skel = {
        "title": "混合卷",
        "doc_kind": "exam_paper",
        "chapters": [
            {
                "id": "c1",
                "label": "综合",
                "kcs": [
                    {"id": "h1", "label": "有引用1", "source_refs": ["1"]},
                    {"id": "n1", "label": "无引用1", "source_refs": []},
                    {"id": "h2", "label": "有引用2", "source_refs": ["2"]},
                ],
            }
        ],
    }
    mixed_batches = build_notes_batches(mixed_skel, is_v6=True)
    assert len(mixed_batches) == 2
    assert [kc["id"] for kc in mixed_batches[0]["chapters"][0]["kcs"]] == ["h1", "h2"]
    assert [kc["id"] for kc in mixed_batches[1]["chapters"][0]["kcs"]] == ["n1"]


def test_generate_skeleton_overlap_dedups_cross_boundary_kc():
    import asyncio
    from app.config import DeepSeekSettings

    pages = [
        ParsedPage(
            page_no=i,
            extracted_text=f"Page {i} exam content.",
            char_count=20,
            scanned_suspect=False,
            garbled_ratio=0.0,
            formula_warning=False,
        )
        for i in range(1, 13)
    ]
    seen_ranges: list[tuple[int, int]] = []

    def _mock_skel(request: httpx.Request) -> httpx.Response:
        call_idx = len(seen_ranges)
        if call_idx == 0:
            seen_ranges.append((1, 8))
            payload = {
                "title": "长卷1",
                "doc_kind": "exam_paper",
                "chapters": [
                    {
                        "id": "ch1",
                        "label": "概率计算",
                        "kcs": [
                            {
                                "id": "kc1",
                                "label": "条件概率综合题",
                                "source_refs": ["8"],
                                "question_refs": ["三、1"],
                            }
                        ],
                    }
                ],
            }
        else:
            seen_ranges.append((8, 12))
            payload = {
                "title": "长卷2",
                "doc_kind": "exam_paper",
                "chapters": [
                    {
                        "id": "ch1",
                        "label": "概率计算",
                        "kcs": [
                            {
                                "id": "kc1",
                                "label": "条件概率综合题",
                                "source_refs": ["8", "9"],
                                "question_refs": ["三、1", "三、2"],
                            }
                        ],
                    }
                ],
            }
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
                        "message": {"role": "assistant", "content": json.dumps(payload, ensure_ascii=False)},
                    }
                ],
            },
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(_mock_skel)) as client:
            gen = DeepSeekExamPassGenerator(
                DeepSeekSettings(api_key="k", base_url="https://mock.local", model="deepseek-chat"),
                http_async_client=client,
            )
            return await gen.generate_skeleton(
                display_name="长卷A.pdf",
                start_page=1,
                end_page=12,
                pages=pages,
                doc_kind="exam_paper",
                is_v6=True,
            )

    merged = asyncio.run(_run())
    assert len(seen_ranges) == 2
    assert len(merged["chapters"]) == 1
    kcs = merged["chapters"][0]["kcs"]
    assert len(kcs) == 1
    assert kcs[0]["source_refs"] == ["8-9"]
    assert kcs[0]["question_refs"] == ["三、1", "三、2"]


def test_legacy_v5_exam_artifact_resume_and_list_compat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import sqlite3

    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://mock.deepseek.local")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-chat")
    c_alice, _, db_path = _make_two_clients(tmp_path, monkeypatch)
    prev_http = getattr(app.state, "model_http_client", None)

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sys_prompt = body["messages"][0]["content"]
        last_user = body["messages"][-1]["content"]
        if "考情分析专家" in sys_prompt:
            content = json.dumps(
                {
                    "title": "高数期末旧版速通",
                    "doc_kind": "exam_paper",
                    "chapters": [
                        {
                            "id": "ch1",
                            "label": "极限与连续",
                            "kcs": [
                                {
                                    "id": "kc1.1",
                                    "label": "洛必达法则",
                                    "type": "procedure",
                                    "importance": "key",
                                    "deps": [],
                                    "is_hub": True,
                                    "source_refs": ["1"],
                                    "question_refs": ["一(1)"],
                                }
                            ],
                        }
                    ],
                },
                ensure_ascii=False,
            )
        elif "变式题审校" in sys_prompt:
            content = json.dumps({"coverage_warnings": [], "patches": []})
        elif "变式题" in sys_prompt:
            content = json.dumps(
                {
                    "questions": [
                        {
                            "type": "tf",
                            "points": 5,
                            "kc_id": "kc1.1",
                            "question": "使用洛必达法则前需验证未定式类型。",
                            "answer": True,
                            "explanation": "对应原卷同考点解题套路：先判型。",
                            "cognitive": "understand",
                            "difficulty": "basic",
                            "pitfall": "非未定式误用。",
                        }
                    ]
                },
                ensure_ascii=False,
            )
        elif "审校" in last_user and "revisions" in last_user:
            content = json.dumps({"revisions": []})
        else:
            content = (
                '<h2>极限与连续</h2>'
                '<h3 data-kc="kc1.1">洛必达法则<span data-slides="1"></span></h3>'
                '<div class="exam-origin"><div class="exam-origin-head"><strong>本卷原题示例</strong></div><p>原题</p></div>'
                '<div class="tldr"><strong>速通拿分结论：</strong>先判型再求导。</div>'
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
                "Calculus Final Exam Paper Page 1: Evaluate limits using L'Hopital rule and Taylor expansion. "
                "Verify indeterminate forms 0/0 and infinity/infinity before differentiating numerator and denominator.",
            ]
        )
        up = c_alice.post(
            f"/api/conversations/{cid}/materials/upload",
            files={"file": ("高数期末试卷A.pdf", pdf, "application/pdf")},
            headers=TEST_CSRF_HEADERS,
        )
        assert up.status_code == 201, up.text
        mid = up.json()["item"]["material"]["id"]

        # 1. 先按当前新版生成一份 v6:exam 成果
        g_v6 = c_alice.post(
            f"/api/conversations/{cid}/materials/{mid}/generate",
            json={"outputs": ["notes"], "start_page": 1, "end_page": 1, "doc_kind": "exam_paper"},
            headers=TEST_CSRF_HEADERS,
        )
        assert g_v6.status_code == 200, g_v6.text
        art_id = g_v6.json()["artifact"]["id"]
        v6_rv = g_v6.json()["artifact"]["rule_version"]
        assert v6_rv.startswith("exampass-v6:exam:input:")

        # 2. 模拟数据库中已有的旧版 exampass-v5:exam 成果
        v5_rv = v6_rv.replace("exampass-v6:exam:input:", "exampass-v5:exam:input:", 1)
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE material_artifacts SET rule_version = ? WHERE id = ?",
                (v5_rv, art_id),
            )
            conn.commit()

        # 3. 列表仍保留历史旧版，但 matches_current_input=False，不挡住新版 v6 生成入口
        mats = c_alice.get(f"/api/conversations/{cid}/materials").json()["items"]
        art_summary = next(a for a in mats[0]["artifacts"] if a["id"] == art_id)
        assert art_summary["rule_version"] == v5_rv
        assert art_summary["matches_current_input"] is False

        # 3b. 续跑时显式传入冲突 doc_kind 必须被拒绝（409）
        g_conflict = c_alice.post(
            f"/api/conversations/{cid}/materials/{mid}/generate",
            json={
                "outputs": ["quiz"],
                "start_page": 1,
                "end_page": 1,
                "doc_kind": "lecture",
                "resume_artifact_id": art_id,
            },
            headers=TEST_CSRF_HEADERS,
        )
        assert g_conflict.status_code == 409, g_conflict.text

        # 4. 携带 resume_artifact_id 续跑补生成 quiz：必须写回原 v5 成果
        g_resume = c_alice.post(
            f"/api/conversations/{cid}/materials/{mid}/generate",
            json={
                "outputs": ["quiz"],
                "start_page": 1,
                "end_page": 1,
                "doc_kind": "exam_paper",
                "resume_artifact_id": art_id,
            },
            headers=TEST_CSRF_HEADERS,
        )
        assert g_resume.status_code == 200, g_resume.text
        resumed = g_resume.json()["artifact"]
        assert resumed["id"] == art_id
        assert resumed["rule_version"] == v5_rv
        assert resumed["quiz_status"] == "ready"

        # 5. 新建（不传 resume_artifact_id）不得误命中旧 v5 缓存，应新建 v6 成果
        g_new = c_alice.post(
            f"/api/conversations/{cid}/materials/{mid}/generate",
            json={"outputs": ["notes"], "start_page": 1, "end_page": 1, "doc_kind": "exam_paper"},
            headers=TEST_CSRF_HEADERS,
        )
        assert g_new.status_code == 200, g_new.text
        new_art = g_new.json()["artifact"]
        assert new_art["id"] != art_id
        assert new_art["rule_version"] == v6_rv
    finally:
        app.state.model_http_client = prev_http
