"""ExamPass-Assistant 知识图谱、HTML 净化与客观题判分适配模块。

来源与许可说明：
- `skeleton_to_graph_tree`、`validate_tree_json`、`build_fallback_tree` 复用自
  WUBING2023/ExamPass-Assistant (commit 3812643baf5de8b92bac17fbb4e136adcc19c41b,
  `scripts/knowledge_graph.py`)。
- `tf_answer_index`、`choice_answer_index`、`multi_answer_set`、`norm_text`、
  `fill_blank_count`、`fill_blank_answers` 及客观题判分规则复用自同版本
  `templates/test_js_template.js`。
- 原项目采用 CC BY-NC 4.0 许可证（仅限个人、教育与非商业用途）。
- 本站适配修改：将前端 JS 判分迁移至服务端运行，消除答案直接嵌入前端 HTML 的
  越权问题；新增 HTML 片段白名单净化器，阻止模型输出中的脚本或事件属性执行。
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable

# ---------------------------------------------------------------------------
# HTML 片段安全白名单净化
# ---------------------------------------------------------------------------

_ALLOWED_TAGS = frozenset(
    {
        "h2",
        "h3",
        "h4",
        "p",
        "div",
        "span",
        "ul",
        "ol",
        "li",
        "blockquote",
        "details",
        "summary",
        "strong",
        "b",
        "em",
        "i",
        "code",
        "pre",
        "br",
        "hr",
        "table",
        "thead",
        "tbody",
        "tr",
        "th",
        "td",
        "sub",
        "sup",
    }
)
_VOID_TAGS = frozenset({"br", "hr"})
_DROP_CONTENT_TAGS = frozenset({"script", "style", "iframe", "object", "embed", "svg"})
_ALLOWED_ATTRS = frozenset({"class", "data-slides", "data-kc", "open"})


_TAG_TOKEN_RE = re.compile(
    r"<!--[\s\S]*?-->"
    r"|<(/?)([a-zA-Z][a-zA-Z0-9:-]*)((?:\s+[a-zA-Z_:][a-zA-Z0-9_.:-]*(?:\s*=\s*(?:\"[^\"]*\"|'[^']*'|[^\s\"'=<>`&]+))?)*)\s*(/?)>"
)
_DROP_EMPTY_TAGS = frozenset({"img", "input", "link", "meta", "base", "form", "source", "video", "audio"})
_EVENT_ATTR_RE = re.compile(r"\bon[a-z]{2,}\s*=", re.IGNORECASE)
_ATTR_RE = re.compile(
    r"([^\s\"'=<>`/]+)(?:\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s\"'=<>`]+)))?"
)
_ENTITY_RE = re.compile(r"&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);")
_NOTES_MATH = re.compile(
    r"(?<!\\)(?:\$\$[\s\S]+?(?<!\\)\$\$|\$(?!\$)[^\n]+?(?<!\\)\$"
    r"|\\\([\s\S]+?\\\)|\\\[[\s\S]+?\\\])"
)


def _escape_preserving_entities(text: str) -> str:
    """转义普通文本中的 <、> 与未构成实体的 &，绝不对已有实体做二次解码。"""
    parts: list[str] = []
    pos = 0
    for m in _ENTITY_RE.finditer(text):
        chunk = text[pos : m.start()]
        if chunk:
            parts.append(html.escape(chunk, quote=False))
        parts.append(m.group(0))
        pos = m.end()
    tail = text[pos:]
    if tail:
        parts.append(html.escape(tail, quote=False))
    return "".join(parts)


def _parse_attrs(attr_str: str) -> list[tuple[str, str | None]]:
    attrs: list[tuple[str, str | None]] = []
    for m in _ATTR_RE.finditer(attr_str):
        name = m.group(1)
        if m.group(2) is not None:
            val: str | None = m.group(2)
        elif m.group(3) is not None:
            val = m.group(3)
        elif m.group(4) is not None:
            val = m.group(4)
        else:
            val = None
        attrs.append((name, val))
    return attrs


def _format_allowed_starttag(tag: str, attrs: list[tuple[str, str | None]]) -> str:
    attr_strs: list[str] = []
    for name, val in attrs:
        k = name.lower()
        if k not in _ALLOWED_ATTRS:
            continue
        if k == "data-slides" and val is not None:
            cleaned = re.sub(r"[^0-9,\-–~\s]", "", val).strip()
            if cleaned:
                attr_strs.append(f'data-slides="{html.escape(cleaned, quote=True)}"')
        elif k == "data-kc" and tag == "h3" and val and re.fullmatch(r"[a-zA-Z0-9_.-]{1,56}", val):
            attr_strs.append(f'data-kc="{val}"')
        elif k == "class" and val is not None:
            cleaned = re.sub(r"[^a-zA-Z0-9_\-\s]", "", val).strip()
            if cleaned:
                attr_strs.append(f'class="{html.escape(cleaned, quote=True)}"')
        elif k == "open":
            attr_strs.append("open")
    attr_suffix = (" " + " ".join(attr_strs)) if attr_strs else ""
    return f"<{tag}{attr_suffix}>"


def _escape_math_comparisons(text: str) -> str:
    """仅在纯文本片段的数学公式内转义 <、> 比较符，避免误伤 HTML 标签或代码块。"""
    return _NOTES_MATH.sub(
        lambda m: _escape_preserving_entities(m.group(0)),
        text,
    )


_CODE_END_RE = re.compile(r"</(code|pre)\s*>", re.IGNORECASE)
_CODE_NEST_OPEN_RE = re.compile(r"<(code|pre)(\s+[^<>]*)?>", re.IGNORECASE)
_HEADING_BOUNDARY_RE = re.compile(r"<h[23]\b", re.IGNORECASE)
_MATH_INLINE_RE = re.compile(
    r"(?<!\\)(?:\$\$[\s\S]+?(?<!\\)\$\$|\$(?!\$)[^\n$]+?(?<!\\)\$"
    r"|\\\([\s\S]+?\\\)|\\\[[\s\S]+?\\\])"
)
_BLOCK_TAG_RE = re.compile(r"</?(?:div|p|h[1-6]|ul|ol|li|table|thead|tbody|tr|th|td|blockquote|details|summary|pre|code)\b", re.IGNORECASE)


def _apply_code_end_token(stack: list[str], end_tag: str) -> list[str]:
    """统一的 `code`/`pre` 闭合标签栈弹出规则，返回需要补写的闭合标签列表。"""
    if not stack:
        return []
    if end_tag == stack[-1]:
        return [stack.pop()]
    if end_tag == "pre" and "pre" in stack:
        closed: list[str] = []
        while stack and stack[-1] != "pre":
            closed.append(stack.pop())
        closed.append(stack.pop())
        return closed
    return []


def _can_push_code_open_token(stack: list[str], open_tag: str) -> bool:
    """统一的 `code`/`pre` 嵌套开标签压栈判定规则。"""
    return bool(stack) and ((open_tag == "code" and stack[-1] == "pre") or open_tag == stack[-1])


def _has_matching_code_close(text: str, start: int, code_stack: list[str]) -> bool:
    """与主净化器共用 `_CODE_END_RE`、`_CODE_NEST_OPEN_RE` 及栈更新函数判断代码区能否正常闭合。

    只有真正弹出起始栈顶（`len(sim_stack) < init_depth`）才视为已闭合，避免下一节正常的
    `<code>ok</code>` 被误判为上一节未闭合 `<code>` 的闭合标签。
    """
    if not code_stack:
        return True
    stack = list(code_stack)
    init_depth = len(stack)
    pos = start
    n = len(text)
    while pos < n:
        next_lt = text.find("<", pos)
        if next_lt == -1:
            break
        m_end = _CODE_END_RE.match(text, next_lt)
        if m_end is not None:
            if _apply_code_end_token(stack, m_end.group(1).lower()) and len(stack) < init_depth:
                return True
            pos = m_end.end()
            continue
        m_open = _CODE_NEST_OPEN_RE.match(text, next_lt)
        if m_open is not None:
            stack.append(m_open.group(1).lower())
            pos = m_open.end()
            continue
        pos = next_lt + 1
    return False
def _match_next_tag(text: str, start: int) -> re.Match[str] | None:
    return _TAG_TOKEN_RE.match(text, start)


def _match_safe_math(text: str, start: int) -> re.Match[str] | None:
    m = _MATH_INLINE_RE.match(text, start)
    if m is None:
        return None
    # 数学公式禁止跨越块级 HTML 标签
    if _BLOCK_TAG_RE.search(m.group(0)):
        return None
    return m


def sanitize_notes_html(raw_html: str) -> str:
    r"""仅保留安全排版标签与白名单属性，移除脚本与事件处理属性。

    扫描顺序：
    1. 处于 `<code>` / `<pre>` 内部时：优先只识别对应闭合标签（含 `</code >`）、嵌套 `<code>/<pre>`，
       以及下一个 `<h2>`/`<h3>` 小节边界（遇到则先自动闭合 code/pre 避免吃掉后续小节）；
       其余一切字符（含 `<!-- ... -->`、`<script>`、`a<b`）全部按字面文本转义。
    2. 非代码区域：先匹配单段不跨块级 HTML 标签的数学公式（`$...$`/`$$...$$`/`\(...\)`/`\[...\]`），
       将其中的 `<` / `>` 安全转义输出，避免 `$a<b>c$` 被误拆为 `<b>` 标签。
    3. 其余非数学、非代码内容做白名单 HTML 标签解析与危险标签/事件属性丢弃，保持实体不二次解码。
    """
    if not raw_html:
        return ""

    out: list[str] = []
    drop_depth = 0
    raw_code_stack: list[str] = []  # "code" / "pre"
    n = len(raw_html)
    i = 0

    while i < n:
        ch = raw_html[i]

        # 1. 代码块内部态：只识别闭合标签、嵌套 code/pre、或下一个 h2/h3 边界
        if raw_code_stack:
            if ch == "<":
                m_end = _CODE_END_RE.match(raw_html, i)
                if m_end is not None:
                    closed = _apply_code_end_token(raw_code_stack, m_end.group(1).lower())
                    if closed:
                        for c_tag in closed:
                            out.append(f"</{c_tag}>")
                        i = m_end.end()
                        continue

                # 仅在确实找不到匹配闭合标签时，才在遇到下一个 <h2>/<h3> 标题边界提前闭合，
                # 避免把 HTML 编程题里的合法 <code><h2>Title</h2></code> 拆成笔记小节。
                if _HEADING_BOUNDARY_RE.match(raw_html, i) and not _has_matching_code_close(
                    raw_html, i, raw_code_stack
                ):
                    while raw_code_stack:
                        out.append(f"</{raw_code_stack.pop()}>")
                    continue

                m_open = _CODE_NEST_OPEN_RE.match(raw_html, i)
                if m_open is not None:
                    open_tag = m_open.group(1).lower()
                    if _can_push_code_open_token(raw_code_stack, open_tag):
                        raw_code_stack.append(open_tag)
                        out.append(_format_allowed_starttag(open_tag, _parse_attrs(m_open.group(2) or "")))
                        i = m_open.end()
                        continue

                # 其他一切 <...>（包括 <!-- comment -->、<script>、a<b）按纯文本转义
                out.append("&lt;")
                i += 1
                continue

            next_lt = raw_html.find("<", i)
            if next_lt == -1:
                out.append(_escape_preserving_entities(raw_html[i:]))
                break
            out.append(_escape_preserving_entities(raw_html[i:next_lt]))
            i = next_lt
            continue

        # 2. 非代码区域：若处于危险标签丢弃态，仍先找标签以正确维护 drop_depth
        if drop_depth > 0:
            if ch == "<":
                m_tag = _match_next_tag(raw_html, i)
                if m_tag is not None:
                    token = m_tag.group(0)
                    i = m_tag.end()
                    if token.startswith("<!--"):
                        continue
                    is_end = bool(m_tag.group(1))
                    tag = m_tag.group(2).lower()
                    if tag in _DROP_CONTENT_TAGS:
                        if is_end:
                            drop_depth -= 1
                        else:
                            drop_depth += 1
                    continue
            i += 1
            continue

        # 2a. 先识别不跨块级标签的数学公式，避免 $a<b>c$ 被误拆成 <b> 标签
        if ch == "$" or (ch == "\\" and i + 1 < n and raw_html[i + 1] in "(["):
            m_math = _match_safe_math(raw_html, i)
            if m_math is not None:
                out.append(_escape_preserving_entities(m_math.group(0)))
                i = m_math.end()
                continue

        # 3. 标签 token 解析
        if ch == "<":
            m_tag = _match_next_tag(raw_html, i)
            if m_tag is not None:
                token = m_tag.group(0)
                i = m_tag.end()
                if token.startswith("<!--"):
                    continue
                is_end = bool(m_tag.group(1))
                tag = m_tag.group(2).lower()
                attr_str = m_tag.group(3) or ""

                if tag in _DROP_CONTENT_TAGS:
                    if not is_end:
                        drop_depth += 1
                    continue

                if tag not in _ALLOWED_TAGS:
                    if tag in _DROP_EMPTY_TAGS or _EVENT_ATTR_RE.search(attr_str):
                        continue
                    out.append(_escape_preserving_entities(token))
                    continue

                if is_end:
                    if tag not in _VOID_TAGS:
                        out.append(f"</{tag}>")
                else:
                    out.append(_format_allowed_starttag(tag, _parse_attrs(attr_str)))
                    if tag in ("code", "pre"):
                        raw_code_stack.append(tag)
                continue

            out.append("&lt;")
            i += 1
            continue

        # 普通文本批量推进到下一个可能的起始字符 (<, $, \)
        j = i
        while j < n and raw_html[j] not in "<$\\":
            j += 1
        if j > i:
            out.append(_escape_preserving_entities(raw_html[i:j]))
            i = j
        else:
            out.append(_escape_preserving_entities(ch))
            i += 1

    while raw_code_stack:
        out.append(f"</{raw_code_stack.pop()}>")

    return "".join(out).strip()


class _BalancedHtmlChecker(HTMLParser):
    """检查已净化 HTML 片段内的非自闭合标签是否严格配对闭合。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._stack: list[str] = []
        self.balanced = True

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in _VOID_TAGS:
            return
        self._stack.append(t)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _VOID_TAGS:
            return
        if not self._stack or self._stack[-1] != t:
            self.balanced = False
            return
        self._stack.pop()


def _is_balanced_html_fragment(fragment: str) -> bool:
    checker = _BalancedHtmlChecker()
    checker.feed(fragment)
    checker.close()
    return checker.balanced and not checker._stack


_NOTES_SECTION_BOUNDARY_RE = re.compile(r"<h[23]\b", re.IGNORECASE)
_NOTES_ANY_H3_HEAD_RE = re.compile(
    r"^<h3(\b[^>]*)>([\s\S]*?)</h3>([\s\S]*)$",
    re.IGNORECASE,
)
_NOTES_H3_HEAD_RE = re.compile(
    r'^<h3\b[^>]*\bdata-kc="([^"]+)"[^>]*>([\s\S]*?)</h3>([\s\S]*)$',
    re.IGNORECASE,
)


_CLASS_ATTR_RE = re.compile(r'\bclass\s*=\s*(?:"([^"]*)"|\'([^\']*)\')', re.IGNORECASE)
_H3_ELEMENT_RE = re.compile(r"<h3\b[^>]*>[\s\S]*?</h3\s*>", re.IGNORECASE)


class _H3SlidesReader(HTMLParser):
    """仅从真实 HTML 开始标签的 data-slides 属性中提取页码，忽略文本与 <code> 内容。"""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.pages: set[int] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        for name, val in attrs:
            if name.lower() == "data-slides" and val:
                self.pages.update(int(x) for x in re.findall(r"\d+", val))


class _H3SlidesRewriter(HTMLParser):
    """重建 <h3>...</h3>，仅剥离真实标签上的 data-slides 属性及原本仅承载它的空 <span></span>。"""

    def __init__(self, merged_pages: list[int]) -> None:
        super().__init__(convert_charrefs=False)
        self._merged_pages = merged_pages
        self._parts: list[str] = []
        self._pending_empty_slide_span: str | None = None
        self._inserted = False

    def _flush_pending_span(self) -> None:
        if self._pending_empty_slide_span is not None:
            self._parts.append(self._pending_empty_slide_span)
            self._pending_empty_slide_span = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._flush_pending_span()
        t = tag.lower()
        had_slides = any(name.lower() == "data-slides" for name, _ in attrs)
        kept_attrs = [(n, v) for n, v in attrs if n.lower() != "data-slides"]
        attr_strs: list[str] = []
        for name, val in kept_attrs:
            if val is None:
                attr_strs.append(name)
            else:
                attr_strs.append(f'{name}="{html.escape(val, quote=True)}"')
        rendered = f"<{t}{' ' + ' '.join(attr_strs) if attr_strs else ''}>"
        if t == "span" and had_slides and not kept_attrs:
            self._pending_empty_slide_span = rendered
            return
        self._parts.append(rendered)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "span" and self._pending_empty_slide_span is not None:
            self._pending_empty_slide_span = None
            return
        self._flush_pending_span()
        if t == "h3" and not self._inserted:
            slides_val = ",".join(str(p) for p in self._merged_pages)
            self._parts.append(f'<span data-slides="{slides_val}"></span>')
            self._inserted = True
        self._parts.append(f"</{t}>")

    def handle_data(self, data: str) -> None:
        self._flush_pending_span()
        self._parts.append(data)

    def handle_entityref(self, name: str) -> None:
        self._flush_pending_span()
        self._parts.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._flush_pending_span()
        self._parts.append(f"&#{name};")

    def get_html(self) -> str:
        self._flush_pending_span()
        return "".join(self._parts)


def extract_h3_slide_pages(fragment: str) -> set[int]:
    """从首个 `<h3>...</h3>` 的真实 HTML 标签属性中提取全部 `data-slides` 页码并集。"""
    m = _H3_ELEMENT_RE.search(fragment or "")
    if m is None:
        return set()
    reader = _H3SlidesReader()
    reader.feed(m.group(0))
    reader.close()
    return reader.pages


def rewrite_h3_slide_pages(head_part: str, merged_pages: list[int]) -> str:
    """用 HTMLParser 安全重写 `<h3>...</h3>` 的 `data-slides` 页码，不触碰标题文本或 `<code>` 字面量。"""
    rewriter = _H3SlidesRewriter(sorted(set(merged_pages)))
    rewriter.feed(head_part)
    rewriter.close()
    return rewriter.get_html()


def _extract_h3_slide_pages(fragment: str) -> list[int]:
    return sorted(extract_h3_slide_pages(fragment))


def _has_class_token(tag_attrs: str, token: str) -> bool:
    m = _CLASS_ATTR_RE.search(tag_attrs or "")
    if m is None:
        return False
    val = m.group(1) if m.group(1) is not None else (m.group(2) or "")
    return token in val.split()


def _strip_elements_with_class(fragment: str, class_token: str) -> str:
    """剔除片段内所有完整类名包含 class_token 的元素（含其内部嵌套内容）。"""
    if not fragment:
        return ""
    tag_re = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9:-]*)(\s[^<>]*?)?\s*(/?)>")
    out: list[str] = []
    skip_stack: list[str] = []
    pos = 0
    for m in tag_re.finditer(fragment):
        if not skip_stack and m.start() > pos:
            out.append(fragment[pos : m.start()])
        pos = m.end()
        is_end = bool(m.group(1))
        tag = m.group(2).lower()
        attrs = m.group(3) or ""
        is_self_closing = bool(m.group(4)) or tag in _VOID_TAGS
        if skip_stack:
            if is_end and tag == skip_stack[-1]:
                skip_stack.pop()
            elif not is_end and not is_self_closing and tag == skip_stack[-1]:
                skip_stack.append(tag)
            continue
        if not is_end and _has_class_token(attrs, class_token):
            if not is_self_closing:
                skip_stack.append(tag)
            continue
        out.append(m.group(0))
    if not skip_stack and pos < len(fragment):
        out.append(fragment[pos:])
    return "".join(out)


def _has_exam_origin_block(fragment: str) -> bool:
    """检查片段是否包含有效非空的 `.exam-origin` 原题示例块（按完整 class token 匹配并排除 `.exam-origin-head` 标题）。"""
    text = fragment or ""
    div_re = re.compile(r"<(/?)div\b([^>]*)>", re.IGNORECASE)
    for m in div_re.finditer(text):
        if m.group(1):
            continue
        if not _has_class_token(m.group(2) or "", "exam-origin"):
            continue
        # 按 div 嵌套深度提取该 .exam-origin 块的内部 HTML
        depth = 1
        end_pos = len(text)
        for inner_m in div_re.finditer(text, m.end()):
            if inner_m.group(1):
                depth -= 1
                if depth == 0:
                    end_pos = inner_m.start()
                    break
            else:
                depth += 1
        inner = text[m.end() : end_pos]
        body_without_head = _strip_elements_with_class(inner, "exam-origin-head")
        if _strip_all_tags(body_without_head):
            return True
    return False


def validate_exam_origin_and_pages(
    orig_seg: str,
    revised_seg: str,
    *,
    required_pages: set[int] | None = None,
    require_exam_origin: bool = False,
) -> tuple[bool, str]:
    """统一校验审校修订未误删非空 `.exam-origin` 原题块，且未丢失草稿已有页码或必需页码。"""
    if (require_exam_origin or _has_exam_origin_block(orig_seg)) and not _has_exam_origin_block(revised_seg):
        return False, "dropped_exam_origin"
    orig_pages = set(_extract_h3_slide_pages(orig_seg))
    rev_pages = set(_extract_h3_slide_pages(revised_seg))
    if orig_pages and not orig_pages.issubset(rev_pages):
        return False, "dropped_slide_pages"
    if required_pages:
        must_keep = orig_pages & required_pages
        if must_keep and not must_keep.issubset(rev_pages):
            return False, "dropped_slide_pages"
    return True, ""


def _strip_all_tags(fragment: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).strip()


def locate_notes_kc_sections(
    sanitized_html: str,
    expected_kc_ids: set[str],
) -> tuple[list[tuple[str | None, str]], dict[str, int]]:
    """按顶层 <h2> / <h3 data-kc="..."> 切分已净化笔记草稿并校验小节完整性。"""

    if not sanitized_html or not sanitized_html.strip():
        raise ValueError("笔记草稿为空，无法定位小节。")

    positions = [m.start() for m in _NOTES_SECTION_BOUNDARY_RE.finditer(sanitized_html)]
    if not positions:
        raise ValueError("笔记草稿缺少 <h2>/<h3> 结构标题。")

    boundaries = ([0] if positions[0] > 0 else []) + positions + [len(sanitized_html)]
    segments: list[tuple[str | None, str]] = []
    kc_to_seg_idx: dict[str, int] = {}

    for idx in range(len(boundaries) - 1):
        seg = sanitized_html[boundaries[idx] : boundaries[idx + 1]]
        if not seg:
            continue
        if not _is_balanced_html_fragment(seg):
            raise ValueError("笔记草稿存在跨小节未闭合标签，无法安全切分。")

        stripped = seg.lstrip()
        if stripped.lower().startswith("<h3"):
            m_any = _NOTES_ANY_H3_HEAD_RE.match(stripped)
            if m_any is None:
                raise ValueError("笔记草稿存在未闭合的 <h3> 标题。")
            m_kc = re.search(r'\bdata-kc="([^"]*)"', m_any.group(1))
            if m_kc is None:
                segments.append((None, seg))
            else:
                kc_id = m_kc.group(1).strip()
                if not kc_id or kc_id in kc_to_seg_idx:
                    raise ValueError(f"笔记草稿存在空或重复的知识组件 ID: {kc_id}")
                if not _strip_all_tags(m_any.group(2)) or not _strip_all_tags(m_any.group(3)):
                    raise ValueError(f"知识组件 {kc_id} 的笔记缺少标题或正文。")
                kc_to_seg_idx[kc_id] = len(segments)
                segments.append((kc_id, seg))
        else:
            segments.append((None, seg))

    found_ids = set(kc_to_seg_idx.keys())
    if expected_kc_ids and found_ids != expected_kc_ids:
        missing = sorted(expected_kc_ids - found_ids)
        extra = sorted(found_ids - expected_kc_ids)
        raise ValueError(f"笔记草稿知识组件不匹配（缺失={missing}, 多余={extra}）。")

    return segments, kc_to_seg_idx


def merge_notes_kc_revisions(
    sanitized_draft: str,
    *,
    expected_kc_ids: set[str],
    revisions: list[tuple[str, str]],
    sanitize_and_clamp: Callable[[str], str],
    required_pages_by_kc: dict[str, set[int]] | None = None,
    require_exam_origin: bool = False,
) -> str:
    """将按知识组件返回的修订 HTML 校验并合并回原草稿，保留模块标题、顺序与未修改小节。"""

    segments, kc_to_seg_idx = locate_notes_kc_sections(sanitized_draft, expected_kc_ids)
    if not revisions:
        return sanitized_draft.strip()

    seen_ids: set[str] = set()
    replacements: dict[int, str] = {}

    for raw_kc_id, raw_html in revisions:
        kc_id = str(raw_kc_id or "").strip()
        if not kc_id or kc_id not in kc_to_seg_idx:
            raise ValueError(f"修订包含未知的知识组件 ID: {kc_id}")
        if kc_id in seen_ids:
            raise ValueError(f"修订包含重复的知识组件 ID: {kc_id}")
        seen_ids.add(kc_id)

        cleaned = sanitize_and_clamp(raw_html).strip()
        if not cleaned:
            raise ValueError(f"知识组件 {kc_id} 的修订清洗后为空。")
        if re.search(r"<h2\b", cleaned, re.IGNORECASE):
            raise ValueError(f"知识组件 {kc_id} 的修订不允许夹带 <h2> 模块标题。")
        if len(re.findall(r"<h3\b", cleaned, re.IGNORECASE)) != 1:
            raise ValueError(f"知识组件 {kc_id} 的修订必须恰好包含一个 <h3> 小节标题。")
        if not _is_balanced_html_fragment(cleaned):
            raise ValueError(f"知识组件 {kc_id} 的修订标签未闭合配对。")

        m = _NOTES_H3_HEAD_RE.match(cleaned)
        if m is None or m.group(1).strip() != kc_id:
            raise ValueError(f"知识组件 {kc_id} 的修订标题 data-kc 不匹配。")
        if not _strip_all_tags(m.group(2)):
            raise ValueError(f"知识组件 {kc_id} 的修订标题文本为空。")
        if not _strip_all_tags(m.group(3)):
            raise ValueError(f"知识组件 {kc_id} 的修订缺少小节正文。")

        seg_idx = kc_to_seg_idx[kc_id]
        orig_seg = segments[seg_idx][1]
        ok, reason = validate_exam_origin_and_pages(
            orig_seg,
            cleaned,
            required_pages=(required_pages_by_kc or {}).get(kc_id),
            require_exam_origin=require_exam_origin,
        )
        if not ok:
            logging.getLogger(__name__).warning(
                "notes kc revision rejected (%s) for kc_id=%s; keeping original section",
                reason,
                kc_id,
            )
            continue
        leading_ws = orig_seg[: len(orig_seg) - len(orig_seg.lstrip())]
        trailing_ws = orig_seg[len(orig_seg.rstrip()) :]
        replacements[seg_idx] = f"{leading_ws}{cleaned}{trailing_ws}"

    merged_parts = [
        replacements.get(idx, seg) for idx, (_kc_id, seg) in enumerate(segments)
    ]
    merged = "".join(merged_parts).strip()
    locate_notes_kc_sections(merged, expected_kc_ids)
    return merged


# ---------------------------------------------------------------------------
# 知识图谱树转换与校验（复用自 scripts/knowledge_graph.py）
# ---------------------------------------------------------------------------

_TYPE_CN = {"fact": "事实", "concept": "概念", "procedure": "过程", "principle": "原理"}
_IMPORTANCE_CN = {"must": "核心", "key": "重点", "freq": "重点", "info": "了解"}
_TYPE_GROUP_LABEL = {
    "concept": "📐 核心概念",
    "principle": "🔬 原理与推导",
    "procedure": "⚙ 算法与过程",
    "fact": "📋 关键事实",
}


def validate_tree_json(data: dict[str, Any]) -> None:
    if not isinstance(data, dict):
        raise ValueError("根必须是 JSON 对象")
    if "title" not in data:
        raise ValueError("缺少 'title' 字段")
    if "nodes" not in data or not isinstance(data["nodes"], list):
        raise ValueError("缺少或非法的 'nodes' 数组")

    ids: set[str] = set()

    def walk(nodes: list[Any]) -> None:
        for node in nodes:
            if not isinstance(node, dict):
                raise ValueError(f"节点必须是对象: {node}")
            for req in ("id", "label", "summary"):
                if req not in node:
                    raise ValueError(f"节点缺少 {req}: {node}")
            nid = str(node["id"])
            if nid in ids:
                raise ValueError(f"重复 id: {nid}")
            ids.add(nid)
            children = node.get("children")
            if children is not None:
                if not isinstance(children, list):
                    raise ValueError(f"节点 {nid} 的 children 必须是数组")
                walk(children)

    walk(data["nodes"])


def _next_id(counter: list[int]) -> str:
    nid = f"n{counter[0]}"
    counter[0] += 1
    return nid


def _kc_summary(kc: dict[str, Any], label_by_id: dict[str, str]) -> str:
    parts: list[str] = []
    typ = _TYPE_CN.get(str(kc.get("type", "")), str(kc.get("type", "")))
    imp = _IMPORTANCE_CN.get(str(kc.get("importance", "")), "")
    if typ:
        parts.append(typ)
    if imp:
        parts.append(imp)
    deps = [label_by_id.get(str(d), str(d)) for d in (kc.get("deps") or [])]
    if deps:
        parts.append("前置：" + "、".join(deps))
    if kc.get("is_hub"):
        parts.append("枢纽概念")
    return " · ".join(parts)


def skeleton_to_graph_tree(skeleton: dict[str, Any]) -> dict[str, Any]:
    """将 knowledge_skeleton 转为左根右叶知识图谱树结构。"""

    label_by_id: dict[str, str] = {}
    for ch in skeleton.get("chapters", []) or []:
        for kc in ch.get("kcs", []) or []:
            if kc.get("id") and kc.get("label"):
                label_by_id[str(kc["id"])] = str(kc["label"])

    counter = [1]
    nodes: list[dict[str, Any]] = []
    for ch in skeleton.get("chapters", []) or []:
        kcs = ch.get("kcs", []) or []
        groups: dict[str, list[dict[str, Any]]] = {}
        for kc in kcs:
            typ = str(kc.get("type") or "concept")
            groups.setdefault(typ, []).append(kc)

        use_groups = len(groups) >= 2 and len(kcs) >= 4
        children: list[dict[str, Any]] = []
        if use_groups:
            for typ, group_kcs in groups.items():
                group_node: dict[str, Any] = {
                    "id": _next_id(counter),
                    "label": _TYPE_GROUP_LABEL.get(typ, typ),
                    "summary": f"{len(group_kcs)} 个知识组件",
                    "children": [],
                }
                for kc in group_kcs:
                    group_node["children"].append(
                        {
                            "id": _next_id(counter),
                            "label": kc.get("label", kc.get("id")),
                            "summary": _kc_summary(kc, label_by_id),
                            "kc_id": kc.get("id"),
                            "deps": list(kc.get("deps") or []),
                            "source_refs": list(kc.get("source_refs") or []),
                            "is_hub": bool(kc.get("is_hub", False)),
                            "children": [],
                        }
                    )
                children.append(group_node)
        else:
            for kc in kcs:
                children.append(
                    {
                        "id": _next_id(counter),
                        "label": kc.get("label", kc.get("id")),
                        "summary": _kc_summary(kc, label_by_id),
                        "kc_id": kc.get("id"),
                        "deps": list(kc.get("deps") or []),
                        "source_refs": list(kc.get("source_refs") or []),
                        "is_hub": bool(kc.get("is_hub", False)),
                        "children": [],
                    }
                )

        nodes.append(
            {
                "id": _next_id(counter),
                "label": ch.get("label", ch.get("id", "章节")),
                "summary": ch.get("summary", ""),
                "children": children,
            }
        )

    tree = {"title": skeleton.get("title", "课程复习"), "nodes": nodes}
    validate_tree_json(tree)
    return tree


# ---------------------------------------------------------------------------
# 客观题服务端自动判分（复用自 templates/test_js_template.js）
# ---------------------------------------------------------------------------


def tf_answer_index(ans: Any) -> int:
    if isinstance(ans, bool):
        return 0 if ans else 1
    if isinstance(ans, (int, float)):
        return 0 if ans else 1
    s = str(ans).strip().lower()
    if s in {"t", "true", "正确", "对", "是", "yes", "y", "√", "✓"}:
        return 0
    if s in {"f", "false", "错误", "错", "否", "no", "n", "×", "x"}:
        return 1
    return 0 if ans else 1


def choice_answer_index(ans: Any, options: list[str] | None = None) -> int:
    if isinstance(ans, int) and not isinstance(ans, bool):
        return ans
    s = str(ans).strip()
    if re.fullmatch(r"[A-Za-z]", s):
        return ord(s.upper()) - 65
    if re.fullmatch(r"\d+", s):
        return int(s)
    if options:
        for idx, opt in enumerate(options):
            if str(opt).strip() == s:
                return idx
    raise ValueError(f"无法解析选择题答案：{ans!r}")


def multi_answer_set(ans: Any, options: list[str] | None = None) -> set[int]:
    arr = ans if isinstance(ans, list) else [ans]
    return {choice_answer_index(item, options) for item in arr}


def norm_text(s: Any) -> str:
    text = str(s or "").strip().lower()
    text = re.sub(r"[\s\u3000]+", "", text)
    text = re.sub(r"[.,;:!?。，、；：！？“”\"'（）()【】\[\]<>《》$]", "", text)
    out_chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            out_chars.append(chr(code - 0xFEE0))
        else:
            out_chars.append(ch)
    return "".join(out_chars)


def fill_blank_count(question: str) -> int:
    matches = re.findall(r"(_{2,}|＿+)", str(question or ""))
    return len(matches)


def fill_blank_answers(ans: Any, n_blanks: int) -> list[list[str]]:
    if n_blanks < 1:
        n_blanks = 1
    if not isinstance(ans, list):
        out = [[str(ans)]]
    elif ans and any(isinstance(grp, list) for grp in ans):
        out = [
            [str(x) for x in grp] if isinstance(grp, list) else [str(grp)]
            for grp in ans
        ]
    elif n_blanks == 1:
        out = [[str(x) for x in ans]]
    elif len(ans) == n_blanks:
        out = [[str(x)] for x in ans]
    else:
        out = [[str(x) for x in ans]]
    while len(out) < n_blanks:
        out.append([""])
    return out[:n_blanks]


def _round_score(val: float) -> float:
    return math.floor(val * 100 + 0.5) / 100


EXAMPASS_PHYSICS_SAMPLE_SHA256 = (
    "2ed1126963ac6d8ff44dbd7f0a119eca22e7b38119d39d90c77d82394f4a62a7"
)

_MATH_EXPR_RE = re.compile(r"[\\/^{}_=πΔε√∫∑±×·]")


def _has_math_expression(text: str) -> bool:
    return bool(_MATH_EXPR_RE.search(str(text or "")))


def grade_objective_question(
    *,
    q_type: str,
    stem: str,
    options: list[str] | None,
    correct_answer: Any,
    user_answer: Any,
    max_points: float,
) -> tuple[str, bool | None, float | None, str]:
    """服务端客观题判分，返回 (grading_status, is_correct, score, feedback)。"""

    if q_type == "choice":
        expected = choice_answer_index(correct_answer, options)
        actual = choice_answer_index(user_answer, options) if user_answer is not None else -1
        ok = actual == expected
        return (
            "auto_graded",
            ok,
            (float(max_points) if ok else 0.0),
            ("回答正确。" if ok else "选择有误，请查看解析。"),
        )

    if q_type == "tf":
        expected = tf_answer_index(correct_answer)
        actual = tf_answer_index(user_answer) if user_answer is not None else -1
        ok = actual == expected
        return (
            "auto_graded",
            ok,
            (float(max_points) if ok else 0.0),
            ("判断正确。" if ok else "判断有误，请查看解析。"),
        )

    if q_type == "multi":
        expected_set = multi_answer_set(correct_answer, options)
        actual_set = multi_answer_set(user_answer or [], options)
        if actual_set == expected_set:
            return "auto_graded", True, float(max_points), "多选全部正确。"
        if actual_set and actual_set.issubset(expected_set):
            partial = _round_score(max_points * len(actual_set) / max(1, len(expected_set)))
            return "auto_graded", False, partial, "漏选部分正确选项。"
        return "auto_graded", False, 0.0, "存在错选或未作答。"

    if q_type == "fill":
        n = max(1, fill_blank_count(stem))
        blanks = fill_blank_answers(correct_answer, n)
        user_vals = user_answer if isinstance(user_answer, list) else [user_answer]
        hit = 0
        ambiguous_math = False
        for idx, accepted in enumerate(blanks):
            raw_u = str(user_vals[idx] if idx < len(user_vals) else "")
            u = norm_text(raw_u)
            if u and any(a != "" and norm_text(a) == u for a in accepted):
                hit += 1
            elif u and (
                _has_math_expression(raw_u)
                or any(_has_math_expression(a) for a in accepted)
            ):
                ambiguous_math = True

        ok = hit == n
        if not ok and ambiguous_math:
            return (
                "pending_review",
                None,
                None,
                "包含数学表达式，写法可能与标准答案等价但形式不同，已标为待核对，请对照解析或前往对话确认。",
            )
        score = _round_score(max_points * hit / n)
        msg = "填空全部正确。" if ok else (f"答对 {hit}/{n} 空。" if hit > 0 else "填空有误，请核对规范写法或解析。")
        return "auto_graded", ok, score, msg

    raise ValueError(f"非客观题类型不能自动判分：{q_type}")


def parse_source_pages(source_refs: list[str] | None, max_page: int) -> list[int]:
    pages: set[int] = set()
    for ref in source_refs or []:
        s = str(ref)
        if "/" in s:
            s = s.split("/", 1)[1]
        for m in re.finditer(r"(\d+)\s*[-~–]\s*(\d+)", s):
            a, b = int(m.group(1)), int(m.group(2))
            if 1 <= a <= b <= max_page and b - a < 200:
                pages.update(range(a, b + 1))
        no_range = re.sub(r"\d+\s*[-~–]\s*\d+", " ", s)
        for m in re.finditer(r"\d+", no_range):
            p = int(m.group(0))
            if 1 <= p <= max_page:
                pages.add(p)
    return sorted(pages)


def load_sample_exampass_bundle(sample_dir: Path, *, max_page: int) -> dict[str, Any]:
    """只读读取本地 ExamPass 样例中间产物，供检查点 2 导入验证展示。"""

    skeleton_path = sample_dir / "knowledge_skeleton.json"
    notes_path = sample_dir / "notes" / "ch1.html"
    questions_path = sample_dir / "questions" / "ch1.json"

    if not skeleton_path.is_file() or not notes_path.is_file() or not questions_path.is_file():
        raise FileNotFoundError("样例目录缺少 knowledge_skeleton.json / notes/ch1.html / questions/ch1.json。")

    skeleton = json.loads(skeleton_path.read_text(encoding="utf-8"))
    raw_notes_html = notes_path.read_text(encoding="utf-8")
    # 清洗无可靠考纲依据的确定性“必考/高频”标签
    raw_notes_html = raw_notes_html.replace(
        '<span class="tag tag-must">必考</span>',
        '<span class="tag tag-key">核心</span>',
    ).replace(
        '<span class="tag tag-freq">高频</span>',
        '<span class="tag tag-info">重点</span>',
    ).replace(
        r"\frac{Q^2}{4\pi\varepsilon_0}\ln\frac{R_2}{R_1}",
        r"\frac{Q^2}{4\pi\varepsilon_0 l}\ln\frac{R_2}{R_1}",
    )
    notes_html = sanitize_notes_html(raw_notes_html)
    questions_payload = json.loads(questions_path.read_text(encoding="utf-8"))
    graph_tree = skeleton_to_graph_tree(skeleton)

    kc_pages: dict[str, list[int]] = {}
    for ch in skeleton.get("chapters", []) or []:
        for kc in ch.get("kcs", []) or []:
            kc_pages[str(kc.get("id", ""))] = parse_source_pages(kc.get("source_refs"), max_page)

    normalized_questions: list[dict[str, Any]] = []
    for idx, q in enumerate(questions_payload.get("questions", []) or []):
        kc_id = str(q.get("kc_id") or "")
        normalized_questions.append(
            {
                "sort_order": idx + 1,
                "kc_id": kc_id,
                "q_type": str(q.get("type") or "choice"),
                "stem": str(q.get("question") or ""),
                "options": q.get("options"),
                "answer": q.get("answer"),
                "explanation": str(q.get("explanation") or ""),
                "pitfall": str(q.get("pitfall") or ""),
                "cognitive": str(q.get("cognitive") or ""),
                "difficulty": str(q.get("difficulty") or ""),
                "points": float(q.get("points") or 5),
                "source_pages": kc_pages.get(kc_id, []),
            }
        )

    return {
        "title": str(skeleton.get("title") or "导入样例"),
        "skeleton": skeleton,
        "notes_html": notes_html,
        "graph_tree": graph_tree,
        "questions": normalized_questions,
    }
