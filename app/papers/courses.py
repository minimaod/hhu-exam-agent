"""课程名称与别名的集中映射。

页面输入、接口参数和目录记录都通过这里比较，避免别名规则散落在各处。
当前目录把课程合并为 13 门：高等数学、概率论与数理统计、几何与线性代数、
复变函数与积分变换、离散数学、大学物理、C语言程序设计、Python语言程序设计、
中国近现代史纲要、大学英语、思想道德与法治、马克思主义基本原理、转专业；
A/B、上/下、卷别等只保留在标题里。转专业不是科目，但作为一类考试单独成课，
方便学生按“转专业”检索。

注意：转专业是课程类别，不是考试类型；其试卷的 exam_type 记为 other（其他），
与期中、期末并列，不单独占用一种课程层之外的类型。
"""

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from app.papers.models import ExamType

CANONICAL_COURSE = "高等数学"
COURSE_FAMILY = "高等数学"

_WHITESPACE = re.compile(r"\s+")
_ROMAN_TRANSLATION = str.maketrans(
    {
        "Ⅰ": "I",
        "Ⅱ": "II",
        "Ⅲ": "III",
        "Ⅳ": "IV",
        "ⅰ": "I",
        "ⅱ": "II",
        "ⅲ": "III",
        "ⅳ": "IV",
    }
)


def _normalize_chars(raw: str) -> str:
    """将全角 ASCII 字母、数字、常见括号标点转半角，并统一罗马数字。"""

    chars: list[str] = []
    for ch in raw:
        code = ord(ch)
        if 0xFF01 <= code <= 0xFF5E:
            chars.append(chr(code - 0xFEE0))
        elif ch == "\u3000":
            continue
        else:
            chars.append(ch)
    return "".join(chars).translate(_ROMAN_TRANSLATION)


def _key(raw: str) -> str:
    """把用户写法规范成可比较的键：全半角与罗马数字归一、去空白、ASCII 大写。"""

    return _WHITESPACE.sub("", _normalize_chars(raw)).upper()


# 原始别名定义；模块加载时经 _key 统一规范化，避免全半角或罗马数字键失配。
_RAW_ALIASES: dict[str, str] = {
    # 高等数学：A/B/C/D/E、Ⅰ/Ⅱ、1/2、上/下、微积分等归入高等数学大类（卷别保留在标题）。
    "高数": COURSE_FAMILY,
    "高等数学": COURSE_FAMILY,
    "高数A": COURSE_FAMILY,
    "高数B": COURSE_FAMILY,
    "高数C": COURSE_FAMILY,
    "高数D": COURSE_FAMILY,
    "高数E": COURSE_FAMILY,
    "高等数学A": COURSE_FAMILY,
    "高等数学B": COURSE_FAMILY,
    "高等数学C": COURSE_FAMILY,
    "高等数学D": COURSE_FAMILY,
    "高等数学E": COURSE_FAMILY,
    "高数I": COURSE_FAMILY,
    "高数II": COURSE_FAMILY,
    "高数1": COURSE_FAMILY,
    "高数2": COURSE_FAMILY,
    "高等数学I": COURSE_FAMILY,
    "高等数学II": COURSE_FAMILY,
    "高等数学1": COURSE_FAMILY,
    "高等数学2": COURSE_FAMILY,
    "高等数学BI": COURSE_FAMILY,
    "高等数学B1": COURSE_FAMILY,
    "高等数学B上": COURSE_FAMILY,
    "高等数学B(上)": COURSE_FAMILY,
    "高等数学B下": COURSE_FAMILY,
    "高等数学B(下)": COURSE_FAMILY,
    "高等数学BII": COURSE_FAMILY,
    "高等数学B2": COURSE_FAMILY,
    "高等数学AI": COURSE_FAMILY,
    "高等数学A1": COURSE_FAMILY,
    "高等数学A上": COURSE_FAMILY,
    "高等数学A(上)": COURSE_FAMILY,
    "高等数学AII": COURSE_FAMILY,
    "高等数学A2": COURSE_FAMILY,
    "高等数学A下": COURSE_FAMILY,
    "高等数学A(下)": COURSE_FAMILY,
    "高等数学CI": COURSE_FAMILY,
    "高等数学CII": COURSE_FAMILY,
    "高等数学C1": COURSE_FAMILY,
    "高等数学C2": COURSE_FAMILY,
    "高等数学DI": COURSE_FAMILY,
    "高等数学DII": COURSE_FAMILY,
    "高等数学D1": COURSE_FAMILY,
    "高等数学D2": COURSE_FAMILY,
    "高等数学EI": COURSE_FAMILY,
    "高等数学EII": COURSE_FAMILY,
    "高等数学E1": COURSE_FAMILY,
    "高等数学E2": COURSE_FAMILY,
    "高等数学(上)": COURSE_FAMILY,
    "高等数学上": COURSE_FAMILY,
    "高等数学上册": COURSE_FAMILY,
    "高等数学(上册)": COURSE_FAMILY,
    "高等数学(下)": COURSE_FAMILY,
    "高等数学下": COURSE_FAMILY,
    "高等数学下册": COURSE_FAMILY,
    "高等数学(下册)": COURSE_FAMILY,
    "高数BI": COURSE_FAMILY,
    "高数B1": COURSE_FAMILY,
    "高数B上": COURSE_FAMILY,
    "高数B(上)": COURSE_FAMILY,
    "高数B下": COURSE_FAMILY,
    "高数B(下)": COURSE_FAMILY,
    "高数BII": COURSE_FAMILY,
    "高数B2": COURSE_FAMILY,
    "高数AI": COURSE_FAMILY,
    "高数A1": COURSE_FAMILY,
    "高数A上": COURSE_FAMILY,
    "高数A(上)": COURSE_FAMILY,
    "高数AII": COURSE_FAMILY,
    "高数A2": COURSE_FAMILY,
    "高数A下": COURSE_FAMILY,
    "高数A(下)": COURSE_FAMILY,
    "高数CI": COURSE_FAMILY,
    "高数CII": COURSE_FAMILY,
    "高数C1": COURSE_FAMILY,
    "高数C2": COURSE_FAMILY,
    "高数DI": COURSE_FAMILY,
    "高数DII": COURSE_FAMILY,
    "高数D1": COURSE_FAMILY,
    "高数D2": COURSE_FAMILY,
    "高数EI": COURSE_FAMILY,
    "高数EII": COURSE_FAMILY,
    "高数E1": COURSE_FAMILY,
    "高数E2": COURSE_FAMILY,
    "高数(上)": COURSE_FAMILY,
    "高数上": COURSE_FAMILY,
    "高数上册": COURSE_FAMILY,
    "高数(上册)": COURSE_FAMILY,
    "高数(下)": COURSE_FAMILY,
    "高数下": COURSE_FAMILY,
    "高数下册": COURSE_FAMILY,
    "高数(下册)": COURSE_FAMILY,
    "微积分": COURSE_FAMILY,
    "微积分上": COURSE_FAMILY,
    "微积分(上)": COURSE_FAMILY,
    "微积分上册": COURSE_FAMILY,
    "微积分下": COURSE_FAMILY,
    "微积分(下)": COURSE_FAMILY,
    "微积分下册": COURSE_FAMILY,
    "微积分I": COURSE_FAMILY,
    "微积分II": COURSE_FAMILY,
    "微积分1": COURSE_FAMILY,
    "微积分2": COURSE_FAMILY,
    # 概率论与数理统计：A/B、工科、经管只保留在标题里。
    "概率论": "概率论与数理统计",
    "概率": "概率论与数理统计",
    "概统": "概率论与数理统计",
    "概率统计": "概率论与数理统计",
    "概率统计A": "概率论与数理统计",
    "概率统计B": "概率论与数理统计",
    "概率论与数理统计": "概率论与数理统计",
    "概率论与数理统计A": "概率论与数理统计",
    "概率论与数理统计B": "概率论与数理统计",
    "概率论与数理统计(A,B)": "概率论与数理统计",
    "概率论与数理统计工科": "概率论与数理统计",
    "概率论与数理统计经管": "概率论与数理统计",
    "概率论A": "概率论与数理统计",
    "概率论B": "概率论与数理统计",
    "概率A": "概率论与数理统计",
    "概率B": "概率论与数理统计",
    "概统A": "概率论与数理统计",
    "概统B": "概率论与数理统计",
    "概率与数理统计": "概率论与数理统计",
    "概率与统计": "概率论与数理统计",
    "概率论与统计": "概率论与数理统计",
    "数理统计": "概率论与数理统计",
    "工科概率论": "概率论与数理统计",
    "经管概率论": "概率论与数理统计",
    "概率论(工科)": "概率论与数理统计",
    "概率论(经管)": "概率论与数理统计",
    # 几何与线性代数：公共基础课常见写法归并；数学学院专业课“几何与高等代数”不强行映射。
    "几何与线性代数": "几何与线性代数",
    "几何与线性代数A": "几何与线性代数",
    "几何与线性代数B": "几何与线性代数",
    "几何与代数": "几何与线性代数",
    "几何与代数A": "几何与线性代数",
    "几何与代数B": "几何与线性代数",
    "几何线代": "几何与线性代数",
    "几何代数": "几何与线性代数",
    "几何线性代数": "几何与线性代数",
    "几代": "几何与线性代数",
    "线性代数": "几何与线性代数",
    "线性代数A": "几何与线性代数",
    "线性代数B": "几何与线性代数",
    "线性代数I": "几何与线性代数",
    "线性代数II": "几何与线性代数",
    "线性代数1": "几何与线性代数",
    "线性代数2": "几何与线性代数",
    "线代": "几何与线性代数",
    "线代A": "几何与线性代数",
    "线代B": "几何与线性代数",
    "线代I": "几何与线性代数",
    "线代II": "几何与线性代数",
    "线代1": "几何与线性代数",
    "线代2": "几何与线性代数",
    "工程数学线性代数": "几何与线性代数",
    # 复变函数与积分变换：A/B、I/II 只保留在标题里。
    "复变函数与积分变换": "复变函数与积分变换",
    "复变函数": "复变函数与积分变换",
    "复变": "复变函数与积分变换",
    "积分变换": "复变函数与积分变换",
    "复变与积分变换": "复变函数与积分变换",
    "复变积分变换": "复变函数与积分变换",
    "复变函数积分变换": "复变函数与积分变换",
    "复变函数与积分变换A": "复变函数与积分变换",
    "复变函数与积分变换B": "复变函数与积分变换",
    "复变函数与积分变换I": "复变函数与积分变换",
    "复变函数与积分变换II": "复变函数与积分变换",
    "复变函数与积分变换1": "复变函数与积分变换",
    "复变函数与积分变换2": "复变函数与积分变换",
    "复变函数A": "复变函数与积分变换",
    "复变函数B": "复变函数与积分变换",
    "复变A": "复变函数与积分变换",
    "复变B": "复变函数与积分变换",
    "复变I": "复变函数与积分变换",
    "复变II": "复变函数与积分变换",
    "复变1": "复变函数与积分变换",
    "复变2": "复变函数与积分变换",
    "积分变换A": "复变函数与积分变换",
    "积分变换B": "复变函数与积分变换",
    # 离散数学：A/B/C 卷只保留在标题里。
    "离散数学": "离散数学",
    "离散": "离散数学",
    "离散数学A": "离散数学",
    "离散数学B": "离散数学",
    "离散数学C": "离散数学",
    "离散数学I": "离散数学",
    "离散数学II": "离散数学",
    "离散数学1": "离散数学",
    "离散数学2": "离散数学",
    "离散A": "离散数学",
    "离散B": "离散数学",
    "离散C": "离散数学",
    # 大学物理：A/B、I/II、1/2、上/下只保留在标题里。
    "大学物理": "大学物理",
    "大物": "大学物理",
    "物理": "大学物理",
    "普物": "大学物理",
    "普通物理": "大学物理",
    "大学物理A": "大学物理",
    "大学物理B": "大学物理",
    "大学物理I": "大学物理",
    "大学物理II": "大学物理",
    "大学物理1": "大学物理",
    "大学物理2": "大学物理",
    "大学物理上": "大学物理",
    "大学物理下": "大学物理",
    "大学物理(上)": "大学物理",
    "大学物理(下)": "大学物理",
    "大学物理上册": "大学物理",
    "大学物理下册": "大学物理",
    "大学物理AI": "大学物理",
    "大学物理AII": "大学物理",
    "大学物理A1": "大学物理",
    "大学物理A2": "大学物理",
    "大学物理A上": "大学物理",
    "大学物理A下": "大学物理",
    "大学物理BI": "大学物理",
    "大学物理BII": "大学物理",
    "大学物理B1": "大学物理",
    "大学物理B2": "大学物理",
    "大学物理B上": "大学物理",
    "大学物理B下": "大学物理",
    "大物A": "大学物理",
    "大物B": "大学物理",
    "大物I": "大学物理",
    "大物II": "大学物理",
    "大物1": "大学物理",
    "大物2": "大学物理",
    "大物上": "大学物理",
    "大物下": "大学物理",
    "大物上册": "大学物理",
    "大物下册": "大学物理",
    "大物AI": "大学物理",
    "大物AII": "大学物理",
    "大物A1": "大学物理",
    "大物A2": "大学物理",
    "大物A上": "大学物理",
    "大物A下": "大学物理",
    "大物BI": "大学物理",
    "大物BII": "大学物理",
    "大物B1": "大学物理",
    "大物B2": "大学物理",
    "大物B上": "大学物理",
    "大物B下": "大学物理",
    "物理A": "大学物理",
    "物理B": "大学物理",
    "物理I": "大学物理",
    "物理II": "大学物理",
    "物理1": "大学物理",
    "物理2": "大学物理",
    "物理上": "大学物理",
    "物理下": "大学物理",
    # C 语言程序设计：C/C语言/程序设计等写法归到同一门课程。
    "C": "C语言程序设计",
    "C语言": "C语言程序设计",
    "C语言程序设计": "C语言程序设计",
    "C语言程序设计基础": "C语言程序设计",
    "C程序设计": "C语言程序设计",
    "C语言程序": "C语言程序设计",
    "C语言编程": "C语言程序设计",
    "C编程": "C语言程序设计",
    "C程序": "C语言程序设计",
    "程序设计C": "C语言程序设计",
    "C语言基础": "C语言程序设计",
    # Python 语言程序设计：PY 仅在精确课程查询生效，不在 detect_course 中做子串匹配。
    "PY": "Python语言程序设计",
    "PYTHON": "Python语言程序设计",
    "PYTHON语言": "Python语言程序设计",
    "PYTHON程序设计": "Python语言程序设计",
    "PYTHON语言程序设计": "Python语言程序设计",
    "PYTHON程序设计基础": "Python语言程序设计",
    "PYTHON语言基础": "Python语言程序设计",
    "PYTHON编程": "Python语言程序设计",
    "PYTHON程序": "Python语言程序设计",
    "PYTHON基础": "Python语言程序设计",
    # 中国近现代史纲要：卷面有“中国近代史纲要”“中国近现代史纲要”两种写法，合并。
    "中国近现代史纲要": "中国近现代史纲要",
    "中国近代史纲要": "中国近现代史纲要",
    "中国近现代史": "中国近现代史纲要",
    "中国近代史": "中国近现代史纲要",
    "近现代史纲要": "中国近现代史纲要",
    "近代史纲要": "中国近现代史纲要",
    "近现代史": "中国近现代史纲要",
    "近代史": "中国近现代史纲要",
    "纲要": "中国近现代史纲要",
    "史纲": "中国近现代史纲要",
    "中国史纲": "中国近现代史纲要",
    "近史纲": "中国近现代史纲要",
    "中近史": "中国近现代史纲要",
    # 大学英语：大英、I/II/III/IV、1/2/3/4、大一英语等归入大类。
    "大学英语": "大学英语",
    "大学英语I": "大学英语",
    "大学英语II": "大学英语",
    "大学英语III": "大学英语",
    "大学英语IV": "大学英语",
    "大学英语1": "大学英语",
    "大学英语2": "大学英语",
    "大学英语3": "大学英语",
    "大学英语4": "大学英语",
    "大学英语上": "大学英语",
    "大学英语下": "大学英语",
    "大英": "大学英语",
    "大英I": "大学英语",
    "大英II": "大学英语",
    "大英III": "大学英语",
    "大英IV": "大学英语",
    "大英1": "大学英语",
    "大英2": "大学英语",
    "大英3": "大学英语",
    "大英4": "大学英语",
    "大英上": "大学英语",
    "大英下": "大学英语",
    "英语": "大学英语",
    "英语I": "大学英语",
    "英语II": "大学英语",
    "英语III": "大学英语",
    "英语IV": "大学英语",
    "英语1": "大学英语",
    "英语2": "大学英语",
    "英语3": "大学英语",
    "英语4": "大学英语",
    "英语上": "大学英语",
    "英语下": "大学英语",
    "大一英语": "大学英语",
    "大二英语": "大学英语",
    "大一上英语": "大学英语",
    "大一下英语": "大学英语",
    # 思想道德与法治：旧课程名“思想道德修养与法律基础”合并到现名。
    "思想道德与法治": "思想道德与法治",
    "思想道德修养与法律基础": "思想道德与法治",
    "思想道德与法律基础": "思想道德与法治",
    "思想道德修养": "思想道德与法治",
    "思想道德": "思想道德与法治",
    "道德与法治": "思想道德与法治",
    "思修": "思想道德与法治",
    "思法": "思想道德与法治",
    "思修与法治": "思想道德与法治",
    "思修与法律基础": "思想道德与法治",
    # 马克思主义基本原理：概论版、马原、马基等写法归到同一门课程。
    "马克思主义基本原理": "马克思主义基本原理",
    "马克思主义基本原理概论": "马克思主义基本原理",
    "马克思主义原理": "马克思主义基本原理",
    "马克思主义": "马克思主义基本原理",
    "马克思": "马克思主义基本原理",
    "马原": "马克思主义基本原理",
    "马原概论": "马克思主义基本原理",
    "马基": "马克思主义基本原理",
    "马基概论": "马克思主义基本原理",
    "马原理": "马克思主义基本原理",
    # 转专业：不是科目，作为一类选拔考试单独成课，方便按“转专业”检索。
    "转专业": "转专业",
    "转专业考试": "转专业",
    "转专业真题": "转专业",
    "转专业试卷": "转专业",
    "转专业往年卷": "转专业",
    "转专业历年真题": "转专业",
    "河海转专业": "转专业",
}

ALIASES: dict[str, str] = {_key(alias): course for alias, course in _RAW_ALIASES.items()}

# 仅允许精确查课程的纯 ASCII 短别名，防止在自由文本子串匹配中误伤 numpy/copy/type 等词。
_EXACT_ONLY_ALIASES: frozenset[str] = frozenset({"C", "PY"})

# 仅用于查卷入口（parse_paper_query）的白名单尾部修饰词，按长度降序剥离。
_PAPER_QUERY_SUFFIXES: tuple[tuple[str, str | None], ...] = (
    ("往年", None),
    ("历年", None),
    ("期末", "final"),
    ("期中", "midterm"),
    ("考试", None),
    ("试卷", None),
    ("真题", None),
    ("试题", None),
    ("卷子", None),
    ("复习", None),
    ("资料", None),
    ("卷", None),
)


def detect_course(text: str | None) -> str | None:
    """从自由文本中识别学生提到的课程。

    只做确定性匹配：在文本里找命中的别名，忽略单字母与纯 ASCII 精确短别名
    （如 C、PY），命中多门不同课程时返回 None，交给模型澄清。
    返回规范课程名；没提课程也返回 None。
    """

    if not text:
        return None
    haystack = _key(text)
    hits = {
        course
        for alias, course in ALIASES.items()
        if len(alias) >= 2 and alias not in _EXACT_ONLY_ALIASES and alias in haystack
    }
    return hits.pop() if len(hits) == 1 else None


def normalize_course(raw: str | None) -> str | None:
    """把课程写法转换为规范课程名（精确查表，不剥离修饰词）。

    - None 或只有空白：返回 None，表示“不按课程过滤”。
    - 命中别名：返回规范课程名；“高数/高等数学”返回课程族名。
    - 未命中：返回规范化后的原值，因此查询结果为空，不会被替换成已知课程。
    """

    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    normalized = _key(text)
    return ALIASES.get(normalized, normalized)


def parse_paper_query(
    course: str | None,
    exam_type: "ExamType | None" = None,
    *,
    infer_exam_type: bool = True,
) -> tuple[str | None, "ExamType | None"]:
    """查卷入口专用解析：精确别名优先，未命中时尝试剥离白名单尾部修饰词。

    - 仅当剥离尾部常见考试/资料修饰词后，剩余整串精确命中 ALIASES 时才采纳，
      绝不将未入库课程（如“工程制图期末试卷”）错配给已有课程。
    - 仅当 infer_exam_type=True 且调用方未显式传入 exam_type，且剥离的尾词中
      明确且唯一出现“期中”或“期末”时，才同步收敛 exam_type；
      当调用方明确要求查全部类型（如 all_exam_types=True）时，传 infer_exam_type=False
      避免课程尾词覆盖“全部类型”意图。
    """

    if course is None:
        return None, exam_type
    text = course.strip()
    if not text:
        return None, exam_type

    normalized = _key(text)
    if normalized in ALIASES:
        return ALIASES[normalized], exam_type

    remaining = normalized
    inferred_types: set[str] = set()
    while remaining:
        matched_suffix = False
        for suffix, inferred in _PAPER_QUERY_SUFFIXES:
            if remaining.endswith(suffix) and len(remaining) > len(suffix):
                remaining = remaining[: -len(suffix)]
                if inferred is not None:
                    inferred_types.add(inferred)
                matched_suffix = True
                break
        if not matched_suffix:
            break
        if remaining in ALIASES:
            resolved_type = exam_type
            if infer_exam_type and resolved_type is None and len(inferred_types) == 1:
                resolved_type = next(iter(inferred_types))  # type: ignore[assignment]
            return ALIASES[remaining], resolved_type

    return course, exam_type


def course_in_family(course: str) -> bool:
    """目录课程是否属于高等数学课程族。"""

    normalized = normalize_course(course)
    return normalized is not None and normalized.startswith(COURSE_FAMILY)


def course_matches(query: str | None, course: str) -> bool:
    """判断一条目录记录是否满足课程筛选。

    - 未给课程：全部匹配。
    - 族查询（高数/高等数学）：匹配所有高等数学记录。
    - 具体课程：按规范名精确匹配。
    """

    wanted = normalize_course(query)
    if wanted is None:
        return True
    if wanted == COURSE_FAMILY:
        return course_in_family(course)
    return normalize_course(course) == wanted
