"""R013：Agent 评测中心聚合、隔离子进程执行器、单轮公开样例回放与报告归档导入。

加固特性（落实 GPT 6.2 Sol 复审）：
1. SQL 层窗口过滤：选「今日」不再整表扫描历史 Trace/事件；
2. Bad Case 全量分页筛完所有可执行样例并分批执行，未跑完绝不判整批通过；
3. R006 套件在真实隔离子进程环境下完整导入探测后再决定是否开放；
4. 报告归档导入严格校验布尔值（拒绝 "false" 转 True）、有限非负数、汇总与明细一致性，
   剥离所有自由回复原文，统一返回不回显原文的 422。
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.analytics.models import (
    AdminEvalSummaryResponse,
    BadCaseSummary,
    DailyAgentTrendPoint,
    EvalRunDetail,
    EvalScenarioMetricsItem,
    EvalSuiteInfo,
    FailureBreakdownItem,
    OnlineQualitySummary,
    OutcomeQuadrants,
    PendingActionSummaryItem,
    ReplayTraceEvalResponse,
    ToolHealthItem,
)
from app.analytics.repository import AnalyticsRepository, analytics_db_path_for
from app.analytics.service import (
    _has_sensitive_pattern,
    _percentile,
    _ratio,
    compute_beijing_window,
    estimate_cost_cny,
    open_study_readonly,
    sql_utc_window_clause,
    utc_iso_to_beijing_date,
)
from app.quota.gate import beijing_day
from app.tracing.exporter import PUBLIC_QUERIES, export_anonymized_eval_case, public_checks

PROJECT_ROOT = Path(__file__).resolve().parents[2]
EVAL_SUBPROCESS_TIMEOUT_SECONDS = 30.0
MAX_IMPORT_BYTES = 512 * 1024
BAD_CASE_BATCH_SIZE = 25

_EVAL_MUTEX = asyncio.Lock()
_R006_PROBE_LOCK = threading.Lock()
_R006_PROBE_CACHE: tuple[bool, str | None] | None = None

_R006_VARIANT_NAMES: dict[str, frozenset[str]] = {
    "short-reply": frozenset({"baseline", "enabled"}),
    "agent-shortcuts": frozenset({"baseline", "hint_only", "followup_only", "combined"}),
    "tool-profiles": frozenset({"dynamic", "fixed"}),
}
_GIT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


class EvalBusyError(RuntimeError):
    """已有离线评测或回放任务正在运行（映射 409）。"""


class EvalUnavailableError(RuntimeError):
    """当前环境无法运行指定套件（映射 422）。"""


class EvalExecutionError(RuntimeError):
    """评测子进程超时或执行失败（映射 504）。"""


class EvalImportError(ValueError):
    """导入报告格式或统计一致性不合法（映射 422，绝不回显原始文本）。"""


# ---------------------------------------------------------------------------
# 隔离子进程环境与 R006 真实导入探测
# ---------------------------------------------------------------------------


def _build_sanitized_worker_env(temp_dir: Path) -> dict[str, str]:
    keep_keys = {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "LANG",
        "LC_ALL",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "VIRTUAL_ENV",
    }
    env: dict[str, str] = {}
    for key, val in os.environ.items():
        if key.upper() in keep_keys:
            env[key] = val
    env["TEMP"] = str(temp_dir)
    env["TMP"] = str(temp_dir)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["PYTHONPATH"] = str(PROJECT_ROOT)
    return env


def _probe_r006_in_worker_env() -> tuple[bool, str | None]:
    """在真实隔离子进程环境下验证 evals.r006.run 全部间接依赖可导入，缓存结果。"""

    global _R006_PROBE_CACHE
    if _R006_PROBE_CACHE is not None:
        return _R006_PROBE_CACHE
    with _R006_PROBE_LOCK:
        if _R006_PROBE_CACHE is not None:
            return _R006_PROBE_CACHE
        try:
            with tempfile.TemporaryDirectory(prefix="hhu-r006-probe-") as td:
                proc = subprocess.run(
                    [sys.executable, "-c", "import pytest, evals.r006.run"],
                    cwd=str(PROJECT_ROOT),
                    env=_build_sanitized_worker_env(Path(td)),
                    capture_output=True,
                    timeout=8.0,
                    check=False,
                )
            if proc.returncode == 0:
                _R006_PROBE_CACHE = (True, None)
            else:
                _R006_PROBE_CACHE = (
                    False,
                    "当前运行环境缺少扩展评测套件依赖，请在本地运行后导入 JSON 报告。",
                )
        except Exception:
            _R006_PROBE_CACHE = (
                False,
                "当前运行环境无法验证扩展评测套件依赖，请在本地运行后导入 JSON 报告。",
            )
        return _R006_PROBE_CACHE


def detect_available_suites() -> list[EvalSuiteInfo]:
    r006_ok, r006_reason = _probe_r006_in_worker_env()
    return [
        EvalSuiteInfo(
            suite="r005_core",
            title="核心调度黄金集回归（12 例）",
            description="确定性沙箱验证解题诊断分支、纯概念单跳、单题快路径、动态工具门控与确认卡幂等（0 外部调用）。",
            available=True,
        ),
        EvalSuiteInfo(
            suite="bad_case_regression",
            title="线上 Bad Case 回归集",
            description="确定性沙箱全量筛选已填写可执行期望的异常样例重跑，检验修复规则是否通过（0 外部调用）。",
            available=True,
        ),
        EvalSuiteInfo(
            suite="r006_short_reply",
            title="精简教学回复对照",
            description="确定性沙箱验证诊断追问与起手提示精简策略对照（0 外部调用）。",
            available=r006_ok,
            unavailable_reason=r006_reason,
        ),
        EvalSuiteInfo(
            suite="r006_shortcuts",
            title="单卡提示与轻追问快路径",
            description="确定性沙箱验证单卡起手提示与轻追问减少子模型调用（0 外部调用）。",
            available=r006_ok,
            unavailable_reason=r006_reason,
        ),
        EvalSuiteInfo(
            suite="r006_tool_profiles",
            title="两档固定工具前缀对照",
            description="确定性沙箱验证学习档/工作台档固定工具前缀与缓存波次（0 外部调用）。",
            available=r006_ok,
            unavailable_reason=r006_reason,
        ),
    ]


async def _run_worker_subprocess_unlocked(
    payload: dict[str, Any],
    *,
    timeout_seconds: float = EVAL_SUBPROCESS_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="hhu-r013-eval-") as td:
        work_tmp = Path(td)
        env = _build_sanitized_worker_env(work_tmp)
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "app.analytics.eval_worker",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(PROJECT_ROOT),
            env=env,
        )
        stdin_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(
                proc.communicate(stdin_bytes),
                timeout=timeout_seconds,
            )
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise EvalExecutionError(
                f"离线评测超过 {int(timeout_seconds)} 秒已强制终止。"
            ) from exc

        out_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        if not out_text:
            err_tail = stderr_bytes.decode("utf-8", errors="replace").strip()[:200]
            raise EvalExecutionError(
                f"离线评测子进程未返回结果（退出码 {proc.returncode}）：{err_tail or '未知错误'}"
            )
        try:
            parsed = json.loads(out_text)
        except json.JSONDecodeError as exc:
            raise EvalExecutionError("离线评测子进程返回了无效格式。") from exc
        if not isinstance(parsed, dict) or not parsed.get("ok"):
            err_msg = (
                str(parsed.get("error") or "评测执行失败")
                if isinstance(parsed, dict)
                else "评测执行失败"
            )
            raise EvalExecutionError(err_msg)
        data = parsed.get("data")
        if not isinstance(data, dict):
            raise EvalExecutionError("离线评测子进程缺少结果数据。")
        return data


async def _run_worker_subprocess(
    payload: dict[str, Any],
    *,
    timeout_seconds: float = EVAL_SUBPROCESS_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    if _EVAL_MUTEX.locked():
        raise EvalBusyError("当前已有评测或回放任务在执行中，请稍候再试。")
    await _EVAL_MUTEX.acquire()
    try:
        return await _run_worker_subprocess_unlocked(
            payload, timeout_seconds=timeout_seconds
        )
    finally:
        _EVAL_MUTEX.release()


# ---------------------------------------------------------------------------
# 线上 Agent 质量全量 SQL 窗口下推聚合（study.sqlite3 v15 mode=ro）
# ---------------------------------------------------------------------------


def build_admin_eval_summary(
    study_db_path: Path,
    *,
    days: int = 7,
    now_utc: datetime | None = None,
) -> AdminEvalSummaryResponse:
    window = compute_beijing_window(days, now_utc=now_utc)
    analytics_repo = AnalyticsRepository(analytics_db_path_for(study_db_path))
    latest_runs = analytics_repo.latest_eval_runs(limit=10)

    tr_where, tr_params = sql_utc_window_clause("started_at", window)
    tr_join_where, tr_join_params = sql_utc_window_clause("t.started_at", window)
    pa_where, pa_params = sql_utc_window_clause("created_at", window)

    conn = open_study_readonly(study_db_path)
    try:
        # 1. SQL 窗口内 Trace（选「今日」不再拉全历史）
        window_traces = conn.execute(
            f"""
            SELECT id, attempt_no, billing_source, scenario_tag, status, failed_stage,
                   error_code, model_calls, input_tokens, output_tokens,
                   cache_hit_tokens, cache_miss_tokens, first_progress_ms,
                   first_delta_ms, total_ms, is_bad_case, started_at
            FROM turn_traces
            WHERE {tr_where}
            ORDER BY started_at DESC
            """,
            tr_params,
        ).fetchall()

        bad_window_total = sum(1 for r in window_traces if bool(r["is_bad_case"]))

        # 2. 全量 Bad Case 仅筛选 is_bad_case = 1 的极少行（按 (conversation_id, request_id) 去重取最新尝试）
        bad_rows = conn.execute(
            """
            SELECT t.scenario_tag, t.expected_behavior
            FROM turn_traces t
            WHERE t.is_bad_case = 1
            """
        ).fetchall()
        bad_all_total = len(bad_rows)
        bad_executable = 0
        bad_needs_spec = 0
        for row in bad_rows:
            tag = row["scenario_tag"]
            if tag == "material_flow":
                tag = "material_review"
            try:
                checks = public_checks(json.loads(row["expected_behavior"] or "{}"))
            except (ValueError, TypeError):
                checks = {}
            if tag in PUBLIC_QUERIES and checks:
                bad_executable += 1
            else:
                bad_needs_spec += 1

        # 3. SQL 层 JOIN 过滤窗口内 tool_call 与 pending_action 事件（用于健康榜与轨迹四维指标）
        tool_buckets: dict[str, dict[str, Any]] = {}
        trace_tool_seq: dict[str, list[str]] = {}
        trace_has_failed_tool: set[str] = set()
        trace_has_pending_action: set[str] = set()
        for ev in conn.execute(
            f"""
            SELECT e.trace_id, e.seq, e.event_type, e.name, e.status, e.reason_code, e.latency_ms
            FROM turn_trace_events e
            JOIN turn_traces t ON t.id = e.trace_id
            WHERE e.event_type IN ('tool_call', 'pending_action') AND {tr_join_where}
            ORDER BY e.trace_id, e.seq ASC
            """,
            tr_join_params,
        ).fetchall():
            tid = str(ev["trace_id"])
            ev_type = str(ev["event_type"])
            if ev_type == "pending_action":
                trace_has_pending_action.add(tid)
                continue
            tname = str(ev["name"] or "unknown")
            trace_tool_seq.setdefault(tid, []).append(tname)
            bucket = tool_buckets.setdefault(
                tname,
                {
                    "total": 0,
                    "success": 0,
                    "failed": 0,
                    "latencies": [],
                    "reasons": Counter(),
                },
            )
            bucket["total"] += 1
            if str(ev["status"]) in ("ok", "success", "completed"):
                bucket["success"] += 1
            else:
                bucket["failed"] += 1
                trace_has_failed_tool.add(tid)
                if ev["reason_code"]:
                    bucket["reasons"][str(ev["reason_code"])] += 1
            if ev["latency_ms"] is not None:
                bucket["latencies"].append(int(ev["latency_ms"]))

        # 4. SQL 层窗口过滤 Pending Action 聚合
        pa_buckets: dict[str, Counter[str]] = {}
        for row in conn.execute(
            f"""
            SELECT action_type, status, COUNT(*) AS cnt
            FROM pending_actions
            WHERE {pa_where}
            GROUP BY action_type, status
            """,
            pa_params,
        ).fetchall():
            pa_buckets.setdefault(str(row["action_type"]), Counter())[str(row["status"])] += int(
                row["cnt"]
            )
    finally:
        conn.close()

    total_turns = len(window_traces)
    completed_turns = sum(1 for r in window_traces if r["status"] == "completed")
    failed_turns = sum(1 for r in window_traces if r["status"] == "failed")
    interrupted_turns = sum(1 for r in window_traces if r["status"] == "interrupted")
    single_hop_turns = sum(
        1
        for r in window_traces
        if r["status"] == "completed" and int(r["model_calls"] or 0) <= 1
    )
    avg_calls = (
        round(sum(int(r["model_calls"] or 0) for r in window_traces) / max(1, total_turns), 2)
        if total_turns > 0
        else 0.0
    )

    # 四象限终局分布（严格互斥，总和 = total_turns）
    quad_clean = 0
    quad_recovered = 0
    quad_guarded = 0
    quad_failed = 0
    error_recovery_total = 0
    error_recovery_recovered = 0
    for r in window_traces:
        tid = str(r["id"])
        status = str(r["status"])
        attempt_no = int(r["attempt_no"] or 1)
        had_tool_fail = tid in trace_has_failed_tool
        had_pending = tid in trace_has_pending_action
        if had_tool_fail:
            error_recovery_total += 1
            if status == "completed":
                error_recovery_recovered += 1
        if status != "completed":
            quad_failed += 1
        elif had_tool_fail or attempt_no > 1:
            quad_recovered += 1
        elif had_pending:
            quad_guarded += 1
        else:
            quad_clean += 1

    # 工具调用总准确率 & 相邻重复调用率（死循环倾向监控）
    tool_total_calls = sum(b["total"] for b in tool_buckets.values())
    tool_success_calls = sum(b["success"] for b in tool_buckets.values())
    repeat_turns = sum(
        1
        for seq_names in trace_tool_seq.values()
        if any(seq_names[i] == seq_names[i - 1] for i in range(1, len(seq_names)))
    )

    prog_vals = [int(r["first_progress_ms"]) for r in window_traces if r["first_progress_ms"] is not None]
    delta_vals = [int(r["first_delta_ms"]) for r in window_traces if r["first_delta_ms"] is not None]
    total_vals = [int(r["total_ms"]) for r in window_traces if r["total_ms"] is not None]

    in_vals = [int(r["input_tokens"]) for r in window_traces if r["input_tokens"] is not None]
    out_vals = [int(r["output_tokens"]) for r in window_traces if r["output_tokens"] is not None]
    hit_vals = [int(r["cache_hit_tokens"]) for r in window_traces if r["cache_hit_tokens"] is not None]
    miss_vals = [int(r["cache_miss_tokens"]) for r in window_traces if r["cache_miss_tokens"] is not None]
    hit_sum = sum(hit_vals) if hit_vals else None
    miss_sum = sum(miss_vals) if miss_vals else None
    out_sum = sum(out_vals) if out_vals else None
    in_sum = sum(in_vals) if in_vals else None
    cache_hit_rate = (
        round(hit_sum / (hit_sum + miss_sum), 4)
        if hit_sum is not None and miss_sum is not None and (hit_sum + miss_sum) > 0
        else None
    )

    turns_with_usage = sum(
        1 for r in window_traces if r["input_tokens"] is not None or r["output_tokens"] is not None
    )
    avg_tokens_per_turn = (
        int(round(((in_sum or 0) + (out_sum or 0)) / turns_with_usage))
        if turns_with_usage > 0
        else None
    )
    estimated_total_cost = estimate_cost_cny(hit_sum, miss_sum, out_sum)
    avg_cost_per_turn = (
        round(estimated_total_cost / turns_with_usage, 6)
        if turns_with_usage > 0 and estimated_total_cost is not None
        else None
    )

    def _cost_for_source(src: str) -> float | None:
        sub = [r for r in window_traces if str(r["billing_source"] or "platform") == src]
        sh = [int(r["cache_hit_tokens"]) for r in sub if r["cache_hit_tokens"] is not None]
        sm = [int(r["cache_miss_tokens"]) for r in sub if r["cache_miss_tokens"] is not None]
        so = [int(r["output_tokens"]) for r in sub if r["output_tokens"] is not None]
        return estimate_cost_cny(
            sum(sh) if sh else None,
            sum(sm) if sm else None,
            sum(so) if so else None,
        )

    online_quality = OnlineQualitySummary(
        total_turns=total_turns,
        completed_turns=completed_turns,
        failed_turns=failed_turns,
        interrupted_turns=interrupted_turns,
        success_rate=_ratio(completed_turns, total_turns),
        avg_model_calls=avg_calls,
        single_hop_rate=_ratio(single_hop_turns, completed_turns),
        outcome_quadrants=OutcomeQuadrants(
            clean_completed=quad_clean,
            recovered_completed=quad_recovered,
            guarded_confirmation=quad_guarded,
            failed_or_interrupted=quad_failed,
        ),
        tool_total_calls=tool_total_calls,
        tool_overall_success_rate=_ratio(tool_success_calls, tool_total_calls),
        repeat_tool_call_rate=_ratio(repeat_turns, total_turns),
        error_recovery_recovered=error_recovery_recovered,
        error_recovery_total=error_recovery_total,
        error_recovery_rate=_ratio(error_recovery_recovered, error_recovery_total),
        p50_first_progress_ms=_percentile(prog_vals, 0.5),
        p50_first_delta_ms=_percentile(delta_vals, 0.5),
        p50_total_ms=_percentile(total_vals, 0.5),
        p95_total_ms=_percentile(total_vals, 0.95),
        total_input_tokens=in_sum,
        total_output_tokens=out_sum,
        total_cache_hit_tokens=hit_sum,
        total_cache_miss_tokens=miss_sum,
        cache_hit_rate=cache_hit_rate,
        avg_tokens_per_turn=avg_tokens_per_turn,
        avg_cost_per_turn_cny=avg_cost_per_turn,
        estimated_platform_cost_cny=_cost_for_source("platform"),
        estimated_personal_cost_cny=_cost_for_source("personal"),
        estimated_total_cost_cny=estimated_total_cost,
    )

    grouped: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for row in window_traces:
        tag = str(row["scenario_tag"] or "general")
        src = str(row["billing_source"] or "platform")
        grouped.setdefault((tag, src), []).append(row)

    scenario_metrics: list[EvalScenarioMetricsItem] = []
    for (tag, src), bucket in sorted(
        grouped.items(), key=lambda kv: (-len(kv[1]), kv[0][0], kv[0][1])
    ):
        n = len(bucket)
        comp = sum(1 for r in bucket if r["status"] == "completed")
        fail = sum(1 for r in bucket if r["status"] in ("failed", "interrupted"))
        b_totals = [int(r["total_ms"]) for r in bucket if r["total_ms"] is not None]
        b_deltas = [int(r["first_delta_ms"]) for r in bucket if r["first_delta_ms"] is not None]
        b_in = [int(r["input_tokens"]) for r in bucket if r["input_tokens"] is not None]
        b_out = [int(r["output_tokens"]) for r in bucket if r["output_tokens"] is not None]
        b_hit = [int(r["cache_hit_tokens"]) for r in bucket if r["cache_hit_tokens"] is not None]
        b_miss = [int(r["cache_miss_tokens"]) for r in bucket if r["cache_miss_tokens"] is not None]
        bh_sum = sum(b_hit) if b_hit else None
        bm_sum = sum(b_miss) if b_miss else None
        bo_sum = sum(b_out) if b_out else None
        b_rate = (
            round(bh_sum / (bh_sum + bm_sum), 4)
            if bh_sum is not None and bm_sum is not None and (bh_sum + bm_sum) > 0
            else None
        )
        scenario_metrics.append(
            EvalScenarioMetricsItem(
                scenario_tag=tag,
                billing_source=src,
                total_turns=n,
                completed_turns=comp,
                failed_turns=fail,
                success_rate=_ratio(comp, n),
                avg_model_calls=round(sum(int(r["model_calls"] or 0) for r in bucket) / max(1, n), 2),
                p50_first_delta_ms=_percentile(b_deltas, 0.5),
                p50_total_ms=_percentile(b_totals, 0.5),
                p95_total_ms=_percentile(b_totals, 0.95),
                total_input_tokens=sum(b_in) if b_in else None,
                total_output_tokens=bo_sum,
                total_cache_hit_tokens=bh_sum,
                total_cache_miss_tokens=bm_sum,
                cache_hit_rate=b_rate,
                estimated_cost_cny=estimate_cost_cny(bh_sum, bm_sum, bo_sum),
            )
        )

    tool_health = [
        ToolHealthItem(
            tool_name=tname,
            total_calls=b["total"],
            success_calls=b["success"],
            failed_calls=b["failed"],
            success_rate=round(b["success"] / max(1, b["total"]), 4),
            avg_latency_ms=(
                int(round(sum(b["latencies"]) / len(b["latencies"])))
                if b["latencies"]
                else None
            ),
            p50_latency_ms=_percentile(b["latencies"], 0.5),
            top_reason_code=b["reasons"].most_common(1)[0][0] if b["reasons"] else None,
        )
        for tname, b in sorted(
            tool_buckets.items(), key=lambda kv: (-kv[1]["total"], kv[0])
        )
    ]

    fail_counter: Counter[tuple[str, str]] = Counter()
    for row in window_traces:
        if row["status"] in ("failed", "interrupted"):
            stage = str(row["failed_stage"] or "unknown_stage")
            code = str(row["error_code"] or row["status"])
            fail_counter[(stage, code)] += 1
    failure_breakdown = [
        FailureBreakdownItem(failed_stage=stage, error_code=code, count=cnt)
        for (stage, code), cnt in fail_counter.most_common(12)
    ]

    pending_actions_summary: list[PendingActionSummaryItem] = []
    for atype in ("select_question", "material_generate", "memory_mutate"):
        counts = pa_buckets.get(atype, Counter())
        total_pa = sum(counts.values())
        if total_pa == 0:
            continue
        confirmed = counts.get("confirmed", 0)
        resolved = confirmed + counts.get("cancelled", 0) + counts.get("expired", 0)
        pending_actions_summary.append(
            PendingActionSummaryItem(
                action_type=atype,
                total=total_pa,
                confirmed=confirmed,
                cancelled=counts.get("cancelled", 0),
                expired=counts.get("expired", 0),
                pending=counts.get("pending", 0),
                confirm_rate=_ratio(confirmed, resolved),
            )
        )

    by_day: dict[str, list[sqlite3.Row]] = {}
    for row in window_traces:
        bj_d = utc_iso_to_beijing_date(row["started_at"])
        if bj_d:
            by_day.setdefault(bj_d, []).append(row)

    day_keys = sorted(by_day.keys())[-60:] if window.days == 0 else list(window.trend_dates_bj)
    daily_agent_trend: list[DailyAgentTrendPoint] = []
    for d in day_keys:
        bucket = by_day.get(d, [])
        n = len(bucket)
        comp = sum(1 for r in bucket if r["status"] == "completed")
        d_deltas = [int(r["first_delta_ms"]) for r in bucket if r["first_delta_ms"] is not None]
        d_hit = [int(r["cache_hit_tokens"]) for r in bucket if r["cache_hit_tokens"] is not None]
        d_miss = [int(r["cache_miss_tokens"]) for r in bucket if r["cache_miss_tokens"] is not None]
        d_out = [int(r["output_tokens"]) for r in bucket if r["output_tokens"] is not None]
        dh = sum(d_hit) if d_hit else None
        dm = sum(d_miss) if d_miss else None
        do = sum(d_out) if d_out else None
        d_rate = (
            round(dh / (dh + dm), 4)
            if dh is not None and dm is not None and (dh + dm) > 0
            else None
        )
        daily_agent_trend.append(
            DailyAgentTrendPoint(
                date=d,
                total_turns=n,
                success_rate=_ratio(comp, n),
                p50_first_delta_ms=_percentile(d_deltas, 0.5),
                cache_hit_rate=d_rate,
                estimated_cost_cny=estimate_cost_cny(dh, dm, do),
            )
        )

    return AdminEvalSummaryResponse(
        range_days=window.days,
        generated_at=window.now_utc.isoformat(),
        window_start_date=window.start_date_bj,
        window_end_date=window.end_date_bj,
        online_quality=online_quality,
        scenario_metrics=scenario_metrics,
        tool_health=tool_health,
        failure_breakdown=failure_breakdown,
        pending_actions_summary=pending_actions_summary,
        bad_case_summary=BadCaseSummary(
            window_total=bad_window_total,
            all_time_total=bad_all_total,
            executable_total=bad_executable,
            needs_spec_total=bad_needs_spec,
        ),
        daily_agent_trend=daily_agent_trend,
        latest_eval_runs=latest_runs,
        available_suites=detect_available_suites(),
    )


# ---------------------------------------------------------------------------
# 全量分页筛选 Bad Case + 分批离线回归 & 单轮公开样例离线回放
# ---------------------------------------------------------------------------


def _open_study_readonly_with_deadline(
    study_db_path: Path, deadline: float | None
) -> sqlite3.Connection:
    """打开受统一 deadline 约束的只读 SQLite 连接，到期通过 progress_handler 强制中断正在执行的查询。"""

    if deadline is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise EvalExecutionError("离线评测准备阶段超过 30 秒已中止，请稍后重试。")
        busy_ms = max(50, min(5000, int(remaining * 1000)))
        conn_timeout = max(0.05, min(5.0, remaining))
    else:
        busy_ms = 5000
        conn_timeout = 5.0

    try:
        conn = sqlite3.connect(
            f"file:{Path(study_db_path).as_posix()}?mode=ro",
            uri=True,
            timeout=conn_timeout,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {busy_ms}")
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.OperationalError as exc:
        if deadline is not None and time.monotonic() >= deadline:
            raise EvalExecutionError("离线评测准备阶段超过 30 秒已中止，请稍后重试。") from exc
        raise

    if deadline is not None:
        conn.set_progress_handler(
            lambda: 1 if time.monotonic() >= deadline else 0,
            1000,
        )
    return conn


def _refresh_connection_deadline(conn: sqlite3.Connection, deadline: float | None) -> None:
    if deadline is None:
        return
    remaining = deadline - time.monotonic()
    if remaining <= 0.0:
        raise EvalExecutionError("离线评测准备阶段超过 30 秒已中止，请稍后重试。")
    busy_ms = max(50, min(5000, int(remaining * 1000)))
    conn.execute(f"PRAGMA busy_timeout = {busy_ms}")


def _collect_all_executable_bad_cases(
    study_db_path: Path,
    *,
    page_size: int = 200,
    deadline: float | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """在同一只读快照内全量分页遍历所有 is_bad_case=1 记录，受统一 deadline 约束且并发修改不漏行。"""

    executable: list[dict[str, Any]] = []
    skipped = 0
    seen_pairs: set[tuple[str, str]] = set()
    offset = 0

    conn = _open_study_readonly_with_deadline(study_db_path, deadline)
    try:
        conn.execute("BEGIN DEFERRED")
        while True:
            _refresh_connection_deadline(conn, deadline)
            rows = conn.execute(
                """
                SELECT conversation_id, request_id
                FROM turn_traces
                WHERE is_bad_case = 1
                ORDER BY started_at DESC, attempt_no DESC, id DESC
                LIMIT ? OFFSET ?
                """,
                (page_size, offset),
            ).fetchall()
            if not rows:
                break
            offset += len(rows)
            for row in rows:
                _refresh_connection_deadline(conn, deadline)
                pair = (str(row["conversation_id"]), str(row["request_id"]))
                if pair in seen_pairs:
                    continue
                seen_pairs.add(pair)
                exported = export_anonymized_eval_case(
                    study_db_path,
                    conversation_id=pair[0],
                    request_id=pair[1],
                    conn=conn,
                )
                if exported is None:
                    continue
                if exported.preview.get("needs_specification"):
                    skipped += 1
                else:
                    executable.append(exported.preview)
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if deadline is not None and (
            "interrupted" in msg or "locked" in msg or "busy" in msg or time.monotonic() >= deadline
        ):
            raise EvalExecutionError("离线评测准备阶段超过 30 秒已中止，请稍后重试。") from exc
        raise
    finally:
        if deadline is not None:
            try:
                conn.set_progress_handler(None, 0)
            except sqlite3.Error:
                pass
        if conn.in_transaction:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        conn.close()

    return executable, skipped


async def trigger_offline_eval_run(
    study_db_path: Path,
    *,
    suite: str,
    label: str | None,
    admin_user_id: str,
) -> EvalRunDetail:
    # 先抢占单并发评测锁再准备任务，防止并发请求重复扫库或同时探测子进程。
    if _EVAL_MUTEX.locked():
        raise EvalBusyError("当前已有评测或回放任务在执行中，请稍候再试。")

    await _EVAL_MUTEX.acquire()
    deadline = time.monotonic() + EVAL_SUBPROCESS_TIMEOUT_SECONDS
    try:
        suites = {s.suite: s for s in await asyncio.to_thread(detect_available_suites)}
        info = suites.get(suite)  # type: ignore[arg-type]
        if info is None:
            raise EvalUnavailableError("不支持的评测套件。")
        if not info.available:
            raise EvalUnavailableError(
                info.unavailable_reason or "当前环境暂不可运行该评测套件。"
            )

        repo = AnalyticsRepository(analytics_db_path_for(study_db_path))
        today_bj = beijing_day(datetime.now(timezone.utc)).isoformat()
        clean_label = label.strip()[:80] if label and label.strip() else info.title

        if suite == "bad_case_regression":
            executable, skipped_unspec = await asyncio.to_thread(
                _collect_all_executable_bad_cases,
                study_db_path,
                deadline=deadline,
            )
            if not executable:
                raise EvalUnavailableError(
                    f"当前没有可执行结构化期望的 Bad Case（待补全 {skipped_unspec} 条），请先在诊断页补全期望规则。"
                )

            planned_total = len(executable)
            all_results: list[dict[str, Any]] = []
            total_duration = 0
            total_calls = 0
            timed_out = False

            for start in range(0, planned_total, BAD_CASE_BATCH_SIZE):
                remaining = deadline - time.monotonic()
                if remaining <= 0.5:
                    timed_out = True
                    break
                batch = executable[start : start + BAD_CASE_BATCH_SIZE]
                try:
                    batch_data = await _run_worker_subprocess_unlocked(
                        {"action": "run_suite", "suite": "bad_case_regression", "cases": batch},
                        timeout_seconds=remaining,
                    )
                except EvalExecutionError:
                    timed_out = True
                    break
                all_results.extend(list(batch_data.get("results") or []))
                total_duration += int(batch_data.get("duration_ms") or 0)
                total_calls += int((batch_data.get("summary") or {}).get("total_model_calls") or 0)

            executed_total = len(all_results)
            unrun_total = max(0, planned_total - executed_total)
            passed_cnt = sum(1 for r in all_results if r.get("passed"))
            failed_cnt = (executed_total - passed_cnt) + unrun_total
            status = (
                "passed"
                if (unrun_total == 0 and not timed_out and failed_cnt == 0)
                else "failed"
            )
            summary = {
                "mode": "fake",
                "replay_kind": "public_fixture_replay",
                "planned_cases": planned_total,
                "executed_cases": executed_total,
                "unrun_cases": unrun_total,
                "timed_out": timed_out,
                "skipped_needs_specification": skipped_unspec,
                "passed": passed_cnt,
                "failed": failed_cnt,
                "total_model_calls": total_calls,
            }
            return repo.insert_eval_run(
                run_date=today_bj,
                suite="bad_case_regression",
                mode="fake",
                trigger_source="admin_ui",
                label=clean_label,
                git_commit=None,
                status=status,
                total_cases=planned_total,
                passed_cases=passed_cnt,
                failed_cases=failed_cnt,
                duration_ms=total_duration,
                summary=summary,
                results=all_results,
                created_by=admin_user_id,
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            raise EvalExecutionError("离线评测准备阶段已超时。")
        data = await _run_worker_subprocess_unlocked(
            {"action": "run_suite", "suite": suite},
            timeout_seconds=remaining,
        )
        summary = dict(data.get("summary") or {})
        return repo.insert_eval_run(
            run_date=today_bj,
            suite=suite,
            mode="fake",
            trigger_source="admin_ui",
            label=clean_label,
            git_commit=None,
            status=str(data.get("status") or "failed"),
            total_cases=int(data.get("total_cases") or 0),
            passed_cases=int(data.get("passed_cases") or 0),
            failed_cases=int(data.get("failed_cases") or 0),
            duration_ms=int(data.get("duration_ms") or 0),
            summary=summary,
            results=list(data.get("results") or []),
            created_by=admin_user_id,
        )
    finally:
        _EVAL_MUTEX.release()


async def replay_trace_public_eval(
    study_db_path: Path,
    *,
    conversation_id: str,
    request_id: str,
) -> ReplayTraceEvalResponse | None:
    exported = export_anonymized_eval_case(
        study_db_path,
        conversation_id=conversation_id,
        request_id=request_id,
    )
    if exported is None:
        return None

    needs_spec = bool(exported.preview.get("needs_specification"))
    if needs_spec:
        return ReplayTraceEvalResponse(
            case_id=exported.case_id,
            executed=False,
            passed=None,
            reason="该轮次缺少可执行的结构化期望规则，或所属场景不在公开回放夹具内，请补充 JSON 期望后再执行公开样例回放。",
            model_calls=0,
            needs_specification=True,
            preview=exported.preview,
            redacted_fields=exported.redacted_fields,
        )

    data = await _run_worker_subprocess(
        {"action": "replay_export", "case": exported.preview}
    )
    return ReplayTraceEvalResponse(
        case_id=exported.case_id,
        executed=True,
        passed=bool(data.get("passed")),
        reason=str(data.get("reason") or ""),
        model_calls=int(data.get("model_calls") or 0),
        needs_specification=False,
        preview=exported.preview,
        redacted_fields=exported.redacted_fields,
    )


# ---------------------------------------------------------------------------
# 本地 CLI 报告归档导入（严格类型校验、汇总与明细一致性校验、剥离自由文本）
# ---------------------------------------------------------------------------


def _strict_bool(val: Any, field_name: str) -> bool:
    if not isinstance(val, bool):
        raise EvalImportError(f"字段 {field_name} 必须为布尔值。")
    return val


def _strict_nonneg_int(val: Any, field_name: str, *, allow_none: bool = True) -> int | None:
    if val is None:
        if allow_none:
            return None
        raise EvalImportError(f"缺少必需整数字段 {field_name}。")
    if isinstance(val, bool) or not isinstance(val, int) or val < 0:
        raise EvalImportError(f"字段 {field_name} 必须为非负整数。")
    return val


def _strict_nonneg_float(
    val: Any, field_name: str, *, allow_none: bool = True, max_val: float | None = None
) -> float | None:
    if val is None:
        if allow_none:
            return None
        raise EvalImportError(f"缺少必需数值字段 {field_name}。")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise EvalImportError(f"字段 {field_name} 必须为数值。")
    f = float(val)
    if not math.isfinite(f) or f < 0.0:
        raise EvalImportError(f"字段 {field_name} 必须为有限非负数。")
    if max_val is not None and f > max_val:
        raise EvalImportError(f"字段 {field_name} 超出允许范围。")
    return round(f, 6)


def _strict_safe_token(
    val: Any, field_name: str, *, max_len: int = 80, allow_none: bool = False
) -> str | None:
    if val is None:
        if allow_none:
            return None
        raise EvalImportError(f"缺少必需文本字段 {field_name}。")
    if not isinstance(val, str):
        raise EvalImportError(f"字段 {field_name} 必须为字符串。")
    cleaned = val.strip()
    if not cleaned:
        if allow_none:
            return None
        raise EvalImportError(f"字段 {field_name} 不能为空。")
    if "\n" in cleaned or "\r" in cleaned or len(cleaned) > max_len or _has_sensitive_pattern(cleaned):
        raise EvalImportError(f"字段 {field_name} 格式不符合安全规范。")
    return cleaned


def _safe_case_outcome_label(passed: bool) -> str:
    """导入报告的逐例判定说明统一归一化为受控状态标签，不留存任何自由文本原文。"""

    return "通过" if passed else "未通过"


def _parse_r005_variant_summary(raw: Any, name: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise EvalImportError(f"R005 汇总缺少 {name} 对象。")
    sample_size = _strict_nonneg_int(raw.get("sample_size"), f"{name}.sample_size", allow_none=False)
    passed = _strict_nonneg_int(raw.get("passed"), f"{name}.passed", allow_none=False)
    assert sample_size is not None and passed is not None
    if passed > sample_size:
        raise EvalImportError(f"R005 汇总 {name} 通过数大于样本总数。")
    return {
        "sample_size": sample_size,
        "passed": passed,
        "pass_rate": _strict_nonneg_float(raw.get("pass_rate"), f"{name}.pass_rate", max_val=1.0),
        "total_model_calls": _strict_nonneg_int(raw.get("total_model_calls"), f"{name}.total_model_calls"),
        "avg_model_calls": _strict_nonneg_float(raw.get("avg_model_calls"), f"{name}.avg_model_calls"),
        "avg_first_delta_ms": _strict_nonneg_int(raw.get("avg_first_delta_ms"), f"{name}.avg_first_delta_ms"),
        "avg_total_ms": _strict_nonneg_int(raw.get("avg_total_ms"), f"{name}.avg_total_ms"),
        "total_input_tokens": _strict_nonneg_int(raw.get("total_input_tokens"), f"{name}.total_input_tokens"),
        "total_output_tokens": _strict_nonneg_int(raw.get("total_output_tokens"), f"{name}.total_output_tokens"),
        "total_cache_hit_tokens": _strict_nonneg_int(raw.get("total_cache_hit_tokens"), f"{name}.total_cache_hit_tokens"),
        "total_cache_miss_tokens": _strict_nonneg_int(raw.get("total_cache_miss_tokens"), f"{name}.total_cache_miss_tokens"),
        "cache_hit_rate": _strict_nonneg_float(raw.get("cache_hit_rate"), f"{name}.cache_hit_rate", max_val=1.0),
        "total_cost_cny": _strict_nonneg_float(raw.get("total_cost_cny"), f"{name}.total_cost_cny"),
        "cost_per_success_cny": _strict_nonneg_float(raw.get("cost_per_success_cny"), f"{name}.cost_per_success_cny"),
    }


def _parse_r005_row(raw: Any, expected_variant: str | None = None) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise EvalImportError("R005 用例条目必须为对象。")
    cid = _strict_safe_token(raw.get("id"), "row.id", max_len=80)
    passed = _strict_bool(raw.get("passed"), "row.passed")
    variant = _strict_safe_token(raw.get("variant"), "row.variant", max_len=40, allow_none=True) or (
        expected_variant or ""
    )
    if expected_variant and variant != expected_variant:
        raise EvalImportError("R005 明细 variant 与所属分组不一致。")
    category = _strict_safe_token(raw.get("category"), "row.category", max_len=60, allow_none=True) or ""
    return {
        "id": cid,
        "category": category,
        "variant": variant,
        "passed": passed,
        "reason": _safe_case_outcome_label(passed),
        "model_calls": _strict_nonneg_int(raw.get("model_calls"), "row.model_calls") or 0,
        "first_delta_ms": _strict_nonneg_int(raw.get("first_delta_ms"), "row.first_delta_ms"),
        "total_ms": _strict_nonneg_int(raw.get("total_ms"), "row.total_ms"),
        "input_tokens": _strict_nonneg_int(raw.get("input_tokens"), "row.input_tokens"),
        "output_tokens": _strict_nonneg_int(raw.get("output_tokens"), "row.output_tokens"),
        "cache_hit_tokens": _strict_nonneg_int(raw.get("cache_hit_tokens"), "row.cache_hit_tokens"),
        "cache_miss_tokens": _strict_nonneg_int(raw.get("cache_miss_tokens"), "row.cache_miss_tokens"),
        "cache_hit_rate": _strict_nonneg_float(raw.get("cache_hit_rate"), "row.cache_hit_rate", max_val=1.0),
        "cost_cny": _strict_nonneg_float(raw.get("cost_cny"), "row.cost_cny"),
    }


def _parse_r006_variant_summary(raw: Any, name: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise EvalImportError(f"R006 汇总缺少 {name} 对象。")
    passed = _strict_nonneg_int(raw.get("passed"), f"{name}.passed", allow_none=False)
    planned = _strict_nonneg_int(raw.get("planned"), f"{name}.planned", allow_none=False)
    evaluated = _strict_nonneg_int(raw.get("evaluated"), f"{name}.evaluated", allow_none=False)
    assert passed is not None and planned is not None and evaluated is not None
    if passed > evaluated or evaluated > planned:
        raise EvalImportError(f"R006 汇总 {name} 计数关系不一致。")
    return {
        "passed": passed,
        "planned": planned,
        "evaluated": evaluated,
        "short_prompt_applied": _strict_nonneg_int(raw.get("short_prompt_applied"), f"{name}.short_prompt_applied"),
        "shortcuts_applied": _strict_nonneg_int(raw.get("shortcuts_applied"), f"{name}.shortcuts_applied"),
        "http_calls": _strict_nonneg_int(raw.get("http_calls"), f"{name}.http_calls"),
        "tutor_followup_http_calls": _strict_nonneg_int(
            raw.get("tutor_followup_http_calls"), f"{name}.tutor_followup_http_calls"
        ),
        "cost_per_success": _strict_nonneg_float(raw.get("cost_per_success"), f"{name}.cost_per_success"),
    }


def _parse_r006_row(raw: Any, allowed_variants: frozenset[str]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise EvalImportError("R006 用例条目必须为对象。")
    cid = _strict_safe_token(raw.get("case"), "row.case", max_len=80)
    variant = _strict_safe_token(raw.get("variant"), "row.variant", max_len=40)
    if variant not in allowed_variants:
        raise EvalImportError("R006 用例 variant 不在允许集合内。")
    passed = _strict_bool(raw.get("passed"), "row.passed")
    wave = _strict_safe_token(raw.get("wave"), "row.wave", max_len=20, allow_none=True)
    return {
        "id": cid,
        "variant": variant,
        "wave": wave,
        "passed": passed,
        "reason": _safe_case_outcome_label(passed),
        "model_calls": _strict_nonneg_int(raw.get("http_calls"), "row.http_calls") or 0,
        "tutor_followup_http_calls": _strict_nonneg_int(
            raw.get("tutor_followup_http_calls"), "row.tutor_followup_http_calls"
        ) or 0,
        "first_delta_ms": _strict_nonneg_int(raw.get("first_readable_event_ms"), "row.first_readable_event_ms"),
        "total_ms": _strict_nonneg_int(raw.get("total_ms"), "row.total_ms"),
        "input_tokens": _strict_nonneg_int(raw.get("input_tokens"), "row.input_tokens"),
        "output_tokens": _strict_nonneg_int(raw.get("output_tokens"), "row.output_tokens"),
        "cache_hit_tokens": _strict_nonneg_int(raw.get("cache_hit_tokens"), "row.cache_hit_tokens"),
        "cache_miss_tokens": _strict_nonneg_int(raw.get("cache_miss_tokens"), "row.cache_miss_tokens"),
        "cost_cny": _strict_nonneg_float(raw.get("cost"), "row.cost"),
    }


def import_eval_report(
    study_db_path: Path,
    *,
    raw_payload: Any,
    admin_user_id: str,
) -> EvalRunDetail:
    """严格校验并脱敏导入 R005 / R006 本地 CLI 评测 JSON 报告。"""

    if not isinstance(raw_payload, dict):
        raise EvalImportError("导入请求体必须为 JSON 对象。")

    label = _strict_safe_token(raw_payload.get("label"), "label", max_len=80)
    assert label is not None
    raw_commit = raw_payload.get("git_commit")
    git_commit: str | None = None
    if raw_commit is not None:
        if not isinstance(raw_commit, str):
            raise EvalImportError("git_commit 必须为字符串。")
        c_str = raw_commit.strip()
        if c_str:
            if not _GIT_COMMIT_RE.fullmatch(c_str):
                raise EvalImportError("git_commit 必须为 7–40 位十六进制提交哈希。")
            git_commit = c_str.lower()

    report = raw_payload.get("report")
    if not isinstance(report, dict):
        raise EvalImportError("缺少合法的评测报告对象（report）。")

    today_bj = beijing_day(datetime.now(timezone.utc)).isoformat()
    repo = AnalyticsRepository(analytics_db_path_for(study_db_path))

    raw_mode = report.get("mode")
    if raw_mode is not None and not isinstance(raw_mode, str):
        raise EvalImportError("评测报告字段 mode 必须为字符串。")
    raw_experiment = report.get("experiment")
    if raw_experiment is not None and not isinstance(raw_experiment, str):
        raise EvalImportError("评测报告字段 experiment 必须为字符串。")

    try:
        # 分支 1：R005 live_ab 报告
        if raw_mode == "live_ab" and isinstance(report.get("summary"), dict):
            summary_in = report["summary"]
            before_sum = _parse_r005_variant_summary(summary_in.get("before_baseline"), "before_baseline")
            after_sum = _parse_r005_variant_summary(summary_in.get("after_r005"), "after_r005")
            raw_before = report.get("before")
            raw_after = report.get("after")
            if not isinstance(raw_before, list) or not isinstance(raw_after, list):
                raise EvalImportError("R005 实模报告缺少 before 或 after 明细列表。")
            if len(raw_before) > 200 or len(raw_after) > 200:
                raise EvalImportError("R005 实模报告明细条数超过上限。")
            before_rows = [_parse_r005_row(r, "before_baseline") for r in raw_before]
            after_rows = [_parse_r005_row(r, "after_r005") for r in raw_after]
            # 强一致校验：明细条数与通过数必须与汇总完全匹配
            if (
                len(before_rows) != before_sum["sample_size"]
                or sum(1 for r in before_rows if r["passed"]) != before_sum["passed"]
                or len(after_rows) != after_sum["sample_size"]
                or sum(1 for r in after_rows if r["passed"]) != after_sum["passed"]
            ):
                raise EvalImportError("R005 实模报告的汇总统计与逐例明细不一致。")

            combined = before_rows + after_rows
            total_cases = after_sum["sample_size"]
            passed_cases = after_sum["passed"]
            failed_cases = total_cases - passed_cases
            clean_summary = {
                "report_format": "r005_live_ab",
                "model": _strict_safe_token(report.get("model"), "model", max_len=60, allow_none=True) or "",
                "budget_used": _strict_nonneg_int(report.get("budget_used"), "budget_used"),
                "budget_limit": _strict_nonneg_int(report.get("budget_limit"), "budget_limit"),
                "before_baseline": before_sum,
                "after_r005": after_sum,
            }
            return repo.insert_eval_run(
                run_date=today_bj,
                suite="imported_live_ab",
                mode="live_ab",
                trigger_source="cli_import",
                label=label,
                git_commit=git_commit,
                status="passed" if failed_cases == 0 and total_cases > 0 else "failed",
                total_cases=total_cases,
                passed_cases=passed_cases,
                failed_cases=failed_cases,
                duration_ms=sum(int(r.get("total_ms") or 0) for r in combined),
                summary=clean_summary,
                results=combined,
                created_by=admin_user_id,
            )

        # 分支 2：R006 实验报告（short-reply / agent-shortcuts / tool-profiles）
        experiment = raw_experiment
        if (
            experiment in _R006_VARIANT_NAMES
            and raw_mode in {"fake", "live"}
            and isinstance(report.get("summary"), dict)
        ):
            allowed_variants = _R006_VARIANT_NAMES[str(experiment)]
            raw_summary = report["summary"]
            if not raw_summary or set(raw_summary.keys()) != allowed_variants:
                raise EvalImportError("R006 报告汇总必须完整包含该实验的全部组别。")
            variants_clean = {
                vname: _parse_r006_variant_summary(vval, vname)
                for vname, vval in raw_summary.items()
            }
            raw_results = report.get("results")
            if not isinstance(raw_results, list) or len(raw_results) > 300:
                raise EvalImportError("R006 报告缺少合法 results 明细列表。")
            rows_clean = [_parse_r006_row(r, allowed_variants) for r in raw_results]

            # 汇总与逐例明细必须完全逐组一致，且不存在未计入汇总的多余明细
            if len(rows_clean) != sum(v["evaluated"] for v in variants_clean.values()):
                raise EvalImportError("R006 报告明细总条数与汇总执行数不一致。")
            for vname, vsum in variants_clean.items():
                vrows = [r for r in rows_clean if r["variant"] == vname]
                if (
                    len(vrows) != vsum["evaluated"]
                    or sum(1 for r in vrows if r["passed"]) != vsum["passed"]
                ):
                    raise EvalImportError("R006 报告的汇总统计与逐例明细不一致。")

            planned_cases = sum(v["planned"] for v in variants_clean.values())
            evaluated_cases = sum(v["evaluated"] for v in variants_clean.values())
            passed_cases = sum(v["passed"] for v in variants_clean.values())
            unrun_cases = max(0, planned_cases - evaluated_cases)
            failed_cases = max(0, planned_cases - passed_cases)
            all_passed = (
                planned_cases > 0
                and evaluated_cases == planned_cases
                and passed_cases == planned_cases
            )
            suite_map = {
                "short-reply": "r006_short_reply",
                "agent-shortcuts": "r006_shortcuts",
                "tool-profiles": "r006_tool_profiles",
            }
            run_mode = "live_ab" if report.get("mode") == "live" else "fake"
            clean_summary = {
                "report_format": "r006_experiment",
                "experiment": experiment,
                "model": _strict_safe_token(report.get("model"), "model", max_len=60, allow_none=True) or "",
                "currency": _strict_safe_token(report.get("currency"), "currency", max_len=16, allow_none=True),
                "http_calls": _strict_nonneg_int(report.get("http_calls"), "http_calls"),
                "http_budget": _strict_nonneg_int(report.get("http_budget"), "http_budget"),
                "planned_cases": planned_cases,
                "evaluated_cases": evaluated_cases,
                "unrun_cases": unrun_cases,
                "variants": variants_clean,
            }
            return repo.insert_eval_run(
                run_date=today_bj,
                suite="imported_live_ab" if run_mode == "live_ab" else suite_map[str(experiment)],
                mode=run_mode,
                trigger_source="cli_import",
                label=label,
                git_commit=git_commit,
                status="passed" if all_passed else "failed",
                total_cases=planned_cases,
                passed_cases=passed_cases,
                failed_cases=failed_cases,
                duration_ms=sum(int(r.get("total_ms") or 0) for r in rows_clean),
                summary=clean_summary,
                results=rows_clean,
                created_by=admin_user_id,
            )

        # 分支 3：R005 fake 离线报告
        if raw_mode == "fake" and isinstance(report.get("results"), list):
            raw_results = report["results"]
            if not raw_results or len(raw_results) > 200:
                raise EvalImportError("R005 离线报告缺少有效的用例结果。")
            rows_clean = [_parse_r005_row(r) for r in raw_results]
            total_cases = len(rows_clean)
            passed_cases = sum(1 for r in rows_clean if r["passed"])
            failed_cases = total_cases - passed_cases
            if "total" in report:
                if _strict_nonneg_int(report["total"], "total") != total_cases:
                    raise EvalImportError("R005 离线报告 total 与明细条数不一致。")
            if "passed" in report:
                if _strict_nonneg_int(report["passed"], "passed") != passed_cases:
                    raise EvalImportError("R005 离线报告 passed 与明细通过数不一致。")
            if "failed" in report:
                if _strict_nonneg_int(report["failed"], "failed") != failed_cases:
                    raise EvalImportError("R005 离线报告 failed 与明细失败数不一致。")
            return repo.insert_eval_run(
                run_date=today_bj,
                suite="r005_core",
                mode="fake",
                trigger_source="cli_import",
                label=label,
                git_commit=git_commit,
                status="passed" if failed_cases == 0 else "failed",
                total_cases=total_cases,
                passed_cases=passed_cases,
                failed_cases=failed_cases,
                duration_ms=sum(int(r.get("total_ms") or 0) for r in rows_clean),
                summary={
                    "report_format": "r005_fake",
                    "total": total_cases,
                    "passed": passed_cases,
                    "failed": failed_cases,
                },
                results=rows_clean,
                created_by=admin_user_id,
            )
    except ValueError as exc:
        if isinstance(exc, EvalImportError):
            raise
        raise EvalImportError("报告数值或体积超出允许范围。") from exc

    raise EvalImportError("无法识别的评测报告格式，仅支持 R005 或 R006 导出的 JSON 报告。")
