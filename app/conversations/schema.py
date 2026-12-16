"""本地学习数据库的结构与迁移（当前 v7）。

只有两种数据库允许写入：真正的空库，或结构与目标版本完全兼容的库。旧版
数据库在单个事务中逐级迁移到 v6；任何未知结构、损坏或迁移失败都只返回
ConversationStorageError，不删除、不清空、不覆盖原文件。

v4 在 v3 基础上增加练习的“作答尝试”历史：首次作答、补充和订正分别保存为
不可变尝试行，评价只写回对应尝试，不覆盖旧答案与旧评价。

v5（F007 P4）只追加三张表，不改旧列：
- question_selections：会话当前选中的真题、公开快照与答案开放事实；
- exercise_question_sources：练习到真题的稳定关联；
- record_question_sources：正式错题到真题的稳定关联。
答案正文不进入本库；读取时按 build 从只读题库取。

v6（F009）只追加两张“记忆覆盖”表，不改旧列、不回填旧数据：
- memory_corrections：用户对某条证据的课程归属、知识点和补充说明的纠正；
- memory_exclusions：用户删除某条证据后持续生效的排除标记。
学习条目本身仍由 exercises/attempts/problems 实时投影，所以“重新汇总又把
删掉的记忆长回来”在结构上不会发生。

迁移步骤：
1. 校验来源版本的表、列、主键、唯一约束和运行中唯一索引；
2. BEGIN IMMEDIATE，建新表/索引并回填旧练习的首次作答；
3. 写 PRAGMA user_version，提交；
4. 提交成功后才启用 WAL；失败回滚，不切换 WAL。
"""

import logging
import sqlite3
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from app.conversations.errors import ConversationStorageError
from app.conversations.inputs import query_input

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 18

_STORAGE_MESSAGE = "本地学习数据暂时不可用，请稍后再试。"
_UPGRADE_MESSAGE = "本地学习数据的结构版本不兼容，请保留原文件并联系维护者。"
_UNKNOWN_MESSAGE = (
    "检测到已有数据库的结构与当前版本不一致；为避免修改原文件，"
    "已停止初始化，请保留原文件并联系维护者。"
)
_MIGRATION_MESSAGE = (
    "本地学习数据的结构升级失败，已回滚并保留原数据；请停止使用并联系维护者。"
)
_MIGRATION_NEEDED_MESSAGE = (
    "本地学习数据库仍为旧版本。请先停止服务，运行管理员迁移命令后再启动。"
)

# ---------------------------------------------------------------------------
# v1（F004）结构
# ---------------------------------------------------------------------------

_V1_COLUMNS: dict[str, tuple[str, ...]] = {
    "conversations": ("id", "title", "created_at", "updated_at"),
    "conversation_turns": (
        "id",
        "conversation_id",
        "request_id",
        "seq",
        "query",
        "status",
        "result_json",
        "error_code",
        "error_message",
        "started_at",
        "finished_at",
    ),
}

_V1_TABLES = frozenset(_V1_COLUMNS)
_V1_INDEXES = frozenset({"turns_one_running"})

# ---------------------------------------------------------------------------
# v2 结构
# ---------------------------------------------------------------------------

_V2_COLUMNS: dict[str, tuple[str, ...]] = {
    "conversations": ("id", "title", "created_at", "updated_at"),
    "conversation_turns": (
        "id",
        "conversation_id",
        "request_id",
        "seq",
        "query",
        "status",
        "result_json",
        "error_code",
        "error_message",
        "started_at",
        "finished_at",
        "kind",
        "input_json",
        "output_json",
        "problem_id",
        "record_id",
    ),
    "problems": (
        "id",
        "conversation_id",
        "root_problem_id",
        "supersedes_problem_id",
        "version",
        "statement_text",
        "status",
        "clarity",
        "unclear_points_json",
        "uncertainties_json",
        "source_type",
        "source_text",
        "paper_id",
        "source_title",
        "student_answer_text",
        "solution_text",
        "explanation_json",
        "self_reported_understood",
        "active",
        "created_at",
        "updated_at",
    ),
    "attachments": (
        "id",
        "conversation_id",
        "stored_name",
        "mime",
        "width",
        "height",
        "size_bytes",
        "sha256",
        "pending",
        "created_at",
    ),
    "turn_attachments": ("turn_id", "attachment_id", "role"),
    "problem_attachments": ("problem_id", "attachment_id", "role"),
    "mistake_records": (
        "id",
        "conversation_id",
        "problem_id",
        "root_problem_id",
        "problem_version",
        "request_id",
        "title",
        "statement_text",
        "student_answer_text",
        "solution_text",
        "source_json",
        "explanation_json",
        "followups_json",
        "feedback_json",
        "self_reported_understood",
        "created_at",
        "updated_at",
    ),
    "mistake_record_attachments": ("record_id", "attachment_id", "role"),
    "mistake_record_revisions": (
        "id",
        "record_id",
        "request_id",
        "reason",
        "snapshot_json",
        "created_at",
    ),
}

_V2_TABLES = frozenset(_V2_COLUMNS)
_V2_INDEXES = frozenset(
    {
        "turns_one_running",
        "turns_problem",
        "problems_one_active",
        "problems_root",
        "attachments_conversation",
        "attachments_pending",
        "turn_attachments_attachment",
        "problem_attachments_attachment",
        "mistake_records_created",
        "mistake_record_attachments_attachment",
    }
)

_V1_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "conversations": ("id",),
    "conversation_turns": ("id",),
}

_V2_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    "conversations": ("id",),
    "conversation_turns": ("id",),
    "problems": ("id",),
    "attachments": ("id",),
    "turn_attachments": ("turn_id", "attachment_id", "role"),
    "problem_attachments": ("problem_id", "attachment_id", "role"),
    "mistake_records": ("id",),
    "mistake_record_attachments": ("record_id", "attachment_id", "role"),
    "mistake_record_revisions": ("id",),
}

_V1_UNIQUE_SETS = {
    ("conversation_id", "request_id"),
    ("conversation_id", "seq"),
}

_V2_UNIQUE_SETS = {
    ("conversation_id", "request_id"),
    ("conversation_id", "seq"),
    ("conversation_id", "root_problem_id", "version"),
    ("conversation_id", "root_problem_id"),
    ("record_id", "request_id"),
    ("stored_name",),
}

_V1_FOREIGN_KEYS = {
    ("conversation_id", "conversations", "id"),
}

_V2_FOREIGN_KEYS = {
    ("conversation_id", "conversations", "id"),
    ("turn_id", "conversation_turns", "id"),
    ("attachment_id", "attachments", "id"),
    ("problem_id", "problems", "id"),
    ("record_id", "mistake_records", "id"),
}

_V2_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    "conversation_turns": (
        "statusin('running','completed','failed','interrupted')",
    ),
    "problems": (
        "statusin('awaiting_supplement','explained')",
        "clarityin('clear','unclear')",
        "source_typein('none','student_text','registered_paper')",
        "self_reported_understoodin(0,1)",
        "activein(0,1)",
    ),
    "attachments": (
        "mimein('image/jpeg','image/png','image/gif','image/webp')",
        "pendingin(0,1)",
    ),
    "turn_attachments": ("rolein('statement','solution','supplement')",),
    "problem_attachments": ("rolein('statement','solution','supplement')",),
    "mistake_records": ("self_reported_understoodin(0,1)",),
    "mistake_record_attachments": ("rolein('statement','solution','supplement')",),
    "mistake_record_revisions": (
        "reasonin('correction','retutor','adopt_problem')",
    ),
}

# ---------------------------------------------------------------------------
# v3 结构（F006：动态对话上下文、练习与评价）
# ---------------------------------------------------------------------------

_V3_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V2_COLUMNS,
    "conversation_turns": (
        *_V2_COLUMNS["conversation_turns"],
        "exercise_id",
    ),
    "conversation_contexts": (
        "conversation_id",
        "confirmed_course",
        "active_problem_id",
        "active_exercise_id",
        "last_suggestions_json",
        "last_action_summary",
        "updated_at",
    ),
    "exercises": (
        "id",
        "conversation_id",
        "problem_id",
        "root_problem_id",
        "statement_text",
        "reference_solution_text",
        "knowledge_point",
        "status",
        "student_answer_text",
        "student_solution_text",
        "revealed_solution_at",
        "answered_after_revealed",
        "evaluation_json",
        "created_at",
        "updated_at",
    ),
    "exercise_attachments": ("exercise_id", "attachment_id", "role"),
}

_V3_TABLES = frozenset(_V3_COLUMNS)
_V3_INDEXES = frozenset(
    _V2_INDEXES
    | {
        "exercises_conversation",
        "exercises_problem",
        "exercise_attachments_attachment",
    }
)

_V3_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V2_PRIMARY_KEYS,
    "conversation_contexts": ("conversation_id",),
    "exercises": ("id",),
    "exercise_attachments": ("exercise_id", "attachment_id", "role"),
}

_V3_UNIQUE_SETS = {
    *_V2_UNIQUE_SETS,
}

_V3_FOREIGN_KEYS = {
    *_V2_FOREIGN_KEYS,
    ("exercise_id", "exercises", "id"),
    ("active_problem_id", "problems", "id"),
    ("active_exercise_id", "exercises", "id"),
}

_V3_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V2_REQUIRED_CHECKS,
    "exercises": (
        "statusin('pending_answer','submitted','revealed')",
        "answered_after_revealedin(0,1)",
    ),
    "exercise_attachments": (
        "rolein('student_solution','student_answer')",
    ),
}

# ---------------------------------------------------------------------------
# v4 结构（F006 B 批：不可变作答尝试、补充与订正历史）
# ---------------------------------------------------------------------------

_V4_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V3_COLUMNS,
    "exercise_attempts": (
        "id",
        "exercise_id",
        "attempt_no",
        "kind",
        "student_answer_text",
        "student_solution_text",
        "answered_after_revealed",
        "evaluation_json",
        "request_id",
        "created_at",
        "updated_at",
    ),
    "exercise_attempt_attachments": ("attempt_id", "attachment_id", "role"),
}

_V4_TABLES = frozenset(_V4_COLUMNS)
_V4_INDEXES = frozenset(
    _V3_INDEXES
    | {
        "exercise_attempts_exercise",
        "exercise_attempt_attachments_attachment",
    }
)

_V4_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V3_PRIMARY_KEYS,
    "exercise_attempts": ("id",),
    "exercise_attempt_attachments": ("attempt_id", "attachment_id", "role"),
}

_V4_UNIQUE_SETS = {
    *_V3_UNIQUE_SETS,
    ("exercise_id", "attempt_no"),
}

_V4_FOREIGN_KEYS = {
    *_V3_FOREIGN_KEYS,
    ("exercise_id", "exercises", "id"),
    ("attempt_id", "exercise_attempts", "id"),
    ("attachment_id", "attachments", "id"),
}

_V4_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V3_REQUIRED_CHECKS,
    "exercise_attempts": (
        "attempt_no>=1",
        "kindin('initial','supplement','correction')",
        "answered_after_revealedin(0,1)",
    ),
    "exercise_attempt_attachments": (
        "rolein('student_solution','student_answer')",
    ),
}

# ---------------------------------------------------------------------------
# v5 结构（F007 P4：真题选中、练习来源、错题来源）
# ---------------------------------------------------------------------------

_V5_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V4_COLUMNS,
    "question_selections": (
        "id",
        "conversation_id",
        "request_id",
        "source_request_id",
        "question_id",
        "paper_id",
        "build_id",
        "source_version",
        "content_sha256",
        "question_type",
        "number_label",
        "snapshot_json",
        "problem_id",
        "answer_revealed_at",
        "answer_reveal_source",
        "active",
        "created_at",
        "updated_at",
    ),
    "exercise_question_sources": (
        "exercise_id",
        "question_id",
        "paper_id",
        "build_id",
        "source_version",
        "content_sha256",
        "snapshot_json",
        "created_at",
    ),
    "record_question_sources": (
        "record_id",
        "question_id",
        "paper_id",
        "build_id",
        "source_version",
        "content_sha256",
        "created_at",
    ),
}

_V5_TABLES = frozenset(_V5_COLUMNS)
_V5_INDEXES = frozenset(
    _V4_INDEXES
    | {
        "question_selections_one_active",
        "question_selections_conversation",
    }
)

_V5_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V4_PRIMARY_KEYS,
    "question_selections": ("id",),
    "exercise_question_sources": ("exercise_id",),
    "record_question_sources": ("record_id",),
}

_V5_UNIQUE_SETS = {
    *_V4_UNIQUE_SETS,
    ("conversation_id", "request_id", "question_id"),
}

_V5_FOREIGN_KEYS = set(_V4_FOREIGN_KEYS)

_V5_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V4_REQUIRED_CHECKS,
    "question_selections": (
        "question_typein('choice','fill','code')",
        "answer_reveal_sourcein('view','explain')",
        "activein(0,1)",
    ),
}

# v6（F009）：只追加记忆覆盖表。entry_key 的取值形如
# exercise:<uuid> / attempt:<uuid> / selfreport:<uuid>，直接复用原始记录主键，
# 因此迁移不需要回填，删除标记也不会因为重新汇总而失效。
_V6_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V5_COLUMNS,
    "memory_corrections": (
        "entry_key",
        "course",
        "knowledge_point",
        "note",
        "created_at",
        "updated_at",
    ),
    "memory_exclusions": (
        "entry_key",
        "reason",
        "created_at",
    ),
}

_V6_TABLES = frozenset(_V6_COLUMNS)
_V6_INDEXES = frozenset(_V5_INDEXES)

_V6_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V5_PRIMARY_KEYS,
    "memory_corrections": ("entry_key",),
    "memory_exclusions": ("entry_key",),
}

_V6_UNIQUE_SETS = set(_V5_UNIQUE_SETS)
_V6_FOREIGN_KEYS = set(_V5_FOREIGN_KEYS)
_V6_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = dict(_V5_REQUIRED_CHECKS)

# ---------------------------------------------------------------------------
# v7 结构（F012：账号、邀请码、登录会话与数据归属）
# ---------------------------------------------------------------------------

_V7_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V6_COLUMNS,
    "conversations": ("id", "title", "created_at", "updated_at", "owner_id"),
    "users": (
        "id",
        "username",
        "username_normalized",
        "password_hash",
        "created_at",
        "disabled_at",
    ),
    "invite_codes": (
        "id",
        "code_sha256",
        "label",
        "created_by",
        "created_at",
        "expires_at",
        "used_at",
        "used_by",
    ),
    "login_sessions": (
        "id",
        "user_id",
        "token_sha256",
        "created_at",
        "expires_at",
        "revoked_at",
    ),
    "memory_corrections": (
        "owner_id",
        "entry_key",
        "course",
        "knowledge_point",
        "note",
        "created_at",
        "updated_at",
    ),
    "memory_exclusions": (
        "owner_id",
        "entry_key",
        "reason",
        "created_at",
    ),
}

_V7_TABLES = frozenset(_V7_COLUMNS)
_V7_INDEXES = frozenset(
    _V6_INDEXES
    | {
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
    }
)

_V7_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V6_PRIMARY_KEYS,
    "conversations": ("id",),
    "users": ("id",),
    "invite_codes": ("id",),
    "login_sessions": ("id",),
    "memory_corrections": ("owner_id", "entry_key"),
    "memory_exclusions": ("owner_id", "entry_key"),
}

_V7_UNIQUE_SETS = {
    *_V6_UNIQUE_SETS,
    ("username_normalized",),
    ("code_sha256",),
    ("token_sha256",),
}

_V7_FOREIGN_KEYS = {
    *_V6_FOREIGN_KEYS,
    ("owner_id", "users", "id"),
    ("user_id", "users", "id"),
    ("created_by", "users", "id"),
    ("used_by", "users", "id"),
}

_V7_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = dict(_V6_REQUIRED_CHECKS)

# ---------------------------------------------------------------------------
# v8 结构（F013：模型用量、临时额度与每账号执行占用）
# ---------------------------------------------------------------------------

_V8_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V7_COLUMNS,
    "model_usage_events": (
        "id",
        "owner_id",
        "usage_date",
        "created_at",
        "kind",
        "conversation_id",
        "request_id",
    ),
    "model_quota_overrides": (
        "owner_id",
        "daily_requests",
        "daily_images",
        "expires_on",
        "updated_at",
    ),
    "user_active_turns": (
        "owner_id",
        "conversation_id",
        "request_id",
        "lease_token",
        "started_at",
    ),
}

_V8_TABLES = frozenset(_V8_COLUMNS)
_V8_INDEXES = frozenset(
    _V7_INDEXES
    | {
        "model_usage_user_day",
        "model_usage_site_day",
        "user_active_turns_request",
    }
)

_V8_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V7_PRIMARY_KEYS,
    "model_usage_events": ("id",),
    "model_quota_overrides": ("owner_id",),
    "user_active_turns": ("owner_id",),
}

_V8_UNIQUE_SETS = {
    *_V7_UNIQUE_SETS,
    ("lease_token",),
}

_V8_FOREIGN_KEYS = {
    *_V7_FOREIGN_KEYS,
    ("owner_id", "users", "id"),
    ("conversation_id", "conversations", "id"),
}

_V8_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = dict(_V7_REQUIRED_CHECKS)

# ---------------------------------------------------------------------------
# v9 结构（F019 第二阶段：个人资料 PDF、物理页缓存、章节复习清单与清单项）
# ---------------------------------------------------------------------------

_V9_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V8_COLUMNS,
    "personal_materials": (
        "id",
        "owner_id",
        "display_name",
        "stored_name",
        "file_sha256",
        "size_bytes",
        "page_count",
        "status",
        "dedicated_conversation_id",
        "created_at",
        "updated_at",
    ),
    "personal_material_pages": (
        "material_id",
        "page_no",
        "extracted_text",
        "char_count",
        "scanned_suspect",
        "garbled_ratio",
        "formula_warning",
        "parser_version",
        "created_at",
    ),
    "material_review_guides": (
        "id",
        "owner_id",
        "material_id",
        "file_sha256",
        "start_page",
        "end_page",
        "rule_version",
        "course_hint",
        "conversation_id",
        "status",
        "generation_token",
        "readability_json",
        "error_code",
        "error_message",
        "created_at",
        "updated_at",
    ),
    "material_guide_items": (
        "id",
        "guide_id",
        "owner_id",
        "sort_order",
        "category",
        "title",
        "source_excerpt",
        "ai_explanation",
        "practice_prompt",
        "verified_citations_json",
        "created_at",
    ),
    "pending_file_cleanups": (
        "id",
        "root_kind",
        "stored_name",
        "attempts",
        "last_error",
        "created_at",
    ),
}

_V9_TABLES = frozenset(_V9_COLUMNS)
_V9_INDEXES = frozenset(
    _V8_INDEXES
    | {
        "personal_materials_owner",
        "material_review_guides_owner",
        "material_guide_items_guide",
    }
)

_V9_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V8_PRIMARY_KEYS,
    "personal_materials": ("id",),
    "personal_material_pages": ("material_id", "page_no"),
    "material_review_guides": ("id",),
    "material_guide_items": ("id",),
    "pending_file_cleanups": ("id",),
}

_V9_UNIQUE_SETS = {
    *_V8_UNIQUE_SETS,
    ("stored_name",),
    ("owner_id", "material_id", "file_sha256", "start_page", "end_page", "rule_version", "course_hint"),
}

_V9_FOREIGN_KEYS = {
    *_V8_FOREIGN_KEYS,
    ("dedicated_conversation_id", "conversations", "id"),
    ("material_id", "personal_materials", "id"),
    ("guide_id", "material_review_guides", "id"),
}

_V9_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V8_REQUIRED_CHECKS,
    "personal_materials": (
        "statusin('active','deleting')",
        "page_count>=1",
    ),
    "personal_material_pages": (
        "page_no>=1",
        "scanned_suspectin(0,1)",
        "formula_warningin(0,1)",
    ),
    "material_review_guides": (
        "start_page>=1",
        "end_page>=start_page",
        "statusin('generating','ready','failed')",
    ),
    "material_guide_items": (
        "categoryin('concept','formula','method','pitfall')",
    ),
    "pending_file_cleanups": (
        "root_kindin('material','attachment')",
    ),
}

_V10_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V9_COLUMNS,
    "material_artifacts": (
        "id",
        "owner_id",
        "material_id",
        "file_sha256",
        "start_page",
        "end_page",
        "rule_version",
        "course_hint",
        "title",
        "is_sample",
        "status",
        "current_step",
        "generation_token",
        "conversation_id",
        "skeleton_json",
        "notes_html",
        "graph_tree_json",
        "coverage_warnings_json",
        "error_code",
        "error_message",
        "created_at",
        "updated_at",
    ),
    "material_quiz_questions": (
        "id",
        "artifact_id",
        "owner_id",
        "sort_order",
        "kc_id",
        "q_type",
        "stem",
        "options_json",
        "answer_json",
        "explanation",
        "pitfall",
        "cognitive",
        "difficulty",
        "points",
        "source_pages_json",
        "created_at",
    ),
    "material_quiz_attempts": (
        "id",
        "question_id",
        "artifact_id",
        "owner_id",
        "user_answer_json",
        "is_correct",
        "score",
        "max_points",
        "grading_status",
        "evaluation_json",
        "revealed_solution_at",
        "answered_after_revealed",
        "created_at",
        "updated_at",
    ),
    "material_graph_notes": (
        "id",
        "owner_id",
        "material_id",
        "artifact_id",
        "node_id",
        "note_text",
        "updated_at",
    ),
}

_V10_TABLES = frozenset(_V10_COLUMNS)
_V10_INDEXES = frozenset(
    _V9_INDEXES
    | {
        "material_artifacts_owner",
        "material_quiz_questions_artifact",
        "material_quiz_attempts_artifact",
        "material_graph_notes_artifact",
    }
)

_V10_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V9_PRIMARY_KEYS,
    "material_artifacts": ("id",),
    "material_quiz_questions": ("id",),
    "material_quiz_attempts": ("id",),
    "material_graph_notes": ("id",),
}

_V10_UNIQUE_SETS = {
    *_V9_UNIQUE_SETS,
    ("owner_id", "material_id", "file_sha256", "start_page", "end_page", "rule_version", "course_hint"),
    ("owner_id", "question_id"),
    ("owner_id", "artifact_id", "node_id"),
}

_V10_FOREIGN_KEYS = {
    *_V9_FOREIGN_KEYS,
    ("artifact_id", "material_artifacts", "id"),
    ("question_id", "material_quiz_questions", "id"),
}

_V10_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V9_REQUIRED_CHECKS,
    "material_artifacts": (
        "start_page>=1",
        "end_page>=start_page",
        "is_samplein(0,1)",
        "statusin('generating','ready','failed')",
    ),
    "material_quiz_questions": (
        "q_typein('choice','multi','tf','fill','calc','code','short')",
    ),
    "material_quiz_attempts": (
        "grading_statusin('auto_graded','pending_review','evaluated','unanswered')",
        "answered_after_revealedin(0,1)",
    ),
}

# v11（F007 多学科拓展）：扩展 question_selections.question_type 允许解答/证明/判断题。
_V11_COLUMNS: dict[str, tuple[str, ...]] = dict(_V10_COLUMNS)
_V11_TABLES = _V10_TABLES
_V11_INDEXES = _V10_INDEXES
_V11_PRIMARY_KEYS: dict[str, tuple[str, ...]] = dict(_V10_PRIMARY_KEYS)
_V11_UNIQUE_SETS = set(_V10_UNIQUE_SETS)
_V11_FOREIGN_KEYS = set(_V10_FOREIGN_KEYS)
_V11_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V10_REQUIRED_CHECKS,
    "question_selections": (
        "question_typein('choice','fill','code','solve','proof','judge')",
        "answer_reveal_sourcein('view','explain')",
        "activein(0,1)",
    ),
}

# v12（F019 第三阶段）：会话-资料多对多关联与产物分项按需生成状态。
_V12_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V11_COLUMNS,
    "material_artifacts": (
        *_V11_COLUMNS["material_artifacts"],
        "requested_outputs_json",
        "notes_status",
        "notes_error_code",
        "notes_error_message",
        "quiz_status",
        "quiz_error_code",
        "quiz_error_message",
        "graph_status",
        "graph_error_code",
        "graph_error_message",
    ),
    "conversation_materials": (
        "id",
        "owner_id",
        "conversation_id",
        "material_id",
        "created_at",
    ),
}
_V12_TABLES = frozenset(_V12_COLUMNS)
_V12_INDEXES = frozenset(
    _V11_INDEXES
    | {
        "conversation_materials_conv",
        "conversation_materials_mat",
    }
)
_V12_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V11_PRIMARY_KEYS,
    "conversation_materials": ("id",),
}
_V12_UNIQUE_SETS = {
    *_V11_UNIQUE_SETS,
    ("owner_id", "conversation_id", "material_id"),
}
_V12_FOREIGN_KEYS = set(_V11_FOREIGN_KEYS)
_V12_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V11_REQUIRED_CHECKS,
    "material_artifacts": (
        *_V11_REQUIRED_CHECKS["material_artifacts"],
        "notes_statusin('none','generating','ready','failed')",
        "quiz_statusin('none','generating','ready','failed')",
        "graph_statusin('none','generating','ready','failed')",
    ),
}

# v13（F018）：个人 API 配置表、用量来源分离与轮次计费来源记录。
_V13_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V12_COLUMNS,
    "user_model_settings": (
        "owner_id",
        "billing_mode",
        "encrypted_api_key",
        "key_id",
        "key_hint",
        "credential_version",
        "key_updated_at",
        "updated_at",
    ),
    "model_usage_events": (
        *_V12_COLUMNS["model_usage_events"],
        "billing_source",
    ),
    "conversation_turns": (
        *_V12_COLUMNS["conversation_turns"],
        "billing_source",
        "credential_version",
    ),
    "material_review_guides": (
        *_V12_COLUMNS["material_review_guides"],
        "billing_source",
        "credential_version",
    ),
    "material_artifacts": (
        *_V12_COLUMNS["material_artifacts"],
        "billing_source",
        "credential_version",
    ),
    "personal_material_pages": (
        *_V12_COLUMNS["personal_material_pages"],
        "ocr_billing_source",
        "ocr_credential_version",
    ),
}
_V13_TABLES = frozenset(_V13_COLUMNS)
_V13_INDEXES = frozenset(_V12_INDEXES | {"model_usage_source_day"})
_V13_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V12_PRIMARY_KEYS,
    "user_model_settings": ("owner_id",),
}
_V13_UNIQUE_SETS = set(_V12_UNIQUE_SETS)
_V13_FOREIGN_KEYS = set(_V12_FOREIGN_KEYS)
_V13_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V12_REQUIRED_CHECKS,
    "user_model_settings": (
        "billing_modein('platform','personal')",
    ),
    "model_usage_events": (
        "kindin('model_request','image_upload','personal_key_verify')",
        "billing_sourcein('platform','personal')",
    ),
    "conversation_turns": (
        *_V12_REQUIRED_CHECKS["conversation_turns"],
        "billing_sourceisnullorbilling_sourcein('platform','personal')",
    ),
    "material_review_guides": (
        *_V12_REQUIRED_CHECKS["material_review_guides"],
        "billing_sourceisnullorbilling_sourcein('platform','personal')",
    ),
    "material_artifacts": (
        *_V12_REQUIRED_CHECKS["material_artifacts"],
        "billing_sourceisnullorbilling_sourcein('platform','personal')",
    ),
    "personal_material_pages": (
        "ocr_billing_sourceisnullorocr_billing_sourcein('platform','personal')",
    ),
}

# v14（R005）：轻量 Trace、事件时间线与 Pending Action 待确认动作表。
_V14_COLUMNS: dict[str, tuple[str, ...]] = {
    **_V13_COLUMNS,
    "turn_traces": (
        "id",
        "owner_id",
        "conversation_id",
        "request_id",
        "retry_of_request_id",
        "attempt_no",
        "billing_source",
        "scenario_tag",
        "status",
        "failed_stage",
        "error_code",
        "model_calls",
        "input_tokens",
        "output_tokens",
        "cache_hit_tokens",
        "cache_miss_tokens",
        "first_progress_ms",
        "first_delta_ms",
        "total_ms",
        "is_bad_case",
        "bad_case_note",
        "expected_behavior",
        "started_at",
        "finished_at",
    ),
    "turn_trace_events": (
        "id",
        "trace_id",
        "seq",
        "event_type",
        "name",
        "status",
        "reason_code",
        "latency_ms",
        "usage_json",
        "public_meta_json",
        "created_at",
    ),
    "pending_actions": (
        "id",
        "owner_id",
        "conversation_id",
        "turn_request_id",
        "action_type",
        "status",
        "target_ref",
        "target_version",
        "payload_json",
        "editable_fields_json",
        "result_json",
        "idempotency_key",
        "created_at",
        "resolved_at",
    ),
}
_V14_TABLES = frozenset(_V14_COLUMNS)
_V14_INDEXES = frozenset(
    _V13_INDEXES
    | {
        "turn_traces_owner_started",
        "turn_traces_conv_req",
        "turn_trace_events_trace_seq",
        "pending_actions_conv_status",
        "pending_actions_owner_status",
    }
)
_V14_PRIMARY_KEYS: dict[str, tuple[str, ...]] = {
    **_V13_PRIMARY_KEYS,
    "turn_traces": ("id",),
    "turn_trace_events": ("id",),
    "pending_actions": ("id",),
}
_V14_UNIQUE_SETS = {
    *_V13_UNIQUE_SETS,
    ("conversation_id", "request_id", "attempt_no"),
}
_V14_FOREIGN_KEYS = {
    *_V13_FOREIGN_KEYS,
    ("trace_id", "turn_traces", "id"),
}
_V14_REQUIRED_CHECKS: dict[str, tuple[str, ...]] = {
    **_V13_REQUIRED_CHECKS,
    "turn_traces": (
        "statusin('running','completed','failed','interrupted')",
        "billing_sourceisnullorbilling_sourcein('platform','personal')",
        "is_bad_casein(0,1)",
    ),
    "turn_trace_events": (
        "event_typein('stage','llm_call','tool_call','pending_action')",
    ),
    "pending_actions": (
        "action_typein('memory_mutate','material_generate','select_question')",
        "statusin('pending','confirmed','cancelled','expired')",
    ),
}

# ---------------------------------------------------------------------------
# DDL
# ---------------------------------------------------------------------------

_CONVERSATIONS = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_CONVERSATION_TURNS = """
CREATE TABLE IF NOT EXISTS conversation_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    query TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('running', 'completed', 'failed', 'interrupted')),
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    kind TEXT NOT NULL DEFAULT 'query',
    input_json TEXT,
    output_json TEXT,
    problem_id TEXT,
    record_id TEXT,
    UNIQUE (conversation_id, request_id),
    UNIQUE (conversation_id, seq)
)
"""

_TURNS_ONE_RUNNING = """
CREATE UNIQUE INDEX IF NOT EXISTS turns_one_running
    ON conversation_turns(conversation_id)
    WHERE status = 'running'
"""

_TURNS_PROBLEM = """
CREATE INDEX IF NOT EXISTS turns_problem
    ON conversation_turns(problem_id, seq)
"""

_PROBLEMS = """
CREATE TABLE IF NOT EXISTS problems (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    root_problem_id TEXT NOT NULL,
    supersedes_problem_id TEXT,
    version INTEGER NOT NULL CHECK (version >= 1),
    statement_text TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('awaiting_supplement', 'explained')),
    clarity TEXT NOT NULL CHECK (clarity IN ('clear', 'unclear')),
    unclear_points_json TEXT,
    uncertainties_json TEXT,
    source_type TEXT NOT NULL
        CHECK (source_type IN ('none', 'student_text', 'registered_paper')),
    source_text TEXT,
    paper_id TEXT,
    source_title TEXT,
    student_answer_text TEXT,
    solution_text TEXT,
    explanation_json TEXT,
    self_reported_understood INTEGER NOT NULL DEFAULT 0
        CHECK (self_reported_understood IN (0, 1)),
    active INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (conversation_id, root_problem_id, version)
)
"""

_PROBLEMS_ONE_ACTIVE = """
CREATE UNIQUE INDEX IF NOT EXISTS problems_one_active
    ON problems(conversation_id)
    WHERE active = 1
"""

_PROBLEMS_ROOT = """
CREATE INDEX IF NOT EXISTS problems_root
    ON problems(root_problem_id, version)
"""

_ATTACHMENTS = """
CREATE TABLE IF NOT EXISTS attachments (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    stored_name TEXT NOT NULL UNIQUE,
    mime TEXT NOT NULL
        CHECK (mime IN ('image/jpeg', 'image/png', 'image/gif', 'image/webp')),
    width INTEGER NOT NULL CHECK (width > 0),
    height INTEGER NOT NULL CHECK (height > 0),
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
    sha256 TEXT NOT NULL,
    pending INTEGER NOT NULL DEFAULT 1 CHECK (pending IN (0, 1)),
    created_at TEXT NOT NULL
)
"""

_ATTACHMENTS_CONVERSATION = """
CREATE INDEX IF NOT EXISTS attachments_conversation
    ON attachments(conversation_id, created_at)
"""

_ATTACHMENTS_PENDING = """
CREATE INDEX IF NOT EXISTS attachments_pending
    ON attachments(pending, created_at)
"""

_TURN_ATTACHMENTS = """
CREATE TABLE IF NOT EXISTS turn_attachments (
    turn_id INTEGER NOT NULL
        REFERENCES conversation_turns(id) ON DELETE CASCADE,
    attachment_id TEXT NOT NULL
        REFERENCES attachments(id) ON DELETE CASCADE,
    role TEXT NOT NULL
        CHECK (role IN ('statement', 'solution', 'supplement')),
    PRIMARY KEY (turn_id, attachment_id, role)
)
"""

_TURN_ATTACHMENTS_ATTACHMENT = """
CREATE INDEX IF NOT EXISTS turn_attachments_attachment
    ON turn_attachments(attachment_id)
"""

_PROBLEM_ATTACHMENTS = """
CREATE TABLE IF NOT EXISTS problem_attachments (
    problem_id TEXT NOT NULL
        REFERENCES problems(id) ON DELETE CASCADE,
    attachment_id TEXT NOT NULL
        REFERENCES attachments(id) ON DELETE CASCADE,
    role TEXT NOT NULL
        CHECK (role IN ('statement', 'solution', 'supplement')),
    PRIMARY KEY (problem_id, attachment_id, role)
)
"""

_PROBLEM_ATTACHMENTS_ATTACHMENT = """
CREATE INDEX IF NOT EXISTS problem_attachments_attachment
    ON problem_attachments(attachment_id)
"""

_MISTAKE_RECORDS = """
CREATE TABLE IF NOT EXISTS mistake_records (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    problem_id TEXT NOT NULL
        REFERENCES problems(id) ON DELETE CASCADE,
    root_problem_id TEXT NOT NULL,
    problem_version INTEGER NOT NULL CHECK (problem_version >= 1),
    request_id TEXT NOT NULL,
    title TEXT NOT NULL,
    statement_text TEXT NOT NULL,
    student_answer_text TEXT,
    solution_text TEXT,
    source_json TEXT NOT NULL,
    explanation_json TEXT,
    followups_json TEXT,
    feedback_json TEXT,
    self_reported_understood INTEGER NOT NULL DEFAULT 0
        CHECK (self_reported_understood IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (conversation_id, root_problem_id)
)
"""

_MISTAKE_RECORDS_CREATED = """
CREATE INDEX IF NOT EXISTS mistake_records_created
    ON mistake_records(created_at DESC, id ASC)
"""

_MISTAKE_RECORD_ATTACHMENTS = """
CREATE TABLE IF NOT EXISTS mistake_record_attachments (
    record_id TEXT NOT NULL
        REFERENCES mistake_records(id) ON DELETE CASCADE,
    attachment_id TEXT NOT NULL
        REFERENCES attachments(id) ON DELETE CASCADE,
    role TEXT NOT NULL
        CHECK (role IN ('statement', 'solution', 'supplement')),
    PRIMARY KEY (record_id, attachment_id, role)
)
"""

_MISTAKE_RECORD_ATTACHMENTS_ATTACHMENT = """
CREATE INDEX IF NOT EXISTS mistake_record_attachments_attachment
    ON mistake_record_attachments(attachment_id)
"""

_MISTAKE_RECORD_REVISIONS = """
CREATE TABLE IF NOT EXISTS mistake_record_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    record_id TEXT NOT NULL
        REFERENCES mistake_records(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    reason TEXT NOT NULL
        CHECK (reason IN ('correction', 'retutor', 'adopt_problem')),
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (record_id, request_id)
)
"""

_CREATE_V2_STATEMENTS = (
    _CONVERSATIONS,
    _CONVERSATION_TURNS,
    _TURNS_ONE_RUNNING,
    _TURNS_PROBLEM,
    _PROBLEMS,
    _PROBLEMS_ONE_ACTIVE,
    _PROBLEMS_ROOT,
    _ATTACHMENTS,
    _ATTACHMENTS_CONVERSATION,
    _ATTACHMENTS_PENDING,
    _TURN_ATTACHMENTS,
    _TURN_ATTACHMENTS_ATTACHMENT,
    _PROBLEM_ATTACHMENTS,
    _PROBLEM_ATTACHMENTS_ATTACHMENT,
    _MISTAKE_RECORDS,
    _MISTAKE_RECORDS_CREATED,
    _MISTAKE_RECORD_ATTACHMENTS,
    _MISTAKE_RECORD_ATTACHMENTS_ATTACHMENT,
    _MISTAKE_RECORD_REVISIONS,
)

_ALTER_TURN_COLUMNS = (
    "ALTER TABLE conversation_turns ADD COLUMN kind TEXT NOT NULL DEFAULT 'query'",
    "ALTER TABLE conversation_turns ADD COLUMN input_json TEXT",
    "ALTER TABLE conversation_turns ADD COLUMN output_json TEXT",
    "ALTER TABLE conversation_turns ADD COLUMN problem_id TEXT",
    "ALTER TABLE conversation_turns ADD COLUMN record_id TEXT",
)

_MIGRATION_STATEMENTS = (
    *_ALTER_TURN_COLUMNS,
    _TURNS_PROBLEM,
    _PROBLEMS,
    _PROBLEMS_ONE_ACTIVE,
    _PROBLEMS_ROOT,
    _ATTACHMENTS,
    _ATTACHMENTS_CONVERSATION,
    _ATTACHMENTS_PENDING,
    _TURN_ATTACHMENTS,
    _TURN_ATTACHMENTS_ATTACHMENT,
    _PROBLEM_ATTACHMENTS,
    _PROBLEM_ATTACHMENTS_ATTACHMENT,
    _MISTAKE_RECORDS,
    _MISTAKE_RECORDS_CREATED,
    _MISTAKE_RECORD_ATTACHMENTS,
    _MISTAKE_RECORD_ATTACHMENTS_ATTACHMENT,
    _MISTAKE_RECORD_REVISIONS,
)


def _migration_statements() -> tuple[str, ...]:
    """单独成函数，测试可以替换成含失败语句的序列。"""

    return _MIGRATION_STATEMENTS


_CONVERSATION_TURNS_V3 = """
CREATE TABLE IF NOT EXISTS conversation_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    query TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('running', 'completed', 'failed', 'interrupted')),
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    kind TEXT NOT NULL DEFAULT 'query',
    input_json TEXT,
    output_json TEXT,
    problem_id TEXT,
    record_id TEXT,
    exercise_id TEXT,
    UNIQUE (conversation_id, request_id),
    UNIQUE (conversation_id, seq)
)
"""

_CONVERSATION_CONTEXTS = """
CREATE TABLE IF NOT EXISTS conversation_contexts (
    conversation_id TEXT PRIMARY KEY
        REFERENCES conversations(id) ON DELETE CASCADE,
    confirmed_course TEXT,
    active_problem_id TEXT
        REFERENCES problems(id),
    active_exercise_id TEXT
        REFERENCES exercises(id),
    last_suggestions_json TEXT,
    last_action_summary TEXT,
    updated_at TEXT NOT NULL
)
"""

_EXERCISES = """
CREATE TABLE IF NOT EXISTS exercises (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    problem_id TEXT NOT NULL
        REFERENCES problems(id) ON DELETE CASCADE,
    root_problem_id TEXT NOT NULL,
    statement_text TEXT NOT NULL,
    reference_solution_text TEXT NOT NULL,
    knowledge_point TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('pending_answer', 'submitted', 'revealed')),
    student_answer_text TEXT,
    student_solution_text TEXT,
    revealed_solution_at TEXT,
    answered_after_revealed INTEGER NOT NULL DEFAULT 0
        CHECK (answered_after_revealed IN (0, 1)),
    evaluation_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_EXERCISES_CONVERSATION = """
CREATE INDEX IF NOT EXISTS exercises_conversation
    ON exercises(conversation_id, created_at)
"""

_EXERCISES_PROBLEM = """
CREATE INDEX IF NOT EXISTS exercises_problem
    ON exercises(problem_id)
"""

_EXERCISE_ATTACHMENTS = """
CREATE TABLE IF NOT EXISTS exercise_attachments (
    exercise_id TEXT NOT NULL
        REFERENCES exercises(id) ON DELETE CASCADE,
    attachment_id TEXT NOT NULL
        REFERENCES attachments(id) ON DELETE CASCADE,
    role TEXT NOT NULL
        CHECK (role IN ('student_solution', 'student_answer')),
    PRIMARY KEY (exercise_id, attachment_id, role)
)
"""

_EXERCISE_ATTACHMENTS_ATTACHMENT = """
CREATE INDEX IF NOT EXISTS exercise_attachments_attachment
    ON exercise_attachments(attachment_id)
"""

_EXERCISE_ATTEMPTS = """
CREATE TABLE IF NOT EXISTS exercise_attempts (
    id TEXT PRIMARY KEY,
    exercise_id TEXT NOT NULL
        REFERENCES exercises(id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
    kind TEXT NOT NULL
        CHECK (kind IN ('initial', 'supplement', 'correction')),
    student_answer_text TEXT,
    student_solution_text TEXT,
    answered_after_revealed INTEGER NOT NULL DEFAULT 0
        CHECK (answered_after_revealed IN (0, 1)),
    evaluation_json TEXT,
    request_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (exercise_id, attempt_no)
)
"""

_EXERCISE_ATTEMPTS_EXERCISE = """
CREATE INDEX IF NOT EXISTS exercise_attempts_exercise
    ON exercise_attempts(exercise_id, attempt_no)
"""

_EXERCISE_ATTEMPT_ATTACHMENTS = """
CREATE TABLE IF NOT EXISTS exercise_attempt_attachments (
    attempt_id TEXT NOT NULL
        REFERENCES exercise_attempts(id) ON DELETE CASCADE,
    attachment_id TEXT NOT NULL
        REFERENCES attachments(id) ON DELETE CASCADE,
    role TEXT NOT NULL
        CHECK (role IN ('student_solution', 'student_answer')),
    PRIMARY KEY (attempt_id, attachment_id, role)
)
"""

_EXERCISE_ATTEMPT_ATTACHMENTS_ATTACHMENT = """
CREATE INDEX IF NOT EXISTS exercise_attempt_attachments_attachment
    ON exercise_attempt_attachments(attachment_id)
"""

_CREATE_V3_STATEMENTS = (
    _CONVERSATIONS,
    _CONVERSATION_TURNS_V3,
    _TURNS_ONE_RUNNING,
    _TURNS_PROBLEM,
    _PROBLEMS,
    _PROBLEMS_ONE_ACTIVE,
    _PROBLEMS_ROOT,
    _ATTACHMENTS,
    _ATTACHMENTS_CONVERSATION,
    _ATTACHMENTS_PENDING,
    _TURN_ATTACHMENTS,
    _TURN_ATTACHMENTS_ATTACHMENT,
    _PROBLEM_ATTACHMENTS,
    _PROBLEM_ATTACHMENTS_ATTACHMENT,
    _MISTAKE_RECORDS,
    _MISTAKE_RECORDS_CREATED,
    _MISTAKE_RECORD_ATTACHMENTS,
    _MISTAKE_RECORD_ATTACHMENTS_ATTACHMENT,
    _MISTAKE_RECORD_REVISIONS,
    _CONVERSATION_CONTEXTS,
    _EXERCISES,
    _EXERCISES_CONVERSATION,
    _EXERCISES_PROBLEM,
    _EXERCISE_ATTACHMENTS,
    _EXERCISE_ATTACHMENTS_ATTACHMENT,
)

_V3_MIGRATION_STATEMENTS = (
    "ALTER TABLE conversation_turns ADD COLUMN exercise_id TEXT",
    _CONVERSATION_CONTEXTS,
    _EXERCISES,
    _EXERCISES_CONVERSATION,
    _EXERCISES_PROBLEM,
    _EXERCISE_ATTACHMENTS,
    _EXERCISE_ATTACHMENTS_ATTACHMENT,
)


def _v3_migration_statements() -> tuple[str, ...]:
    return _V3_MIGRATION_STATEMENTS


_CREATE_V4_STATEMENTS = (
    *_CREATE_V3_STATEMENTS,
    _EXERCISE_ATTEMPTS,
    _EXERCISE_ATTEMPTS_EXERCISE,
    _EXERCISE_ATTEMPT_ATTACHMENTS,
    _EXERCISE_ATTEMPT_ATTACHMENTS_ATTACHMENT,
)

_V4_MIGRATION_STATEMENTS = (
    _EXERCISE_ATTEMPTS,
    _EXERCISE_ATTEMPTS_EXERCISE,
    _EXERCISE_ATTEMPT_ATTACHMENTS,
    _EXERCISE_ATTEMPT_ATTACHMENTS_ATTACHMENT,
)

# 把 v3 的单份作答快照回填为第 1 次尝试；旧列保留不删，便于只读兼容。
_V4_BACKFILL_ATTEMPTS = """
INSERT OR IGNORE INTO exercise_attempts (
    id, exercise_id, attempt_no, kind,
    student_answer_text, student_solution_text, answered_after_revealed,
    evaluation_json, request_id, created_at, updated_at
)
SELECT
    e.id || '-attempt-1', e.id, 1, 'initial',
    e.student_answer_text, e.student_solution_text, e.answered_after_revealed,
    e.evaluation_json, NULL, e.created_at, e.updated_at
FROM exercises e
WHERE e.student_answer_text IS NOT NULL
   OR e.student_solution_text IS NOT NULL
   OR e.evaluation_json IS NOT NULL
   OR e.answered_after_revealed = 1
   OR EXISTS (
       SELECT 1 FROM exercise_attachments ea WHERE ea.exercise_id = e.id
   )
"""

_V4_BACKFILL_ATTEMPT_ATTACHMENTS = """
INSERT OR IGNORE INTO exercise_attempt_attachments (
    attempt_id, attachment_id, role
)
SELECT e.id || '-attempt-1', ea.attachment_id, ea.role
FROM exercise_attachments ea
JOIN exercises e ON e.id = ea.exercise_id
JOIN exercise_attempts at ON at.id = e.id || '-attempt-1'
"""


def _v4_migration_statements() -> tuple[str, ...]:
    return _V4_MIGRATION_STATEMENTS


# ---------------------------------------------------------------------------
# v5 DDL（F007 P4）
# ---------------------------------------------------------------------------

_QUESTION_SELECTIONS = """
CREATE TABLE IF NOT EXISTS question_selections (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    source_request_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    paper_id TEXT NOT NULL,
    build_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    question_type TEXT NOT NULL CHECK (question_type IN ('choice', 'fill', 'code')),
    number_label TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    problem_id TEXT REFERENCES problems(id) ON DELETE SET NULL,
    answer_revealed_at TEXT,
    answer_reveal_source TEXT CHECK (answer_reveal_source IN ('view', 'explain')),
    active INTEGER NOT NULL DEFAULT 0 CHECK (active IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (conversation_id, request_id, question_id)
)
"""

_QUESTION_SELECTIONS_ONE_ACTIVE = """
CREATE UNIQUE INDEX IF NOT EXISTS question_selections_one_active
    ON question_selections(conversation_id) WHERE active = 1
"""

_QUESTION_SELECTIONS_CONVERSATION = """
CREATE INDEX IF NOT EXISTS question_selections_conversation
    ON question_selections(conversation_id, created_at)
"""

_EXERCISE_QUESTION_SOURCES = """
CREATE TABLE IF NOT EXISTS exercise_question_sources (
    exercise_id TEXT PRIMARY KEY REFERENCES exercises(id) ON DELETE CASCADE,
    question_id TEXT NOT NULL,
    paper_id TEXT NOT NULL,
    build_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    snapshot_json TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

_RECORD_QUESTION_SOURCES = """
CREATE TABLE IF NOT EXISTS record_question_sources (
    record_id TEXT PRIMARY KEY REFERENCES mistake_records(id) ON DELETE CASCADE,
    question_id TEXT NOT NULL,
    paper_id TEXT NOT NULL,
    build_id TEXT NOT NULL,
    source_version TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

_CREATE_V5_STATEMENTS = (
    *_CREATE_V4_STATEMENTS,
    _QUESTION_SELECTIONS,
    _QUESTION_SELECTIONS_ONE_ACTIVE,
    _QUESTION_SELECTIONS_CONVERSATION,
    _EXERCISE_QUESTION_SOURCES,
    _RECORD_QUESTION_SOURCES,
)

_V5_MIGRATION_STATEMENTS = (
    _QUESTION_SELECTIONS,
    _QUESTION_SELECTIONS_ONE_ACTIVE,
    _QUESTION_SELECTIONS_CONVERSATION,
    _EXERCISE_QUESTION_SOURCES,
    _RECORD_QUESTION_SOURCES,
)

# ---------------------------------------------------------------------------
# v6 DDL（F009 学习记忆）
# ---------------------------------------------------------------------------

_MEMORY_CORRECTIONS = """
CREATE TABLE IF NOT EXISTS memory_corrections (
    entry_key TEXT PRIMARY KEY,
    course TEXT,
    knowledge_point TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_MEMORY_EXCLUSIONS = """
CREATE TABLE IF NOT EXISTS memory_exclusions (
    entry_key TEXT PRIMARY KEY,
    reason TEXT,
    created_at TEXT NOT NULL
)
"""

_CREATE_V6_STATEMENTS = (
    *_CREATE_V5_STATEMENTS,
    _MEMORY_CORRECTIONS,
    _MEMORY_EXCLUSIONS,
)

_V6_MIGRATION_STATEMENTS = (
    _MEMORY_CORRECTIONS,
    _MEMORY_EXCLUSIONS,
)


def _v6_migration_statements() -> tuple[str, ...]:
    return _V6_MIGRATION_STATEMENTS


def _v5_migration_statements() -> tuple[str, ...]:
    return _V5_MIGRATION_STATEMENTS


# ---------------------------------------------------------------------------
# v7 DDL（F012 账号与归属）
# ---------------------------------------------------------------------------

_USERS = """
CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    username_normalized TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    disabled_at TEXT
)
"""

_USERS_USERNAME = """
CREATE UNIQUE INDEX IF NOT EXISTS users_username
    ON users(username_normalized)
"""

_INVITE_CODES = """
CREATE TABLE IF NOT EXISTS invite_codes (
    id TEXT PRIMARY KEY,
    code_sha256 TEXT NOT NULL,
    label TEXT,
    created_by TEXT REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT,
    used_at TEXT,
    used_by TEXT REFERENCES users(id),
    CHECK (used_at IS NULL OR used_by IS NOT NULL)
)
"""

_INVITE_CODES_CODE = """
CREATE UNIQUE INDEX IF NOT EXISTS invite_codes_code
    ON invite_codes(code_sha256)
"""

_LOGIN_SESSIONS = """
CREATE TABLE IF NOT EXISTS login_sessions (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT
)
"""

_LOGIN_SESSIONS_TOKEN = """
CREATE UNIQUE INDEX IF NOT EXISTS login_sessions_token
    ON login_sessions(token_sha256)
"""

_LOGIN_SESSIONS_USER = """
CREATE INDEX IF NOT EXISTS login_sessions_user
    ON login_sessions(user_id, expires_at)
"""

_CONVERSATIONS_V7 = """
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    owner_id TEXT REFERENCES users(id)
)
"""

_CONVERSATIONS_OWNER = """
CREATE INDEX IF NOT EXISTS conversations_owner
    ON conversations(owner_id, updated_at DESC)
"""

_MEMORY_CORRECTIONS_V7 = """
CREATE TABLE IF NOT EXISTS memory_corrections (
    owner_id TEXT NOT NULL REFERENCES users(id),
    entry_key TEXT NOT NULL,
    course TEXT,
    knowledge_point TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, entry_key)
)
"""

_MEMORY_EXCLUSIONS_V7 = """
CREATE TABLE IF NOT EXISTS memory_exclusions (
    owner_id TEXT NOT NULL REFERENCES users(id),
    entry_key TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, entry_key)
)
"""

_MEMORY_CORRECTIONS_V7_TMP = """
CREATE TABLE memory_corrections_v7 (
    owner_id TEXT NOT NULL REFERENCES users(id),
    entry_key TEXT NOT NULL,
    course TEXT,
    knowledge_point TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, entry_key)
)
"""

_MEMORY_EXCLUSIONS_V7_TMP = """
CREATE TABLE memory_exclusions_v7 (
    owner_id TEXT NOT NULL REFERENCES users(id),
    entry_key TEXT NOT NULL,
    reason TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_id, entry_key)
)
"""

_CREATE_V7_STATEMENTS = (
    _USERS,
    _USERS_USERNAME,
    _INVITE_CODES,
    _INVITE_CODES_CODE,
    _LOGIN_SESSIONS,
    _LOGIN_SESSIONS_TOKEN,
    _LOGIN_SESSIONS_USER,
    _CONVERSATIONS_V7,
    _CONVERSATIONS_OWNER,
    *(
        statement
        for statement in _CREATE_V6_STATEMENTS
        if statement
        not in {
            _CONVERSATIONS,
            _MEMORY_CORRECTIONS,
            _MEMORY_EXCLUSIONS,
        }
    ),
    _MEMORY_CORRECTIONS_V7,
    _MEMORY_EXCLUSIONS_V7,
)

_V7_MIGRATION_STATEMENTS = (
    _USERS,
    _USERS_USERNAME,
    _INVITE_CODES,
    _INVITE_CODES_CODE,
    _LOGIN_SESSIONS,
    _LOGIN_SESSIONS_TOKEN,
    _LOGIN_SESSIONS_USER,
    "ALTER TABLE conversations ADD COLUMN owner_id TEXT REFERENCES users(id)",
    _CONVERSATIONS_OWNER,
)


def _v7_migration_statements() -> tuple[str, ...]:
    return _V7_MIGRATION_STATEMENTS


# ---------------------------------------------------------------------------
# v8 DDL（F013 用量）
# ---------------------------------------------------------------------------

_MODEL_USAGE_EVENTS = """
CREATE TABLE IF NOT EXISTS model_usage_events (
    id INTEGER PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    usage_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('model_request', 'image_upload')),
    conversation_id TEXT,
    request_id TEXT
)
"""

_MODEL_USAGE_USER_DAY = """
CREATE INDEX IF NOT EXISTS model_usage_user_day
    ON model_usage_events(owner_id, usage_date, kind)
"""

_MODEL_USAGE_SITE_DAY = """
CREATE INDEX IF NOT EXISTS model_usage_site_day
    ON model_usage_events(usage_date, kind)
"""

_MODEL_QUOTA_OVERRIDES = """
CREATE TABLE IF NOT EXISTS model_quota_overrides (
    owner_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    daily_requests INTEGER CHECK (daily_requests IS NULL OR daily_requests >= 0),
    daily_images INTEGER CHECK (daily_images IS NULL OR daily_images >= 0),
    expires_on TEXT,
    updated_at TEXT NOT NULL
)
"""

_USER_ACTIVE_TURNS = """
CREATE TABLE IF NOT EXISTS user_active_turns (
    owner_id TEXT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    lease_token TEXT NOT NULL UNIQUE,
    started_at TEXT NOT NULL
)
"""

_USER_ACTIVE_TURNS_REQUEST = """
CREATE INDEX IF NOT EXISTS user_active_turns_request
    ON user_active_turns(request_id)
"""

_CREATE_V8_STATEMENTS = (
    *_CREATE_V7_STATEMENTS,
    _MODEL_USAGE_EVENTS,
    _MODEL_USAGE_USER_DAY,
    _MODEL_USAGE_SITE_DAY,
    _MODEL_QUOTA_OVERRIDES,
    _USER_ACTIVE_TURNS,
    _USER_ACTIVE_TURNS_REQUEST,
)

_V8_MIGRATION_STATEMENTS = (
    _MODEL_USAGE_EVENTS,
    _MODEL_USAGE_USER_DAY,
    _MODEL_USAGE_SITE_DAY,
    _MODEL_QUOTA_OVERRIDES,
    _USER_ACTIVE_TURNS,
    _USER_ACTIVE_TURNS_REQUEST,
)


def _v8_migration_statements() -> tuple[str, ...]:
    return _V8_MIGRATION_STATEMENTS


# ---------------------------------------------------------------------------
# v9 DDL（F019 第二阶段：个人资料）
# ---------------------------------------------------------------------------

_PERSONAL_MATERIALS = """
CREATE TABLE IF NOT EXISTS personal_materials (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    display_name TEXT NOT NULL,
    stored_name TEXT NOT NULL UNIQUE,
    file_sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes > 0),
    page_count INTEGER NOT NULL CHECK (page_count >= 1),
    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'deleting')),
    dedicated_conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_PERSONAL_MATERIALS_OWNER = """
CREATE INDEX IF NOT EXISTS personal_materials_owner
    ON personal_materials(owner_id, created_at DESC)
"""

_PERSONAL_MATERIAL_PAGES = """
CREATE TABLE IF NOT EXISTS personal_material_pages (
    material_id TEXT NOT NULL
        REFERENCES personal_materials(id) ON DELETE CASCADE,
    page_no INTEGER NOT NULL CHECK (page_no >= 1),
    extracted_text TEXT NOT NULL,
    char_count INTEGER NOT NULL CHECK (char_count >= 0),
    scanned_suspect INTEGER NOT NULL DEFAULT 0
        CHECK (scanned_suspect IN (0, 1)),
    garbled_ratio REAL NOT NULL DEFAULT 0.0,
    formula_warning INTEGER NOT NULL DEFAULT 0
        CHECK (formula_warning IN (0, 1)),
    parser_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (material_id, page_no)
)
"""

_MATERIAL_REVIEW_GUIDES = """
CREATE TABLE IF NOT EXISTS material_review_guides (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    material_id TEXT NOT NULL
        REFERENCES personal_materials(id) ON DELETE CASCADE,
    file_sha256 TEXT NOT NULL,
    start_page INTEGER NOT NULL CHECK (start_page >= 1),
    end_page INTEGER NOT NULL CHECK (end_page >= start_page),
    rule_version TEXT NOT NULL,
    course_hint TEXT NOT NULL DEFAULT '',
    conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
    status TEXT NOT NULL
        CHECK (status IN ('generating', 'ready', 'failed')),
    generation_token TEXT NOT NULL,
    readability_json TEXT NOT NULL,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (owner_id, material_id, file_sha256, start_page, end_page, rule_version, course_hint)
)
"""

_MATERIAL_REVIEW_GUIDES_OWNER = """
CREATE INDEX IF NOT EXISTS material_review_guides_owner
    ON material_review_guides(owner_id, material_id, created_at DESC)
"""

_MATERIAL_GUIDE_ITEMS = """
CREATE TABLE IF NOT EXISTS material_guide_items (
    id TEXT PRIMARY KEY,
    guide_id TEXT NOT NULL
        REFERENCES material_review_guides(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL CHECK (sort_order >= 0),
    category TEXT NOT NULL
        CHECK (category IN ('concept', 'formula', 'method', 'pitfall')),
    title TEXT NOT NULL,
    source_excerpt TEXT NOT NULL,
    ai_explanation TEXT NOT NULL,
    practice_prompt TEXT NOT NULL,
    verified_citations_json TEXT NOT NULL,
    created_at TEXT NOT NULL
)
"""

_MATERIAL_GUIDE_ITEMS_GUIDE = """
CREATE INDEX IF NOT EXISTS material_guide_items_guide
    ON material_guide_items(guide_id, sort_order ASC)
"""

_PENDING_FILE_CLEANUPS = """
CREATE TABLE IF NOT EXISTS pending_file_cleanups (
    id TEXT PRIMARY KEY,
    root_kind TEXT NOT NULL CHECK (root_kind IN ('material', 'attachment')),
    stored_name TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL
)
"""

_CREATE_V9_STATEMENTS = (
    *_CREATE_V8_STATEMENTS,
    _PERSONAL_MATERIALS,
    _PERSONAL_MATERIALS_OWNER,
    _PERSONAL_MATERIAL_PAGES,
    _MATERIAL_REVIEW_GUIDES,
    _MATERIAL_REVIEW_GUIDES_OWNER,
    _MATERIAL_GUIDE_ITEMS,
    _MATERIAL_GUIDE_ITEMS_GUIDE,
    _PENDING_FILE_CLEANUPS,
)

_V9_MIGRATION_STATEMENTS = (
    _PERSONAL_MATERIALS,
    _PERSONAL_MATERIALS_OWNER,
    _PERSONAL_MATERIAL_PAGES,
    _MATERIAL_REVIEW_GUIDES,
    _MATERIAL_REVIEW_GUIDES_OWNER,
    _MATERIAL_GUIDE_ITEMS,
    _MATERIAL_GUIDE_ITEMS_GUIDE,
    _PENDING_FILE_CLEANUPS,
)


def _v9_migration_statements() -> tuple[str, ...]:
    return _V9_MIGRATION_STATEMENTS


_MATERIAL_ARTIFACTS = """
CREATE TABLE IF NOT EXISTS material_artifacts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL
        REFERENCES users(id) ON DELETE CASCADE,
    material_id TEXT NOT NULL
        REFERENCES personal_materials(id) ON DELETE CASCADE,
    file_sha256 TEXT NOT NULL,
    start_page INTEGER NOT NULL CHECK (start_page >= 1),
    end_page INTEGER NOT NULL CHECK (end_page >= start_page),
    rule_version TEXT NOT NULL,
    course_hint TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    is_sample INTEGER NOT NULL DEFAULT 0 CHECK (is_sample IN (0, 1)),
    status TEXT NOT NULL
        CHECK (status IN ('generating', 'ready', 'failed')),
    current_step TEXT NOT NULL DEFAULT 'pending',
    generation_token TEXT,
    conversation_id TEXT
        REFERENCES conversations(id) ON DELETE SET NULL,
    skeleton_json TEXT,
    notes_html TEXT,
    graph_tree_json TEXT,
    coverage_warnings_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (owner_id, material_id, file_sha256, start_page, end_page, rule_version, course_hint)
)
"""

_MATERIAL_ARTIFACTS_OWNER = """
CREATE INDEX IF NOT EXISTS material_artifacts_owner
    ON material_artifacts(owner_id, material_id, updated_at DESC)
"""

_MATERIAL_QUIZ_QUESTIONS = """
CREATE TABLE IF NOT EXISTS material_quiz_questions (
    id TEXT PRIMARY KEY,
    artifact_id TEXT NOT NULL
        REFERENCES material_artifacts(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL
        REFERENCES users(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL,
    kc_id TEXT NOT NULL DEFAULT '',
    q_type TEXT NOT NULL
        CHECK (q_type IN ('choice', 'multi', 'tf', 'fill', 'calc', 'code', 'short')),
    stem TEXT NOT NULL,
    options_json TEXT,
    answer_json TEXT NOT NULL,
    explanation TEXT NOT NULL DEFAULT '',
    pitfall TEXT NOT NULL DEFAULT '',
    cognitive TEXT NOT NULL DEFAULT '',
    difficulty TEXT NOT NULL DEFAULT '',
    points REAL NOT NULL DEFAULT 5,
    source_pages_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL
)
"""

_MATERIAL_QUIZ_QUESTIONS_ARTIFACT = """
CREATE INDEX IF NOT EXISTS material_quiz_questions_artifact
    ON material_quiz_questions(artifact_id, sort_order)
"""

_MATERIAL_QUIZ_ATTEMPTS = """
CREATE TABLE IF NOT EXISTS material_quiz_attempts (
    id TEXT PRIMARY KEY,
    question_id TEXT NOT NULL
        REFERENCES material_quiz_questions(id) ON DELETE CASCADE,
    artifact_id TEXT NOT NULL
        REFERENCES material_artifacts(id) ON DELETE CASCADE,
    owner_id TEXT NOT NULL
        REFERENCES users(id) ON DELETE CASCADE,
    user_answer_json TEXT,
    is_correct INTEGER CHECK (is_correct IS NULL OR is_correct IN (0, 1)),
    score REAL,
    max_points REAL NOT NULL,
    grading_status TEXT NOT NULL
        CHECK (grading_status IN ('auto_graded', 'pending_review', 'evaluated', 'unanswered')),
    evaluation_json TEXT,
    revealed_solution_at TEXT,
    answered_after_revealed INTEGER NOT NULL DEFAULT 0 CHECK (answered_after_revealed IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (owner_id, question_id)
)
"""

_MATERIAL_QUIZ_ATTEMPTS_ARTIFACT = """
CREATE INDEX IF NOT EXISTS material_quiz_attempts_artifact
    ON material_quiz_attempts(owner_id, artifact_id, question_id)
"""

_MATERIAL_GRAPH_NOTES = """
CREATE TABLE IF NOT EXISTS material_graph_notes (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL
        REFERENCES users(id) ON DELETE CASCADE,
    material_id TEXT NOT NULL
        REFERENCES personal_materials(id) ON DELETE CASCADE,
    artifact_id TEXT NOT NULL
        REFERENCES material_artifacts(id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    note_text TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE (owner_id, artifact_id, node_id)
)
"""

_MATERIAL_GRAPH_NOTES_ARTIFACT = """
CREATE INDEX IF NOT EXISTS material_graph_notes_artifact
    ON material_graph_notes(owner_id, artifact_id, node_id)
"""

_V10_MIGRATION_STATEMENTS = (
    _MATERIAL_ARTIFACTS,
    _MATERIAL_ARTIFACTS_OWNER,
    _MATERIAL_QUIZ_QUESTIONS,
    _MATERIAL_QUIZ_QUESTIONS_ARTIFACT,
    _MATERIAL_QUIZ_ATTEMPTS,
    _MATERIAL_QUIZ_ATTEMPTS_ARTIFACT,
    _MATERIAL_GRAPH_NOTES,
    _MATERIAL_GRAPH_NOTES_ARTIFACT,
)

_CREATE_V10_STATEMENTS = (
    *_CREATE_V9_STATEMENTS,
    *_V10_MIGRATION_STATEMENTS,
)

_QUESTION_SELECTIONS_V11 = _QUESTION_SELECTIONS.replace(
    "CHECK (question_type IN ('choice', 'fill', 'code'))",
    "CHECK (question_type IN ('choice', 'fill', 'code', 'solve', 'proof', 'judge'))",
)

_CREATE_V11_STATEMENTS = tuple(
    _QUESTION_SELECTIONS_V11 if stmt is _QUESTION_SELECTIONS else stmt
    for stmt in _CREATE_V10_STATEMENTS
)


_MATERIAL_ARTIFACTS_V12 = """
CREATE TABLE IF NOT EXISTS material_artifacts (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL
        REFERENCES users(id) ON DELETE CASCADE,
    material_id TEXT NOT NULL
        REFERENCES personal_materials(id) ON DELETE CASCADE,
    file_sha256 TEXT NOT NULL,
    start_page INTEGER NOT NULL CHECK (start_page >= 1),
    end_page INTEGER NOT NULL CHECK (end_page >= start_page),
    rule_version TEXT NOT NULL,
    course_hint TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    is_sample INTEGER NOT NULL DEFAULT 0 CHECK (is_sample IN (0, 1)),
    status TEXT NOT NULL
        CHECK (status IN ('generating', 'ready', 'failed')),
    current_step TEXT NOT NULL DEFAULT 'pending',
    generation_token TEXT,
    conversation_id TEXT
        REFERENCES conversations(id) ON DELETE SET NULL,
    skeleton_json TEXT,
    notes_html TEXT,
    graph_tree_json TEXT,
    coverage_warnings_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    requested_outputs_json TEXT NOT NULL DEFAULT '["notes","quiz","graph"]',
    notes_status TEXT NOT NULL DEFAULT 'none'
        CHECK (notes_status IN ('none', 'generating', 'ready', 'failed')),
    notes_error_code TEXT,
    notes_error_message TEXT,
    quiz_status TEXT NOT NULL DEFAULT 'none'
        CHECK (quiz_status IN ('none', 'generating', 'ready', 'failed')),
    quiz_error_code TEXT,
    quiz_error_message TEXT,
    graph_status TEXT NOT NULL DEFAULT 'none'
        CHECK (graph_status IN ('none', 'generating', 'ready', 'failed')),
    graph_error_code TEXT,
    graph_error_message TEXT,
    UNIQUE (owner_id, material_id, file_sha256, start_page, end_page, rule_version, course_hint)
)
"""

_CONVERSATION_MATERIALS = """
CREATE TABLE IF NOT EXISTS conversation_materials (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL
        REFERENCES users(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    material_id TEXT NOT NULL
        REFERENCES personal_materials(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    UNIQUE (owner_id, conversation_id, material_id)
)
"""

_CONVERSATION_MATERIALS_CONV = """
CREATE INDEX IF NOT EXISTS conversation_materials_conv
    ON conversation_materials(owner_id, conversation_id, created_at DESC)
"""

_CONVERSATION_MATERIALS_MAT = """
CREATE INDEX IF NOT EXISTS conversation_materials_mat
    ON conversation_materials(owner_id, material_id)
"""

_CREATE_V12_STATEMENTS = (
    *(
        _MATERIAL_ARTIFACTS_V12 if stmt is _MATERIAL_ARTIFACTS else stmt
        for stmt in _CREATE_V11_STATEMENTS
    ),
    _CONVERSATION_MATERIALS,
    _CONVERSATION_MATERIALS_CONV,
    _CONVERSATION_MATERIALS_MAT,
)

_V12_ALTER_MATERIAL_ARTIFACTS = (
    "ALTER TABLE material_artifacts ADD COLUMN requested_outputs_json TEXT NOT NULL DEFAULT '[\"notes\",\"quiz\",\"graph\"]'",
    "ALTER TABLE material_artifacts ADD COLUMN notes_status TEXT NOT NULL DEFAULT 'none' CHECK (notes_status IN ('none', 'generating', 'ready', 'failed'))",
    "ALTER TABLE material_artifacts ADD COLUMN notes_error_code TEXT",
    "ALTER TABLE material_artifacts ADD COLUMN notes_error_message TEXT",
    "ALTER TABLE material_artifacts ADD COLUMN quiz_status TEXT NOT NULL DEFAULT 'none' CHECK (quiz_status IN ('none', 'generating', 'ready', 'failed'))",
    "ALTER TABLE material_artifacts ADD COLUMN quiz_error_code TEXT",
    "ALTER TABLE material_artifacts ADD COLUMN quiz_error_message TEXT",
    "ALTER TABLE material_artifacts ADD COLUMN graph_status TEXT NOT NULL DEFAULT 'none' CHECK (graph_status IN ('none', 'generating', 'ready', 'failed'))",
    "ALTER TABLE material_artifacts ADD COLUMN graph_error_code TEXT",
    "ALTER TABLE material_artifacts ADD COLUMN graph_error_message TEXT",
)

# ---------------------------------------------------------------------------
# v13 DDL（F018：个人 API 接入与计费来源隔离）
# ---------------------------------------------------------------------------

_USER_MODEL_SETTINGS = """
CREATE TABLE IF NOT EXISTS user_model_settings (
    owner_id TEXT PRIMARY KEY
        REFERENCES users(id) ON DELETE CASCADE,
    billing_mode TEXT NOT NULL DEFAULT 'platform'
        CHECK (billing_mode IN ('platform', 'personal')),
    encrypted_api_key TEXT,
    key_id TEXT,
    key_hint TEXT,
    credential_version INTEGER NOT NULL DEFAULT 0,
    key_updated_at TEXT,
    updated_at TEXT NOT NULL
)
"""

_MODEL_USAGE_EVENTS_V13 = """
CREATE TABLE IF NOT EXISTS model_usage_events (
    id INTEGER PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    usage_date TEXT NOT NULL,
    created_at TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('model_request', 'image_upload', 'personal_key_verify')),
    conversation_id TEXT,
    request_id TEXT,
    billing_source TEXT NOT NULL DEFAULT 'platform'
        CHECK (billing_source IN ('platform', 'personal'))
)
"""

_MODEL_USAGE_SOURCE_DAY = """
CREATE INDEX IF NOT EXISTS model_usage_source_day
    ON model_usage_events(owner_id, billing_source, usage_date, kind)
"""

_CONVERSATION_TURNS_V13 = """
CREATE TABLE IF NOT EXISTS conversation_turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    query TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('running', 'completed', 'failed', 'interrupted')),
    result_json TEXT,
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    kind TEXT NOT NULL DEFAULT 'query',
    input_json TEXT,
    output_json TEXT,
    problem_id TEXT,
    record_id TEXT,
    exercise_id TEXT,
    billing_source TEXT
        CHECK (billing_source IS NULL OR billing_source IN ('platform', 'personal')),
    credential_version INTEGER,
    UNIQUE (conversation_id, request_id),
    UNIQUE (conversation_id, seq)
)
"""

_CREATE_V13_STATEMENTS = (
    *(
        _CONVERSATION_TURNS_V13
        if stmt is _CONVERSATION_TURNS_V3
        else (_MODEL_USAGE_EVENTS_V13 if stmt is _MODEL_USAGE_EVENTS else stmt)
        for stmt in _CREATE_V12_STATEMENTS
    ),
    _MODEL_USAGE_SOURCE_DAY,
    _USER_MODEL_SETTINGS,
)

_V13_ALTER_MATERIAL_TABLES = (
    "ALTER TABLE material_review_guides ADD COLUMN billing_source TEXT CHECK (billing_source IS NULL OR billing_source IN ('platform', 'personal'))",
    "ALTER TABLE material_review_guides ADD COLUMN credential_version INTEGER",
    "ALTER TABLE material_artifacts ADD COLUMN billing_source TEXT CHECK (billing_source IS NULL OR billing_source IN ('platform', 'personal'))",
    "ALTER TABLE material_artifacts ADD COLUMN credential_version INTEGER",
    "ALTER TABLE personal_material_pages ADD COLUMN ocr_billing_source TEXT CHECK (ocr_billing_source IS NULL OR ocr_billing_source IN ('platform', 'personal'))",
    "ALTER TABLE personal_material_pages ADD COLUMN ocr_credential_version INTEGER",
)

_V13_ALTER_CONVERSATION_TURNS = (
    "ALTER TABLE conversation_turns ADD COLUMN billing_source TEXT CHECK (billing_source IS NULL OR billing_source IN ('platform', 'personal'))",
    "ALTER TABLE conversation_turns ADD COLUMN credential_version INTEGER",
    *_V13_ALTER_MATERIAL_TABLES,
)

_TURN_TRACES = """
CREATE TABLE IF NOT EXISTS turn_traces (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    request_id TEXT NOT NULL,
    retry_of_request_id TEXT,
    attempt_no INTEGER NOT NULL DEFAULT 1,
    billing_source TEXT
        CHECK (billing_source IS NULL OR billing_source IN ('platform', 'personal')),
    scenario_tag TEXT,
    status TEXT NOT NULL
        CHECK (status IN ('running', 'completed', 'failed', 'interrupted')),
    failed_stage TEXT,
    error_code TEXT,
    model_calls INTEGER NOT NULL DEFAULT 0,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cache_hit_tokens INTEGER,
    cache_miss_tokens INTEGER,
    first_progress_ms INTEGER,
    first_delta_ms INTEGER,
    total_ms INTEGER,
    is_bad_case INTEGER NOT NULL DEFAULT 0 CHECK (is_bad_case IN (0, 1)),
    bad_case_note TEXT,
    expected_behavior TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    UNIQUE (conversation_id, request_id, attempt_no)
)
"""

_TURN_TRACES_OWNER_STARTED = """
CREATE INDEX IF NOT EXISTS turn_traces_owner_started
    ON turn_traces(owner_id, started_at DESC)
"""

_TURN_TRACES_CONV_REQ = """
CREATE INDEX IF NOT EXISTS turn_traces_conv_req
    ON turn_traces(conversation_id, request_id, attempt_no DESC)
"""

_TURN_TRACE_EVENTS = """
CREATE TABLE IF NOT EXISTS turn_trace_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT NOT NULL
        REFERENCES turn_traces(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    event_type TEXT NOT NULL
        CHECK (event_type IN ('stage', 'llm_call', 'tool_call', 'pending_action')),
    name TEXT NOT NULL,
    status TEXT NOT NULL,
    reason_code TEXT,
    latency_ms INTEGER,
    usage_json TEXT,
    public_meta_json TEXT,
    created_at TEXT NOT NULL
)
"""

_TURN_TRACE_EVENTS_TRACE_SEQ = """
CREATE INDEX IF NOT EXISTS turn_trace_events_trace_seq
    ON turn_trace_events(trace_id, seq ASC)
"""

_PENDING_ACTIONS = """
CREATE TABLE IF NOT EXISTS pending_actions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    turn_request_id TEXT NOT NULL,
    action_type TEXT NOT NULL
        CHECK (action_type IN ('memory_mutate', 'material_generate', 'select_question')),
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'confirmed', 'cancelled', 'expired')),
    target_ref TEXT,
    target_version TEXT,
    payload_json TEXT NOT NULL,
    editable_fields_json TEXT NOT NULL,
    result_json TEXT,
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
)
"""

_PENDING_ACTIONS_CONV_STATUS = """
CREATE INDEX IF NOT EXISTS pending_actions_conv_status
    ON pending_actions(conversation_id, status, created_at DESC)
"""

_PENDING_ACTIONS_OWNER_STATUS = """
CREATE INDEX IF NOT EXISTS pending_actions_owner_status
    ON pending_actions(owner_id, status, created_at DESC)
"""

_V14_NEW_STATEMENTS = (
    _TURN_TRACES,
    _TURN_TRACES_OWNER_STARTED,
    _TURN_TRACES_CONV_REQ,
    _TURN_TRACE_EVENTS,
    _TURN_TRACE_EVENTS_TRACE_SEQ,
    _PENDING_ACTIONS,
    _PENDING_ACTIONS_CONV_STATUS,
    _PENDING_ACTIONS_OWNER_STATUS,
)

_CREATE_V14_STATEMENTS = (
    *_CREATE_V13_STATEMENTS,
    *_V14_NEW_STATEMENTS,
)

_V15_NEW_STATEMENTS = (
    "ALTER TABLE users ADD COLUMN email TEXT CHECK (email IS NULL OR email = lower(email))",
    "ALTER TABLE users ADD COLUMN email_verified_at TEXT "
    "CHECK ((email IS NULL) = (email_verified_at IS NULL))",
    "ALTER TABLE users ADD COLUMN account_tier TEXT NOT NULL DEFAULT 'invited' "
    "CHECK (account_tier IN ('standard', 'invited'))",
    "CREATE UNIQUE INDEX users_email ON users(email) WHERE email IS NOT NULL",
    """
    CREATE TABLE email_verification_codes (
        id TEXT PRIMARY KEY,
        email TEXT NOT NULL,
        purpose TEXT NOT NULL CHECK (purpose IN ('register', 'reset', 'bind')),
        user_id TEXT REFERENCES users(id) ON DELETE CASCADE,
        code_digest TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        expires_at INTEGER NOT NULL,
        sent_at INTEGER,
        used_at INTEGER,
        failed_attempts INTEGER NOT NULL DEFAULT 0 CHECK (failed_attempts >= 0),
        CHECK ((purpose = 'register' AND user_id IS NULL) OR
               (purpose IN ('reset', 'bind') AND user_id IS NOT NULL))
    )
    """,
    "CREATE INDEX email_codes_target ON email_verification_codes(email, purpose, user_id, created_at DESC)",
    "CREATE INDEX email_codes_expires ON email_verification_codes(expires_at)",
    """
    CREATE TABLE auth_rate_events (
        id INTEGER PRIMARY KEY,
        bucket TEXT NOT NULL,
        key_digest TEXT NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX auth_rate_bucket ON auth_rate_events(bucket, key_digest, created_at)",
    "CREATE INDEX auth_rate_created ON auth_rate_events(created_at)",
)

_V15_COLUMNS = {
    **_V14_COLUMNS,
    "users": (*_V14_COLUMNS["users"], "email", "email_verified_at", "account_tier"),
    "email_verification_codes": (
        "id", "email", "purpose", "user_id", "code_digest", "created_at", "expires_at", "sent_at",
        "used_at", "failed_attempts",
    ),
    "auth_rate_events": ("id", "bucket", "key_digest", "created_at"),
}
_V15_INDEXES = _V14_INDEXES | {
    "users_email", "email_codes_target", "email_codes_expires", "auth_rate_bucket", "auth_rate_created",
}
_V15_PRIMARY_KEYS = {**_V14_PRIMARY_KEYS, "email_verification_codes": ("id",), "auth_rate_events": ("id",)}
_V15_FOREIGN_KEYS = _V14_FOREIGN_KEYS | {("user_id", "users", "id")}
_V15_REQUIRED_CHECKS = {
    **_V14_REQUIRED_CHECKS,
    "users": (
        *_V14_REQUIRED_CHECKS.get("users", ()),
        "check(emailisnulloremail=lower(email))", "check((emailisnull)=(email_verified_atisnull))",
        "check(account_tierin('standard','invited'))",
    ),
    "email_verification_codes": (
        "referencesusers(id)ondeletecascade", "check(purposein('register','reset','bind'))",
        "check(failed_attempts>=0)",
    ),
}

# ---------------------------------------------------------------------------
# v16 结构（R008 A：会话语义压缩摘要持久化）
# ---------------------------------------------------------------------------

_V16_NEW_STATEMENTS = (
    """
    CREATE TABLE conversation_context_summaries (
        conversation_id TEXT PRIMARY KEY REFERENCES conversations(id) ON DELETE CASCADE,
        owner_id TEXT NOT NULL REFERENCES users(id),
        summary_version INTEGER NOT NULL CHECK (summary_version >= 1),
        covered_until_seq INTEGER NOT NULL CHECK (covered_until_seq >= 1),
        covered_until_request_id TEXT NOT NULL,
        source_fingerprint TEXT NOT NULL,
        summary_json TEXT NOT NULL,
        summary_text TEXT NOT NULL,
        compressed_turns_count INTEGER NOT NULL CHECK (compressed_turns_count >= 1),
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX conversation_context_summaries_owner ON conversation_context_summaries(owner_id, conversation_id)",
)

_V16_COLUMNS = {
    **_V15_COLUMNS,
    "conversation_context_summaries": (
        "conversation_id",
        "owner_id",
        "summary_version",
        "covered_until_seq",
        "covered_until_request_id",
        "source_fingerprint",
        "summary_json",
        "summary_text",
        "compressed_turns_count",
        "created_at",
        "updated_at",
    ),
}
_V16_INDEXES = _V15_INDEXES | {"conversation_context_summaries_owner"}
_V16_PRIMARY_KEYS = {
    **_V15_PRIMARY_KEYS,
    "conversation_context_summaries": ("conversation_id",),
}
_V16_FOREIGN_KEYS = _V15_FOREIGN_KEYS | {
    ("conversation_id", "conversations", "id"),
    ("owner_id", "users", "id"),
}
_V16_REQUIRED_CHECKS = {
    **_V15_REQUIRED_CHECKS,
    "conversation_context_summaries": (
        "referencesconversations(id)ondeletecascade",
        "check(summary_version>=1)",
        "check(covered_until_seq>=1)",
        "check(compressed_turns_count>=1)",
    ),
}

# ---------------------------------------------------------------------------
# v17 结构（R009 A：冲刺计划、计划单元与待确认动作类型扩展）
# ---------------------------------------------------------------------------

_PENDING_ACTIONS_V17 = """
CREATE TABLE IF NOT EXISTS pending_actions (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL
        REFERENCES conversations(id) ON DELETE CASCADE,
    turn_request_id TEXT NOT NULL,
    action_type TEXT NOT NULL
        CHECK (action_type IN (
            'memory_mutate',
            'material_generate',
            'select_question',
            'study_plan_create',
            'study_plan_update',
            'study_plan_skip_item'
        )),
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'confirmed', 'cancelled', 'expired')),
    target_ref TEXT,
    target_version TEXT,
    payload_json TEXT NOT NULL,
    editable_fields_json TEXT NOT NULL,
    result_json TEXT,
    idempotency_key TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
)
"""

_STUDY_PLANS = """
CREATE TABLE IF NOT EXISTS study_plans (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id),
    course TEXT NOT NULL,
    exam_type TEXT
        CHECK (exam_type IS NULL OR exam_type IN ('midterm', 'final', 'other')),
    target_date TEXT NOT NULL,
    daily_minutes INTEGER NOT NULL CHECK (daily_minutes >= 1),
    status TEXT NOT NULL
        CHECK (status IN ('active', 'paused', 'completed', 'archived')),
    version INTEGER NOT NULL DEFAULT 1 CHECK (version >= 1),
    source_action_id TEXT,
    profile_snapshot_json TEXT NOT NULL,
    deferred_items_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_STUDY_PLANS_ONE_ACTIVE = """
CREATE UNIQUE INDEX IF NOT EXISTS study_plans_one_active
    ON study_plans(owner_id, course)
    WHERE status = 'active'
"""

_STUDY_PLANS_OWNER_STATUS = """
CREATE INDEX IF NOT EXISTS study_plans_owner_status
    ON study_plans(owner_id, status, updated_at DESC)
"""

_STUDY_PLANS_SOURCE_ACTION = """
CREATE INDEX IF NOT EXISTS study_plans_source_action
    ON study_plans(source_action_id)
"""

_STUDY_PLAN_ITEMS = """
CREATE TABLE IF NOT EXISTS study_plan_items (
    id TEXT PRIMARY KEY,
    plan_id TEXT NOT NULL REFERENCES study_plans(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL CHECK (sort_order >= 0),
    knowledge_point TEXT NOT NULL,
    kp_slug TEXT,
    estimated_minutes INTEGER NOT NULL CHECK (estimated_minutes >= 1),
    status TEXT NOT NULL
        CHECK (status IN ('pending', 'in_progress', 'needs_review', 'passed', 'skipped')),
    priority_reason TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    active_question_id TEXT,
    active_build_id TEXT,
    active_content_sha256 TEXT,
    active_selection_id TEXT,
    active_conversation_id TEXT,
    active_attempt_id TEXT,
    skip_action_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""

_STUDY_PLAN_ITEMS_PLAN_ORDER = """
CREATE INDEX IF NOT EXISTS study_plan_items_plan_order
    ON study_plan_items(plan_id, sort_order ASC)
"""

_STUDY_PLAN_ITEMS_SKIP_ACTION = """
CREATE INDEX IF NOT EXISTS study_plan_items_skip_action
    ON study_plan_items(skip_action_id)
"""

_V17_NEW_STATEMENTS = (
    _STUDY_PLANS,
    _STUDY_PLANS_ONE_ACTIVE,
    _STUDY_PLANS_OWNER_STATUS,
    _STUDY_PLANS_SOURCE_ACTION,
    _STUDY_PLAN_ITEMS,
    _STUDY_PLAN_ITEMS_PLAN_ORDER,
    _STUDY_PLAN_ITEMS_SKIP_ACTION,
)

_V17_COLUMNS = {
    **_V16_COLUMNS,
    "study_plans": (
        "id",
        "owner_id",
        "course",
        "exam_type",
        "target_date",
        "daily_minutes",
        "status",
        "version",
        "source_action_id",
        "profile_snapshot_json",
        "deferred_items_json",
        "created_at",
        "updated_at",
    ),
    "study_plan_items": (
        "id",
        "plan_id",
        "sort_order",
        "knowledge_point",
        "kp_slug",
        "estimated_minutes",
        "status",
        "priority_reason",
        "evidence_json",
        "active_question_id",
        "active_build_id",
        "active_content_sha256",
        "active_selection_id",
        "active_conversation_id",
        "active_attempt_id",
        "skip_action_id",
        "created_at",
        "updated_at",
    ),
}
_V17_INDEXES = _V16_INDEXES | {
    "study_plans_one_active",
    "study_plans_owner_status",
    "study_plans_source_action",
    "study_plan_items_plan_order",
    "study_plan_items_skip_action",
}
_V17_PRIMARY_KEYS = {
    **_V16_PRIMARY_KEYS,
    "study_plans": ("id",),
    "study_plan_items": ("id",),
}
_V17_FOREIGN_KEYS = _V16_FOREIGN_KEYS | {
    ("owner_id", "users", "id"),
    ("plan_id", "study_plans", "id"),
}
_V17_REQUIRED_CHECKS = {
    **_V16_REQUIRED_CHECKS,
    "pending_actions": (
        "action_typein('memory_mutate','material_generate','select_question','study_plan_create','study_plan_update','study_plan_skip_item')",
        "statusin('pending','confirmed','cancelled','expired')",
    ),
    "study_plans": (
        "exam_typeisnullorexam_typein('midterm','final','other')",
        "daily_minutes>=1",
        "statusin('active','paused','completed','archived')",
        "version>=1",
    ),
    "study_plan_items": (
        "sort_order>=0",
        "estimated_minutes>=1",
        "statusin('pending','in_progress','needs_review','passed','skipped')",
    ),
}

# ---------------------------------------------------------------------------
# v18 DDL（R009 B：冲刺诊断证据、提示等级与验证题来源）
# ---------------------------------------------------------------------------

_V18_ALTER_STUDY_PLAN_ITEMS = (
    "ALTER TABLE study_plan_items ADD COLUMN active_source_kind TEXT NOT NULL DEFAULT 'real_question'",
    "ALTER TABLE study_plan_items ADD COLUMN active_exercise_id TEXT",
    "ALTER TABLE study_plan_items ADD COLUMN verification_required INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE study_plan_items ADD COLUMN passed_evidence_id TEXT",
)

_STUDY_PLAN_EVIDENCE = """
CREATE TABLE IF NOT EXISTS study_plan_evidence (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id),
    plan_id TEXT NOT NULL REFERENCES study_plans(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL REFERENCES study_plan_items(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    turn_request_id TEXT NOT NULL,
    source_kind TEXT NOT NULL
        CHECK (source_kind IN ('real_question', 'material_question', 'generated_variant')),
    question_key TEXT NOT NULL,
    build_id TEXT,
    content_sha256 TEXT,
    problem_id TEXT,
    exercise_id TEXT,
    attempt_id TEXT,
    attempt_role TEXT NOT NULL
        CHECK (attempt_role IN ('initial_question', 'same_question_retry', 'verification_question')),
    answered_after_revealed INTEGER NOT NULL DEFAULT 0
        CHECK (answered_after_revealed IN (0, 1)),
    prior_hint_level TEXT NOT NULL DEFAULT 'none'
        CHECK (prior_hint_level IN ('none', 'light', 'substantive')),
    had_prior_issue INTEGER NOT NULL DEFAULT 0
        CHECK (had_prior_issue IN (0, 1)),
    source_verified INTEGER NOT NULL DEFAULT 0
        CHECK (source_verified IN (0, 1)),
    diagnosis TEXT NOT NULL
        CHECK (diagnosis IN (
            'concept_confusion',
            'calculation_error',
            'insufficient_steps',
            'independent_pass',
            'evaluation_failed'
        )),
    is_correct INTEGER CHECK (is_correct IS NULL OR is_correct IN (0, 1)),
    needs_supplement INTEGER NOT NULL DEFAULT 0
        CHECK (needs_supplement IN (0, 1)),
    independence_verified INTEGER NOT NULL DEFAULT 0
        CHECK (independence_verified IN (0, 1)),
    detail_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (owner_id, item_id, turn_request_id, source_kind)
)
"""

_STUDY_PLAN_EVIDENCE_ITEM_TIME = """
CREATE INDEX IF NOT EXISTS study_plan_evidence_item_time
    ON study_plan_evidence(item_id, created_at DESC)
"""

_STUDY_PLAN_EVIDENCE_PLAN_DIAG = """
CREATE INDEX IF NOT EXISTS study_plan_evidence_plan_diag
    ON study_plan_evidence(plan_id, diagnosis)
"""

_STUDY_PLAN_ITEM_HINTS = """
CREATE TABLE IF NOT EXISTS study_plan_item_hints (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL REFERENCES users(id),
    plan_id TEXT NOT NULL REFERENCES study_plans(id) ON DELETE CASCADE,
    item_id TEXT NOT NULL REFERENCES study_plan_items(id) ON DELETE CASCADE,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    turn_request_id TEXT NOT NULL,
    question_key TEXT NOT NULL,
    hint_level TEXT NOT NULL
        CHECK (hint_level IN ('light', 'substantive')),
    source_action TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (owner_id, item_id, turn_request_id, source_action)
)
"""

_STUDY_PLAN_ITEM_HINTS_ITEM = """
CREATE INDEX IF NOT EXISTS study_plan_item_hints_item
    ON study_plan_item_hints(item_id, question_key, created_at DESC)
"""

_V18_NEW_STATEMENTS = (
    _STUDY_PLAN_EVIDENCE,
    _STUDY_PLAN_EVIDENCE_ITEM_TIME,
    _STUDY_PLAN_EVIDENCE_PLAN_DIAG,
    _STUDY_PLAN_ITEM_HINTS,
    _STUDY_PLAN_ITEM_HINTS_ITEM,
)

_V18_COLUMNS = {
    **_V17_COLUMNS,
    "study_plan_items": _V17_COLUMNS["study_plan_items"] + (
        "active_source_kind",
        "active_exercise_id",
        "verification_required",
        "passed_evidence_id",
    ),
    "study_plan_evidence": (
        "id",
        "owner_id",
        "plan_id",
        "item_id",
        "conversation_id",
        "turn_request_id",
        "source_kind",
        "question_key",
        "build_id",
        "content_sha256",
        "problem_id",
        "exercise_id",
        "attempt_id",
        "attempt_role",
        "answered_after_revealed",
        "prior_hint_level",
        "had_prior_issue",
        "source_verified",
        "diagnosis",
        "is_correct",
        "needs_supplement",
        "independence_verified",
        "detail_json",
        "created_at",
    ),
    "study_plan_item_hints": (
        "id",
        "owner_id",
        "plan_id",
        "item_id",
        "conversation_id",
        "turn_request_id",
        "question_key",
        "hint_level",
        "source_action",
        "created_at",
    ),
}
_V18_INDEXES = _V17_INDEXES | {
    "study_plan_evidence_item_time",
    "study_plan_evidence_plan_diag",
    "study_plan_item_hints_item",
}
_V18_PRIMARY_KEYS = {
    **_V17_PRIMARY_KEYS,
    "study_plan_evidence": ("id",),
    "study_plan_item_hints": ("id",),
}
_V18_FOREIGN_KEYS = _V17_FOREIGN_KEYS | {
    ("item_id", "study_plan_items", "id"),
}
_V18_REQUIRED_CHECKS = {
    **_V17_REQUIRED_CHECKS,
    "study_plan_evidence": (
        "source_kindin('real_question','material_question','generated_variant')",
        "attempt_rolein('initial_question','same_question_retry','verification_question')",
        "prior_hint_levelin('none','light','substantive')",
        "diagnosisin('concept_confusion','calculation_error','insufficient_steps','independent_pass','evaluation_failed')",
    ),
    "study_plan_item_hints": (
        "hint_levelin('light','substantive')",
    ),
}


def _v10_migration_statements() -> tuple[str, ...]:
    return _V10_MIGRATION_STATEMENTS


@dataclass(frozen=True)
class SchemaOwner:
    """v6→v7 迁移时创建/复用的管理员。"""

    id: str
    username: str
    username_normalized: str
    password_hash: str
    created_at: str


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def initialize_database(
    db_path: Path,
    *,
    migration_owner: SchemaOwner | None = None,
) -> None:
    """建库、校验或迁移到当前结构，并恢复遗留运行中轮次。"""

    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc

    connection = _open(db_path)
    try:
        try:
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            objects = _user_objects(connection)
        except sqlite3.DatabaseError as exc:
            raise ConversationStorageError(_STORAGE_MESSAGE) from exc

        if version == 0:
            if not objects:
                _create_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v18(connection):
                _adopt_version(connection, SCHEMA_VERSION)
                _enable_wal(connection)
            elif _is_compatible_v17(connection):
                _adopt_version(connection, 17)
                _enable_wal(connection)
            elif _is_compatible_v16(connection):
                _adopt_version(connection, 16)
                _enable_wal(connection)
            elif _is_compatible_v15(connection):
                _adopt_version(connection, 15)
                _enable_wal(connection)
            elif _is_compatible_v14(connection):
                _adopt_version(connection, 14)
                _enable_wal(connection)
            elif _is_compatible_v13(connection):
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v12(connection):
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v11(connection):
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v10(connection):
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v9(connection):
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v8(connection):
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v7(connection):
                _migrate_v7_to_v8(connection)
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v6(connection):
                _migrate_v6_to_v7(connection, _require_owner(migration_owner))
                _migrate_v7_to_v8(connection)
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v5(connection):
                _migrate_v5_to_v6(connection)
                _migrate_v6_to_v7(connection, _require_owner(migration_owner))
                _migrate_v7_to_v8(connection)
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v4(connection):
                _migrate_v4_to_v5(connection)
                _migrate_v5_to_v6(connection)
                _migrate_v6_to_v7(connection, _require_owner(migration_owner))
                _migrate_v7_to_v8(connection)
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v3(connection):
                _migrate_v3_to_v4(connection)
                _migrate_v4_to_v5(connection)
                _migrate_v5_to_v6(connection)
                _migrate_v6_to_v7(connection, _require_owner(migration_owner))
                _migrate_v7_to_v8(connection)
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v2(connection):
                _migrate_v2_to_v3(connection)
                _migrate_v3_to_v4(connection)
                _migrate_v4_to_v5(connection)
                _migrate_v5_to_v6(connection)
                _migrate_v6_to_v7(connection, _require_owner(migration_owner))
                _migrate_v7_to_v8(connection)
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            elif _is_compatible_v1(connection):
                _migrate_v1_to_v2(connection)
                _migrate_v2_to_v3(connection)
                _migrate_v3_to_v4(connection)
                _migrate_v4_to_v5(connection)
                _migrate_v5_to_v6(connection)
                _migrate_v6_to_v7(connection, _require_owner(migration_owner))
                _migrate_v7_to_v8(connection)
                _migrate_v8_to_v9(connection)
                _migrate_v9_to_v10(connection)
                _migrate_v10_to_v11(connection)
                _migrate_v11_to_v12(connection)
                _migrate_v12_to_v13(connection)
                _migrate_v13_to_v14(connection)
                _enable_wal(connection)
            else:
                raise ConversationStorageError(_UNKNOWN_MESSAGE)
        elif version == 1:
            if not _is_compatible_v1(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v1_to_v2(connection)
            _migrate_v2_to_v3(connection)
            _migrate_v3_to_v4(connection)
            _migrate_v4_to_v5(connection)
            _migrate_v5_to_v6(connection)
            _migrate_v6_to_v7(connection, _require_owner(migration_owner))
            _migrate_v7_to_v8(connection)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 2:
            if not _is_compatible_v2(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v2_to_v3(connection)
            _migrate_v3_to_v4(connection)
            _migrate_v4_to_v5(connection)
            _migrate_v5_to_v6(connection)
            _migrate_v6_to_v7(connection, _require_owner(migration_owner))
            _migrate_v7_to_v8(connection)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 3:
            if not _is_compatible_v3(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v3_to_v4(connection)
            _migrate_v4_to_v5(connection)
            _migrate_v5_to_v6(connection)
            _migrate_v6_to_v7(connection, _require_owner(migration_owner))
            _migrate_v7_to_v8(connection)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 4:
            if not _is_compatible_v4(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v4_to_v5(connection)
            _migrate_v5_to_v6(connection)
            _migrate_v6_to_v7(connection, _require_owner(migration_owner))
            _migrate_v7_to_v8(connection)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 5:
            if not _is_compatible_v5(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v5_to_v6(connection)
            _migrate_v6_to_v7(connection, _require_owner(migration_owner))
            _migrate_v7_to_v8(connection)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 6:
            if not _is_compatible_v6(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v6_to_v7(connection, _require_owner(migration_owner))
            _migrate_v7_to_v8(connection)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 7:
            if not _is_compatible_v7(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v7_to_v8(connection)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 8:
            if not _is_compatible_v8(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v8_to_v9(connection)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 9:
            if not _is_compatible_v9(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v9_to_v10(connection)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 10:
            if not _is_compatible_v10(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v10_to_v11(connection)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 11:
            if not _is_compatible_v11(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v11_to_v12(connection)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 12:
            if not _is_compatible_v12(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v12_to_v13(connection)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 13:
            if not _is_compatible_v13(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _migrate_v13_to_v14(connection)
            _enable_wal(connection)
        elif version == 14:
            _enable_wal(connection)
        elif version == 15:
            if not _is_compatible_v15(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _enable_wal(connection)
        elif version == 16:
            if not _is_compatible_v16(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _enable_wal(connection)
        elif version == 17:
            if not _is_compatible_v17(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _enable_wal(connection)
        elif version == SCHEMA_VERSION:
            if not _is_compatible_v18(connection):
                raise ConversationStorageError(_UPGRADE_MESSAGE)
            _enable_wal(connection)
        else:
            raise ConversationStorageError(_UPGRADE_MESSAGE)

        if connection.execute("PRAGMA user_version").fetchone()[0] == 14:
            _migrate_v14_to_v15(connection)
        if connection.execute("PRAGMA user_version").fetchone()[0] == 15:
            _migrate_v15_to_v16(connection)
        if connection.execute("PRAGMA user_version").fetchone()[0] == 16:
            _migrate_v16_to_v17(connection)
        if connection.execute("PRAGMA user_version").fetchone()[0] == 17:
            _migrate_v17_to_v18(connection)
        _recover_running(connection)
    finally:
        connection.close()


def _require_owner(owner: SchemaOwner | None) -> SchemaOwner:
    if owner is None:
        raise ConversationStorageError(_MIGRATION_NEEDED_MESSAGE)
    return owner


def _open(db_path: Path) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(db_path, timeout=5.0)
    except (sqlite3.Error, OSError) as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc

    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
    except sqlite3.Error as exc:
        connection.close()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc
    return connection


def _user_objects(connection: sqlite3.Connection) -> dict[str, str]:
    try:
        rows = connection.execute("SELECT name, type FROM sqlite_master").fetchall()
    except sqlite3.DatabaseError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc
    return {
        row["name"]: row["type"]
        for row in rows
        if not row["name"].startswith("sqlite_")
    }


def _is_compatible_v1(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V1_TABLES) | set(_V1_INDEXES):
        return False
    if objects.get("turns_one_running") != "index":
        return False
    return _check_common(
        connection,
        columns=_V1_COLUMNS,
        primary_keys=_V1_PRIMARY_KEYS,
        unique_sets=_V1_UNIQUE_SETS,
        foreign_keys=_V1_FOREIGN_KEYS,
        required_checks={},
    ) and _has_partial_unique_index(
        connection,
        table="conversation_turns",
        name="turns_one_running",
        column="conversation_id",
        where="wherestatus='running'",
    )


def _is_compatible_v2(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V2_TABLES) | set(_V2_INDEXES):
        return False
    if objects.get("turns_one_running") != "index":
        return False
    if objects.get("problems_one_active") != "index":
        return False
    return (
        _check_common(
            connection,
            columns=_V2_COLUMNS,
            primary_keys=_V2_PRIMARY_KEYS,
            unique_sets=_V2_UNIQUE_SETS,
            foreign_keys=_V2_FOREIGN_KEYS,
            required_checks=_V2_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v3(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V3_TABLES) | set(_V3_INDEXES):
        return False
    if objects.get("turns_one_running") != "index":
        return False
    if objects.get("problems_one_active") != "index":
        return False
    return (
        _check_common(
            connection,
            columns=_V3_COLUMNS,
            primary_keys=_V3_PRIMARY_KEYS,
            unique_sets=_V3_UNIQUE_SETS,
            foreign_keys=_V3_FOREIGN_KEYS,
            required_checks=_V3_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v4(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V4_TABLES) | set(_V4_INDEXES):
        return False
    if objects.get("turns_one_running") != "index":
        return False
    if objects.get("problems_one_active") != "index":
        return False
    return (
        _check_common(
            connection,
            columns=_V4_COLUMNS,
            primary_keys=_V4_PRIMARY_KEYS,
            unique_sets=_V4_UNIQUE_SETS,
            foreign_keys=_V4_FOREIGN_KEYS,
            required_checks=_V4_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v5(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V5_TABLES) | set(_V5_INDEXES):
        return False
    if objects.get("turns_one_running") != "index":
        return False
    if objects.get("problems_one_active") != "index":
        return False
    if objects.get("question_selections_one_active") != "index":
        return False
    return (
        _check_common(
            connection,
            columns=_V5_COLUMNS,
            primary_keys=_V5_PRIMARY_KEYS,
            unique_sets=_V5_UNIQUE_SETS,
            foreign_keys=_V5_FOREIGN_KEYS,
            required_checks=_V5_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v6(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V6_TABLES) | set(_V6_INDEXES):
        return False
    if objects.get("turns_one_running") != "index":
        return False
    if objects.get("problems_one_active") != "index":
        return False
    if objects.get("question_selections_one_active") != "index":
        return False
    return (
        _check_common(
            connection,
            columns=_V6_COLUMNS,
            primary_keys=_V6_PRIMARY_KEYS,
            unique_sets=_V6_UNIQUE_SETS,
            foreign_keys=_V6_FOREIGN_KEYS,
            required_checks=_V6_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v7(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V7_TABLES) | set(_V7_INDEXES):
        return False
    for name in (
        "turns_one_running",
        "problems_one_active",
        "question_selections_one_active",
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
    ):
        if objects.get(name) != "index":
            return False
    return (
        _check_common(
            connection,
            columns=_V7_COLUMNS,
            primary_keys=_V7_PRIMARY_KEYS,
            unique_sets=_V7_UNIQUE_SETS,
            foreign_keys=_V7_FOREIGN_KEYS,
            required_checks=_V7_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v8(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V8_TABLES) | set(_V8_INDEXES):
        return False
    for name in (
        "turns_one_running",
        "problems_one_active",
        "question_selections_one_active",
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
        "model_usage_user_day",
        "model_usage_site_day",
        "user_active_turns_request",
    ):
        if objects.get(name) != "index":
            return False
    return (
        _check_common(
            connection,
            columns=_V8_COLUMNS,
            primary_keys=_V8_PRIMARY_KEYS,
            unique_sets=_V8_UNIQUE_SETS,
            foreign_keys=_V8_FOREIGN_KEYS,
            required_checks=_V8_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v12(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V12_TABLES) | set(_V12_INDEXES):
        return False
    for name in (
        "turns_one_running",
        "problems_one_active",
        "question_selections_one_active",
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
        "model_usage_user_day",
        "model_usage_site_day",
        "user_active_turns_request",
        "personal_materials_owner",
        "material_review_guides_owner",
        "material_guide_items_guide",
        "material_artifacts_owner",
        "material_quiz_questions_artifact",
        "material_quiz_attempts_artifact",
        "material_graph_notes_artifact",
        "conversation_materials_conv",
        "conversation_materials_mat",
    ):
        if objects.get(name) != "index":
            return False
    return (
        _check_common(
            connection,
            columns=_V12_COLUMNS,
            primary_keys=_V12_PRIMARY_KEYS,
            unique_sets=_V12_UNIQUE_SETS,
            foreign_keys=_V12_FOREIGN_KEYS,
            required_checks=_V12_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v14(connection: sqlite3.Connection) -> bool:
    return _is_compatible_v14_family(connection, email_auth=False, context_summary=False)


def _is_compatible_v15(connection: sqlite3.Connection) -> bool:
    return _is_compatible_v14_family(connection, email_auth=True, context_summary=False)


def _is_compatible_v16(connection: sqlite3.Connection) -> bool:
    return _is_compatible_v14_family(
        connection, email_auth=True, context_summary=True, study_plans=False
    )


def _is_compatible_v17(connection: sqlite3.Connection) -> bool:
    return _is_compatible_v14_family(
        connection,
        email_auth=True,
        context_summary=True,
        study_plans=True,
        study_plan_evidence=False,
    )


def _is_compatible_v18(connection: sqlite3.Connection) -> bool:
    return _is_compatible_v14_family(
        connection,
        email_auth=True,
        context_summary=True,
        study_plans=True,
        study_plan_evidence=True,
    )


def _is_compatible_v14_family(
    connection: sqlite3.Connection,
    *,
    email_auth: bool,
    context_summary: bool = False,
    study_plans: bool = False,
    study_plan_evidence: bool = False,
) -> bool:
    objects = _user_objects(connection)
    if study_plan_evidence:
        columns = _V18_COLUMNS
        indexes = _V18_INDEXES
        primary_keys = _V18_PRIMARY_KEYS
        foreign_keys = _V18_FOREIGN_KEYS
        required_checks = _V18_REQUIRED_CHECKS
        # R010 B：允许运行态持久资料队列辅助表及其索引与 v18 共存，其他未知对象仍严格拒绝。
        aux_objects = {
            "material_jobs": "table",
            "material_jobs_active_dedupe": "index",
            "material_jobs_claimable": "index",
            "material_jobs_owner_material": "index",
            "material_jobs_artifact": "index",
        }
        objects = {
            name: obj_type
            for name, obj_type in objects.items()
            if aux_objects.get(name) != obj_type
        }
    elif study_plans:
        columns = _V17_COLUMNS
        indexes = _V17_INDEXES
        primary_keys = _V17_PRIMARY_KEYS
        foreign_keys = _V17_FOREIGN_KEYS
        required_checks = _V17_REQUIRED_CHECKS
    elif context_summary:
        columns = _V16_COLUMNS
        indexes = _V16_INDEXES
        primary_keys = _V16_PRIMARY_KEYS
        foreign_keys = _V16_FOREIGN_KEYS
        required_checks = _V16_REQUIRED_CHECKS
    elif email_auth:
        columns = _V15_COLUMNS
        indexes = _V15_INDEXES
        primary_keys = _V15_PRIMARY_KEYS
        foreign_keys = _V15_FOREIGN_KEYS
        required_checks = _V15_REQUIRED_CHECKS
    else:
        columns = _V14_COLUMNS
        indexes = _V14_INDEXES
        primary_keys = _V14_PRIMARY_KEYS
        foreign_keys = _V14_FOREIGN_KEYS
        required_checks = _V14_REQUIRED_CHECKS
    if set(objects) != set(columns) | set(indexes):
        return False
    if any(objects.get(name) != "index" for name in indexes):
        return False
    return (
        _check_common(
            connection,
            columns=columns,
            primary_keys=primary_keys,
            unique_sets=_V14_UNIQUE_SETS,
            foreign_keys=foreign_keys,
            required_checks=required_checks,
        )
        and (not email_auth or _has_partial_unique_index(
            connection, table="users", name="users_email", column="email", where="whereemailisnotnull",
        ))
        and (not study_plans or _has_partial_unique_index(
            connection,
            table="study_plans",
            name="study_plans_one_active",
            column=("owner_id", "course"),
            where="wherestatus='active'",
        ))
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v13(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V13_TABLES) | set(_V13_INDEXES):
        return False
    for name in (
        "turns_one_running",
        "problems_one_active",
        "question_selections_one_active",
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
        "model_usage_user_day",
        "model_usage_site_day",
        "model_usage_source_day",
        "user_active_turns_request",
        "personal_materials_owner",
        "material_review_guides_owner",
        "material_guide_items_guide",
        "material_artifacts_owner",
        "material_quiz_questions_artifact",
        "material_quiz_attempts_artifact",
        "material_graph_notes_artifact",
        "conversation_materials_conv",
        "conversation_materials_mat",
    ):
        if objects.get(name) != "index":
            return False
    return (
        _check_common(
            connection,
            columns=_V13_COLUMNS,
            primary_keys=_V13_PRIMARY_KEYS,
            unique_sets=_V13_UNIQUE_SETS,
            foreign_keys=_V13_FOREIGN_KEYS,
            required_checks=_V13_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v11(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V11_TABLES) | set(_V11_INDEXES):
        return False
    for name in (
        "turns_one_running",
        "problems_one_active",
        "question_selections_one_active",
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
        "model_usage_user_day",
        "model_usage_site_day",
        "user_active_turns_request",
        "personal_materials_owner",
        "material_review_guides_owner",
        "material_guide_items_guide",
        "material_artifacts_owner",
        "material_quiz_questions_artifact",
        "material_quiz_attempts_artifact",
        "material_graph_notes_artifact",
    ):
        if objects.get(name) != "index":
            return False
    return (
        _check_common(
            connection,
            columns=_V11_COLUMNS,
            primary_keys=_V11_PRIMARY_KEYS,
            unique_sets=_V11_UNIQUE_SETS,
            foreign_keys=_V11_FOREIGN_KEYS,
            required_checks=_V11_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v10(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V10_TABLES) | set(_V10_INDEXES):
        return False
    for name in (
        "turns_one_running",
        "problems_one_active",
        "question_selections_one_active",
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
        "model_usage_user_day",
        "model_usage_site_day",
        "user_active_turns_request",
        "personal_materials_owner",
        "material_review_guides_owner",
        "material_guide_items_guide",
        "material_artifacts_owner",
        "material_quiz_questions_artifact",
        "material_quiz_attempts_artifact",
        "material_graph_notes_artifact",
    ):
        if objects.get(name) != "index":
            return False
    return (
        _check_common(
            connection,
            columns=_V10_COLUMNS,
            primary_keys=_V10_PRIMARY_KEYS,
            unique_sets=_V10_UNIQUE_SETS,
            foreign_keys=_V10_FOREIGN_KEYS,
            required_checks=_V10_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _is_compatible_v9(connection: sqlite3.Connection) -> bool:
    objects = _user_objects(connection)
    if set(objects) != set(_V9_TABLES) | set(_V9_INDEXES):
        return False
    for name in (
        "turns_one_running",
        "problems_one_active",
        "question_selections_one_active",
        "users_username",
        "invite_codes_code",
        "login_sessions_token",
        "login_sessions_user",
        "conversations_owner",
        "model_usage_user_day",
        "model_usage_site_day",
        "user_active_turns_request",
        "personal_materials_owner",
        "material_review_guides_owner",
        "material_guide_items_guide",
    ):
        if objects.get(name) != "index":
            return False
    return (
        _check_common(
            connection,
            columns=_V9_COLUMNS,
            primary_keys=_V9_PRIMARY_KEYS,
            unique_sets=_V9_UNIQUE_SETS,
            foreign_keys=_V9_FOREIGN_KEYS,
            required_checks=_V9_REQUIRED_CHECKS,
        )
        and _has_partial_unique_index(
            connection,
            table="conversation_turns",
            name="turns_one_running",
            column="conversation_id",
            where="wherestatus='running'",
        )
        and _has_partial_unique_index(
            connection,
            table="problems",
            name="problems_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
        and _has_partial_unique_index(
            connection,
            table="question_selections",
            name="question_selections_one_active",
            column="conversation_id",
            where="whereactive=1",
        )
    )


def _check_common(
    connection: sqlite3.Connection,
    *,
    columns: dict[str, tuple[str, ...]],
    primary_keys: dict[str, tuple[str, ...]],
    unique_sets: set[tuple[str, ...]],
    foreign_keys: set[tuple[str, str, str]],
    required_checks: dict[str, tuple[str, ...]],
) -> bool:
    for table, expected in columns.items():
        try:
            rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.DatabaseError as exc:
            raise ConversationStorageError(_STORAGE_MESSAGE) from exc
        if tuple(row["name"] for row in rows) != expected:
            return False

    for table, expected_pk in primary_keys.items():
        if _primary_key_columns(connection, table) != expected_pk:
            return False

    found_unique = _unique_index_columns(connection, tuple(columns))
    if not unique_sets.issubset(found_unique):
        return False

    if _foreign_key_set(connection, tuple(columns)) != foreign_keys:
        return False

    for table, needles in required_checks.items():
        sql = _normalized_table_sql(connection, table)
        if sql is None or any(needle not in sql for needle in needles):
            return False

    return True


def _primary_key_columns(
    connection: sqlite3.Connection, table: str
) -> tuple[str, ...]:
    try:
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    except sqlite3.DatabaseError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc
    ordered = sorted(
        ((row["pk"], row["name"]) for row in rows if row["pk"]),
        key=lambda item: item[0],
    )
    return tuple(name for _, name in ordered)


def _unique_index_columns(
    connection: sqlite3.Connection, tables: tuple[str, ...]
) -> set[tuple[str, ...]]:
    result: set[tuple[str, ...]] = set()
    try:
        for table in tables:
            indexes = connection.execute(f"PRAGMA index_list({table})").fetchall()
            for index in indexes:
                if not index["unique"]:
                    continue
                columns = tuple(
                    row["name"]
                    for row in connection.execute(
                        f"PRAGMA index_info({index['name']})"
                    ).fetchall()
                )
                result.add(columns)
    except sqlite3.DatabaseError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc
    return result


def _foreign_key_set(
    connection: sqlite3.Connection, tables: tuple[str, ...]
) -> set[tuple[str, str, str]]:
    result: set[tuple[str, str, str]] = set()
    try:
        for table in tables:
            for row in connection.execute(
                f"PRAGMA foreign_key_list({table})"
            ).fetchall():
                result.add((row["from"], row["table"], row["to"]))
    except sqlite3.DatabaseError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc
    return result


def _normalized_table_sql(
    connection: sqlite3.Connection, table: str
) -> str | None:
    try:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
    except sqlite3.DatabaseError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc
    if row is None or not row["sql"]:
        return None
    return "".join(row["sql"].lower().split())


def _has_partial_unique_index(
    connection: sqlite3.Connection,
    *,
    table: str,
    name: str,
    column: str | tuple[str, ...],
    where: str,
) -> bool:
    """确认同名索引唯一、只索引指定列、带指定 WHERE 条件。"""

    expected_cols = (column,) if isinstance(column, str) else tuple(column)
    try:
        indexes = connection.execute(f"PRAGMA index_list({table})").fetchall()
        target = next((index for index in indexes if index["name"] == name), None)
        if target is None or not target["unique"]:
            return False
        if "partial" in target.keys() and not target["partial"]:
            return False

        columns = tuple(
            row["name"]
            for row in connection.execute(f"PRAGMA index_info({name})").fetchall()
        )
        if columns != expected_cols:
            return False

        row = connection.execute(
            "SELECT tbl_name, sql FROM sqlite_master "
            "WHERE type = 'index' AND name = ?",
            (name,),
        ).fetchone()
    except sqlite3.DatabaseError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc

    if row is None or not row["sql"] or row["tbl_name"] != table:
        return False
    normalized = "".join(row["sql"].lower().split())
    return where in normalized


# ---------------------------------------------------------------------------
# 创建、迁移、恢复
# ---------------------------------------------------------------------------


def _create_v2(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V2_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v3(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V3_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 3")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v4(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V4_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 4")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v5(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V5_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 5")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v6(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V6_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 6")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v7(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V7_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 7")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v14(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V14_STATEMENTS:
            connection.execute(statement)
        for statement in _V13_ALTER_MATERIAL_TABLES:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 14")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v13_to_v14(connection: sqlite3.Connection) -> None:
    """升级到 v14：追加轻量 Trace、事件时间线与 Pending Action 待确认表。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _V14_NEW_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 14")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v13→v14 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v14_to_v15(connection: sqlite3.Connection) -> None:
    """同一事务内添加邮箱认证结构，旧账号使用 invited 档。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 14 and _is_compatible_v14(connection):
            for statement in _V15_NEW_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 15")
        elif version != 15:
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        if not _is_compatible_v15(connection):
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        connection.commit()
    except (sqlite3.Error, ConversationStorageError) as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v15_to_v16(connection: sqlite3.Connection) -> None:
    """同一事务内追加会话语义压缩摘要表。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 15 and _is_compatible_v15(connection):
            for statement in _V16_NEW_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 16")
        elif version != 16:
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        if not _is_compatible_v16(connection):
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        connection.commit()
    except (sqlite3.Error, ConversationStorageError) as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v15→v16 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v16_to_v17(connection: sqlite3.Connection) -> None:
    """同一事务内新增冲刺计划表，并重建 pending_actions 以扩展 action_type 约束。"""

    cols = ", ".join(_V17_COLUMNS["pending_actions"])
    create_temp = _PENDING_ACTIONS_V17.replace(
        "CREATE TABLE IF NOT EXISTS pending_actions",
        "CREATE TABLE pending_actions_v17",
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 16 and _is_compatible_v16(connection):
            for statement in _V17_NEW_STATEMENTS:
                connection.execute(statement)
            connection.execute(create_temp)
            connection.execute(
                f"INSERT INTO pending_actions_v17 ({cols}) "
                f"SELECT {cols} FROM pending_actions"
            )
            connection.execute("DROP TABLE pending_actions")
            connection.execute(
                "ALTER TABLE pending_actions_v17 RENAME TO pending_actions"
            )
            connection.execute(_PENDING_ACTIONS_CONV_STATUS)
            connection.execute(_PENDING_ACTIONS_OWNER_STATUS)
            connection.execute("PRAGMA user_version = 17")
        elif version != 17:
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        if not _is_compatible_v17(connection):
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        connection.commit()
    except (sqlite3.Error, ConversationStorageError) as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v16→v17 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v17_to_v18(connection: sqlite3.Connection) -> None:
    """同一事务内增量扩展冲刺计划单元列，并新增作答诊断证据与提示记录表。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version == 17 and _is_compatible_v17(connection):
            existing_cols = {
                str(r[1])
                for r in connection.execute("PRAGMA table_info(study_plan_items)").fetchall()
            }
            for statement in _V18_ALTER_STUDY_PLAN_ITEMS:
                col_name = statement.split("ADD COLUMN ")[1].split()[0]
                if col_name not in existing_cols:
                    connection.execute(statement)
            for statement in _V18_NEW_STATEMENTS:
                connection.execute(statement)
            connection.execute("PRAGMA user_version = 18")
        elif version != 18:
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        if not _is_compatible_v18(connection):
            raise ConversationStorageError(_UPGRADE_MESSAGE)
        connection.commit()
    except (sqlite3.Error, ConversationStorageError) as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v17→v18 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _create_v13(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V13_STATEMENTS:
            connection.execute(statement)
        for statement in _V13_ALTER_MATERIAL_TABLES:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 13")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v12_to_v13(connection: sqlite3.Connection) -> None:
    """升级到 v13：新增个人 API 配置表、扩展用量来源列与轮次计费来源列。"""

    create_usage_temp = _MODEL_USAGE_EVENTS_V13.replace(
        "CREATE TABLE IF NOT EXISTS model_usage_events",
        "CREATE TABLE model_usage_events_v13",
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(_USER_MODEL_SETTINGS)
        connection.execute(create_usage_temp)
        connection.execute(
            """
            INSERT INTO model_usage_events_v13 (
                id, owner_id, usage_date, created_at, kind,
                conversation_id, request_id, billing_source
            )
            SELECT id, owner_id, usage_date, created_at, kind,
                   conversation_id, request_id, 'platform'
            FROM model_usage_events
            """
        )
        connection.execute("DROP TABLE model_usage_events")
        connection.execute(
            "ALTER TABLE model_usage_events_v13 RENAME TO model_usage_events"
        )
        connection.execute(_MODEL_USAGE_USER_DAY)
        connection.execute(_MODEL_USAGE_SITE_DAY)
        connection.execute(_MODEL_USAGE_SOURCE_DAY)
        for statement in _V13_ALTER_CONVERSATION_TURNS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 13")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v12→v13 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _create_v12(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V12_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 12")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v11_to_v12(connection: sqlite3.Connection) -> None:
    """升级到 v12：追加会话-资料关联表，为产物表增加按需生成分项状态并回填历史记录。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _V12_ALTER_MATERIAL_ARTIFACTS:
            connection.execute(statement)
        connection.execute(_CONVERSATION_MATERIALS)
        connection.execute(_CONVERSATION_MATERIALS_CONV)
        connection.execute(_CONVERSATION_MATERIALS_MAT)

        # 回填历史 material_artifacts 分项状态
        connection.execute(
            """
            UPDATE material_artifacts
            SET notes_status = CASE
                    WHEN notes_html IS NOT NULL AND notes_html != '' THEN 'ready'
                    WHEN status = 'failed' THEN 'failed'
                    ELSE 'none'
                END,
                quiz_status = CASE
                    WHEN EXISTS (
                        SELECT 1 FROM material_quiz_questions q
                        WHERE q.artifact_id = material_artifacts.id
                    ) THEN 'ready'
                    WHEN status = 'failed' THEN 'failed'
                    ELSE 'none'
                END,
                graph_status = CASE
                    WHEN graph_tree_json IS NOT NULL AND graph_tree_json != '' THEN 'ready'
                    WHEN status = 'failed' THEN 'failed'
                    ELSE 'none'
                END
            """
        )

        # 回填历史专用会话关联到 conversation_materials
        connection.execute(
            """
            INSERT OR IGNORE INTO conversation_materials (
                id, owner_id, conversation_id, material_id, created_at
            )
            SELECT lower(hex(randomblob(16))), m.owner_id, m.dedicated_conversation_id, m.id, m.created_at
            FROM personal_materials m
            JOIN conversations c ON c.id = m.dedicated_conversation_id AND c.owner_id = m.owner_id
            WHERE m.dedicated_conversation_id IS NOT NULL
            """
        )
        connection.execute("PRAGMA user_version = 12")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v11→v12 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _create_v11(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V11_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 11")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v10_to_v11(connection: sqlite3.Connection) -> None:
    """重建 question_selections 以扩展 question_type CHECK 约束，完整保留历史数据。"""

    cols = ", ".join(_V11_COLUMNS["question_selections"])
    create_temp = _QUESTION_SELECTIONS_V11.replace(
        "CREATE TABLE IF NOT EXISTS question_selections",
        "CREATE TABLE question_selections_v11",
    )
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(create_temp)
        connection.execute(
            f"INSERT INTO question_selections_v11 ({cols}) "
            f"SELECT {cols} FROM question_selections"
        )
        connection.execute("DROP TABLE question_selections")
        connection.execute(
            "ALTER TABLE question_selections_v11 RENAME TO question_selections"
        )
        connection.execute(_QUESTION_SELECTIONS_ONE_ACTIVE)
        connection.execute(_QUESTION_SELECTIONS_CONVERSATION)
        connection.execute("PRAGMA user_version = 11")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v10(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V10_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 10")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v9_to_v10(connection: sqlite3.Connection) -> None:
    """只追加 v10 ExamPass 个人资料产物、测试与图谱笔记表，保留旧数据。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v10_migration_statements():
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 10")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v9(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V9_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 9")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v8_to_v9(connection: sqlite3.Connection) -> None:
    """只追加 v9 个人资料与复习清单表，不改旧数据。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v9_migration_statements():
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 9")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _create_v8(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _CREATE_V8_STATEMENTS:
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 8")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v7_to_v8(connection: sqlite3.Connection) -> None:
    """只追加 v8 用量表，不改旧数据。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v8_migration_statements():
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 8")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _migrate_v6_to_v7(
    connection: sqlite3.Connection, owner: SchemaOwner
) -> None:
    """单事务升级：建认证表、回填会话归属、重建记忆覆盖表。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v7_migration_statements():
            connection.execute(statement)
        connection.execute(
            """
            INSERT INTO users (
                id, username, username_normalized, password_hash,
                created_at, disabled_at
            ) VALUES (?, ?, ?, ?, ?, NULL)
            """,
            (
                owner.id,
                owner.username,
                owner.username_normalized,
                owner.password_hash,
                owner.created_at,
            ),
        )
        connection.execute(
            "UPDATE conversations SET owner_id = ?", (owner.id,)
        )
        connection.execute(_MEMORY_CORRECTIONS_V7_TMP)
        connection.execute(_MEMORY_EXCLUSIONS_V7_TMP)
        connection.execute(
            """
            INSERT INTO memory_corrections_v7 (
                owner_id, entry_key, course, knowledge_point, note,
                created_at, updated_at
            )
            SELECT ?, entry_key, course, knowledge_point, note,
                   created_at, updated_at
            FROM memory_corrections
            """,
            (owner.id,),
        )
        connection.execute(
            """
            INSERT INTO memory_exclusions_v7 (
                owner_id, entry_key, reason, created_at
            )
            SELECT ?, entry_key, reason, created_at
            FROM memory_exclusions
            """,
            (owner.id,),
        )
        connection.execute("DROP TABLE memory_corrections")
        connection.execute("DROP TABLE memory_exclusions")
        connection.execute(
            "ALTER TABLE memory_corrections_v7 RENAME TO memory_corrections"
        )
        connection.execute(
            "ALTER TABLE memory_exclusions_v7 RENAME TO memory_exclusions"
        )
        connection.execute("PRAGMA user_version = 7")

        unowned = connection.execute(
            "SELECT COUNT(*) FROM conversations WHERE owner_id IS NULL"
        ).fetchone()[0]
        if unowned:
            raise ConversationStorageError(_MIGRATION_MESSAGE)
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ConversationStorageError(_MIGRATION_MESSAGE)
        connection.commit()
    except ConversationStorageError:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v6→v7 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v1_to_v2(connection: sqlite3.Connection) -> None:
    """单事务升级；失败回滚，不切换 WAL，原数据保持不变。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _migration_statements():
            connection.execute(statement)

        rows = connection.execute(
            "SELECT id, query FROM conversation_turns"
        ).fetchall()
        for row in rows:
            connection.execute(
                "UPDATE conversation_turns SET input_json = ? WHERE id = ?",
                (query_input(row["query"]), row["id"]),
            )
        connection.execute("PRAGMA user_version = 2")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v1→v2 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v2_to_v3(connection: sqlite3.Connection) -> None:
    """单事务升级：从 v2 升级到 v3，增加练习、评价及上下文。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v3_migration_statements():
            connection.execute(statement)

        # 为已有会话初始化默认上下文
        rows = connection.execute("SELECT id, updated_at FROM conversations").fetchall()
        for row in rows:
            cid = row["id"]
            up_at = row["updated_at"]
            act_p = connection.execute(
                "SELECT id FROM problems WHERE conversation_id = ? AND active = 1",
                (cid,),
            ).fetchone()
            act_pid = act_p["id"] if act_p else None
            connection.execute(
                """
                INSERT OR IGNORE INTO conversation_contexts
                (conversation_id, confirmed_course, active_problem_id, active_exercise_id, last_suggestions_json, last_action_summary, updated_at)
                VALUES (?, NULL, ?, NULL, NULL, NULL, ?)
                """,
                (cid, act_pid, up_at),
            )
        connection.execute("PRAGMA user_version = 3")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v2→v3 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v3_to_v4(connection: sqlite3.Connection) -> None:
    """单事务升级：增加不可变作答尝试，并把旧作答回填为第 1 次尝试。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v4_migration_statements():
            connection.execute(statement)
        connection.execute(_V4_BACKFILL_ATTEMPTS)
        connection.execute(_V4_BACKFILL_ATTEMPT_ATTACHMENTS)
        connection.execute("PRAGMA user_version = 4")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v3→v4 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v4_to_v5(connection: sqlite3.Connection) -> None:
    """单事务升级：只追加真题选中、练习来源和错题来源三张表。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v5_migration_statements():
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 5")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v4→v5 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _migrate_v5_to_v6(connection: sqlite3.Connection) -> None:
    """单事务升级：只追加两张记忆覆盖表，不回填、不改旧列。"""

    try:
        connection.execute("BEGIN IMMEDIATE")
        for statement in _v6_migration_statements():
            connection.execute(statement)
        connection.execute("PRAGMA user_version = 6")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        logger.warning("本地学习数据库 v5→v6 迁移失败：%s", exc)
        raise ConversationStorageError(_MIGRATION_MESSAGE) from exc


def _adopt_version(connection: sqlite3.Connection, version: int) -> None:
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(f"PRAGMA user_version = {version}")
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _enable_wal(connection: sqlite3.Connection) -> None:
    try:
        connection.execute("PRAGMA journal_mode = WAL").fetchone()
    except sqlite3.DatabaseError as exc:
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _recover_running(connection: sqlite3.Connection) -> None:
    """启动恢复：遗留 running 轮次变成 interrupted，不重跑模型。

    当前部署以单后端进程为前提，因此启动时可以清空全部执行占用；多进程部署
    不能直接复用这个假设。
    """

    from datetime import datetime, timezone

    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("DELETE FROM user_active_turns")
        running = connection.execute(
            "SELECT COUNT(*) FROM conversation_turns WHERE status = 'running'"
        ).fetchone()[0]
        generating_guides = connection.execute(
            "SELECT COUNT(*) FROM material_review_guides WHERE status = 'generating'"
        ).fetchone()[0]
        generating_artifacts = connection.execute(
            """
            SELECT COUNT(*) FROM material_artifacts
            WHERE status = 'generating'
               OR notes_status = 'generating'
               OR quiz_status = 'generating'
               OR graph_status = 'generating'
            """
        ).fetchone()[0]
        if not running and not generating_guides and not generating_artifacts:
            _recover_study_plan_pending_actions(connection)
            connection.commit()
            return

        now = datetime.now(timezone.utc).isoformat()
        if running:
            connection.execute(
                """
                UPDATE conversations SET updated_at = ?
                WHERE id IN (
                    SELECT conversation_id FROM conversation_turns
                    WHERE status = 'running'
                )
                """,
                (now,),
            )
            connection.execute(
                """
                UPDATE conversation_turns
                SET status = 'interrupted', finished_at = ?
                WHERE status = 'running'
                """,
                (now,),
            )
        if generating_guides:
            connection.execute(
                """
                UPDATE material_review_guides
                SET status = 'failed',
                    error_code = 'INTERRUPTED',
                    error_message = '服务重启导致生成中断，请重试。',
                    updated_at = ?
                WHERE status = 'generating'
                """,
                (now,),
            )
        if generating_artifacts:
            connection.execute(
                """
                UPDATE material_artifacts
                SET status = CASE
                        WHEN notes_status = 'ready' OR quiz_status = 'ready' OR graph_status = 'ready' THEN 'ready'
                        ELSE 'failed'
                    END,
                    notes_status = CASE WHEN notes_status = 'generating' THEN 'failed' ELSE notes_status END,
                    notes_error_code = CASE WHEN notes_status = 'generating' THEN 'INTERRUPTED' ELSE notes_error_code END,
                    notes_error_message = CASE WHEN notes_status = 'generating' THEN '服务重启导致笔记生成中断，请重试。' ELSE notes_error_message END,
                    quiz_status = CASE WHEN quiz_status = 'generating' THEN 'failed' ELSE quiz_status END,
                    quiz_error_code = CASE WHEN quiz_status = 'generating' THEN 'INTERRUPTED' ELSE quiz_error_code END,
                    quiz_error_message = CASE WHEN quiz_status = 'generating' THEN '服务重启导致测试生成中断，请重试。' ELSE quiz_error_message END,
                    graph_status = CASE WHEN graph_status = 'generating' THEN 'failed' ELSE graph_status END,
                    graph_error_code = CASE WHEN graph_status = 'generating' THEN 'INTERRUPTED' ELSE graph_error_code END,
                    graph_error_message = CASE WHEN graph_status = 'generating' THEN '服务重启导致图谱生成中断，请重试。' ELSE graph_error_message END,
                    error_code = COALESCE(error_code, 'INTERRUPTED'),
                    error_message = COALESCE(error_message, '服务重启导致生成中断，请重试。'),
                    updated_at = ?
                WHERE status = 'generating'
                   OR notes_status = 'generating'
                   OR quiz_status = 'generating'
                   OR graph_status = 'generating'
                """,
                (now,),
            )
        _recover_study_plan_pending_actions(connection)
        connection.commit()
    except sqlite3.Error as exc:
        with suppress(sqlite3.Error):
            connection.rollback()
        raise ConversationStorageError(_STORAGE_MESSAGE) from exc


def _recover_study_plan_pending_actions(connection: sqlite3.Connection) -> None:
    """R009 A 启动恢复：仅修复冲刺计划类待确认动作的两处进程退出窗口，不改动旧动作类型。"""

    import json
    from datetime import datetime, timezone

    rows = connection.execute(
        """
        SELECT id, owner_id, action_type, target_ref
        FROM pending_actions
        WHERE status = 'pending'
          AND idempotency_key IS NOT NULL
          AND action_type IN ('study_plan_create', 'study_plan_update', 'study_plan_skip_item')
        """
    ).fetchall()
    if not rows:
        return

    now = datetime.now(timezone.utc).isoformat()
    for row in rows:
        action_id = str(row["id"])
        owner_id = str(row["owner_id"])
        action_type = str(row["action_type"])
        if action_type in ("study_plan_create", "study_plan_update"):
            plan = connection.execute(
                """
                SELECT id, course, status, version, target_date, daily_minutes
                FROM study_plans
                WHERE source_action_id = ? AND owner_id = ?
                ORDER BY updated_at DESC
                LIMIT 1
                """,
                (action_id, owner_id),
            ).fetchone()
            if plan is not None:
                receipt = {
                    "plan_id": str(plan["id"]),
                    "course": str(plan["course"]),
                    "status": str(plan["status"]),
                    "version": int(plan["version"]),
                    "target_date": str(plan["target_date"]),
                    "daily_minutes": int(plan["daily_minutes"]),
                    "recovered": True,
                    "message": (
                        f"已恢复并确认 {plan['course']} 冲刺计划（版本 v{plan['version']}）。"
                    ),
                }
                connection.execute(
                    """
                    UPDATE pending_actions
                    SET status = 'confirmed',
                        result_json = ?,
                        resolved_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (json.dumps(receipt, ensure_ascii=False), now, action_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE pending_actions
                    SET idempotency_key = NULL
                    WHERE id = ? AND status = 'pending'
                    """,
                    (action_id,),
                )
        elif action_type == "study_plan_skip_item":
            item = connection.execute(
                """
                SELECT i.id AS item_id, i.plan_id, i.knowledge_point, i.status AS item_status,
                       p.course, p.status AS plan_status, p.version AS plan_version
                FROM study_plan_items i
                JOIN study_plans p ON p.id = i.plan_id
                WHERE i.skip_action_id = ? AND p.owner_id = ?
                LIMIT 1
                """,
                (action_id, owner_id),
            ).fetchone()
            if item is not None:
                receipt = {
                    "plan_id": str(item["plan_id"]),
                    "item_id": str(item["item_id"]),
                    "course": str(item["course"]),
                    "knowledge_point": str(item["knowledge_point"]),
                    "item_status": str(item["item_status"]),
                    "plan_status": str(item["plan_status"]),
                    "version": int(item["plan_version"]),
                    "recovered": True,
                    "message": f"已恢复并确认跳过单元「{item['knowledge_point']}」。",
                }
                connection.execute(
                    """
                    UPDATE pending_actions
                    SET status = 'confirmed',
                        result_json = ?,
                        resolved_at = ?
                    WHERE id = ? AND status = 'pending'
                    """,
                    (json.dumps(receipt, ensure_ascii=False), now, action_id),
                )
            else:
                connection.execute(
                    """
                    UPDATE pending_actions
                    SET idempotency_key = NULL
                    WHERE id = ? AND status = 'pending'
                    """,
                    (action_id,),
                )
