"""R009 A：真实考情画像（get_course_exam_profile）隔离夹具逐项核对测试。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

from app.question_bank.service import QuestionBankService
from app.questions.runtime import QuestionRuntime


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _create_isolated_bank(tmp_path: Path) -> tuple[Path, Path]:
    bank_root = tmp_path / "bank"
    papers_root = tmp_path / "papers"
    papers_root.mkdir(parents=True, exist_ok=True)
    build_id = "iv-0123456789abcdef"
    db_dir = bank_root / "db"
    build_dir = db_dir / "builds" / build_id
    build_dir.mkdir(parents=True, exist_ok=True)

    catalog = [
        {
            "id": "math-2024-final",
            "title": "2023-2024学年高等数学期末试卷",
            "course": "高等数学",
            "academic_year": "2023-2024",
            "exam_type": "final",
            "exam_date": "2024-01-10",
            "file_path": "高等数学/2024.pdf",
        },
        {
            "id": "math-2023-final",
            "title": "2022-2023学年高等数学期末试卷",
            "course": "高等数学",
            "academic_year": "2022-2023",
            "exam_type": "final",
            "exam_date": "2023-01-10",
            "file_path": "高等数学/2023.pdf",
        },
        {
            "id": "math-nodate-final",
            "title": "高等数学期末试卷（缺失学年）",
            "course": "高等数学",
            "academic_year": "unknown",
            "exam_type": "final",
            "exam_date": None,
            "file_path": "高等数学/nodate.pdf",
        },
        {
            "id": "linear-2024-final",
            "title": "2023-2024几何与线性代数期末试卷",
            "course": "几何与线性代数",
            "academic_year": "2023-2024",
            "exam_type": "final",
            "exam_date": "2024-01-12",
            "file_path": "线代/2024.pdf",
        },
        {
            "id": "physics-2024-final",
            "title": "2023-2024大学物理期末试卷",
            "course": "大学物理",
            "academic_year": "2023-2024",
            "exam_type": "final",
            "exam_date": "2024-01-15",
            "file_path": "大物/2024.pdf",
        },
    ]
    (papers_root / "catalog.json").write_text(
        json.dumps(catalog, ensure_ascii=False), encoding="utf-8"
    )

    build_meta = {
        "build_id": build_id,
        "schema_version": 1,
        "index_version": build_id,
        "source_version": "s1",
        "course": "高等数学",
        "courses": ["高等数学", "大学物理"],
        "model": {"id": "stub", "dim": 4, "sha256": "stub"},
    }
    (build_dir / "build.json").write_text(
        json.dumps(build_meta, ensure_ascii=False), encoding="utf-8"
    )
    (db_dir / "current.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "build_id": build_id,
                "index_version": build_id,
                "source_version": "s1",
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    db_path = build_dir / "questions.sqlite3"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            PRAGMA user_version = 1;
            CREATE TABLE papers (
                paper_id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                course TEXT NOT NULL,
                exam_type TEXT NOT NULL,
                academic_year TEXT
            );
            CREATE TABLE questions (
                question_id TEXT PRIMARY KEY,
                paper_id TEXT NOT NULL,
                course TEXT NOT NULL,
                section_code TEXT NOT NULL,
                section_title TEXT NOT NULL,
                number_label TEXT NOT NULL,
                question_type TEXT NOT NULL,
                statement TEXT NOT NULL,
                content_sha256 TEXT NOT NULL,
                automated_status TEXT DEFAULT 'pass',
                visual_status TEXT DEFAULT 'pass',
                review_status TEXT DEFAULT 'approved',
                content_status TEXT DEFAULT 'complete',
                content_issue TEXT,
                searchable INTEGER NOT NULL DEFAULT 1,
                answer_state TEXT DEFAULT 'original',
                answer_available INTEGER NOT NULL DEFAULT 1,
                answer_label TEXT DEFAULT '参考答案',
                pages_statement_json TEXT DEFAULT '[1]',
                pages_answer_json TEXT DEFAULT '[2]',
                answer_json TEXT DEFAULT '{"text":"1"}',
                reference_code TEXT,
                reference_code_pages_json TEXT DEFAULT '[]'
            );
            CREATE TABLE knowledge_points (
                slug TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                aliases_json TEXT DEFAULT '[]',
                sort_order INTEGER DEFAULT 0
            );
            CREATE TABLE question_knowledge_points (
                question_id TEXT NOT NULL,
                kp_slug TEXT NOT NULL,
                status TEXT NOT NULL,
                ordinal INTEGER NOT NULL
            );
            CREATE TABLE options (question_id TEXT, ordinal INTEGER, label TEXT, text TEXT);
            CREATE TABLE code_lines (question_id TEXT, ordinal INTEGER, text TEXT);
            CREATE TABLE blank_marks (question_id TEXT, ordinal INTEGER, blank_no INTEGER);
            CREATE TABLE formulas (question_id TEXT, ordinal INTEGER, text TEXT, page INTEGER);
            CREATE TABLE assets (question_id TEXT, ordinal INTEGER, asset_id TEXT, page INTEGER, bbox_json TEXT, description TEXT);
            CREATE TABLE fragments (id TEXT PRIMARY KEY);
            CREATE TABLE independent_solutions (question_id TEXT, ordinal INTEGER, author TEXT, text TEXT, note TEXT);
            CREATE TABLE answer_sources (question_id TEXT, ordinal INTEGER, kind TEXT, text TEXT, detail TEXT, pairing_verified INTEGER, pages_json TEXT);
            CREATE TABLE code_blocks (question_id TEXT, ordinal INTEGER, pages_json TEXT, depends_on_json TEXT, bbox_json TEXT);
            CREATE TABLE code_annotations (question_id TEXT, ordinal INTEGER, bbox_json TEXT);
            CREATE TABLE code_examples (question_id TEXT, ordinal INTEGER, label TEXT, text TEXT);
            """
        )
        conn.executemany(
            "INSERT INTO papers VALUES (?, ?, ?, ?, ?)",
            [
                ("math-2024-final", "2023-2024高数期末", "高等数学", "final", "2023-2024"),
                ("math-2023-final", "2022-2023高数期末", "高等数学", "final", "2022-2023"),
                ("math-nodate-final", "缺失学年高数期末", "高等数学", "final", "unknown"),
                ("physics-2024-final", "2023-2024大物期末", "大学物理", "final", "2023-2024"),
            ],
        )
        conn.executemany(
            "INSERT INTO knowledge_points VALUES (?, ?, '[]', ?)",
            [
                ("limit", "极限计算", 1),
                ("integral", "不定积分", 2),
                ("series", "无穷级数", 3),
            ],
        )

        # q1, q2, q3, q4 为已审核且哈希匹配；q5 审核哈希失效；q6 被 reject；p1(大物) 未审核
        h1, h2, h3, h4, h5, h6, hp1 = (
            _sha("q1"),
            _sha("q2"),
            _sha("q3"),
            _sha("q4"),
            _sha("q5-new"),
            _sha("q6"),
            _sha("hp1"),
        )
        conn.executemany(
            """
            INSERT INTO questions (
                question_id, paper_id, course, section_code, section_title,
                number_label, question_type, statement, content_sha256, searchable
            ) VALUES (?, ?, ?, 'S1', '计算题', ?, ?, ?, ?, 1)
            """,
            [
                ("q1", "math-2024-final", "高等数学", "1", "solve", "求极限 lim(x->0) sinx/x", h1),
                ("q2", "math-2023-final", "高等数学", "2", "solve", "求极限 lim(x->0) (1+x)^(1/x)", h2),
                ("q3", "math-nodate-final", "高等数学", "3", "choice", "求不定积分 ∫x e^x dx", h3),
                ("q4", "math-2024-final", "高等数学", "4", "fill", "无知识点标签的填空题", h4),
                ("q5", "math-2024-final", "高等数学", "5", "solve", "内容哈希已变更的题", h5),
                ("q6", "math-2023-final", "高等数学", "6", "solve", "审核拒绝的题", h6),
                ("hp1", "physics-2024-final", "大学物理", "1", "solve", "未审核物理题", hp1),
            ],
        )
        # q1 故意给重复的 limit 标签，验证去重；q4 无已验证标签，测试覆盖率；q5/q6 标签不应计入
        conn.executemany(
            "INSERT INTO question_knowledge_points VALUES (?, ?, ?, ?)",
            [
                ("q1", "limit", "verified", 1),
                ("q1", "limit", "verified", 2),
                ("q1", "series", "candidate", 3),
                ("q2", "limit", "verified", 1),
                ("q3", "integral", "verified", 1),
                ("q5", "series", "verified", 1),
                ("q6", "series", "verified", 1),
            ],
        )
        conn.commit()
    finally:
        conn.close()

    # 写入 db/reviews.json（QuestionBankService 读取审核决策的格式）
    reviews_file = db_dir / "reviews.json"
    decisions = {
        "q1": {"action": "approve", "content_sha256": h1},
        "q2": {"action": "approve", "content_sha256": h2},
        "q3": {"action": "approve", "content_sha256": h3},
        "q4": {"action": "approve", "content_sha256": h4},
        # q5 审核记录里的哈希是旧的，必须被排除！
        "q5": {"action": "approve", "content_sha256": _sha("q5-old")},
        "q6": {"action": "reject", "content_sha256": h6},
    }
    reviews_file.write_text(
        json.dumps({"decisions": decisions}, ensure_ascii=False),
        encoding="utf-8",
    )
    return bank_root, papers_root


def test_course_exam_profile_dedup_audit_and_edge_cases(tmp_path: Path) -> None:
    bank_root, papers_root = _create_isolated_bank(tmp_path)
    svc = QuestionBankService(
        bank_root, catalog_path=papers_root / "catalog.json"
    )
    try:
        runtime = QuestionRuntime(svc, bank_root=bank_root, papers_root=papers_root)

        # 1. 高等数学（别名“高数”归一）：4 道已审核匹配哈希题（q5 哈希失效、q6 拒绝均排除）
        profile = runtime.course_exam_profile("高数", exam_type="final")
        assert profile["course"] == "高等数学"
        assert profile["bank_status"] == "ready"
        assert profile["build_id"] == "iv-0123456789abcdef"
        assert profile["paper_count"] == 3
        assert profile["question_count"] == 4
        assert profile["known_years"] == ["2022-2023", "2023-2024"]
        assert profile["missing_year_paper_count"] == 1
        assert profile["question_type_distribution"] == {
            "solve": 2,
            "choice": 1,
            "fill": 1,
        }
        # 已验证知识点覆盖 3/4 = 0.75（q4 无标签）
        assert profile["verified_kp_question_count"] == 3
        assert profile["verified_kp_coverage_ratio"] == 0.75
        assert profile["low_kp_coverage"] is False

        kps = {item["slug"]: item for item in profile["knowledge_points"]}
        assert set(kps) == {"limit", "integral"}
        # q1 重复 limit 标签已去重：2 份卷、2 道题
        assert kps["limit"]["paper_count"] == 2
        assert kps["limit"]["question_count"] == 2
        assert "在收录的 3 份期末卷中出现 2 份" in kps["limit"]["statement"]
        assert kps["integral"]["paper_count"] == 1
        assert kps["integral"]["question_count"] == 1
        # candidate 标签与失效/拒绝题的 series 不得出现
        assert "series" not in kps

        # 2. 指定考试类型无样本（期中卷为 0）
        midterm = runtime.course_exam_profile("高等数学", exam_type="midterm")
        assert midterm["bank_status"] == "no_samples_for_exam_type"
        assert midterm["question_count"] == 0

        # 3. 仅目录课程（线代在 catalog 中但无题库）
        cat_only = runtime.course_exam_profile("线代")
        assert cat_only["course"] == "几何与线性代数"
        assert cat_only["bank_status"] == "catalog_only"
        assert cat_only["catalog_paper_count"] == 1

        # 4. 题目未审核（大学物理）
        unrev = runtime.course_exam_profile("大物")
        assert unrev["course"] == "大学物理"
        assert unrev["bank_status"] == "unreviewed"

        # 5. 题库不可用
        broken_runtime = QuestionRuntime(None, error="题库损坏", bank_root=bank_root, papers_root=papers_root)
        unavailable = broken_runtime.course_exam_profile("高等数学")
        assert unavailable["bank_status"] == "unavailable"
    finally:
        svc.close()
