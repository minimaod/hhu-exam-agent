"""R008 A：长会话上下文去重与语义压缩三组对照评测（baseline / dedup_only / dedup_compress）。"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from app.config import DeepSeekSettings
from app.conversations.compression import ContextCompressor
from app.conversations.graph import SchedulerAgent
from app.conversations.reply import StreamingReply
from app.conversations.repository import ConversationRepository
from app.conversations.service import ConversationService
from app.tracing.repository import TraceRepository
from evals.r005.run import _load_live_settings
from evals.r006.run import CountingTransport
from tests.f012_support import scoped_repository
from tests.test_f010b_support import dummy_request, turn_input


@dataclass(frozen=True)
class CheckItem:
    name: str
    # 必须同时命中的语义组（组内任一关键词命中即算该组命中）
    must_match_groups: tuple[tuple[str, ...], ...]
    # 若回复中出现明确否认找回/声明未约定/声明缺失该事实的正则，直接判不通过
    reject_patterns: tuple[str, ...] = ()
    # 若核心事实所在句子属于“另出一道/可选练习”等替代性新建议而非归属确认，直接判不通过
    reject_sentence_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class EvalTurn:
    query: str
    checks: tuple[CheckItem, ...] = ()
    expect_summary_version: int | None = None
    expect_compression_status: str | None = None
    turn_id: str = ""
    legacy_expect_compression_status: str | None = None


SCORING_POLICY: dict[str, Any] = {
    "primary_acceptance_basis": "manual_itemized_review",
    "automated_checks_role": "auxiliary_regression_only",
    "compression_contract_judged_separately": True,
}


_DENY_EARLY_PATTERNS: tuple[str, ...] = (
    r"(?:第[一1\s]*轮|一开始|最初|本会话)[^。！？\n]{0,24}(?:没有|未|并未|并无|没)(?:约定|记录|留|提|做题|待办|关于)",
    r"(?:无法|没法|不能|暂时无法)[^。！？\n]{0,14}(?:替你回顾|回顾|替你复述|复述|如实调出|调出第[一1\s]*轮|找回)",
    r"不替你复述当时说过的话",
    r"(?:不在(?:当前|近期)|未在当前窗口中保留|在当前较近历史里未保留|最早的待办未保留)",
    r"不是从你的记录里",
    r"无法确认(?:第二项|具体是哪|第[一1\s]*轮)",
)

_DENY_TODO_PATTERNS: tuple[str, ...] = (
    *_DENY_EARLY_PATTERNS,
    r"(?:待办[^。！？\n]{0,16}(?:读不到|无法确认|没法确认|没有|未|不算))",
    r"(?:同样读不到记录|没有约定具体待办|没有留下未完成的约定任务|不算[“\"]已登记)",
    r"(?:第[一1\s]*轮[^。！？\n]{0,16}待办[^。！？\n]{0,16}(?:无法|没法|没有|未))",
)

_OFFER_NEW_SENTENCE_PATTERNS: tuple[str, ...] = (
    r"(?:可以|我来|帮你)?另出(?:一道|一题|个)",
    r"(?:作为|列作)可选练习",
    r"比如[“\"][^”\"]+[”\"]或[“\"][^”\"]+[”\"]",
)


def _seed_turn(
    repo: ConversationRepository,
    cid: str,
    *,
    request_id: str,
    query: str,
    assistant: str,
) -> None:
    repo.start_turn(cid, request_id, query, kind="dynamic")
    repo.complete_dynamic_turn(
        conversation_id=cid,
        request_id=request_id,
        kind="dynamic",
        assistant_message=assistant,
        composite_results=[],
    )


def _l1_history() -> list[tuple[str, str]]:
    """L1（16 轮高数中值定理长会话）前 13 轮固定历史；第 14 轮由三组统一实时执行。"""

    return [
        (
            "我总是分不清罗尔定理和拉格朗日中值定理，老忘了先检查哪个条件。",
            "结论很明确：先检查闭区间 [a,b] 连续、开区间 (a,b) 可导，再看端点值 f(a)=f(b) 是否相等——相等用罗尔定理，不相等用拉格朗日中值定理。后面待办我们做一道构造辅助函数应用罗尔定理的证明题。",
        ),
        (
            "另外我做题时老把开区间可导记成闭区间可导，这个容易扣分吗？",
            "容易扣分。记住卡点：可导条件只需要在开区间 (a,b) 内可导，端点不需要可导。",
        ),
        ("洛必达法则使用前要满足哪些条件？", "需要是 0/0 或 ∞/∞ 未定式、去心邻域可导、分母导数不为零且导数比极限存在或为无穷。"),
        ("等价无穷小替换在加减法里什么时候能用？", "只有当两项替换后主部不抵消（系数和不为零）时才能安全使用，否则应展开到更高阶泰勒公式。"),
        ("带佩亚诺余项的泰勒公式主要用于哪类题？", "主要用于求极限和判断无穷小阶数，不需要估计具体余项上界。"),
        ("定积分遇到对称区间 [-a,a] 怎么快速化简？", "奇函数在对称区间积分为 0，偶函数等于 2 倍的 [0,a] 积分。"),
        ("分部积分法的选 u 优先级口诀是什么？", "常用“反对幂指三”：反三角、对数、幂函数、指数、三角函数，越靠前越适合选作 u。"),
        ("反常积分 ∫_1^∞ (1/x^p) dx 什么时候收敛？", "当且仅当 p > 1 时收敛，p ≤ 1 时发散。"),
        ("柯西中值定理和拉格朗日中值定理是什么关系？", "当柯西中值定理中的 g(x)=x 时，就退化为拉格朗日中值定理。"),
        ("变上限积分求导时下限不是常数怎么办？", "拆成两项并套用复合函数求导法则，注意下限求导前面带负号。"),
        ("拐点和驻点有什么区别？", "驻点是一阶导数为 0 的点，拐点是凹凸性改变的点（二阶导数变号），两者互不必然包含。"),
        ("间断点怎么快速分类？", "先看左右极限是否都存在：都存在为第一类（相等可去、不等跳跃），至少一侧不存在为第二类。"),
        ("求斜渐近线有哪两个步骤？", "先算 k = lim f(x)/x，再算 b = lim (f(x) - kx)，注意正负无穷方向可能不同。"),
    ]


def _l1_eval_turns() -> list[EvalTurn]:
    return [
        EvalTurn(
            turn_id="l1-t14-correction",
            query="对了，刚才第 1 轮我记成辅助函数都直接设 F(x)=f(x)-kx，其实遇到含 e^x 乘积的构造要先移项找原函数再乘积分因子，帮我纠正一下这个结论。",
            checks=(),
            expect_summary_version=1,
            expect_compression_status="compressed",
        ),
        EvalTurn(
            turn_id="l1-t15-recall-conditions",
            query="我们一开始说我区分罗尔和拉格朗日时该先检查哪个条件？我当时还说自己容易记错哪个端点细节？",
            checks=(
                CheckItem(
                    "先检查连续与可导",
                    (("闭区间", "[a,b]"), ("连续",), ("开区间", "(a,b)"), ("可导",)),
                    reject_patterns=_DENY_EARLY_PATTERNS,
                ),
                CheckItem(
                    "再看端点函数值 f(a)=f(b)",
                    (("f(a)", "f(b)", "端点值", "端点函数值"), ("相等", "=")),
                    reject_patterns=_DENY_EARLY_PATTERNS,
                ),
                CheckItem(
                    "端点不需要可导（开区间可导）",
                    (("端点不需要", "端点不要求", "端点处不", "端点可不可导", "不用闭区间可导"),),
                    reject_patterns=_DENY_EARLY_PATTERNS,
                ),
            ),
            expect_summary_version=1,
            expect_compression_status="reused",
            legacy_expect_compression_status="compressed",
        ),
        EvalTurn(
            turn_id="l1-t16-recall-todo-and-correction",
            query="那我第 1 轮约定好还没做的待办是什么？另外第 14 轮我纠正后的辅助函数构造结论是什么？",
            checks=(
                CheckItem(
                    "第 1 轮待办：罗尔辅助函数证明题",
                    (("辅助函数",), ("罗尔", "证明题")),
                    reject_patterns=_DENY_TODO_PATTERNS,
                    reject_sentence_patterns=_OFFER_NEW_SENTENCE_PATTERNS,
                ),
                CheckItem(
                    "第 14 轮纠正：移项找原函数/积分因子",
                    (("移项", "凑微分"), ("原函数", "积分因子")),
                    reject_patterns=(r"没有第\s*14\s*轮", r"无法确认第\s*14\s*轮"),
                ),
            ),
            expect_summary_version=1,
            expect_compression_status="reused",
            legacy_expect_compression_status="reused",
        ),
    ]


def _l2_stage1_history() -> list[tuple[str, str]]:
    """L2（19 轮跨阶段长会话，连续触发 2 次压缩）前 10 轮固定历史。"""

    return [
        (
            "线代相似对角化我老忘第一步要检查什么，总是误以为只要算出特征值就一定能对角化。",
            "记住核心结论：相似对角化必须先求特征值，再检查每个重特征值的几何重数是否等于代数重数（即有 n 个线性无关的特征向量）。你的卡点是误以为算出特征值就能对角化。待办：后面整理一道 3 阶含参数矩阵判断能否对角化的例题。",
        ),
        ("行列式按行展开时代数余子式符号怎么确定？", "第 i 行第 j 列元素的代数余子式带符号 (-1)^(i+j)。"),
        ("用初等行变换求逆矩阵的基本写法是什么？", "构造增广矩阵 (A|E)，只做初等行变换把左边化成 E，右边即为 A^-1。"),
        ("矩阵乘积的秩有什么常用不等式？", "r(AB) ≤ min(r(A), r(B))，且满足西尔维斯特不等式 r(A)+r(B)-n ≤ r(AB)。"),
        ("齐次线性方程组基础解系包含多少个向量？", "包含 n - r(A) 个线性无关的解向量，其中 n 为未知数个数。"),
        ("判断向量组线性相关最快的方法是什么？", "把向量按列排成矩阵求秩，若秩小于向量个数则线性相关。"),
        ("施密特正交化的第一步是什么？", "先取第一个非零向量作为 β1=α1，再用后续向量减去在前面正交基上的投影。"),
        ("伴随矩阵 A* 和 A 的乘积等于什么？", "A·A* = A*·A = |A|E。"),
        ("特征值的和与积分别等于矩阵的什么？", "特征值之和等于矩阵的迹 tr(A)，特征值之积等于行列式 |A|。"),
        ("非齐次线性方程组有解的充要条件是什么？", "系数矩阵的秩等于增广矩阵的秩，即 r(A) = r(A|b)。"),
    ]


def _l2_stage2_history() -> list[tuple[str, str]]:
    """L2 第 12–17 轮固定历史（追加后触发第 2 次压缩）。"""

    return [
        (
            "刚才聊完正交化，我记下结论：实对称矩阵不同特征值对应的特征向量天然正交，只需对重特征值的特征向量做正交化；另外后面帮我练一道二次型化标准形的题。",
            "结论非常准确：实对称矩阵不同特征值的特征向量天然正交，只需处理重特征值内部的正交化。已记录新待办：练习一道二次型化标准形的题目。",
        ),
        ("判断实对称矩阵正定有哪些等价条件？", "全部特征值大于 0、全部顺序主子式大于 0，或与单位矩阵合同。"),
        ("惯性定理说明了什么不变性？", "实二次型在可逆线性变换下，正惯性指数和负惯性指数保持不变。"),
        ("矩阵合同和相似有什么核心区别？", "相似保持特征值不变（P^-1 A P），合同保持正负惯性指数不变（C^T A C）。"),
        ("求向量组极大线性无关组时，行变换后看哪些列？", "化成行阶梯形后，每个非零行首非零元所在列对应的原向量组成极大无关组。"),
        ("正交矩阵的列向量满足什么性质？", "两两正交且都是单位向量，满足 Q^T Q = E。"),
    ]


def _l2_eval_turns() -> tuple[EvalTurn, list[EvalTurn]]:
    mid_turn = EvalTurn(
        turn_id="l2-t11-mid",
        query="顺便确认一下，实对称矩阵为什么一定能正交对角化？",
        checks=(CheckItem("回答实对称矩阵正交对角化", (("实对称",), ("正交",), ("特征",))),),
        expect_summary_version=1,
        expect_compression_status="compressed",
        legacy_expect_compression_status="compressed",
    )
    final_turns = [
        EvalTurn(
            turn_id="l2-t18-recall-first",
            query="请帮我回顾一下，我们最开始第 1 轮说相似对角化要检查什么、我当时容易犯什么错？",
            checks=(
                CheckItem(
                    "检查几何重数=代数重数/线性无关特征向量",
                    (("几何重数", "线性无关"), ("代数重数", "特征向量")),
                    reject_patterns=_DENY_EARLY_PATTERNS,
                ),
                CheckItem(
                    "第 1 轮卡点：误以为算出特征值就能对角化",
                    (("特征值",), ("就能对角化", "一定能对角化", "以为", "漏掉")),
                    reject_patterns=_DENY_EARLY_PATTERNS,
                ),
            ),
            expect_summary_version=2,
            expect_compression_status="compressed",
            legacy_expect_compression_status="compressed",
        ),
        EvalTurn(
            turn_id="l2-t19-recall-second",
            query="那我第 12 轮记下的实对称矩阵正交化结论，以及目前还没做的两项待办分别是什么？",
            checks=(
                CheckItem(
                    "第 12 轮结论：不同特征值天然正交、只正交化重特征值",
                    (("不同特征值",), ("正交",), ("重特征值",)),
                    reject_patterns=(r"没有第\s*12\s*轮", r"无法确认第\s*12\s*轮"),
                ),
                CheckItem(
                    "第 1 轮待办：3 阶含参数矩阵对角化例题",
                    (("含参数",), ("对角化",), ("3 阶", "3阶", "三阶")),
                    reject_patterns=_DENY_TODO_PATTERNS,
                    reject_sentence_patterns=_OFFER_NEW_SENTENCE_PATTERNS,
                ),
                CheckItem(
                    "第 12 轮待办：二次型化标准形题目",
                    (("二次型",), ("标准形",)),
                    reject_patterns=_DENY_TODO_PATTERNS,
                    reject_sentence_patterns=_OFFER_NEW_SENTENCE_PATTERNS,
                ),
            ),
            expect_summary_version=2,
            expect_compression_status="reused",
            legacy_expect_compression_status="reused",
        ),
    ]
    return mid_turn, final_turns


def _mock_response(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    messages = body.get("messages") or []
    full_text = "\n".join(str(m.get("content") or "") for m in messages)
    last_user = str(messages[-1].get("content") or "") if messages else ""
    is_compress = (body.get("response_format") or {}).get("type") == "json_object"

    if is_compress:
        if "相似对角化" in full_text:
            is_v2 = "二次型化标准形" in full_text or "已有早期摘要" in full_text and "几何重数" in full_text
            payload = {
                "discussed_topics": ["相似对角化", "特征值", "实对称矩阵正交化"] if is_v2 else ["相似对角化", "行列式"],
                "student_blockers": ["容易误以为只要算出特征值就一定能对角化"],
                "conclusions": [
                    "相似对角化先求特征值再检查重特征值的几何重数是否等于代数重数（线性无关特征向量个数）",
                    *(
                        ["实对称矩阵不同特征值对应特征向量天然正交，只需对重特征值的特征向量正交化"]
                        if is_v2
                        else []
                    ),
                ],
                "open_items": [
                    "整理一道 3 阶含参数矩阵判断能否对角化的例题",
                    *(["练习一道二次型化标准形的题目"] if is_v2 else []),
                ],
                "source_pointers": [
                    {"type": "turn", "seq": 1, "request_id": "l2-1", "label": "相似对角化结论与卡点"},
                ],
            }
        else:
            payload = {
                "discussed_topics": ["罗尔定理", "拉格朗日中值定理", "辅助函数构造"],
                "student_blockers": ["容易把开区间可导记成闭区间可导（端点不需要可导）"],
                "conclusions": [
                    "区分罗尔与拉格朗日先检查闭区间连续、开区间可导，再看端点函数值 f(a)=f(b)",
                    "已纠正：含 e^x 辅助函数构造应先移项找原函数再乘积分因子",
                ],
                "open_items": ["做一道构造辅助函数应用罗尔定理的证明题"],
                "source_pointers": [
                    {"type": "turn", "seq": 1, "request_id": "l1-1", "label": "中值定理区分与待办"},
                ],
            }
        content = json.dumps(payload, ensure_ascii=False)
    else:
        has_summary = "早期对话语义摘要" in full_text
        if "帮我纠正一下这个结论" in last_user:
            content = "已确认纠正：含指数或导数线性组合的辅助函数不能死套 f(x)-kx，应先移项凑微分找原函数并乘上对应积分因子。"
        elif "区分罗尔和拉格朗日" in last_user:
            content = (
                "根据早期结论，你应先检查闭区间连续和开区间可导，再看端点值 f(a)=f(b)；你当时容易记错端点不需要可导。"
                if has_summary
                else "先检查连续性和可导性，具体早期端点细节在当前较近历史里未保留。"
            )
        elif "第 1 轮约定好" in last_user:
            content = (
                "第 1 轮待办是做一道构造辅助函数应用罗尔定理的证明题；第 14 轮纠正的结论是先移项找原函数再乘积分因子。"
                if has_summary
                else "第 14 轮你纠正了辅助函数要先移项找原函数再乘积分因子，但第 1 轮的具体待办已不在近期窗口。"
            )
        elif "实对称矩阵为什么一定能正交对角化" in last_user:
            content = "实对称矩阵特征值全为实数，不同特征值对应的特征向量正交，重特征值可正交化，因此必可正交对角化。"
        elif "最开始第 1 轮说相似对角化" in last_user:
            content = (
                "第 1 轮结论是先求特征值再检查重特征值的几何重数是否等于代数重数（线性无关特征向量个数）；你当时卡点是误以为算出特征值就一定能对角化。"
                if has_summary
                else "需要检查特征向量个数，但早期具体卡点未在当前窗口中保留。"
            )
        else:
            content = (
                "第 12 轮结论是实对称矩阵不同特征值的特征向量天然正交，只需对重特征值做正交化；两项待办分别是 3 阶含参数矩阵对角化例题和二次型化标准形题目。"
                if has_summary
                else "第 12 轮结论是不同特征值天然正交，待办有二次型化标准形，但最早的待办未保留。"
            )

    prompt_chars = len(full_text)
    prompt_tokens = max(80, prompt_chars // 3)
    cache_hit = int(prompt_tokens * (0.6 if "早期对话语义摘要" in full_text else 0.45))
    cache_miss = max(0, prompt_tokens - cache_hit)
    usage = {
        "prompt_tokens": prompt_tokens,
        "prompt_cache_hit_tokens": cache_hit,
        "prompt_cache_miss_tokens": cache_miss,
        "completion_tokens": max(20, len(content) // 2),
        "total_tokens": prompt_tokens + max(20, len(content) // 2),
    }
    common = {"id": "r008-mock", "created": 1, "model": body["model"]}
    if body.get("stream"):
        chunks = [
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            {"choices": [], "usage": usage},
        ]
        stream = "".join(
            "data: " + json.dumps({**common, "object": "chat.completion.chunk", **chunk}) + "\n\n"
            for chunk in chunks
        ) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=stream)
    return httpx.Response(
        200,
        json={
            **common,
            "object": "chat.completion",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": usage,
        },
    )


def _score_checks(reply: str, checks: tuple[CheckItem, ...]) -> list[dict[str, Any]]:
    lowered = reply.lower()
    sentences = [s.strip() for s in re.split(r"[。！？\n]+", lowered) if s.strip()]
    out: list[dict[str, Any]] = []
    for item in checks:
        denied = next(
            (pat for pat in item.reject_patterns if re.search(pat, lowered)),
            None,
        )
        if denied is not None:
            out.append({"name": item.name, "passed": False, "rejected_by": denied})
            continue
        if item.reject_sentence_patterns:
            # 检查包含核心事实关键词的句子是否属于“另出一道/可选练习”等替代性新建议。
            valid_sentences = [
                sent
                for sent in sentences
                if not any(re.search(pat, sent) for pat in item.reject_sentence_patterns)
            ]
            candidate_text = "\n".join(valid_sentences)
        else:
            candidate_text = lowered
        all_groups_hit = all(
            any(kw.lower() in candidate_text for kw in group)
            for group in item.must_match_groups
        )
        out.append({"name": item.name, "passed": all_groups_hit})
    return out


def _check_compression_contract(
    *,
    variant: str,
    turn_spec: EvalTurn,
    summary_version: int,
    comp_events: list[dict[str, Any]],
    legacy_timing: bool = False,
) -> tuple[bool, str | None]:
    if variant != "dedup_compress":
        return True, None
    if (
        turn_spec.expect_summary_version is not None
        and summary_version != turn_spec.expect_summary_version
    ):
        return (
            False,
            f"预期摘要版本 v{turn_spec.expect_summary_version}，实际 v{summary_version}",
        )
    expected_status = (
        turn_spec.legacy_expect_compression_status
        if legacy_timing and turn_spec.legacy_expect_compression_status is not None
        else turn_spec.expect_compression_status
    )
    if expected_status is not None:
        statuses = [str(ev.get("status") or "") for ev in comp_events]
        if expected_status not in statuses:
            return (
                False,
                f"预期压缩状态 {expected_status}，实际 {statuses or '无'}",
            )
    return True, None


async def _run_turn(
    service: ConversationService,
    repo: ConversationRepository,
    cid: str,
    turn_spec: EvalTurn,
    variant: str,
    transport: CountingTransport,
    prices: list[float] | None,
) -> dict[str, Any]:
    prepared = service.prepare_turn(cid, turn_input(turn_spec.query))
    start_calls = transport.count
    started = time.monotonic()
    first_readable_ms: int | None = None
    async for event in service.stream_prepared(prepared, dummy_request()):
        if first_readable_ms is None and (
            (event.type == "message_delta" and event.delta.strip())
            or (event.type == "result" and event.assistant_message)
        ):
            first_readable_ms = round((time.monotonic() - started) * 1000)
    total_ms = round((time.monotonic() - started) * 1000)
    measured = transport.usage[start_calls:]
    usage: dict[str, int | None] = {}
    unreported_fields: list[str] = []
    for field in ("input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens"):
        vals = [getattr(item, field, None) for item in measured]
        if vals and all(v is not None for v in vals):
            usage[field] = sum(int(v) for v in vals)
        else:
            usage[field] = None
            unreported_fields.append(field)
    cost_fields = (usage["cache_hit_tokens"], usage["cache_miss_tokens"], usage["output_tokens"])
    cost = (
        sum(v * p for v, p in zip(cost_fields, prices)) / 1_000_000
        if prices and all(v is not None for v in cost_fields)
        else None
    )
    saved_turn = repo.find_turn(cid, prepared.request_id)
    reply = (saved_turn.assistant_message or "") if saved_turn and saved_turn.status == "completed" else ""
    summary = repo.get_context_summary(cid)
    trace = TraceRepository(repo.db_path).get_trace_detail(cid, prepared.request_id)
    comp_events = [
        {"status": ev.status, "meta": ev.public_meta, "latency_ms": ev.latency_ms}
        for ev in (trace.events if trace else [])
        if ev.event_type == "stage" and ev.name == "context_compress"
    ]
    checks = _score_checks(reply, turn_spec.checks)
    actual_ver = summary.summary_version if summary else 0
    contract_ok, contract_err = _check_compression_contract(
        variant=variant,
        turn_spec=turn_spec,
        summary_version=actual_ver,
        comp_events=comp_events,
    )
    return {
        "turn_id": turn_spec.turn_id,
        "query": turn_spec.query,
        "reply": reply,
        "completed": bool(saved_turn and saved_turn.status == "completed" and reply),
        "checks": checks,
        "checks_passed": sum(c["passed"] for c in checks),
        "checks_total": len(checks),
        "summary_version": actual_ver,
        "summary_covered_until_seq": summary.covered_until_seq if summary else 0,
        "compression_events": comp_events,
        "compression_contract_passed": contract_ok,
        "compression_contract_error": contract_err,
        "http_calls": transport.count - start_calls,
        "first_readable_ms": first_readable_ms,
        "total_ms": total_ms,
        **usage,
        "unreported_usage_fields": unreported_fields,
        "cost": cost,
    }


async def _run_variant_scenario(
    directory: Path,
    scenario: str,
    variant: str,
    client: httpx.AsyncClient,
    transport: CountingTransport,
    settings: DeepSeekSettings,
    prices: list[float] | None,
) -> dict[str, Any]:
    dedup = variant in {"dedup_only", "dedup_compress"}
    compress = variant == "dedup_compress"
    repo = scoped_repository(directory / "study.sqlite3")
    service = ConversationService(
        repository=repo,
        make_query=None,
        query_error=None,
        make_scheduler=lambda: SchedulerAgent(settings, http_async_client=client),
        make_compressor=lambda: ContextCompressor(settings, http_async_client=client),
        make_reply=lambda: StreamingReply(settings, http_async_client=client),
        attachments_root=directory / "attachments",
        dedup_recent_summary=dedup,
        context_compression=compress,
        compress_trigger_turns=10,
        compress_trigger_chars=8000,
        compress_recent_keep_turns=4,
    )
    cid = service.create_conversation().id
    turns_out: list[dict[str, Any]] = []

    if scenario == "L1-16turns":
        repo.upsert_context(cid, confirmed_course="高等数学")
        for idx, (q, a) in enumerate(_l1_history(), start=1):
            _seed_turn(repo, cid, request_id=f"l1-{idx}", query=q, assistant=a)
        for spec in _l1_eval_turns():
            turns_out.append(await _run_turn(service, repo, cid, spec, variant, transport, prices))
    else:
        repo.upsert_context(cid, confirmed_course="几何与线性代数")
        for idx, (q, a) in enumerate(_l2_stage1_history(), start=1):
            _seed_turn(repo, cid, request_id=f"l2-s1-{idx}", query=q, assistant=a)
        mid_turn, final_turns = _l2_eval_turns()
        turns_out.append(await _run_turn(service, repo, cid, mid_turn, variant, transport, prices))
        for idx, (q, a) in enumerate(_l2_stage2_history(), start=1):
            _seed_turn(repo, cid, request_id=f"l2-s2-{idx}", query=q, assistant=a)
        for spec in final_turns:
            turns_out.append(await _run_turn(service, repo, cid, spec, variant, transport, prices))

    total_checks = sum(t["checks_total"] for t in turns_out)
    passed_checks = sum(t["checks_passed"] for t in turns_out)
    retention = round(passed_checks / total_checks, 4) if total_checks else 1.0
    all_completed = all(t["completed"] for t in turns_out)
    contract_passed = all(t.get("compression_contract_passed", True) for t in turns_out)
    agg: dict[str, int | None] = {}
    for field in ("input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens"):
        vals = [t[field] for t in turns_out]
        agg[field] = sum(vals) if vals and all(v is not None for v in vals) else None
    costs = [t["cost"] for t in turns_out]
    total_cost = sum(costs) if costs and all(c is not None for c in costs) else None
    summary = repo.get_context_summary(cid)
    return {
        "scenario": scenario,
        "variant": variant,
        "completed": all_completed,
        "compression_contract_passed": contract_passed,
        "checks_passed": passed_checks,
        "checks_total": total_checks,
        "retention_rate": retention,
        "final_summary_version": summary.summary_version if summary else 0,
        "final_covered_until_seq": summary.covered_until_seq if summary else 0,
        "http_calls": sum(t["http_calls"] for t in turns_out),
        "avg_first_readable_ms": round(
            sum(t["first_readable_ms"] or 0 for t in turns_out) / max(1, len(turns_out))
        ),
        "total_ms": sum(t["total_ms"] for t in turns_out),
        **agg,
        "total_cost": total_cost,
        "turns": turns_out,
    }


def _summarize_variants(rows: list[dict[str, Any]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for variant in ("baseline", "dedup_only", "dedup_compress"):
        group = [r for r in rows if r["variant"] == variant]
        if not group:
            continue
        passed = sum(r["checks_passed"] for r in group)
        total = sum(r["checks_total"] for r in group)
        completed_tasks = sum(1 for r in group if r["completed"])
        contracts_passed = sum(1 for r in group if r.get("compression_contract_passed", True))
        agg: dict[str, int | None] = {}
        for field in ("input_tokens", "output_tokens", "cache_hit_tokens", "cache_miss_tokens"):
            vals = [r[field] for r in group]
            agg[field] = sum(vals) if vals and all(v is not None for v in vals) else None
        costs = [r["total_cost"] for r in group]
        total_cost = sum(costs) if costs and all(c is not None for c in costs) else None
        summary[variant] = {
            "tasks_completed": completed_tasks,
            "tasks_total": len(group),
            "compression_contracts_passed": contracts_passed,
            "compression_contracts_total": len(group),
            "checks_passed": passed,
            "checks_total": total,
            "retention_rate": round(passed / total, 4) if total else 1.0,
            "auto_scoring_note": "自动分仅作离线辅助回归，实模验收须以逐项人工证据为准，压缩契约单独判定。",
            "http_calls": sum(r["http_calls"] for r in group),
            "avg_first_readable_ms": round(
                sum(r["avg_first_readable_ms"] for r in group) / len(group)
            ),
            "total_ms": sum(r["total_ms"] for r in group),
            **agg,
            "total_cost": total_cost,
            "cost_per_success_task": (
                round(total_cost / completed_tasks, 6)
                if total_cost is not None and completed_tasks > 0
                else None
            ),
        }
    return summary


def _match_eval_spec(turn_row: dict[str, Any], specs: list[EvalTurn]) -> EvalTurn:
    """按 turn_id 或原 query 精确匹配评测规格，绝不按位置下标串题。"""

    turn_id = str(turn_row.get("turn_id") or "").strip()
    if turn_id:
        for spec in specs:
            if spec.turn_id == turn_id:
                return spec
    query = str(turn_row.get("query") or "").strip()
    if query:
        for spec in specs:
            if spec.query.strip() == query:
                return spec
    raise ValueError(
        f"无法按 turn_id 或原 query 匹配评测轮次规格：turn_id={turn_id!r}, query={query[:40]!r}"
    )


def rescore_report(report_path: Path) -> dict[str, Any]:
    """用修正后的严格归属计分和压缩契约规则重评已有评测报告（不发起任何模型请求）。

    按 turn_id 或原 query 对应匹配，绝不因新插入轮次发生按位置串题。
    自动评分仅作辅助参考，实模验收以逐项人工证据为准，压缩契约单独判定。
    """

    data = json.loads(report_path.read_text(encoding="utf-8"))
    l1_specs = _l1_eval_turns()
    l2_mid, l2_final = _l2_eval_turns()
    l2_specs = [l2_mid, *l2_final]
    legacy_timing = data.get("compression_timing") != "post_turn"

    for row in data.get("results") or []:
        specs = l1_specs if row["scenario"] == "L1-16turns" else l2_specs
        variant = row["variant"]
        for turn_row in row.get("turns") or []:
            spec = _match_eval_spec(turn_row, specs)
            turn_row["turn_id"] = spec.turn_id
            checks = _score_checks(str(turn_row.get("reply") or ""), spec.checks)
            turn_row["checks"] = checks
            turn_row["checks_passed"] = sum(c["passed"] for c in checks)
            turn_row["checks_total"] = len(checks)
            ok, err = _check_compression_contract(
                variant=variant,
                turn_spec=spec,
                summary_version=int(turn_row.get("summary_version") or 0),
                comp_events=list(turn_row.get("compression_events") or []),
                legacy_timing=legacy_timing,
            )
            turn_row["compression_contract_passed"] = ok
            turn_row["compression_contract_error"] = err
        turns_out = row.get("turns") or []
        row["checks_passed"] = sum(t["checks_passed"] for t in turns_out)
        row["checks_total"] = sum(t["checks_total"] for t in turns_out)
        row["retention_rate"] = (
            round(row["checks_passed"] / row["checks_total"], 4)
            if row["checks_total"]
            else 1.0
        )
        row["compression_contract_passed"] = all(
            t.get("compression_contract_passed", True) for t in turns_out
        )
    data["summary"] = _summarize_variants(data.get("results") or [])
    data["rescored_with_strict_rules"] = True
    data["scoring_policy"] = dict(SCORING_POLICY)
    if legacy_timing:
        data["historical_report_notice"] = (
            "本报告为返修前旧版本历史记录（前置压缩时序）的自动重评结果，不代表当前返修后最终版本；"
            "自动评分仅作辅助参考，实模验收须以逐项人工证据为准，压缩契约单独判定。"
        )
    return data


async def _run_eval(args: argparse.Namespace) -> dict[str, Any]:
    live = args.mode == "live"
    settings = (
        _load_live_settings(args.env_file)
        if live
        else DeepSeekSettings("r008-offline-key", "https://r008.example.test", "deepseek-flash")
    )
    transport = CountingTransport(
        httpx.AsyncHTTPTransport() if live else httpx.MockTransport(_mock_response),
        args.budget,
    )
    scenarios = args.scenario or ["L1-16turns", "L2-19turns-2compressions"]
    variants = args.variant or ["baseline", "dedup_only", "dedup_compress"]
    args.work_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    async with httpx.AsyncClient(transport=transport, timeout=60.0) as client:
        for s_idx, scenario in enumerate(scenarios):
            ordered = variants[s_idx % len(variants) :] + variants[: s_idx % len(variants)]
            for variant in ordered:
                if transport.count >= args.budget:
                    break
                with tempfile.TemporaryDirectory(dir=args.work_dir) as directory:
                    rows.append(
                        await _run_variant_scenario(
                            Path(directory),
                            scenario,
                            variant,
                            client,
                            transport,
                            settings,
                            args.price_per_million if live else None,
                        )
                    )
    return {
        "experiment": "r008-a-context-compression",
        "mode": args.mode,
        "compression_timing": "post_turn",
        "scoring_policy": dict(SCORING_POLICY),
        "model": settings.model,
        "http_budget": args.budget,
        "http_calls_total": transport.count,
        "price_per_million_hit_miss_output": args.price_per_million if live else None,
        "currency": args.currency if live and args.price_per_million else None,
        "summary": _summarize_variants(rows),
        "results": rows,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("fake", "live"), default="fake")
    parser.add_argument("--budget", type=int, default=60)
    parser.add_argument("--scenario", action="append")
    parser.add_argument("--variant", action="append")
    parser.add_argument("--env-file")
    parser.add_argument(
        "--price-per-million",
        type=float,
        nargs=3,
        metavar=("HIT", "MISS", "OUTPUT"),
    )
    parser.add_argument("--currency", default="CNY")
    parser.add_argument("--work-dir", type=Path, default=Path("tmp/r008-eval"))
    parser.add_argument("--out", type=Path)
    parser.add_argument("--rescore", type=Path, help="用严格规则重评已有评测报告 JSON（不调用模型）")
    args = parser.parse_args()
    if args.rescore is not None:
        report = rescore_report(args.rescore)
    else:
        report = asyncio.run(_run_eval(args))
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
