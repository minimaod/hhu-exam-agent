"""R005：Trace 与事件时间线的双库（SQLite / PostgreSQL）持久化与统计聚合。"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.db.backend import advisory_lock_key
from app.db.runtime import StoreHandle, coerce_store_handle, first_col
from app.tracing.context import TraceRecorder
from app.tracing.models import (
    ScenarioMetricsItem,
    TokenUsageRecord,
    TraceEventView,
    TraceMetricsResponse,
    TurnTraceDetail,
    TurnTraceListResponse,
    TurnTraceSummary,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _percentile(values: list[int], pct: float) -> int | None:
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(round((len(ordered) - 1) * pct))))
    return ordered[idx]


class TraceRepository:
    def __init__(self, db_path: Path | StoreHandle) -> None:
        self._store = coerce_store_handle(db_path)
        self._db_path = self._store.db_path

    @property
    def store(self) -> StoreHandle:
        return self._store

    def create_recorder(
        self,
        *,
        owner_id: str,
        conversation_id: str,
        request_id: str,
        billing_source: str | None = None,
        retry_of_request_id: str | None = None,
        scenario_tag: str | None = None,
    ) -> TraceRecorder:
        trace_id = str(uuid.uuid4())
        now = _now_iso()
        p = self._store.placeholder

        def _op(conn: Any) -> None:
            if self._store.is_postgres:
                lk = advisory_lock_key("trace:attempt", conversation_id, request_id)
                conn.execute("SELECT pg_advisory_xact_lock(%s)", (lk,))
            row = conn.execute(
                f"SELECT COALESCE(MAX(attempt_no), 0) AS n FROM turn_traces "
                f"WHERE conversation_id = {p} AND request_id = {p}",
                (conversation_id, request_id),
            ).fetchone()
            attempt_no = int(first_col(row) or 0) + 1
            conn.execute(
                f"""
                INSERT INTO turn_traces (
                    id, owner_id, conversation_id, request_id,
                    retry_of_request_id, attempt_no, billing_source,
                    scenario_tag, status, model_calls, is_bad_case, started_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, 'running', 0, 0, {p})
                """,
                (
                    trace_id,
                    owner_id,
                    conversation_id,
                    request_id,
                    retry_of_request_id,
                    attempt_no,
                    billing_source,
                    scenario_tag,
                    now,
                ),
            )

        self._store.run_write_tx(_op, read_committed=True)
        return TraceRecorder(
            self._store,
            trace_id=trace_id,
            owner_id=owner_id,
            conversation_id=conversation_id,
            request_id=request_id,
            billing_source=billing_source,
            retry_of_request_id=retry_of_request_id,
            scenario_tag=scenario_tag,
        )

    def append_event(
        self,
        *,
        trace_id: str,
        seq: int,
        event_type: str,
        name: str,
        status: str,
        reason_code: str | None = None,
        latency_ms: int | None = None,
        usage: TokenUsageRecord | None = None,
        public_meta: dict[str, Any] | None = None,
    ) -> None:
        p = self._store.placeholder
        self._store.run_write_tx(
            lambda conn: conn.execute(
                f"""
                INSERT INTO turn_trace_events (
                    trace_id, seq, event_type, name, status, reason_code,
                    latency_ms, usage_json, public_meta_json, created_at
                ) VALUES ({p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p}, {p})
                """,
                (
                    trace_id,
                    seq,
                    event_type,
                    name,
                    status,
                    reason_code,
                    latency_ms,
                    usage.model_dump_json() if usage is not None else None,
                    json.dumps(public_meta or {}, ensure_ascii=False),
                    _now_iso(),
                ),
            )
        )

    def finish_trace(
        self,
        trace_id: str,
        *,
        status: str,
        failed_stage: str | None,
        error_code: str | None,
        scenario_tag: str | None,
        model_calls: int,
        input_tokens: int | None,
        output_tokens: int | None,
        cache_hit_tokens: int | None,
        cache_miss_tokens: int | None,
        first_progress_ms: int | None,
        first_delta_ms: int | None,
        total_ms: int,
    ) -> None:
        p = self._store.placeholder
        self._store.run_write_tx(
            lambda conn: conn.execute(
                f"""
                UPDATE turn_traces
                SET status = {p},
                    failed_stage = {p},
                    error_code = {p},
                    scenario_tag = COALESCE({p}, scenario_tag),
                    model_calls = {p},
                    input_tokens = {p},
                    output_tokens = {p},
                    cache_hit_tokens = {p},
                    cache_miss_tokens = {p},
                    first_progress_ms = COALESCE(first_progress_ms, {p}),
                    first_delta_ms = COALESCE(first_delta_ms, {p}),
                    total_ms = {p},
                    finished_at = {p}
                WHERE id = {p}
                """,
                (
                    status,
                    failed_stage,
                    error_code,
                    scenario_tag,
                    model_calls,
                    input_tokens,
                    output_tokens,
                    cache_hit_tokens,
                    cache_miss_tokens,
                    first_progress_ms,
                    first_delta_ms,
                    total_ms,
                    _now_iso(),
                    trace_id,
                ),
            )
        )

    def update_client_metrics(
        self,
        *,
        owner_id: str,
        conversation_id: str,
        request_id: str,
        first_progress_ms: int | None,
        first_delta_ms: int | None,
    ) -> bool:
        p = self._store.placeholder
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""

        def _op(conn: Any) -> bool:
            row = conn.execute(
                f"""
                SELECT id FROM turn_traces
                WHERE owner_id = {p} AND conversation_id = {p} AND request_id = {p}
                ORDER BY attempt_no DESC LIMIT 1{lock_suffix}
                """,
                (owner_id, conversation_id, request_id),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                f"""
                UPDATE turn_traces
                SET first_progress_ms = COALESCE({p}, first_progress_ms),
                    first_delta_ms = COALESCE({p}, first_delta_ms)
                WHERE id = {p} AND owner_id = {p}
                """,
                (first_progress_ms, first_delta_ms, row["id"], owner_id),
            )
            return True

        return self._store.run_write_tx(_op, read_committed=True)

    def list_traces(
        self,
        *,
        conversation_id: str | None = None,
        status: str | None = None,
        scenario_tag: str | None = None,
        bad_case_only: bool = False,
        limit: int = 50,
        offset: int = 0,
    ) -> TurnTraceListResponse:
        p = self._store.placeholder
        clauses: list[str] = []
        params: list[Any] = []
        if conversation_id:
            clauses.append(f"conversation_id = {p}")
            params.append(conversation_id)
        if status:
            clauses.append(f"status = {p}")
            params.append(status)
        if scenario_tag:
            clauses.append(f"scenario_tag = {p}")
            params.append(scenario_tag)
        if bad_case_only:
            clauses.append("is_bad_case = 1")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._store.read_conn() as conn:
            total = int(
                first_col(
                    conn.execute(f"SELECT COUNT(*) AS n FROM turn_traces {where}", params).fetchone()
                )
                or 0
            )
            rows = conn.execute(
                f"SELECT * FROM turn_traces {where} ORDER BY started_at DESC, attempt_no DESC "
                f"LIMIT {p} OFFSET {p}",
                [*params, limit, offset],
            ).fetchall()
        return TurnTraceListResponse(
            items=[self._row_to_summary(row) for row in rows],
            total=total,
        )

    def get_trace_detail(
        self, conversation_id: str, request_id: str
    ) -> TurnTraceDetail | None:
        p = self._store.placeholder
        with self._store.read_conn() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM turn_traces
                WHERE conversation_id = {p}
                  AND (request_id = {p} OR retry_of_request_id = {p})
                ORDER BY started_at ASC, attempt_no ASC
                """,
                (conversation_id, request_id, request_id),
            ).fetchall()
            if not rows:
                return None
            primary_rows = [r for r in rows if r["request_id"] == request_id]
            target = primary_rows[-1] if primary_rows else rows[-1]
            event_rows = conn.execute(
                f"SELECT * FROM turn_trace_events WHERE trace_id = {p} ORDER BY seq ASC",
                (target["id"],),
            ).fetchall()
        return TurnTraceDetail(
            trace=self._row_to_summary(target),
            attempts=[self._row_to_summary(r) for r in rows],
            events=[self._row_to_event(r) for r in event_rows],
        )

    def mark_bad_case(
        self,
        conversation_id: str,
        request_id: str,
        *,
        is_bad_case: bool,
        note: str | None,
        expected_behavior: str | None,
    ) -> TurnTraceSummary | None:
        p = self._store.placeholder
        lock_suffix = " FOR UPDATE" if self._store.is_postgres else ""

        def _op(conn: Any) -> TurnTraceSummary | None:
            row = conn.execute(
                f"""
                SELECT id FROM turn_traces
                WHERE conversation_id = {p} AND request_id = {p}
                ORDER BY attempt_no DESC LIMIT 1{lock_suffix}
                """,
                (conversation_id, request_id),
            ).fetchone()
            if row is None:
                return None
            conn.execute(
                f"""
                UPDATE turn_traces
                SET is_bad_case = {p},
                    bad_case_note = {p},
                    expected_behavior = {p}
                WHERE id = {p}
                """,
                (1 if is_bad_case else 0, note, expected_behavior, row["id"]),
            )
            updated = conn.execute(
                f"SELECT * FROM turn_traces WHERE id = {p}", (row["id"],)
            ).fetchone()
            return self._row_to_summary(updated) if updated else None

        return self._store.run_write_tx(_op, read_committed=True)

    def aggregate_metrics(self) -> TraceMetricsResponse:
        with self._store.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM turn_traces ORDER BY started_at DESC LIMIT 2000"
            ).fetchall()
        grouped: dict[tuple[str, str], list[Any]] = {}
        for row in rows:
            tag = str(row["scenario_tag"] or "general")
            source = str(row["billing_source"] or "platform")
            grouped.setdefault((tag, source), []).append(row)

        items: list[ScenarioMetricsItem] = []
        for (tag, source), bucket in sorted(grouped.items()):
            total_turns = len(bucket)
            completed = sum(1 for r in bucket if r["status"] == "completed")
            failed = sum(1 for r in bucket if r["status"] in ("failed", "interrupted"))
            avg_calls = round(
                sum(int(r["model_calls"] or 0) for r in bucket) / max(1, total_turns), 2
            )
            totals = [int(r["total_ms"]) for r in bucket if r["total_ms"] is not None]
            deltas = [
                int(r["first_delta_ms"]) for r in bucket if r["first_delta_ms"] is not None
            ]
            in_vals = [int(r["input_tokens"]) for r in bucket if r["input_tokens"] is not None]
            out_vals = [int(r["output_tokens"]) for r in bucket if r["output_tokens"] is not None]
            hit_vals = [
                int(r["cache_hit_tokens"]) for r in bucket if r["cache_hit_tokens"] is not None
            ]
            miss_vals = [
                int(r["cache_miss_tokens"]) for r in bucket if r["cache_miss_tokens"] is not None
            ]
            total_hit = sum(hit_vals) if hit_vals else None
            total_miss = sum(miss_vals) if miss_vals else None
            hit_rate: float | None = None
            if total_hit is not None and total_miss is not None and (total_hit + total_miss) > 0:
                hit_rate = round(total_hit / (total_hit + total_miss), 4)
            items.append(
                ScenarioMetricsItem(
                    scenario_tag=tag,
                    billing_source=source,
                    total_turns=total_turns,
                    completed_turns=completed,
                    failed_turns=failed,
                    avg_model_calls=avg_calls,
                    p50_total_ms=_percentile(totals, 0.5),
                    p95_total_ms=_percentile(totals, 0.95),
                    p50_first_delta_ms=_percentile(deltas, 0.5),
                    total_input_tokens=sum(in_vals) if in_vals else None,
                    total_output_tokens=sum(out_vals) if out_vals else None,
                    total_cache_hit_tokens=total_hit,
                    total_cache_miss_tokens=total_miss,
                    cache_hit_rate=hit_rate,
                )
            )
        return TraceMetricsResponse(items=items)

    @staticmethod
    def _row_to_summary(row: Any) -> TurnTraceSummary:
        return TurnTraceSummary(
            id=row["id"],
            owner_id=row["owner_id"],
            conversation_id=row["conversation_id"],
            request_id=row["request_id"],
            retry_of_request_id=row["retry_of_request_id"],
            attempt_no=int(row["attempt_no"]),
            billing_source=row["billing_source"],
            scenario_tag=row["scenario_tag"],
            status=row["status"],
            failed_stage=row["failed_stage"],
            error_code=row["error_code"],
            model_calls=int(row["model_calls"] or 0),
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
            cache_hit_tokens=row["cache_hit_tokens"],
            cache_miss_tokens=row["cache_miss_tokens"],
            first_progress_ms=row["first_progress_ms"],
            first_delta_ms=row["first_delta_ms"],
            total_ms=row["total_ms"],
            is_bad_case=bool(row["is_bad_case"]),
            bad_case_note=row["bad_case_note"],
            expected_behavior=row["expected_behavior"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
        )

    @staticmethod
    def _row_to_event(row: Any) -> TraceEventView:
        usage = None
        if row["usage_json"]:
            try:
                usage = TokenUsageRecord.model_validate_json(row["usage_json"])
            except Exception:
                usage = None
        public_meta: dict[str, Any] = {}
        if row["public_meta_json"]:
            try:
                parsed = json.loads(row["public_meta_json"])
                if isinstance(parsed, dict):
                    public_meta = parsed
            except Exception:
                public_meta = {}
        return TraceEventView(
            id=int(row["id"]),
            seq=int(row["seq"]),
            event_type=row["event_type"],
            name=row["name"],
            status=row["status"],
            reason_code=row["reason_code"],
            latency_ms=row["latency_ms"],
            usage=usage,
            public_meta=public_meta,
            created_at=row["created_at"],
        )
