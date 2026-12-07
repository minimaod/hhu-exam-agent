"""R005：Pending Action（待确认动作）持久化、版本重验与幂等确认/取消服务。

覆盖三类结构化确认交互：
1. memory_mutate：删除或修改有歧义的学习记忆时选择目标；
2. material_generate：指定 PDF 页码生成复习成果时核对或修改页码和产物；
3. select_question：多个题目满足描述时选择具体题目。

安全与幂等约束：
- 归属校验：仅允许动作所属账号在原会话内读取、确认或取消；跨账号返回 404；
- 幂等性：重复确认（双击、断流重试）返回同一执行结果，每次获准动作最多产生一次业务效果；
- 取消后旧卡不可执行；目标版本变化时拒绝执行并提示重新选择；
- 仅允许修改 editable_fields 白名单内的参数，参数非法返回 422。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Iterator, Literal

from pydantic import BaseModel, ConfigDict, Field

PendingActionType = Literal[
    "memory_mutate",
    "material_generate",
    "select_question",
    "study_plan_create",
    "study_plan_update",
    "study_plan_skip_item",
]
STUDY_PLAN_ACTION_TYPES = frozenset(
    {"study_plan_create", "study_plan_update", "study_plan_skip_item"}
)
PendingActionStatus = Literal["pending", "confirmed", "cancelled", "expired"]

# 进程内正在执行的确认任务，用于同 idempotency_key 并发请求等待并复用同一结果，避免二次执行。
_INFLIGHT_CONFIRMS: dict[tuple[str, str], asyncio.Task["PendingActionActionResponse"]] = {}


class PendingActionError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


class PendingActionOption(BaseModel):
    id: str
    label: str
    description: str | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


class PendingActionView(BaseModel):
    id: str
    conversation_id: str
    turn_request_id: str
    action_type: PendingActionType
    status: PendingActionStatus
    title: str
    consequence: str
    target_ref: str | None = None
    target_version: str | None = None
    options: list[PendingActionOption] = Field(default_factory=list)
    defaults: dict[str, Any] = Field(default_factory=dict)
    editable_fields: list[str] = Field(default_factory=list)
    meta: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    created_at: str
    resolved_at: str | None = None


class PendingActionConfirmRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=1, max_length=120)
    overrides: dict[str, Any] = Field(default_factory=dict)


class PendingActionActionResponse(BaseModel):
    action: PendingActionView
    replayed: bool = False
    message: str


def memory_target_version(entry: BaseModel) -> str:
    data = json.dumps(entry.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _validate_overrides(
    action_type: PendingActionType,
    payload: dict[str, Any],
    editable_fields: list[str],
    overrides: dict[str, Any],
) -> dict[str, Any]:
    allowed = set(editable_fields)
    unknown = [k for k in overrides if k not in allowed]
    if unknown:
        raise PendingActionError(
            422,
            "FIELD_NOT_EDITABLE",
            f"以下字段不允许修改：{', '.join(unknown)}。",
        )

    merged = {**(payload.get("defaults") or {}), **overrides}
    options = payload.get("options") or []
    option_ids = {str(item.get("id")) for item in options if isinstance(item, dict)}

    if action_type == "memory_mutate":
        entry_id = str(merged.get("entry_id") or "").strip()
        if not entry_id:
            raise PendingActionError(422, "MISSING_TARGET", "请选择要操作的学习记忆条目。")
        if option_ids and entry_id not in option_ids:
            raise PendingActionError(422, "INVALID_OPTION", "所选学习记忆条目不在候选列表中。")
        for name, limit in (("course", 40), ("knowledge_point", 120), ("note", 500), ("reason", 500)):
            value = merged.get(name)
            if value is not None and (not isinstance(value, str) or len(value) > limit):
                raise PendingActionError(422, "INVALID_MEMORY_FIELD", f"字段 {name} 需要不超过 {limit} 字的文本。")
        merged["entry_id"] = entry_id

    elif action_type == "select_question":
        qid = str(merged.get("question_id") or "").strip()
        if not qid:
            raise PendingActionError(422, "MISSING_TARGET", "请选择具体题目。")
        if option_ids and qid not in option_ids:
            raise PendingActionError(422, "INVALID_OPTION", "所选题目不在候选列表中。")
        merged["question_id"] = qid

    elif action_type == "material_generate":
        material_id = str(merged.get("material_id") or "").strip()
        if option_ids:
            if not material_id:
                raise PendingActionError(422, "MISSING_TARGET", "请选择要使用的 PDF 资料。")
            if material_id not in option_ids:
                raise PendingActionError(422, "INVALID_OPTION", "所选 PDF 资料不在候选列表中。")
            merged["material_id"] = material_id
        material_page_counts = payload.get("material_page_counts") or {}
        if material_id and isinstance(material_page_counts, dict) and material_id in material_page_counts:
            page_count = int(material_page_counts[material_id] or 0)
        else:
            page_count = int(payload.get("page_count") or 0)
        start_page = merged.get("start_page")
        end_page = merged.get("end_page")
        if start_page is not None:
            try:
                start_page = int(start_page)
            except (TypeError, ValueError) as exc:
                raise PendingActionError(422, "INVALID_PAGE", "起始页码必须是正整数。") from exc
            if start_page < 1 or (page_count and start_page > page_count):
                raise PendingActionError(422, "INVALID_PAGE", f"起始页码超出资料范围（1–{page_count}）。")
            merged["start_page"] = start_page
        if end_page is not None:
            try:
                end_page = int(end_page)
            except (TypeError, ValueError) as exc:
                raise PendingActionError(422, "INVALID_PAGE", "结束页码必须是正整数。") from exc
            if end_page < 1 or (page_count and end_page > page_count):
                raise PendingActionError(422, "INVALID_PAGE", f"结束页码超出资料范围（1–{page_count}）。")
            merged["end_page"] = end_page
        if start_page is not None and end_page is not None and end_page < start_page:
            raise PendingActionError(422, "INVALID_PAGE", "结束页码不能小于起始页码。")
        if merged.get("coverage_mode", "full") not in ("full", "recognize", "partial"):
            raise PendingActionError(422, "INVALID_COVERAGE_MODE", "请选择有效的缺页处理方式。")
        outputs = merged.get("outputs")
        if not isinstance(outputs, list) or not outputs:
            raise PendingActionError(422, "INVALID_OUTPUTS", "至少选择一种要生成的复习产物。")
        valid_outputs = {"notes", "quiz", "graph"}
        if any(not isinstance(item, str) or item not in valid_outputs for item in outputs):
            raise PendingActionError(422, "INVALID_OUTPUTS", "产物类型仅支持 notes、quiz、graph。")
        merged["outputs"] = list(dict.fromkeys(outputs))

    elif action_type in ("study_plan_create", "study_plan_update"):
        import re
        from datetime import date

        from app.study_plans.models import MAX_DAILY_MINUTES

        target_date = merged.get("target_date")
        if target_date is not None:
            raw_date = str(target_date).strip()
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", raw_date):
                raise PendingActionError(422, "INVALID_TARGET_DATE", "目标日期格式须为 YYYY-MM-DD。")
            try:
                date.fromisoformat(raw_date)
            except ValueError as exc:
                raise PendingActionError(422, "INVALID_TARGET_DATE", "目标日期无效。") from exc
            merged["target_date"] = raw_date

        daily_minutes = merged.get("daily_minutes")
        if daily_minutes is not None:
            if type(daily_minutes) is not int or not 1 <= daily_minutes <= MAX_DAILY_MINUTES:
                raise PendingActionError(
                    422, "INVALID_DAILY_MINUTES",
                    f"每日学习时间请输入 1 到 {MAX_DAILY_MINUTES} 之间的整数分钟。",
                )

        if "exam_type" in merged and merged["exam_type"] is not None:
            if merged["exam_type"] not in ("midterm", "final", "other"):
                raise PendingActionError(422, "INVALID_EXAM_TYPE", "考试类型仅支持 midterm、final 或 other。")

        if "selected_item_keys" in merged and merged["selected_item_keys"] is not None:
            keys = merged["selected_item_keys"]
            if not isinstance(keys, list) or not keys:
                raise PendingActionError(422, "INVALID_PLAN_ITEMS", "至少保留一个复习单元。")
            candidate_keys = {
                str(item.get("item_key"))
                for item in (payload.get("candidate_items") or [])
                if isinstance(item, dict) and item.get("item_key")
            }
            cleaned_keys: list[str] = []
            for key in keys:
                k = str(key or "").strip()
                if not k or (candidate_keys and k not in candidate_keys):
                    raise PendingActionError(422, "INVALID_PLAN_ITEMS", "包含不在提案候选范围内的单元。")
                if k not in cleaned_keys:
                    cleaned_keys.append(k)
            merged["selected_item_keys"] = cleaned_keys

        if "must_cover" in merged and merged["must_cover"] is not None:
            mc = merged["must_cover"]
            if not isinstance(mc, list) or any(not isinstance(x, str) or len(x.strip()) > 120 for x in mc):
                raise PendingActionError(422, "INVALID_MUST_COVER", "必复习重点须为文本列表。")
            merged["must_cover"] = [x.strip() for x in mc if x.strip()]

    elif action_type == "study_plan_skip_item":
        reason = merged.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 120):
            raise PendingActionError(422, "INVALID_SKIP_REASON", "跳过说明不能超过 120 字。")

    return merged


class PendingActionService:
    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)

    @contextmanager
    def _open(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            yield conn
        finally:
            conn.close()

    def create(
        self,
        *,
        owner_id: str,
        conversation_id: str,
        turn_request_id: str,
        action_type: PendingActionType,
        title: str,
        consequence: str,
        target_ref: str | None = None,
        target_version: str | None = None,
        options: list[dict[str, Any]] | None = None,
        defaults: dict[str, Any] | None = None,
        editable_fields: list[str] | None = None,
        extra_payload: dict[str, Any] | None = None,
    ) -> PendingActionView:
        action_id = str(uuid.uuid4())
        now = _now_iso()
        payload = {
            "title": title,
            "consequence": consequence,
            "options": options or [],
            "defaults": defaults or {},
            **(extra_payload or {}),
        }
        editable = list(editable_fields or [])
        with self._open() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO pending_actions (
                    id, owner_id, conversation_id, turn_request_id, action_type,
                    status, target_ref, target_version, payload_json,
                    editable_fields_json, created_at
                ) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (
                    action_id,
                    owner_id,
                    conversation_id,
                    turn_request_id,
                    action_type,
                    target_ref,
                    target_version,
                    json.dumps(payload, ensure_ascii=False),
                    json.dumps(editable, ensure_ascii=False),
                    now,
                ),
            )
            conn.commit()
            row = conn.execute(
                "SELECT * FROM pending_actions WHERE id = ?", (action_id,)
            ).fetchone()
        assert row is not None
        return self._row_to_view(row)

    def list_for_conversation(
        self, owner_id: str, conversation_id: str
    ) -> list[PendingActionView]:
        with self._open() as conn:
            rows = conn.execute(
                """
                SELECT * FROM pending_actions
                WHERE owner_id = ? AND conversation_id = ?
                ORDER BY created_at ASC
                """,
                (owner_id, conversation_id),
            ).fetchall()
        return [self._row_to_view(r) for r in rows]

    def get_for_owner(
        self, owner_id: str, conversation_id: str, action_id: str
    ) -> PendingActionView:
        with self._open() as conn:
            row = conn.execute(
                """
                SELECT * FROM pending_actions
                WHERE id = ? AND owner_id = ? AND conversation_id = ?
                """,
                (action_id, owner_id, conversation_id),
            ).fetchone()
        if row is None:
            raise PendingActionError(404, "PENDING_ACTION_NOT_FOUND", "待确认动作不存在。")
        return self._row_to_view(row)

    async def confirm(
        self,
        *,
        owner_id: str,
        conversation_id: str,
        action_id: str,
        idempotency_key: str,
        overrides: dict[str, Any],
        version_checker: Callable[[PendingActionView, dict[str, Any]], bool] | None = None,
        executor: Callable[[PendingActionView, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        transactional_executor: Callable[[sqlite3.Connection, PendingActionView, dict[str, Any]], dict[str, Any]] | None = None,
        recovery_checker: Callable[[sqlite3.Connection, PendingActionView], dict[str, Any] | None] | None = None,
    ) -> PendingActionActionResponse:
        with self._open() as conn:
            row = conn.execute(
                """
                SELECT * FROM pending_actions
                WHERE id = ? AND owner_id = ? AND conversation_id = ?
                """,
                (action_id, owner_id, conversation_id),
            ).fetchone()
        if row is None:
            raise PendingActionError(404, "PENDING_ACTION_NOT_FOUND", "待确认动作不存在。")

        view = self._row_to_view(row)
        if view.status == "confirmed":
            return PendingActionActionResponse(
                action=view,
                replayed=True,
                message="该操作已确认并执行完成，返回已保存结果。",
            )
        if view.status == "cancelled":
            raise PendingActionError(
                409,
                "PENDING_ACTION_CANCELLED",
                "该待确认动作已取消，旧确认卡不能再执行。",
            )
        if view.status == "expired":
            raise PendingActionError(
                409,
                "PENDING_ACTION_EXPIRED",
                "目标状态已变化，当前确认卡已失效，请重新选择。",
            )

        payload = json.loads(row["payload_json"])
        editable_fields = json.loads(row["editable_fields_json"])
        merged_params = _validate_overrides(
            view.action_type, payload, editable_fields, overrides
        )

        # R009 A：冲刺计划类动作走单 SQLite BEGIN IMMEDIATE 事务，不依赖进程内 task 判断权属，
        # 天然序列化多连接并发，并完整覆盖“已抢占未写计划”与“已写计划未存回执”两处退出窗口。
        if view.action_type in STUDY_PLAN_ACTION_TYPES and transactional_executor is not None:
            with self._open() as conn:
                conn.execute("BEGIN IMMEDIATE")
                fresh = conn.execute(
                    """
                    SELECT * FROM pending_actions
                    WHERE id = ? AND owner_id = ? AND conversation_id = ?
                    """,
                    (action_id, owner_id, conversation_id),
                ).fetchone()
                if fresh is None:
                    conn.rollback()
                    raise PendingActionError(404, "PENDING_ACTION_NOT_FOUND", "待确认动作不存在。")
                fresh_view = self._row_to_view(fresh)
                if fresh_view.status == "confirmed":
                    conn.rollback()
                    return PendingActionActionResponse(
                        action=fresh_view,
                        replayed=True,
                        message="该操作已确认并执行完成，返回已保存结果。",
                    )
                if fresh_view.status == "cancelled":
                    conn.rollback()
                    raise PendingActionError(
                        409,
                        "PENDING_ACTION_CANCELLED",
                        "该待确认动作已取消，旧确认卡不能再执行。",
                    )
                if fresh_view.status == "expired":
                    conn.rollback()
                    raise PendingActionError(
                        409,
                        "PENDING_ACTION_EXPIRED",
                        "目标状态已变化，当前确认卡已失效，请重新选择。",
                    )

                # 窗口 ② 恢复：若计划已落盘但上次在写回执前退出，直接补齐回执并返回同一结果。
                if recovery_checker is not None:
                    recovered = recovery_checker(conn, fresh_view)
                    if recovered is not None:
                        now = _now_iso()
                        conn.execute(
                            """
                            UPDATE pending_actions
                            SET status = 'confirmed',
                                idempotency_key = COALESCE(idempotency_key, ?),
                                result_json = ?,
                                resolved_at = ?
                            WHERE id = ? AND status = 'pending'
                            """,
                            (
                                idempotency_key,
                                json.dumps(recovered, ensure_ascii=False),
                                now,
                                action_id,
                            ),
                        )
                        conn.commit()
                        updated = conn.execute(
                            "SELECT * FROM pending_actions WHERE id = ?", (action_id,)
                        ).fetchone()
                        assert updated is not None
                        return PendingActionActionResponse(
                            action=self._row_to_view(updated),
                            replayed=True,
                            message=str(recovered.get("message") or "已恢复并确认操作结果。"),
                        )

                # 版本校验（含窗口 ① 接管后的重新校验）
                if version_checker is not None and not version_checker(fresh_view, merged_params):
                    conn.execute(
                        """
                        UPDATE pending_actions
                        SET status = 'expired',
                            idempotency_key = COALESCE(idempotency_key, ?),
                            resolved_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (idempotency_key, _now_iso(), action_id),
                    )
                    conn.commit()
                    raise PendingActionError(
                        409,
                        "TARGET_VERSION_CHANGED",
                        "计划版本或状态已变化，请刷新提案后重新确认。",
                    )

                try:
                    exec_result = transactional_executor(conn, fresh_view, merged_params)
                    now = _now_iso()
                    conn.execute(
                        """
                        UPDATE pending_actions
                        SET status = 'confirmed',
                            idempotency_key = COALESCE(idempotency_key, ?),
                            result_json = ?,
                            resolved_at = ?
                        WHERE id = ? AND status = 'pending'
                        """,
                        (
                            idempotency_key,
                            json.dumps(exec_result, ensure_ascii=False),
                            now,
                            action_id,
                        ),
                    )
                    conn.commit()
                    updated = conn.execute(
                        "SELECT * FROM pending_actions WHERE id = ?", (action_id,)
                    ).fetchone()
                except PendingActionError:
                    conn.rollback()
                    raise
                except Exception:
                    conn.rollback()
                    raise
            assert updated is not None
            return PendingActionActionResponse(
                action=self._row_to_view(updated),
                replayed=False,
                message=str(exec_result.get("message") or "已确认并执行完成。"),
            )

        assert executor is not None

        # 严格原子抢占：仅当 status='pending' 且 idempotency_key IS NULL 时才允许进入执行器。
        # 将 executor + 写库落盘包装为受保护的 Task，避免请求被 CancelledError 中断后
        # 卡片卡在 pending 且同键永久等待、换键永久报 409。
        inflight_key = (action_id, idempotency_key)
        wait_task: asyncio.Task[PendingActionActionResponse] | None = None
        own_task: asyncio.Task[PendingActionActionResponse] | None = None
        with self._open() as conn:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute(
                "SELECT * FROM pending_actions WHERE id = ? AND owner_id = ?",
                (action_id, owner_id),
            ).fetchone()
            if fresh is None:
                conn.rollback()
                raise PendingActionError(404, "PENDING_ACTION_NOT_FOUND", "待确认动作不存在。")
            if fresh["status"] == "confirmed":
                conn.rollback()
                return PendingActionActionResponse(
                    action=self._row_to_view(fresh),
                    replayed=True,
                    message="该操作已确认并执行完成，返回已保存结果。",
                )
            if fresh["status"] != "pending":
                conn.rollback()
                raise PendingActionError(
                    409,
                    f"PENDING_ACTION_{str(fresh['status']).upper()}",
                    "该待确认动作已结束，无法重复执行。",
                )
            if fresh["idempotency_key"] is not None:
                conn.rollback()
                if fresh["idempotency_key"] == idempotency_key:
                    wait_task = _INFLIGHT_CONFIRMS.get(inflight_key)
                    if wait_task is None:
                        raise PendingActionError(
                            409,
                            "PENDING_ACTION_IN_PROGRESS",
                            "该确认操作正在执行中，请勿重复提交。",
                        )
                else:
                    raise PendingActionError(
                        409,
                        "PENDING_ACTION_IN_PROGRESS",
                        "该确认操作正在执行中，请勿重复提交。",
                    )
            else:
                cur = conn.execute(
                    "UPDATE pending_actions SET idempotency_key = ? "
                    "WHERE id = ? AND status = 'pending' AND idempotency_key IS NULL",
                    (idempotency_key, action_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    raise PendingActionError(
                        409,
                        "PENDING_ACTION_IN_PROGRESS",
                        "该确认操作正在执行中，请勿重复提交。",
                    )
                conn.commit()

                async def _run_and_persist() -> PendingActionActionResponse:
                    try:
                        if version_checker is not None and not version_checker(view, merged_params):
                            self._mark_expired(action_id, idempotency_key)
                            raise PendingActionError(409, "TARGET_VERSION_CHANGED", "目标已变化，请重新选择。")
                        exec_result = await executor(view, merged_params)
                    except BaseException:
                        # 执行失败或被直接取消时清除占位，允许用户修正或重试。
                        with self._open() as rollback_conn:
                            rollback_conn.execute(
                                "UPDATE pending_actions SET idempotency_key = NULL "
                                "WHERE id = ? AND status = 'pending' AND idempotency_key = ?",
                                (action_id, idempotency_key),
                            )
                            rollback_conn.commit()
                        raise
                    now = _now_iso()
                    with self._open() as write_conn:
                        write_conn.execute("BEGIN IMMEDIATE")
                        write_conn.execute(
                            """
                            UPDATE pending_actions
                            SET status = 'confirmed',
                                result_json = ?,
                                resolved_at = ?
                            WHERE id = ? AND status = 'pending'
                            """,
                            (json.dumps(exec_result, ensure_ascii=False), now, action_id),
                        )
                        write_conn.commit()
                        updated = write_conn.execute(
                            "SELECT * FROM pending_actions WHERE id = ?", (action_id,)
                        ).fetchone()
                    assert updated is not None
                    updated_view = self._row_to_view(updated)
                    return PendingActionActionResponse(
                        action=updated_view,
                        replayed=False,
                        message=str(exec_result.get("message") or "已确认并执行完成。"),
                    )

                own_task = asyncio.create_task(_run_and_persist())
                _INFLIGHT_CONFIRMS[inflight_key] = own_task

                def _cleanup(_done_task: asyncio.Task[PendingActionActionResponse]) -> None:
                    if _INFLIGHT_CONFIRMS.get(inflight_key) is _done_task:
                        _INFLIGHT_CONFIRMS.pop(inflight_key, None)

                own_task.add_done_callback(_cleanup)

        if wait_task is not None:
            res = await asyncio.shield(wait_task)
            return PendingActionActionResponse(
                action=res.action,
                replayed=True,
                message=res.message,
            )

        assert own_task is not None
        return await asyncio.shield(own_task)

    def cancel(
        self, *, owner_id: str, conversation_id: str, action_id: str
    ) -> PendingActionActionResponse:
        with self._open() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                """
                SELECT * FROM pending_actions
                WHERE id = ? AND owner_id = ? AND conversation_id = ?
                """,
                (action_id, owner_id, conversation_id),
            ).fetchone()
            if row is None:
                conn.rollback()
                raise PendingActionError(404, "PENDING_ACTION_NOT_FOUND", "待确认动作不存在。")
            if row["status"] == "confirmed":
                conn.rollback()
                raise PendingActionError(409, "PENDING_ACTION_CONFIRMED", "该动作已执行完成，无法取消。")
            if row["status"] == "expired":
                raise PendingActionError(409, "PENDING_ACTION_EXPIRED", "目标已变化，请重新选择。")
            if row["status"] == "cancelled":
                conn.rollback()
                return PendingActionActionResponse(
                    action=self._row_to_view(row),
                    replayed=True,
                    message="已取消该操作。",
                )
            if row["idempotency_key"] is not None:
                conn.rollback()
                raise PendingActionError(
                    409,
                    "PENDING_ACTION_IN_PROGRESS",
                    "该操作已开始执行，无法取消；请等待执行结果。",
                )
            now = _now_iso()
            conn.execute(
                "UPDATE pending_actions SET status = 'cancelled', resolved_at = ? "
                "WHERE id = ? AND status = 'pending' AND idempotency_key IS NULL",
                (now, action_id),
            )
            conn.commit()
            updated = conn.execute(
                "SELECT * FROM pending_actions WHERE id = ?", (action_id,)
            ).fetchone()
        assert updated is not None
        return PendingActionActionResponse(
            action=self._row_to_view(updated),
            replayed=False,
            message="已取消该操作，未产生任何修改。",
        )

    def _mark_expired(self, action_id: str, idempotency_key: str) -> None:
        with self._open() as conn:
            conn.execute(
                "UPDATE pending_actions SET status = 'expired', resolved_at = ? "
                "WHERE id = ? AND status = 'pending' AND idempotency_key = ?",
                (_now_iso(), action_id, idempotency_key),
            )
            conn.commit()

    @staticmethod
    def _row_to_view(row: sqlite3.Row) -> PendingActionView:
        payload = json.loads(row["payload_json"]) if row["payload_json"] else {}
        editable = json.loads(row["editable_fields_json"]) if row["editable_fields_json"] else []
        result = json.loads(row["result_json"]) if row["result_json"] else None
        raw_options = payload.get("options") or []
        options = [
            PendingActionOption(
                id=str(item.get("id", "")),
                label=str(item.get("label", "")),
                description=item.get("description"),
                meta=item.get("meta") if isinstance(item.get("meta"), dict) else {},
            )
            for item in raw_options
            if isinstance(item, dict)
        ]
        return PendingActionView(
            id=row["id"],
            conversation_id=row["conversation_id"],
            turn_request_id=row["turn_request_id"],
            action_type=row["action_type"],
            status=row["status"],
            title=str(payload.get("title") or "请确认操作"),
            consequence=str(payload.get("consequence") or ""),
            target_ref=row["target_ref"],
            target_version=row["target_version"],
            options=options,
            defaults=payload.get("defaults") if isinstance(payload.get("defaults"), dict) else {},
            editable_fields=[str(f) for f in editable],
            meta=payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
            result=result if isinstance(result, dict) else None,
            created_at=row["created_at"],
            resolved_at=row["resolved_at"],
        )
