"""R013：离线 Agent 评测隔离子进程入口（无凭据、禁外网、固定 fake 模式）。

通过 `python -m app.analytics.eval_worker` 启动，从 stdin 读取 JSON 指令，
将脱敏结构化结果输出到 stdout。禁止发起任何真实外部 HTTP 调用。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx


def _install_offline_network_guard() -> None:
    """在子进程内阻断所有真实出站 HTTP 请求，确保 0 付费、0 外连。"""

    async def _block_async(self: Any, request: httpx.Request) -> httpx.Response:
        raise RuntimeError("离线评测子进程禁止发起外部网络请求。")

    def _block_sync(self: Any, request: httpx.Request) -> httpx.Response:
        raise RuntimeError("离线评测子进程禁止发起外部网络请求。")

    httpx.AsyncHTTPTransport.handle_async_request = _block_async  # type: ignore[method-assign]
    httpx.HTTPTransport.handle_request = _block_sync  # type: ignore[method-assign]


async def _run_r005_core() -> dict[str, Any]:
    from evals.r005.run import CASES_PATH, _run_fake_case

    started = time.monotonic()
    payload = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    cases = list(payload.get("cases") or [])
    results: list[dict[str, Any]] = []
    for case in cases:
        item = await _run_fake_case(case)
        results.append(
            {
                "id": str(item.get("id") or ""),
                "source": str(item.get("source") or "constructed"),
                "category": str(item.get("category") or "general"),
                "passed": bool(item.get("passed")),
                "reason": str(item.get("reason") or "")[:200],
                "model_calls": int(item.get("model_calls") or 0),
                "latency_ms": int(item.get("latency_ms") or 0),
            }
        )
    passed = sum(1 for r in results if r["passed"])
    failed = len(results) - passed
    return {
        "status": "passed" if failed == 0 else "failed",
        "total_cases": len(results),
        "passed_cases": passed,
        "failed_cases": failed,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        "summary": {
            "mode": "fake",
            "total": len(results),
            "passed": passed,
            "failed": failed,
            "total_model_calls": sum(r["model_calls"] for r in results),
        },
        "results": results,
    }


async def _run_bad_case_regression(cases: list[dict[str, Any]]) -> dict[str, Any]:
    from evals.r005.run import _replay_export

    started = time.monotonic()
    results: list[dict[str, Any]] = []
    for case in cases:
        case_started = time.monotonic()
        passed, reason, calls = await _replay_export(case)
        results.append(
            {
                "id": str(case.get("id") or ""),
                "source": "beta_anonymized",
                "category": str(case.get("category") or "general"),
                "passed": bool(passed),
                "reason": str(reason)[:200],
                "model_calls": int(calls),
                "latency_ms": max(0, int((time.monotonic() - case_started) * 1000)),
            }
        )
    passed_cnt = sum(1 for r in results if r["passed"])
    failed_cnt = len(results) - passed_cnt
    return {
        "status": "passed" if failed_cnt == 0 else "failed",
        "total_cases": len(results),
        "passed_cases": passed_cnt,
        "failed_cases": failed_cnt,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        "summary": {
            "mode": "fake",
            "replay_kind": "public_fixture_replay",
            "total": len(results),
            "passed": passed_cnt,
            "failed": failed_cnt,
            "total_model_calls": sum(r["model_calls"] for r in results),
        },
        "results": results,
    }


async def _run_r006_suite(
    experiment: str, work_dir: Path, *, budget: int | None = None
) -> dict[str, Any]:
    from evals.r006 import run as r006_run

    started = time.monotonic()
    effective_budget = (
        budget
        if budget is not None
        else (160 if experiment == "agent-shortcuts" else 60)
    )
    ns = argparse.Namespace(
        mode="fake",
        experiment=experiment,
        budget=effective_budget,
        case=None,
        env_file=None,
        price_per_million=None,
        currency="CNY",
        work_dir=work_dir,
        out=None,
    )
    report = await r006_run._run(ns)
    raw_results = list(report.get("results") or [])
    clean_results: list[dict[str, Any]] = []
    for row in raw_results:
        clean_results.append(
            {
                "id": str(row.get("case") or ""),
                "variant": str(row.get("variant") or ""),
                "wave": row.get("wave"),
                "source": "constructed",
                "category": experiment,
                "passed": bool(row.get("passed")),
                "reason": str(row.get("reason") or "")[:200],
                "model_calls": int(row.get("http_calls") or 0),
                "latency_ms": int(row.get("total_ms") or 0),
            }
        )
    variants_summary = (
        dict(report.get("summary"))
        if isinstance(report.get("summary"), dict)
        else {}
    )
    planned_cases = sum(
        int(v.get("planned") or 0)
        for v in variants_summary.values()
        if isinstance(v, dict)
    )
    evaluated_cases = sum(
        int(v.get("evaluated") or 0)
        for v in variants_summary.values()
        if isinstance(v, dict)
    )
    summary_passed = sum(
        int(v.get("passed") or 0)
        for v in variants_summary.values()
        if isinstance(v, dict)
    )
    row_passed = sum(1 for r in clean_results if r["passed"])
    unrun_cases = max(0, planned_cases - evaluated_cases)
    failed_cases = max(0, planned_cases - summary_passed)
    all_passed = (
        planned_cases > 0
        and evaluated_cases == planned_cases
        and len(clean_results) == evaluated_cases
        and summary_passed == planned_cases
        and row_passed == summary_passed
    )
    summary_obj: dict[str, Any] = {
        "mode": "fake",
        "experiment": experiment,
        "http_calls": int(report.get("http_calls") or 0),
        "http_budget": effective_budget,
        "planned_cases": planned_cases,
        "evaluated_cases": evaluated_cases,
        "unrun_cases": unrun_cases,
        "variants": variants_summary,
    }
    if "cache_waves" in report:
        summary_obj["cache_waves"] = report["cache_waves"]
    return {
        "status": "passed" if all_passed else "failed",
        "total_cases": planned_cases,
        "passed_cases": summary_passed,
        "failed_cases": failed_cases,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
        "summary": summary_obj,
        "results": clean_results,
    }


async def _run_single_replay(case: dict[str, Any]) -> dict[str, Any]:
    from evals.r005.run import _replay_export

    passed, reason, calls = await _replay_export(case)
    return {
        "executed": True,
        "passed": bool(passed),
        "reason": str(reason)[:200],
        "model_calls": int(calls),
    }


async def _dispatch(req: dict[str, Any], work_dir: Path) -> dict[str, Any]:
    action = str(req.get("action") or "")
    if action == "run_suite":
        suite = str(req.get("suite") or "")
        if suite == "r005_core":
            return await _run_r005_core()
        if suite == "bad_case_regression":
            cases = req.get("cases")
            if not isinstance(cases, list):
                raise ValueError("bad_case_regression 需要合法用例列表。")
            return await _run_bad_case_regression(cases)
        mapping = {
            "r006_short_reply": "short-reply",
            "r006_shortcuts": "agent-shortcuts",
            "r006_tool_profiles": "tool-profiles",
        }
        if suite in mapping:
            return await _run_r006_suite(mapping[suite], work_dir)
        raise ValueError(f"不支持的离线评测套件：{suite}")
    if action == "replay_export":
        case = req.get("case")
        if not isinstance(case, dict):
            raise ValueError("replay_export 缺少样例对象。")
        return await _run_single_replay(case)
    raise ValueError(f"不支持的工作指令：{action}")


def main() -> int:
    _install_offline_network_guard()
    raw_in = sys.stdin.read()
    try:
        req = json.loads(raw_in)
        if not isinstance(req, dict):
            raise ValueError("输入必须为 JSON 对象。")
        with tempfile.TemporaryDirectory(prefix="hhu-eval-worker-") as tmp_dir:
            result = asyncio.run(_dispatch(req, Path(tmp_dir)))
        sys.stdout.write(json.dumps({"ok": True, "data": result}, ensure_ascii=False))
        sys.stdout.flush()
        return 0
    except Exception as exc:
        sys.stdout.write(
            json.dumps({"ok": False, "error": str(exc)[:300]}, ensure_ascii=False)
        )
        sys.stdout.flush()
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
