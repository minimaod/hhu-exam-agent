"""R009 A：冲刺计划与单元的 SQLite 持久化仓库（按 owner_id 强隔离）。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from app.db.backend import DatabaseError
from app.db.runtime import StoreHandle, coerce_store_handle, first_col, wrap_conn
from app.study_plans.errors import (
    StudyPlanConflictError,
    StudyPlanInvalidError,
    StudyPlanNotFoundError,
    StudyPlanStorageError,
)
from app.study_plans.models import (
    AttemptRole,
    DiagnosisCategory,
    ExistingActivePlanImpact,
    HintLevel,
    PlanDraftItem,
    PlanEvidenceView,
    PlanPriorAttemptSummary,
    SourceKind,
    StudyPlanCounts,
    StudyPlanItemView,
    StudyPlanView,
    feedback_for_attempt,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_iso(value: Any) -> str:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=timezone.utc)).isoformat()
    if value is None:
        return _now_iso()
    text = str(value).strip()
    return text or _now_iso()


class StudyPlanRepository:
    def __init__(self, db_path: Path | StoreHandle, *, owner_id: str) -> None:
        self._store = coerce_store_handle(db_path)
        self._db_path = self._store.db_path
        self._owner_id = owner_id

    @property
    def db_path(self) -> Path | None:
        return self._db_path

    @property
    def store(self) -> StoreHandle:
        return self._store

    @property
    def owner_id(self) -> str:
        return self._owner_id

    @contextmanager
    def _open(self, existing: Any | None = None) -> Iterator[Any]:
        try:
            with self._store.read_conn(existing=existing) as conn:
                yield wrap_conn(conn)
        except (
            StudyPlanConflictError,
            StudyPlanInvalidError,
            StudyPlanNotFoundError,
            StudyPlanStorageError,
        ):
            raise
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise StudyPlanStorageError("本地学习数据暂时不可用，请稍后再试。") from exc

    @contextmanager
    def _open_write(self, existing: Any | None = None) -> Iterator[Any]:
        try:
            with self._store.write_tx(existing=existing) as conn:
                yield wrap_conn(conn)
        except (
            StudyPlanConflictError,
            StudyPlanInvalidError,
            StudyPlanNotFoundError,
            StudyPlanStorageError,
        ):
            raise
        except (sqlite3.Error, DatabaseError, OSError) as exc:
            raise StudyPlanStorageError("本地学习数据读写失败，请稍后再试。") from exc

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def list_plans(
        self,
        *,
        status: str | None = None,
        course: str | None = None,
    ) -> list[StudyPlanView]:
        clauses = ["owner_id = ?"]
        params: list[Any] = [self._owner_id]
        if status:
            clauses.append("status = ?")
            params.append(status)
        if course:
            clauses.append("course = ?")
            params.append(course)
        where = " AND ".join(clauses)
        with self._open() as conn:
            rows = conn.execute(
                f"SELECT * FROM study_plans WHERE {where} ORDER BY updated_at DESC",
                params,
            ).fetchall()
            return [self._hydrate_plan(conn, row) for row in rows]

    def get_plan(self, plan_id: str) -> StudyPlanView | None:
        with self._open() as conn:
            row = conn.execute(
                "SELECT * FROM study_plans WHERE id = ? AND owner_id = ?",
                (plan_id, self._owner_id),
            ).fetchone()
            if row is None:
                return None
            return self._hydrate_plan(conn, row)

    def get_plan_in_conn(
        self, conn: Any, plan_id: str
    ) -> StudyPlanView | None:
        conn = wrap_conn(conn)
        row = conn.execute(
            "SELECT * FROM study_plans WHERE id = ? AND owner_id = ?",
            (plan_id, self._owner_id),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_plan(conn, row)

    def get_active_plan_for_course(self, course: str) -> StudyPlanView | None:
        with self._open() as conn:
            return self.get_active_plan_for_course_in_conn(conn, course)

    def get_active_plan_for_course_in_conn(
        self, conn: Any, course: str
    ) -> StudyPlanView | None:
        conn = wrap_conn(conn)
        row = conn.execute(
            """
            SELECT * FROM study_plans
            WHERE owner_id = ? AND course = ? AND status = 'active'
            LIMIT 1
            """,
            (self._owner_id, course),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_plan(conn, row)

    def active_plan_impact(self, course: str) -> ExistingActivePlanImpact | None:
        plan = self.get_active_plan_for_course(course)
        if plan is None:
            return None
        return ExistingActivePlanImpact(
            plan_id=plan.id,
            course=plan.course,
            target_date=plan.target_date,
            daily_minutes=plan.daily_minutes,
            version=plan.version,
            total_items=plan.counts.total,
            passed_count=plan.counts.passed,
            in_progress_count=plan.counts.in_progress,
            skipped_count=plan.counts.skipped,
        )

    def find_plan_by_source_action(
        self, conn: Any, action_id: str
    ) -> StudyPlanView | None:
        conn = wrap_conn(conn)
        row = conn.execute(
            """
            SELECT * FROM study_plans
            WHERE source_action_id = ? AND owner_id = ?
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (action_id, self._owner_id),
        ).fetchone()
        if row is None:
            return None
        return self._hydrate_plan(conn, row)

    def find_skipped_item_by_action(
        self, conn: Any, action_id: str
    ) -> tuple[StudyPlanView, StudyPlanItemView] | None:
        conn = wrap_conn(conn)
        row = conn.execute(
            """
            SELECT i.id AS item_id, i.plan_id
            FROM study_plan_items i
            JOIN study_plans p ON p.id = i.plan_id
            WHERE i.skip_action_id = ? AND p.owner_id = ?
            LIMIT 1
            """,
            (action_id, self._owner_id),
        ).fetchone()
        if row is None:
            return None
        plan = self.get_plan_in_conn(conn, str(row["plan_id"]))
        if plan is None:
            return None
        item = next((it for it in plan.items if it.id == str(row["item_id"])), None)
        if item is None:
            return None
        return plan, item

    def list_account_attempted_question_ids(self, course: str) -> tuple[str, ...]:
        """收集当前账号可追溯的已做真题 ID（来自已作答的原题或关联真题的练习），用于选题避重。"""

        with self._open() as conn:
            qids: list[str] = []
            seen: set[str] = set()
            # 1. 在真题卡上提交过作答（selection 绑定了有 student_answer_text 的 problem）
            rows1 = conn.execute(
                """
                SELECT DISTINCT qs.question_id
                FROM question_selections qs
                JOIN conversations c ON c.id = qs.conversation_id
                JOIN problems pr ON pr.id = qs.problem_id
                WHERE c.owner_id = ?
                  AND pr.student_answer_text IS NOT NULL
                  AND TRIM(pr.student_answer_text) != ''
                """,
                (self._owner_id,),
            ).fetchall()
            for r in rows1:
                qid = str(r["question_id"])
                if qid not in seen:
                    seen.add(qid)
                    qids.append(qid)

            # 2. 基于真题生成的练习且已有作答
            rows2 = conn.execute(
                """
                SELECT DISTINCT eqs.question_id
                FROM exercise_question_sources eqs
                JOIN exercises e ON e.id = eqs.exercise_id
                JOIN conversations c ON c.id = e.conversation_id
                WHERE c.owner_id = ?
                  AND e.status IN ('submitted', 'revealed')
                """,
                (self._owner_id,),
            ).fetchall()
            for r in rows2:
                qid = str(r["question_id"])
                if qid not in seen:
                    seen.add(qid)
                    qids.append(qid)
            return tuple(qids)

    def find_prior_attempt_summary(
        self,
        *,
        question_id: str,
        build_id: str | None = None,
        content_sha256: str | None = None,
        selection_id: str | None = None,
        source_conversation_id: str | None = None,
    ) -> PlanPriorAttemptSummary | None:
        """按同账号、当前计划题的 build/hash/绑定来源与作答时间，准确取回最新非空作答。"""

        with self._open() as conn:
            clauses = [
                "qs.question_id = ?",
                "c.owner_id = ?",
                "pr.student_answer_text IS NOT NULL",
                "TRIM(pr.student_answer_text) != ''",
            ]
            params: list[Any] = [question_id, self._owner_id]
            if build_id:
                clauses.append("qs.build_id = ?")
                params.append(build_id)
            if content_sha256:
                clauses.append("qs.content_sha256 = ?")
                params.append(content_sha256)
            where = " AND ".join(clauses)
            row = conn.execute(
                f"""
                SELECT qs.conversation_id, pr.student_answer_text,
                       pr.explanation_json, pr.updated_at
                FROM question_selections qs
                JOIN conversations c ON c.id = qs.conversation_id
                JOIN problems pr ON pr.id = qs.problem_id
                WHERE {where}
                ORDER BY pr.updated_at DESC, qs.updated_at DESC
                LIMIT 1
                """,
                params,
            ).fetchone()
            if row is None:
                return None
            ans = str(row["student_answer_text"] or "").strip()
            if not ans:
                return None
            eval_summary: str | None = None
            raw_exp = row["explanation_json"]
            if raw_exp:
                try:
                    parsed = json.loads(raw_exp)
                    if isinstance(parsed, dict):
                        eval_summary = str(
                            parsed.get("summary")
                            or parsed.get("problem_summary")
                            or parsed.get("error_analysis")
                            or parsed.get("diagnosis")
                            or parsed.get("feedback")
                            or ""
                        ).strip()[:160] or None
                except ValueError:
                    eval_summary = None
            return PlanPriorAttemptSummary(
                source_conversation_id=str(
                    row["conversation_id"] or source_conversation_id or ""
                ),
                has_answer=True,
                student_answer_excerpt=ans[:200],
                evaluation_summary=eval_summary,
                updated_at=str(row["updated_at"]) if row["updated_at"] else None,
            )

    # ------------------------------------------------------------------
    # 事务内写入（供 PendingActionService 同事务调用）
    # ------------------------------------------------------------------

    def create_or_replace_in_tx(
        self,
        conn: Any,
        *,
        course: str,
        exam_type: str | None,
        target_date: str,
        daily_minutes: int,
        items: list[PlanDraftItem],
        deferred_items: list[PlanDraftItem],
        profile_snapshot: dict[str, Any],
        source_action_id: str,
        expected_active_version: str | None = None,
    ) -> tuple[StudyPlanView, str | None]:
        """在同一事务内归档旧活跃计划（如有）并创建新活跃计划，返回 (new_plan, archived_plan_id)。"""

        conn = wrap_conn(conn)
        existing = self.get_active_plan_for_course_in_conn(conn, course)
        current_ver_token = (
            f"{existing.id}:{existing.version}" if existing is not None else "none"
        )
        if (
            expected_active_version is not None
            and expected_active_version != current_ver_token
        ):
            raise StudyPlanConflictError("该课程的活跃计划状态已变化，请刷新提案后重试。")

        now = _now_iso()
        archived_id: str | None = None
        if existing is not None:
            archived_id = existing.id
            conn.execute(
                """
                UPDATE study_plans
                SET status = 'archived', version = version + 1, updated_at = ?
                WHERE id = ? AND owner_id = ? AND status = 'active'
                """,
                (now, existing.id, self._owner_id),
            )

        plan_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO study_plans (
                id, owner_id, course, exam_type, target_date, daily_minutes,
                status, version, source_action_id, profile_snapshot_json,
                deferred_items_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'active', 1, ?, ?, ?, ?, ?)
            """,
            (
                plan_id,
                self._owner_id,
                course,
                exam_type,
                target_date,
                int(daily_minutes),
                source_action_id,
                json.dumps(profile_snapshot, ensure_ascii=False),
                json.dumps(
                    [item.model_dump(mode="json") for item in deferred_items],
                    ensure_ascii=False,
                ),
                now,
                now,
            ),
        )
        for idx, draft in enumerate(items):
            conn.execute(
                """
                INSERT INTO study_plan_items (
                    id, plan_id, sort_order, knowledge_point, kp_slug,
                    estimated_minutes, status, priority_reason, evidence_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    plan_id,
                    idx,
                    draft.knowledge_point,
                    draft.kp_slug,
                    int(draft.estimated_minutes),
                    draft.priority_reason,
                    json.dumps(draft.evidence, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        created = self.get_plan_in_conn(conn, plan_id)
        assert created is not None
        return created, archived_id

    def update_plan_in_tx(
        self,
        conn: Any,
        *,
        plan_id: str,
        expected_version: int,
        exam_type: str | None,
        target_date: str,
        daily_minutes: int,
        items: list[PlanDraftItem],
        deferred_items: list[PlanDraftItem],
        source_action_id: str,
    ) -> StudyPlanView:
        """在事务内更新现有计划（保留已完成/已跳过/进行中单元进度，仅重建未开始剩余项）。"""

        conn = wrap_conn(conn)
        existing = self.get_plan_in_conn(conn, plan_id)
        if existing is None:
            raise StudyPlanNotFoundError("冲刺计划不存在。")
        if existing.version != expected_version:
            raise StudyPlanConflictError("计划版本已变化，请刷新提案后重试。")
        if existing.status not in ("active", "paused"):
            raise StudyPlanInvalidError("已归档或已完成的计划不能再调整。")

        now = _now_iso()
        # 1. 保留已过关、已跳过或正在进行的单元及其稳定 ID 与绑定记录
        preserved = [
            it
            for it in existing.items
            if it.status in ("passed", "skipped", "in_progress", "needs_review")
        ]
        preserved_keys = {
            (it.kp_slug or "").strip().lower() or it.knowledge_point.strip().lower()
            for it in preserved
        }
        # 2. 对既有 pending 单元建立索引：若仍在新提案中，原地 UPDATE 保持稳定 ID（绝不 delete+recreate）
        existing_pending_by_key: dict[str, StudyPlanItemView] = {}
        for it in existing.items:
            if it.status == "pending":
                k = (it.kp_slug or "").strip().lower() or it.knowledge_point.strip().lower()
                existing_pending_by_key.setdefault(k, it)

        next_order = 0
        for it in preserved:
            conn.execute(
                "UPDATE study_plan_items SET sort_order = ?, updated_at = ? WHERE id = ?",
                (next_order, now, it.id),
            )
            next_order += 1

        reused_pending_ids: set[str] = set()
        for draft in items:
            key = (draft.kp_slug or "").strip().lower() or draft.knowledge_point.strip().lower()
            if key in preserved_keys:
                continue
            existing_pending = existing_pending_by_key.get(key)
            if existing_pending is not None:
                reused_pending_ids.add(existing_pending.id)
                conn.execute(
                    """
                    UPDATE study_plan_items
                    SET sort_order = ?,
                        knowledge_point = ?,
                        kp_slug = ?,
                        estimated_minutes = ?,
                        priority_reason = ?,
                        evidence_json = ?,
                        updated_at = ?
                    WHERE id = ? AND plan_id = ?
                    """,
                    (
                        next_order,
                        draft.knowledge_point,
                        draft.kp_slug,
                        int(draft.estimated_minutes),
                        draft.priority_reason,
                        json.dumps(draft.evidence, ensure_ascii=False),
                        now,
                        existing_pending.id,
                        plan_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO study_plan_items (
                        id, plan_id, sort_order, knowledge_point, kp_slug,
                        estimated_minutes, status, priority_reason, evidence_json,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        plan_id,
                        next_order,
                        draft.knowledge_point,
                        draft.kp_slug,
                        int(draft.estimated_minutes),
                        draft.priority_reason,
                        json.dumps(draft.evidence, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
            next_order += 1

        # 仅删除被移出计划的未开始旧单元
        for old_pending in existing_pending_by_key.values():
            if old_pending.id not in reused_pending_ids:
                conn.execute(
                    "DELETE FROM study_plan_items WHERE id = ? AND plan_id = ?",
                    (old_pending.id, plan_id),
                )

        cur = conn.execute(
            """
            UPDATE study_plans
            SET exam_type = ?,
                target_date = ?,
                daily_minutes = ?,
                version = version + 1,
                source_action_id = ?,
                deferred_items_json = ?,
                updated_at = ?
            WHERE id = ? AND owner_id = ? AND version = ?
            """,
            (
                exam_type,
                target_date,
                int(daily_minutes),
                source_action_id,
                json.dumps(
                    [item.model_dump(mode="json") for item in deferred_items],
                    ensure_ascii=False,
                ),
                now,
                plan_id,
                self._owner_id,
                expected_version,
            ),
        )
        if cur.rowcount != 1:
            raise StudyPlanConflictError("计划版本已变化，请刷新提案后重试。")
        updated = self.get_plan_in_conn(conn, plan_id)
        assert updated is not None
        return updated

    def skip_item_in_tx(
        self,
        conn: Any,
        *,
        plan_id: str,
        item_id: str,
        expected_version: int,
        skip_action_id: str,
        reason: str | None = None,
    ) -> tuple[StudyPlanView, StudyPlanItemView]:
        """事务内跳过单元，并在全部单元均过关或跳过时自动结束计划。"""

        conn = wrap_conn(conn)
        existing = self.get_plan_in_conn(conn, plan_id)
        if existing is None:
            raise StudyPlanNotFoundError("冲刺计划不存在。")
        if existing.version != expected_version:
            raise StudyPlanConflictError("计划版本已变化，请刷新后重试。")
        target = next((it for it in existing.items if it.id == item_id), None)
        if target is None:
            raise StudyPlanNotFoundError("计划单元不存在。")
        if target.status == "passed":
            raise StudyPlanInvalidError("已过关的单元不能跳过。")

        now = _now_iso()
        evidence = dict(target.evidence)
        if reason:
            evidence["skip_reason"] = reason
        conn.execute(
            """
            UPDATE study_plan_items
            SET status = 'skipped',
                skip_action_id = ?,
                evidence_json = ?,
                updated_at = ?
            WHERE id = ? AND plan_id = ?
            """,
            (
                skip_action_id,
                json.dumps(evidence, ensure_ascii=False),
                now,
                item_id,
                plan_id,
            ),
        )
        # 检查是否所有单元均已过关或跳过
        remaining = first_col(
            conn.execute(
                """
                SELECT COUNT(*) AS n FROM study_plan_items
                WHERE plan_id = ? AND status NOT IN ('passed', 'skipped')
                """,
                (plan_id,),
            ).fetchone()
        )
        new_plan_status = "completed" if int(remaining or 0) == 0 else existing.status
        cur = conn.execute(
            """
            UPDATE study_plans
            SET status = ?, version = version + 1, updated_at = ?
            WHERE id = ? AND owner_id = ? AND version = ?
            """,
            (new_plan_status, now, plan_id, self._owner_id, expected_version),
        )
        if cur.rowcount != 1:
            raise StudyPlanConflictError("计划版本已变化，请刷新后重试。")
        updated_plan = self.get_plan_in_conn(conn, plan_id)
        assert updated_plan is not None
        updated_item = next(it for it in updated_plan.items if it.id == item_id)
        return updated_plan, updated_item

    # ------------------------------------------------------------------
    # 独立写入（开始单元 / 状态切换）
    # ------------------------------------------------------------------

    def bind_item_question(
        self,
        *,
        plan_id: str,
        item_id: str,
        question_id: str | None,
        build_id: str | None,
        content_sha256: str | None,
        selection_id: str | None,
        conversation_id: str,
        attempt_id: str | None = None,
    ) -> tuple[StudyPlanView, StudyPlanItemView]:
        now = _now_iso()
        with self._open_write() as conn:
            plan = self.get_plan_in_conn(conn, plan_id)
            if plan is None:
                raise StudyPlanNotFoundError("冲刺计划不存在。")
            if plan.status == "archived":
                raise StudyPlanConflictError("该冲刺计划已归档，无法开始或继续单元。")
            item = next((it for it in plan.items if it.id == item_id), None)
            if item is None:
                raise StudyPlanNotFoundError("计划单元不存在。")
            if item.status == "skipped":
                raise StudyPlanConflictError("该单元已跳过，无法开始练习。")
            new_status = "in_progress" if item.status == "pending" else item.status
            progress_changed = (new_status != item.status) or (
                question_id is not None and item.active_question_id != question_id
            )
            # 原作答按账号和题目版本找回。当前绑定始终指向刚打开它的会话。
            conn.execute(
                """
                UPDATE study_plan_items
                SET status = ?,
                    active_question_id = COALESCE(?, active_question_id),
                    active_build_id = COALESCE(?, active_build_id),
                    active_content_sha256 = COALESCE(?, active_content_sha256),
                    active_selection_id = COALESCE(?, active_selection_id),
                    active_conversation_id = ?,
                    active_attempt_id = COALESCE(?, active_attempt_id),
                    updated_at = ?
                WHERE id = ? AND plan_id = ?
                """,
                (
                    new_status,
                    question_id,
                    build_id,
                    content_sha256,
                    selection_id,
                    conversation_id,
                    attempt_id,
                    now,
                    item_id,
                    plan_id,
                ),
            )
            if progress_changed:
                # 单元进度变化时递增 plan.version，使旧替换/调整确认卡的影响摘要自然失效
                conn.execute(
                    "UPDATE study_plans SET version = version + 1, updated_at = ? WHERE id = ? AND owner_id = ?",
                    (now, plan_id, self._owner_id),
                )
            else:
                conn.execute(
                    "UPDATE study_plans SET updated_at = ? WHERE id = ? AND owner_id = ?",
                    (now, plan_id, self._owner_id),
                )
            updated = self.get_plan_in_conn(conn, plan_id)
            assert updated is not None
            updated_item = next(it for it in updated.items if it.id == item_id)
            return updated, updated_item

    # ------------------------------------------------------------------
    # R009 B：作答诊断证据、提示等级、过关推进与验证题绑定
    # ------------------------------------------------------------------

    def find_active_item_for_question(
        self,
        question_id: str,
        *,
        build_id: str | None = None,
        content_sha256: str | None = None,
        conversation_id: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[StudyPlanView, StudyPlanItemView] | None:
        """定位当前账号活跃计划中绑定到该真题（且版本/哈希一致）的单元。"""

        def _query(c: sqlite3.Connection) -> tuple[StudyPlanView, StudyPlanItemView] | None:
            rows = c.execute(
                """
                SELECT i.plan_id, i.id AS item_id, i.active_build_id, i.active_content_sha256,
                       i.active_conversation_id, i.status
                FROM study_plan_items i
                JOIN study_plans p ON p.id = i.plan_id
                WHERE p.owner_id = ?
                  AND p.status = 'active'
                  AND i.active_question_id = ?
                  AND i.status != 'skipped'
                ORDER BY
                    CASE WHEN i.active_conversation_id = ? THEN 0 ELSE 1 END ASC,
                    i.updated_at DESC
                """,
                (self._owner_id, question_id, conversation_id or ""),
            ).fetchall()
            for r in rows:
                b_id = str(r["active_build_id"] or "")
                c_sha = str(r["active_content_sha256"] or "")
                if build_id and b_id and b_id != build_id:
                    continue
                if content_sha256 and c_sha and c_sha != content_sha256:
                    continue
                plan = self.get_plan_in_conn(c, str(r["plan_id"]))
                if plan is None:
                    continue
                item = next((it for it in plan.items if it.id == str(r["item_id"])), None)
                if item is not None:
                    return plan, item
            return None

        if conn is not None:
            return _query(wrap_conn(conn))
        with self._open() as opened:
            return _query(opened)

    def find_active_item_for_exercise(
        self,
        exercise_id: str,
        *,
        conversation_id: str | None = None,
        conn: Any | None = None,
    ) -> tuple[StudyPlanView, StudyPlanItemView] | None:
        """定位当前账号活跃计划中绑定到该练习/变式题的单元。"""

        def _query(c: Any) -> tuple[StudyPlanView, StudyPlanItemView] | None:
            row = c.execute(
                """
                SELECT i.plan_id, i.id AS item_id
                FROM study_plan_items i
                JOIN study_plans p ON p.id = i.plan_id
                WHERE p.owner_id = ?
                  AND p.status = 'active'
                  AND i.active_exercise_id = ?
                  AND i.status != 'skipped'
                ORDER BY
                    CASE WHEN i.active_conversation_id = ? THEN 0 ELSE 1 END ASC,
                    i.updated_at DESC
                LIMIT 1
                """,
                (self._owner_id, exercise_id, conversation_id or ""),
            ).fetchone()
            if row is None:
                return None
            plan = self.get_plan_in_conn(c, str(row["plan_id"]))
            if plan is None:
                return None
            item = next((it for it in plan.items if it.id == str(row["item_id"])), None)
            return (plan, item) if item is not None else None

        if conn is not None:
            return _query(wrap_conn(conn))
        with self._open() as opened:
            return _query(opened)

    def has_prior_reveal_or_hint(
        self,
        *,
        item_id: str,
        question_key: str,
        question_id: str | None = None,
        build_id: str | None = None,
        content_sha256: str | None = None,
        exercise_id: str | None = None,
        before_iso: str | None = None,
        conn: Any | None = None,
    ) -> tuple[bool, HintLevel]:
        """冻结检查同账号跨会话/跨重建/跨替换计划的答案揭示与提示等级（严格只认 <= before_iso，不反向污染已提交作答）。"""

        cutoff = _to_iso(before_iso)

        def _query(c: Any) -> tuple[bool, HintLevel]:
            revealed = False
            hint_level: HintLevel = "none"
            # 1. 真题跨会话答案揭示：同时按 question_id 或题面 content_sha256 匹配（防止重建索引换 build_id 洗白旧揭示）
            if question_id or content_sha256:
                match_clauses: list[str] = []
                match_params: list[Any] = [self._owner_id, cutoff]
                if question_id:
                    match_clauses.append("qs.question_id = ?")
                    match_params.append(question_id)
                if content_sha256:
                    match_clauses.append("qs.content_sha256 = ?")
                    match_params.append(content_sha256)
                q_rows = c.execute(
                    f"""
                    SELECT qs.answer_revealed_at, qs.question_id, qs.content_sha256
                    FROM question_selections qs
                    JOIN conversations cv ON cv.id = qs.conversation_id
                    WHERE cv.owner_id = ?
                      AND qs.answer_revealed_at IS NOT NULL
                      AND qs.answer_revealed_at <= ?
                      AND ({' OR '.join(match_clauses)})
                    LIMIT 1
                    """,
                    tuple(match_params),
                ).fetchall()
                if q_rows:
                    revealed = True

            # 2. 练习/变式参考解答揭示
            if not revealed and exercise_id:
                ex_row = c.execute(
                    """
                    SELECT e.revealed_solution_at, e.answered_after_revealed
                    FROM exercises e
                    JOIN conversations cv ON cv.id = e.conversation_id
                    WHERE cv.owner_id = ? AND e.id = ?
                    """,
                    (self._owner_id, exercise_id),
                ).fetchone()
                if ex_row is not None:
                    rev_at = str(ex_row["revealed_solution_at"] or "")
                    if (rev_at and rev_at <= cutoff) or int(ex_row["answered_after_revealed"] or 0) == 1:
                        revealed = True

            # 3. 同账号同题提示等级：按 owner_id + question_key 跨会话/跨替换计划查询（防止换计划洗白同题关键提示）
            h_rows = c.execute(
                """
                SELECT hint_level FROM study_plan_item_hints
                WHERE owner_id = ?
                  AND question_key = ?
                  AND created_at <= ?
                """,
                (self._owner_id, question_key, cutoff),
            ).fetchall()
            for hr in h_rows:
                lvl = str(hr["hint_level"] or "")
                if lvl == "substantive":
                    hint_level = "substantive"
                    break
                if lvl == "light":
                    hint_level = "light"
            return revealed, hint_level

        if conn is not None:
            return _query(wrap_conn(conn))
        with self._open() as opened:
            return _query(opened)

    def record_hint(
        self,
        *,
        plan_id: str,
        item_id: str,
        conversation_id: str,
        turn_request_id: str,
        question_key: str,
        hint_level: Literal["light", "substantive"],
        source_action: str,
    ) -> None:
        """幂等记录提示等级；同轮同动作再次记录时只升不降（light -> substantive）。"""

        now = _now_iso()
        with self._open_write() as conn:
            existing = conn.execute(
                """
                SELECT id, hint_level FROM study_plan_item_hints
                WHERE owner_id = ? AND item_id = ? AND turn_request_id = ? AND source_action = ?
                """,
                (self._owner_id, item_id, turn_request_id, source_action),
            ).fetchone()
            if existing is not None:
                if str(existing["hint_level"]) == "light" and hint_level == "substantive":
                    conn.execute(
                        "UPDATE study_plan_item_hints SET hint_level = 'substantive' WHERE id = ?",
                        (str(existing["id"]),),
                    )
                return
            conn.execute(
                """
                INSERT INTO study_plan_item_hints (
                    id, owner_id, plan_id, item_id, conversation_id,
                    turn_request_id, question_key, hint_level, source_action, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    self._owner_id,
                    plan_id,
                    item_id,
                    conversation_id,
                    turn_request_id,
                    question_key,
                    hint_level,
                    source_action,
                    now,
                ),
            )

    def list_item_evidence(
        self, item_id: str, *, limit: int = 20
    ) -> list[PlanEvidenceView]:
        with self._open() as conn:
            rows = conn.execute(
                """
                SELECT * FROM study_plan_evidence
                WHERE owner_id = ? AND item_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (self._owner_id, item_id, max(1, min(limit, 100))),
            ).fetchall()
            return [self._row_to_evidence(r) for r in rows]

    def list_item_attempted_question_keys(self, item_id: str) -> tuple[str, ...]:
        """返回该单元已尝试或已绑定的全部题目 key，防止换题验证回退到刚失败题。"""

        keys: list[str] = []
        seen: set[str] = set()
        with self._open() as conn:
            it_row = conn.execute(
                """
                SELECT i.active_question_id, i.active_exercise_id, i.evidence_json
                FROM study_plan_items i
                JOIN study_plans p ON p.id = i.plan_id
                WHERE p.owner_id = ? AND i.id = ?
                """,
                (self._owner_id, item_id),
            ).fetchone()
            if it_row is not None:
                for val in (it_row["active_question_id"], it_row["active_exercise_id"]):
                    if val and str(val) not in seen:
                        seen.add(str(val))
                        keys.append(str(val))
                try:
                    ev_obj = json.loads(it_row["evidence_json"] or "{}")
                    if isinstance(ev_obj, dict):
                        for qk in ev_obj.get("seen_question_ids") or []:
                            if qk and str(qk) not in seen:
                                seen.add(str(qk))
                                keys.append(str(qk))
                except ValueError:
                    pass
            ev_rows = conn.execute(
                """
                SELECT DISTINCT question_key FROM study_plan_evidence
                WHERE owner_id = ? AND item_id = ?
                """,
                (self._owner_id, item_id),
            ).fetchall()
            for r in ev_rows:
                qk = str(r["question_key"] or "")
                if qk and qk not in seen:
                    seen.add(qk)
                    keys.append(qk)
        return tuple(keys)

    def list_item_and_account_exercise_statements(
        self, item_id: str, *, limit: int = 30
    ) -> tuple[str, ...]:
        """按 owner_id 隔离读取本单元历史/镜像绑定练习及同账号近期练习题面，供跨会话与重启后去重。"""

        ex_ids: list[str] = []
        seen_ids: set[str] = set()
        stmts: list[str] = []
        seen_stmts: set[str] = set()
        with self._open() as conn:
            it_row = conn.execute(
                """
                SELECT i.active_exercise_id, i.evidence_json
                FROM study_plan_items i
                JOIN study_plans p ON p.id = i.plan_id
                WHERE p.owner_id = ? AND i.id = ?
                """,
                (self._owner_id, item_id),
            ).fetchone()
            if it_row is not None:
                if it_row["active_exercise_id"]:
                    eid = str(it_row["active_exercise_id"])
                    seen_ids.add(eid)
                    ex_ids.append(eid)
                try:
                    ev_obj = json.loads(it_row["evidence_json"] or "{}")
                    if isinstance(ev_obj, dict):
                        for cand in ev_obj.get("seen_exercise_ids") or []:
                            eid = str(cand or "")
                            if eid and eid not in seen_ids:
                                seen_ids.add(eid)
                                ex_ids.append(eid)
                except ValueError:
                    pass
            ev_rows = conn.execute(
                """
                SELECT DISTINCT exercise_id FROM study_plan_evidence
                WHERE owner_id = ? AND item_id = ? AND exercise_id IS NOT NULL
                """,
                (self._owner_id, item_id),
            ).fetchall()
            for r in ev_rows:
                eid = str(r["exercise_id"] or "")
                if eid and eid not in seen_ids:
                    seen_ids.add(eid)
                    ex_ids.append(eid)

            if ex_ids:
                placeholders = ",".join("?" for _ in ex_ids)
                bound_rows = conn.execute(
                    f"""
                    SELECT e.statement_text
                    FROM exercises e
                    JOIN conversations c ON c.id = e.conversation_id
                    WHERE c.owner_id = ? AND e.id IN ({placeholders})
                    ORDER BY e.created_at DESC
                    """,
                    (self._owner_id, *ex_ids),
                ).fetchall()
                for r in bound_rows:
                    st = str(r["statement_text"] or "").strip()
                    if st and st not in seen_stmts:
                        seen_stmts.add(st)
                        stmts.append(st)

            recent_rows = conn.execute(
                """
                SELECT e.statement_text
                FROM exercises e
                JOIN conversations c ON c.id = e.conversation_id
                WHERE c.owner_id = ?
                ORDER BY e.created_at DESC
                LIMIT ?
                """,
                (self._owner_id, max(1, min(limit, 50))),
            ).fetchall()
            for r in recent_rows:
                st = str(r["statement_text"] or "").strip()
                if st and st not in seen_stmts:
                    seen_stmts.add(st)
                    stmts.append(st)
        return tuple(stmts)

    def record_evidence_and_apply_diagnosis(
        self,
        *,
        plan_id: str,
        item_id: str,
        conversation_id: str,
        turn_request_id: str,
        source_kind: SourceKind,
        question_key: str,
        build_id: str | None,
        content_sha256: str | None,
        problem_id: str | None,
        exercise_id: str | None,
        attempt_id: str | None,
        answered_after_revealed: bool,
        prior_hint_level: HintLevel,
        source_verified: bool,
        raw_diagnosis: DiagnosisCategory | None,
        is_correct: bool | None,
        needs_supplement: bool,
        evaluation_failed: bool,
        detail: dict[str, Any],
        before_iso: str | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> tuple[StudyPlanView, StudyPlanItemView, PlanEvidenceView, bool]:
        """单事务写入持久诊断证据并按服务端 DB 硬规则推进单元状态（支持复用外层写事务连接）。"""

        if conn is not None:
            return self.record_evidence_and_apply_diagnosis_in_tx(
                conn,
                plan_id=plan_id,
                item_id=item_id,
                conversation_id=conversation_id,
                turn_request_id=turn_request_id,
                source_kind=source_kind,
                question_key=question_key,
                build_id=build_id,
                content_sha256=content_sha256,
                problem_id=problem_id,
                exercise_id=exercise_id,
                attempt_id=attempt_id,
                answered_after_revealed=answered_after_revealed,
                prior_hint_level=prior_hint_level,
                source_verified=source_verified,
                raw_diagnosis=raw_diagnosis,
                is_correct=is_correct,
                needs_supplement=needs_supplement,
                evaluation_failed=evaluation_failed,
                detail=detail,
                before_iso=before_iso,
            )
        with self._open_write() as opened:
            return self.record_evidence_and_apply_diagnosis_in_tx(
                opened,
                plan_id=plan_id,
                item_id=item_id,
                conversation_id=conversation_id,
                turn_request_id=turn_request_id,
                source_kind=source_kind,
                question_key=question_key,
                build_id=build_id,
                content_sha256=content_sha256,
                problem_id=problem_id,
                exercise_id=exercise_id,
                attempt_id=attempt_id,
                answered_after_revealed=answered_after_revealed,
                prior_hint_level=prior_hint_level,
                source_verified=source_verified,
                raw_diagnosis=raw_diagnosis,
                is_correct=is_correct,
                needs_supplement=needs_supplement,
                evaluation_failed=evaluation_failed,
                detail=detail,
                before_iso=before_iso,
            )

    def record_evidence_and_apply_diagnosis_in_tx(
        self,
        conn: Any,
        *,
        plan_id: str,
        item_id: str,
        conversation_id: str,
        turn_request_id: str,
        source_kind: SourceKind,
        question_key: str,
        build_id: str | None,
        content_sha256: str | None,
        problem_id: str | None,
        exercise_id: str | None,
        attempt_id: str | None,
        answered_after_revealed: bool,
        prior_hint_level: HintLevel,
        source_verified: bool,
        raw_diagnosis: DiagnosisCategory | None,
        is_correct: bool | None,
        needs_supplement: bool,
        evaluation_failed: bool,
        detail: dict[str, Any],
        before_iso: str | None = None,
    ) -> tuple[StudyPlanView, StudyPlanItemView, PlanEvidenceView, bool]:
        """事务内全量 DB 核验持久轮次、绑定、学生证据、揭示/提示时序后再落盘与推进。"""

        conn = wrap_conn(conn)
        now = _now_iso()
        plan_row = conn.execute(
            "SELECT * FROM study_plans WHERE id = ? AND owner_id = ?",
            (plan_id, self._owner_id),
        ).fetchone()
        if plan_row is None:
            raise StudyPlanNotFoundError("冲刺计划不存在。")
        item_row = conn.execute(
            "SELECT * FROM study_plan_items WHERE id = ? AND plan_id = ?",
            (item_id, plan_id),
        ).fetchone()
        if item_row is None:
            raise StudyPlanNotFoundError("计划单元不存在。")

        # 幂等：同账号+同单元+同轮次+同题源不重复写入或重复推进
        existing_ev = conn.execute(
            """
            SELECT * FROM study_plan_evidence
            WHERE owner_id = ? AND item_id = ? AND turn_request_id = ? AND source_kind = ?
            """,
            (self._owner_id, item_id, turn_request_id, source_kind),
        ).fetchone()
        if existing_ev is not None:
            plan = self.get_plan_in_conn(conn, plan_id)
            assert plan is not None
            item = next(it for it in plan.items if it.id == item_id)
            return plan, item, self._row_to_evidence(existing_ev), False

        # --- 事务内 DB 硬核验（绝不信任裸入参）---
        db_verified = True
        verify_fail_reason: str | None = None
        process_missing_for_long_q = False
        effective_raw_diag = raw_diagnosis
        effective_is_correct = is_correct
        effective_needs_supp = needs_supplement
        effective_revealed = bool(answered_after_revealed)
        effective_hint: HintLevel = prior_hint_level
        db_before_iso = _to_iso(before_iso) if before_iso is not None else now

        # 1) 核验持久 conversation_turns 且会话归属当前账号
        turn_row = conn.execute(
            """
            SELECT t.request_id, t.started_at, t.status
            FROM conversation_turns t
            JOIN conversations c ON c.id = t.conversation_id
            WHERE c.owner_id = ? AND t.conversation_id = ? AND t.request_id = ?
            """,
            (self._owner_id, conversation_id, turn_request_id),
        ).fetchone()
        if turn_row is None:
            db_verified = False
            verify_fail_reason = "missing_persisted_turn"
        else:
            turn_created = str(turn_row["started_at"] or "")
            if turn_created and (before_iso is None or turn_created < db_before_iso):
                db_before_iso = turn_created

        # 2) 核验单元当前真实绑定（防止并发旧结果/未绑定会话误推进）
        if db_verified and item_row["active_conversation_id"] != conversation_id:
            db_verified = False
            verify_fail_reason = "stale_conversation_binding"
        if db_verified:
            if source_kind == "real_question":
                if (
                    not item_row["active_question_id"]
                    or str(item_row["active_question_id"]) != question_key
                ):
                    db_verified = False
                    verify_fail_reason = "stale_or_unbound_question"
                elif (
                    item_row["active_build_id"]
                    and build_id
                    and str(item_row["active_build_id"]) != build_id
                ):
                    db_verified = False
                    verify_fail_reason = "build_mismatch"
                elif (
                    item_row["active_content_sha256"]
                    and content_sha256
                    and str(item_row["active_content_sha256"]) != content_sha256
                ):
                    db_verified = False
                    verify_fail_reason = "content_hash_mismatch"
            else:
                if (
                    not item_row["active_exercise_id"]
                    or not exercise_id
                    or str(item_row["active_exercise_id"]) != exercise_id
                ):
                    db_verified = False
                    verify_fail_reason = "stale_or_unbound_exercise"

        # 3) 讲义题必须再校验所绑定 personal_materials 与物理页哈希仍有效（源失效不得过关）
        if db_verified and source_kind == "material_question":
            try:
                it_ev = json.loads(item_row["evidence_json"] or "{}")
            except ValueError:
                it_ev = {}
            vm = it_ev.get("verification_material") if isinstance(it_ev, dict) else None
            if not isinstance(vm, dict) or not vm.get("material_id") or not vm.get("page_number"):
                db_verified = False
                verify_fail_reason = "missing_material_binding"
            else:
                mat_row = conn.execute(
                    """
                    SELECT m.id, m.file_sha256
                    FROM personal_materials m
                    JOIN conversation_materials cm ON cm.material_id = m.id
                    WHERE m.id = ? AND m.owner_id = ? AND cm.conversation_id = ?
                    """,
                    (str(vm["material_id"]), self._owner_id, conversation_id),
                ).fetchone()
                page_row = (
                    conn.execute(
                        """
                        SELECT page_no, extracted_text
                        FROM personal_material_pages
                        WHERE material_id = ? AND page_no = ?
                        """,
                        (str(vm["material_id"]), int(vm["page_number"])),
                    ).fetchone()
                    if mat_row is not None
                    else None
                )
                if (
                    mat_row is None
                    or page_row is None
                    or not str(page_row["extracted_text"] or "").strip()
                    or (
                        vm.get("file_sha256")
                        and str(mat_row["file_sha256"] or "") != str(vm["file_sha256"])
                    )
                ):
                    db_verified = False
                    verify_fail_reason = "material_source_invalid"

        # 4) 从 DB 核验持久评价与真实学生提交证据（非 evaluation_failed 时）
        if db_verified and not evaluation_failed:
            if source_kind == "real_question":
                if not problem_id:
                    db_verified = False
                    verify_fail_reason = "missing_problem_id"
                else:
                    prob_row = conn.execute(
                        """
                        SELECT p.id, p.status, p.student_answer_text, p.solution_text, p.explanation_json,
                               qs.question_type, qs.question_id, qs.build_id, qs.content_sha256
                        FROM problems p
                        JOIN question_selections qs ON qs.problem_id = p.id
                        WHERE p.id = ? AND p.conversation_id = ? AND qs.conversation_id = ? AND qs.question_id = ?
                        """,
                        (problem_id, conversation_id, conversation_id, question_key),
                    ).fetchone()
                    if prob_row is None or str(prob_row["status"]) != "explained":
                        db_verified = False
                        verify_fail_reason = "missing_persisted_problem"
                    else:
                        s_ans = str(prob_row["student_answer_text"] or "").strip()
                        s_sol = str(prob_row["solution_text"] or "").strip()
                        q_type = str(prob_row["question_type"] or "")
                        has_process = bool(s_sol) or conn.execute(
                            """
                            SELECT 1 FROM problem_attachments
                            WHERE problem_id = ? AND role IN ('solution', 'student_solution')
                            LIMIT 1
                            """,
                            (problem_id,),
                        ).fetchone() is not None
                        if not s_ans and not has_process:
                            db_verified = False
                            verify_fail_reason = "missing_student_submission"
                        process_missing_for_long_q = q_type in ("solve", "proof", "code") and not has_process
                        # 优先以 DB 持久化 explanation_json 中的 diagnosis 为准
                        try:
                            exp_obj = json.loads(prob_row["explanation_json"] or "{}")
                        except ValueError:
                            exp_obj = {}
                        db_diag = exp_obj.get("diagnosis") if isinstance(exp_obj, dict) else None
                        if isinstance(db_diag, dict) and db_diag.get("category"):
                            effective_raw_diag = db_diag.get("category")  # type: ignore[assignment]
                            effective_is_correct = db_diag.get("is_correct")
                            effective_needs_supp = bool(db_diag.get("needs_supplement", False))
                        else:
                            # 持久化评价缺失新契约 diagnosis：保守降级待验证，绝不误过关
                            effective_raw_diag = "insufficient_steps"
                            effective_is_correct = None
                            effective_needs_supp = True
            else:
                if not exercise_id or not attempt_id:
                    db_verified = False
                    verify_fail_reason = "missing_exercise_attempt_id"
                else:
                    att_row = conn.execute(
                        """
                        SELECT ea.id, ea.student_answer_text, ea.student_solution_text,
                               ea.answered_after_revealed, ea.evaluation_json, ea.created_at
                        FROM exercise_attempts ea
                        JOIN exercises e ON e.id = ea.exercise_id
                        WHERE ea.id = ? AND ea.exercise_id = ? AND e.conversation_id = ?
                        """,
                        (attempt_id, exercise_id, conversation_id),
                    ).fetchone()
                    if att_row is None or not att_row["evaluation_json"]:
                        db_verified = False
                        verify_fail_reason = "missing_persisted_attempt_evaluation"
                    else:
                        s_ans = str(att_row["student_answer_text"] or "").strip()
                        s_sol = str(att_row["student_solution_text"] or "").strip()
                        att_imgs = first_col(
                            conn.execute(
                                "SELECT COUNT(*) AS n FROM exercise_attempt_attachments WHERE attempt_id = ?",
                                (attempt_id,),
                            ).fetchone()
                        )
                        if not s_ans and not s_sol and int(att_imgs or 0) == 0:
                            db_verified = False
                            verify_fail_reason = "missing_student_submission"
                        if int(att_row["answered_after_revealed"] or 0) == 1:
                            effective_revealed = True
                        try:
                            eval_obj = json.loads(att_row["evaluation_json"] or "{}")
                        except ValueError:
                            eval_obj = {}
                        if not isinstance(eval_obj, dict):
                            db_verified = False
                            verify_fail_reason = "corrupt_evaluation_json"
                        else:
                            indep = eval_obj.get("independence_assessment")
                            if indep == "after_reveal":
                                effective_revealed = True
                            elif indep == "unclear":
                                effective_needs_supp = True
                            db_cat = eval_obj.get("diagnosis_category")
                            effective_is_correct = eval_obj.get("is_correct")
                            effective_needs_supp = bool(
                                effective_needs_supp or eval_obj.get("needs_supplement", False)
                            )
                            if db_cat in (
                                "concept_confusion",
                                "calculation_error",
                                "insufficient_steps",
                                "independent_pass",
                            ):
                                effective_raw_diag = db_cat  # type: ignore[assignment]
                            else:
                                # 缺失 diagnosis_category 不再一概推定 calculation_error，一律降级待验证
                                effective_raw_diag = "insufficient_steps"
                                effective_needs_supp = True

        # 5) 事务内再次核验提交前跨会话/跨重建/跨替换计划的答案揭示与提示等级
        prior_rev_db, prior_hint_db = self.has_prior_reveal_or_hint(
            item_id=item_id,
            question_key=question_key,
            question_id=(question_key if source_kind == "real_question" else None),
            build_id=build_id,
            content_sha256=content_sha256,
            exercise_id=exercise_id,
            before_iso=db_before_iso,
            conn=conn,
        )
        effective_revealed = bool(effective_revealed or prior_rev_db)
        if prior_hint_db == "substantive" or effective_hint == "substantive":
            effective_hint = "substantive"
        elif prior_hint_db == "light" or effective_hint == "light":
            effective_hint = "light"

        effective_source_verified = bool(source_verified and db_verified)

        prior_rows = conn.execute(
            """
            SELECT question_key, diagnosis, attempt_role, source_verified, detail_json
            FROM study_plan_evidence
            WHERE owner_id = ? AND item_id = ?
            ORDER BY created_at ASC
            """,
            (self._owner_id, item_id),
        ).fetchall()
        prior_qkeys = {str(r["question_key"]) for r in prior_rows}
        if question_key in prior_qkeys:
            attempt_role: AttemptRole = "same_question_retry"
        elif prior_qkeys:
            attempt_role = "verification_question"
        else:
            attempt_role = "initial_question"

        def _row_gate_reason(r: Any) -> str | None:
            if not int(r["source_verified"] or 0):
                return None
            raw_detail = r["detail_json"]
            if not raw_detail:
                return None
            try:
                parsed = json.loads(str(raw_detail))
            except ValueError:
                return None
            if isinstance(parsed, dict):
                val = parsed.get("gate_reason")
                return str(val) if val is not None else None
            return None

        prior_mistakes = {
            str(r["question_key"]) for r in prior_rows
            if r["diagnosis"] in ("concept_confusion", "calculation_error")
            or _row_gate_reason(r) == "choice_incorrect"
        }
        had_prior_issue = bool(int(item_row["verification_required"] or 0)) or bool(prior_mistakes)
        same_question_rows = [r for r in prior_rows if str(r["question_key"]) == question_key]
        verification_question = attempt_role == "verification_question" or any(
            r["attempt_role"] == "verification_question" for r in same_question_rows
        )
        needs_fresh_question = question_key in prior_mistakes or (had_prior_issue and not verification_question)

        # 服务端硬规则判定最终 diagnosis 与 independence_verified（绝不盲信模型口头结论）
        independence_verified = False
        final_diagnosis: DiagnosisCategory
        if evaluation_failed or not effective_source_verified:
            final_diagnosis = "evaluation_failed"
        elif effective_needs_supp or effective_is_correct is None:
            final_diagnosis = "insufficient_steps"
        elif effective_is_correct is False:
            if effective_raw_diag in ("concept_confusion", "calculation_error"):
                final_diagnosis = effective_raw_diag
            else:
                # 无明确错误分类依据时不臆断计算失误，退化为步骤不足/待补证
                final_diagnosis = "insufficient_steps"
        else:
            # effective_is_correct is True：逐项核验独立性与过程门禁
            if effective_raw_diag == "concept_confusion":
                final_diagnosis = "concept_confusion"
            elif process_missing_for_long_q:
                final_diagnosis = "insufficient_steps"
            elif effective_revealed or effective_hint == "substantive":
                final_diagnosis = "insufficient_steps"
            elif needs_fresh_question:
                final_diagnosis = "insufficient_steps"
            elif effective_raw_diag != "independent_pass":
                final_diagnosis = "insufficient_steps"
            else:
                final_diagnosis = "independent_pass"
                independence_verified = True

        enriched_detail = dict(detail or {})
        if verify_fail_reason:
            enriched_detail["verify_fail_reason"] = verify_fail_reason
        if process_missing_for_long_q:
            enriched_detail["gate_reason"] = "missing_process_for_long_question"
        if (effective_is_correct is True and not independence_verified and effective_source_verified
                and not process_missing_for_long_q and not effective_needs_supp):
            if effective_revealed:
                enriched_detail["gate_reason"] = "answer_revealed_before_attempt"
            elif effective_hint == "substantive":
                enriched_detail["gate_reason"] = "substantive_hint_before_attempt"
            elif needs_fresh_question:
                enriched_detail["gate_reason"] = "same_question_retry_requires_new_question"
        feedback = feedback_for_attempt(
            final_diagnosis,
            is_correct=effective_is_correct,
            needs_supplement=effective_needs_supp,
            gate_reason=enriched_detail.get("gate_reason"),
        )
        enriched_detail["needs_different_question_verification"] = feedback.action in (
            "verify_with_new_question", "check_material_and_retest", "retry_calculation",
        )

        evidence_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO study_plan_evidence (
                id, owner_id, plan_id, item_id, conversation_id, turn_request_id,
                source_kind, question_key, build_id, content_sha256,
                problem_id, exercise_id, attempt_id, attempt_role,
                answered_after_revealed, prior_hint_level, had_prior_issue, source_verified,
                diagnosis, is_correct, needs_supplement, independence_verified,
                detail_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                evidence_id,
                self._owner_id,
                plan_id,
                item_id,
                conversation_id,
                turn_request_id,
                source_kind,
                question_key,
                build_id,
                content_sha256,
                problem_id,
                exercise_id,
                attempt_id,
                attempt_role,
                1 if effective_revealed else 0,
                effective_hint,
                1 if had_prior_issue else 0,
                1 if effective_source_verified else 0,
                final_diagnosis,
                None if effective_is_correct is None else (1 if effective_is_correct else 0),
                1 if effective_needs_supp else 0,
                1 if independence_verified else 0,
                json.dumps(enriched_detail, ensure_ascii=False),
                now,
            ),
        )

        # 仅当计划处于 active 且本条证据通过 DB 校验时才推进单元/计划状态（绝不从 archived/paused 自动 completed）
        plan_status_before = str(plan_row["status"])
        old_status = str(item_row["status"])
        old_ver_req = int(item_row["verification_required"] or 0)
        new_status = old_status
        new_ver_req = old_ver_req
        new_passed_ev = item_row["passed_evidence_id"]
        bump_version = False

        if plan_status_before == "active" and effective_source_verified and old_status not in ("passed", "skipped"):
            if final_diagnosis == "independent_pass" and independence_verified:
                new_status = "passed"
                new_ver_req = 0
                new_passed_ev = evidence_id
                bump_version = True
            elif final_diagnosis in ("concept_confusion", "calculation_error") or (
                effective_is_correct is False and enriched_detail.get("gate_reason") == "choice_incorrect"
            ):
                new_status = "needs_review"
                new_ver_req = 1
                bump_version = (old_status != new_status or old_ver_req != new_ver_req)
            elif (
                effective_is_correct is True
                and not independence_verified
                and not process_missing_for_long_q
                and not effective_needs_supp
                and (effective_revealed or effective_hint == "substantive" or needs_fresh_question)
            ):
                new_status = "needs_review"
                new_ver_req = 1
                bump_version = (old_status != new_status or old_ver_req != new_ver_req)

        conn.execute(
            """
            UPDATE study_plan_items
            SET status = ?,
                verification_required = ?,
                passed_evidence_id = ?,
                active_attempt_id = COALESCE(?, active_attempt_id),
                updated_at = ?
            WHERE id = ? AND plan_id = ?
            """,
            (
                new_status,
                new_ver_req,
                new_passed_ev,
                (attempt_id or problem_id) if effective_source_verified else None,
                now,
                item_id,
                plan_id,
            ),
        )

        new_plan_status = plan_status_before
        if plan_status_before == "active" and effective_source_verified:
            remaining = first_col(
                conn.execute(
                    """
                    SELECT COUNT(*) AS n FROM study_plan_items
                    WHERE plan_id = ? AND status NOT IN ('passed', 'skipped')
                    """,
                    (plan_id,),
                ).fetchone()
            )
            if int(remaining or 0) == 0:
                new_plan_status = "completed"
                bump_version = True

        if bump_version:
            conn.execute(
                """
                UPDATE study_plans
                SET status = ?, version = version + 1, updated_at = ?
                WHERE id = ? AND owner_id = ?
                """,
                (new_plan_status, now, plan_id, self._owner_id),
            )
        else:
            conn.execute(
                "UPDATE study_plans SET updated_at = ? WHERE id = ? AND owner_id = ?",
                (now, plan_id, self._owner_id),
            )

        ev_row = conn.execute(
            "SELECT * FROM study_plan_evidence WHERE id = ?", (evidence_id,)
        ).fetchone()
        updated_plan = self.get_plan_in_conn(conn, plan_id)
        assert updated_plan is not None and ev_row is not None
        updated_item = next(it for it in updated_plan.items if it.id == item_id)
        return updated_plan, updated_item, self._row_to_evidence(ev_row), True

    def bind_item_verification_source(
        self,
        *,
        plan_id: str,
        item_id: str,
        source_kind: SourceKind,
        conversation_id: str,
        question_id: str | None = None,
        build_id: str | None = None,
        content_sha256: str | None = None,
        selection_id: str | None = None,
        exercise_id: str | None = None,
        verification_material: dict[str, Any] | None = None,
    ) -> tuple[StudyPlanView, StudyPlanItemView]:
        """绑定换题后的不同真题、讲义题或生成变式到当前单元。"""

        now = _now_iso()
        with self._open_write() as conn:
            plan_row = conn.execute(
                "SELECT status FROM study_plans WHERE id = ? AND owner_id = ?",
                (plan_id, self._owner_id),
            ).fetchone()
            if plan_row is None:
                raise StudyPlanNotFoundError("冲刺计划不存在。")
            if str(plan_row["status"]) == "archived":
                raise StudyPlanConflictError("已归档的冲刺计划不能再切换练习题。")
            item_row = conn.execute(
                "SELECT status, evidence_json, active_question_id, active_exercise_id FROM study_plan_items WHERE id = ? AND plan_id = ?",
                (item_id, plan_id),
            ).fetchone()
            if item_row is None:
                raise StudyPlanNotFoundError("计划单元不存在。")
            old_status = str(item_row["status"])
            if old_status == "skipped":
                raise StudyPlanConflictError("已跳过的单元不能再切换练习题。")
            new_status = "in_progress" if old_status in ("pending", "needs_review") else old_status
            progress_changed = new_status != old_status
            try:
                ev_obj = json.loads(item_row["evidence_json"] or "{}")
                if not isinstance(ev_obj, dict):
                    ev_obj = {}
            except ValueError:
                ev_obj = {}
            seen_qids = [str(x) for x in (ev_obj.get("seen_question_ids") or []) if x]
            for q_cand in (item_row["active_question_id"], question_id):
                if q_cand and str(q_cand) not in seen_qids:
                    seen_qids.append(str(q_cand))
            if seen_qids:
                ev_obj["seen_question_ids"] = seen_qids[-50:]
            seen_exids = [str(x) for x in (ev_obj.get("seen_exercise_ids") or []) if x]
            for ex_cand in (item_row["active_exercise_id"], exercise_id):
                if ex_cand and str(ex_cand) not in seen_exids:
                    seen_exids.append(str(ex_cand))
            if seen_exids:
                ev_obj["seen_exercise_ids"] = seen_exids[-50:]
            if verification_material is not None:
                ev_obj["verification_material"] = verification_material
            elif source_kind != "material_question":
                ev_obj.pop("verification_material", None)
            conn.execute(
                """
                UPDATE study_plan_items
                SET status = ?,
                    active_source_kind = ?,
                    active_question_id = ?,
                    active_build_id = ?,
                    active_content_sha256 = ?,
                    active_selection_id = ?,
                    active_exercise_id = ?,
                    active_conversation_id = ?,
                    evidence_json = ?,
                    updated_at = ?
                WHERE id = ? AND plan_id = ?
                """,
                (
                    new_status,
                    source_kind,
                    question_id,
                    build_id,
                    content_sha256,
                    selection_id,
                    exercise_id,
                    conversation_id,
                    json.dumps(ev_obj, ensure_ascii=False),
                    now,
                    item_id,
                    plan_id,
                ),
            )
            if progress_changed:
                conn.execute(
                    "UPDATE study_plans SET version = version + 1, updated_at = ? WHERE id = ? AND owner_id = ?",
                    (now, plan_id, self._owner_id),
                )
            else:
                conn.execute(
                    "UPDATE study_plans SET updated_at = ? WHERE id = ? AND owner_id = ?",
                    (now, plan_id, self._owner_id),
                )
            updated = self.get_plan_in_conn(conn, plan_id)
            assert updated is not None
            updated_item = next(it for it in updated.items if it.id == item_id)
            return updated, updated_item

    @staticmethod
    def _row_to_evidence(row: sqlite3.Row) -> PlanEvidenceView:
        try:
            detail = json.loads(row["detail_json"] or "{}")
            if not isinstance(detail, dict):
                detail = {}
        except ValueError:
            detail = {}
        raw_correct = row["is_correct"]
        return PlanEvidenceView(
            id=str(row["id"]),
            plan_id=str(row["plan_id"]),
            item_id=str(row["item_id"]),
            conversation_id=str(row["conversation_id"]),
            turn_request_id=str(row["turn_request_id"]),
            source_kind=str(row["source_kind"]),  # type: ignore[arg-type]
            question_key=str(row["question_key"]),
            build_id=str(row["build_id"]) if row["build_id"] else None,
            content_sha256=str(row["content_sha256"]) if row["content_sha256"] else None,
            problem_id=str(row["problem_id"]) if row["problem_id"] else None,
            exercise_id=str(row["exercise_id"]) if row["exercise_id"] else None,
            attempt_id=str(row["attempt_id"]) if row["attempt_id"] else None,
            attempt_role=str(row["attempt_role"]),  # type: ignore[arg-type]
            answered_after_revealed=bool(int(row["answered_after_revealed"] or 0)),
            prior_hint_level=str(row["prior_hint_level"] or "none"),  # type: ignore[arg-type]
            had_prior_issue=bool(int(row["had_prior_issue"] or 0)),
            source_verified=bool(int(row["source_verified"] or 0)),
            diagnosis=str(row["diagnosis"]),  # type: ignore[arg-type]
            is_correct=(None if raw_correct is None else bool(int(raw_correct))),
            needs_supplement=bool(int(row["needs_supplement"] or 0)),
            independence_verified=bool(int(row["independence_verified"] or 0)),
            detail=detail,
            created_at=str(row["created_at"]),
        )

    # ------------------------------------------------------------------
    # 水合
    # ------------------------------------------------------------------

    def _hydrate_plan(
        self, conn: sqlite3.Connection, row: sqlite3.Row
    ) -> StudyPlanView:
        item_rows = conn.execute(
            """
            SELECT * FROM study_plan_items
            WHERE plan_id = ?
            ORDER BY sort_order ASC, created_at ASC
            """,
            (row["id"],),
        ).fetchall()
        # 聚合各单元最新诊断与不同题有效独立卡点数
        latest_diag_by_item: dict[str, str] = {}
        stuck_qkeys_by_item: dict[str, set[str]] = {}
        active_attempts = {str(it["id"]): it["active_attempt_id"] for it in item_rows}
        feedback_by_item = {}
        try:
            ev_rows = conn.execute(
                """
                SELECT item_id, question_key, diagnosis, answered_after_revealed,
                       prior_hint_level, source_verified, created_at, is_correct,
                       needs_supplement, detail_json, COALESCE(attempt_id, problem_id) AS submitted_id
                FROM study_plan_evidence
                WHERE plan_id = ? AND owner_id = ?
                ORDER BY created_at DESC
                """,
                (row["id"], self._owner_id),
            ).fetchall()
            for er in ev_rows:
                iid = str(er["item_id"])
                diag = str(er["diagnosis"])
                if iid not in latest_diag_by_item:
                    latest_diag_by_item[iid] = diag
                if iid not in feedback_by_item and er["submitted_id"] and er["submitted_id"] == active_attempts.get(iid):
                    try:
                        evidence_detail = json.loads(er["detail_json"] or "{}")
                    except ValueError:
                        evidence_detail = {}
                    gate_reason = evidence_detail.get("gate_reason") if isinstance(evidence_detail, dict) else None
                    feedback_by_item[iid] = feedback_for_attempt(
                        diag, is_correct=None if er["is_correct"] is None else bool(er["is_correct"]),
                        needs_supplement=bool(er["needs_supplement"]),
                        gate_reason=gate_reason if isinstance(gate_reason, str) else None,
                    )
                if (
                    diag in ("concept_confusion", "calculation_error")
                    and int(er["answered_after_revealed"] or 0) == 0
                    and str(er["prior_hint_level"] or "none") != "substantive"
                    and int(er["source_verified"] or 0) == 1
                ):
                    stuck_qkeys_by_item.setdefault(iid, set()).add(str(er["question_key"]))
        except sqlite3.OperationalError:
            pass

        items: list[StudyPlanItemView] = []
        counts = {"pending": 0, "in_progress": 0, "needs_review": 0, "passed": 0, "skipped": 0}
        for it in item_rows:
            st = str(it["status"])
            if st in counts:
                counts[st] += 1
            try:
                evidence = json.loads(it["evidence_json"]) if it["evidence_json"] else {}
            except ValueError:
                evidence = {}
            it_keys = set(it.keys())
            item_id = str(it["id"])
            active_source_kind = (
                str(it["active_source_kind"])
                if "active_source_kind" in it_keys and it["active_source_kind"]
                else "real_question"
            )
            active_exercise_id = (
                str(it["active_exercise_id"])
                if "active_exercise_id" in it_keys and it["active_exercise_id"]
                else None
            )
            verification_required = bool(
                int(it["verification_required"] or 0)
                if "verification_required" in it_keys
                else 0
            )
            passed_evidence_id = (
                str(it["passed_evidence_id"])
                if "passed_evidence_id" in it_keys and it["passed_evidence_id"]
                else None
            )
            recent_diag = latest_diag_by_item.get(item_id)
            distinct_stuck = len(stuck_qkeys_by_item.get(item_id, set()))
            next_hint: str | None = None
            if st == "passed":
                next_hint = "已独立验证过关"
            elif st == "needs_review":
                if distinct_stuck >= 2:
                    next_hint = f"已在 {distinct_stuck} 道不同题卡住，建议调整或重排计划"
                elif verification_required:
                    next_hint = "纠偏后请换一道不同题独立验证"
                else:
                    next_hint = "待复核巩固"
            items.append(
                StudyPlanItemView(
                    id=item_id,
                    plan_id=str(it["plan_id"]),
                    sort_order=int(it["sort_order"]),
                    knowledge_point=str(it["knowledge_point"]),
                    kp_slug=str(it["kp_slug"]) if it["kp_slug"] else None,
                    estimated_minutes=int(it["estimated_minutes"]),
                    status=st,  # type: ignore[arg-type]
                    priority_reason=str(it["priority_reason"]),
                    evidence=evidence if isinstance(evidence, dict) else {},
                    active_question_id=str(it["active_question_id"]) if it["active_question_id"] else None,
                    active_build_id=str(it["active_build_id"]) if it["active_build_id"] else None,
                    active_content_sha256=str(it["active_content_sha256"]) if it["active_content_sha256"] else None,
                    active_selection_id=str(it["active_selection_id"]) if it["active_selection_id"] else None,
                    active_conversation_id=str(it["active_conversation_id"]) if it["active_conversation_id"] else None,
                    active_attempt_id=str(it["active_attempt_id"]) if it["active_attempt_id"] else None,
                    active_source_kind=active_source_kind,  # type: ignore[arg-type]
                    active_exercise_id=active_exercise_id,
                    verification_required=verification_required,
                    passed_evidence_id=passed_evidence_id,
                    recent_diagnosis=recent_diag,  # type: ignore[arg-type]
                    attempt_feedback=feedback_by_item.get(item_id),
                    distinct_stuck_questions=distinct_stuck,
                    next_action_hint=next_hint,
                    created_at=str(it["created_at"]),
                    updated_at=str(it["updated_at"]),
                )
            )
        try:
            deferred_raw = json.loads(row["deferred_items_json"] or "[]")
            deferred_items = [
                PlanDraftItem.model_validate(entry)
                for entry in deferred_raw
                if isinstance(entry, dict)
            ]
        except Exception:
            deferred_items = []
        try:
            snapshot = json.loads(row["profile_snapshot_json"] or "{}")
            if not isinstance(snapshot, dict):
                snapshot = {}
        except ValueError:
            snapshot = {}

        return StudyPlanView(
            id=str(row["id"]),
            course=str(row["course"]),
            exam_type=str(row["exam_type"]) if row["exam_type"] else None,  # type: ignore[arg-type]
            target_date=str(row["target_date"]),
            daily_minutes=int(row["daily_minutes"]),
            status=str(row["status"]),  # type: ignore[arg-type]
            version=int(row["version"]),
            counts=StudyPlanCounts(total=len(items), **counts),
            items=items,
            deferred_items=deferred_items,
            profile_snapshot=snapshot,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )
