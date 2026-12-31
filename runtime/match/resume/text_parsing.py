"""简历日期区间、中文数字、章节标题与公司/职位拆分等纯词法工具。"""

from __future__ import annotations

import datetime as _dt
import re
from typing import Any, Iterator, Optional

_CJK_RANGE = "\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CJK_CHAR_RE = re.compile(f"[{_CJK_RANGE}]")
_LEAD_MARK_RE = re.compile(r"^[\s#>*•·●○■□▪◆◇\-—–_=+~]+")
_LEAD_NUMBER_RE = re.compile(
    r"^(?:[（(]?[一二三四五六七八九十]+[)）]?[、.．]|[（(]?\d{1,2}[)）]?[、.．]|[（(]\d{1,2}[)）]|[①②③④⑤⑥⑦⑧⑨⑩])"
)

# 日期区间：2021.07-2024.08 / 2021/07~/2024/08 / 2021年7月-2024年8月 / 2021-07 至今
_RANGE_RE = re.compile(
    r"(?P<sy>(?:19|20)\d{2})"
    r"(?:(?P<sd>[./\-·]|[^\S\r\n]*年)\s*(?P<sm>1[0-2]|0?[1-9])(?!\d)\s*月?)?"
    r"\s*(?:-|—|–|－|~|～|至|到|直到)\s*[/]?\s*"
    r"(?:(?P<ey>(?:19|20)\d{2})"
    r"(?:(?P<ed>[./\-·]|[^\S\r\n]*年)\s*(?P<em>1[0-2]|0?[1-9])(?!\d)\s*月?)?"
    r"|(?P<present>至今|现在|目前|今|present|now)"
    r"(?:\s*[\(（]\s*(?:预计|拟|将于)?\s*(?P<py>(?:19|20)\d{2})(?:(?P<pd>[./\-·]|[^\S\r\n]*年)\s*(?P<pm>1[0-2]|0?[1-9])(?!\d)\s*月?)?\s*(?:毕业|止|截止)?\s*[\)）])?)",
    re.IGNORECASE,
)


def _norm_key(text: str) -> str:
    """键名归一：去空白、转小写、去尾部冒号。"""
    return re.sub(r"\s+", "", text or "").lower().strip(":：")


_ZH_SECTION_ALIASES: dict[str, str] = {
    "个人信息": "basic",
    "基本信息": "basic",
    "个人资料": "basic",
    "个人基本信息": "basic",
    "基本资料": "basic",
    "个人档案": "basic",
    "联系方式": "basic",
    "联系信息": "basic",
    "最近工作": "other",
    "求职意向": "job_intent",
    "求职信息": "job_intent",
    "求职期望": "job_intent",
    "应聘意向": "job_intent",
    "求职目标": "job_intent",
    "求职岗位": "job_intent",
    "职业意向": "job_intent",
    "期望工作": "job_intent",
    "教育背景": "education",
    "教育经历": "education",
    "教育情况": "education",
    "学历背景": "education",
    "学历信息": "education",
    "学习经历": "education",
    "教育": "education",
    "教育与工作经历": "education",
    "教育及工作经历": "education",
    "教育和工作经历": "education",
    "教育与工作背景": "education",
    "教育背景及工作经历": "education",
    "学习与工作经历": "education",
    "工作经历": "work",
    "工作经验": "work",
    "职业经历": "work",
    "工作履历": "work",
    "工作背景": "work",
    "从业经历": "work",
    "工作经历与业绩": "work",
    "实习经历": "internship",
    "实习经验": "internship",
    "实践经历": "internship",
    "项目经验": "projects",
    "项目经历": "projects",
    "项目介绍": "projects",
    "项目实践": "projects",
    "科研经历": "projects",
    "科研项目": "projects",
    "专业技能": "skills",
    "技能特长": "skills",
    "技能技巧": "skills",
    "专业技能特长": "skills",
    "计算机技能": "skills",
    "专业能力": "skills",
    "能力特长": "skills",
    "个人技能": "skills",
    "职业技能": "skills",
    "技能": "skills",
    "证书": "certs",
    "资格证书": "certs",
    "职业资格证书": "certs",
    "荣誉证书": "certs",
    "所获证书": "certs",
    "资质证书": "certs",
    "证书荣誉": "certs",
    "获奖情况": "certs",
    "获奖经历": "certs",
    "荣誉奖项": "certs",
    "技能证书": "certs",
    "专业证书": "certs",
    "执业资格": "certs",
    "自我评价": "self_eval",
    "个人评价": "self_eval",
    "自我介绍": "self_eval",
    "个人优势": "self_eval",
    "个人总结": "self_eval",
    "自我描述": "self_eval",
    "个人简介": "self_eval",
    "自我鉴定": "self_eval",
    "主修课程": "other",
    "核心课程": "other",
    "语言能力": "other",
    "兴趣爱好": "other",
    "个人爱好": "other",
    "培训经历": "other",
    "校园经历": "other",
    "社团经历": "other",
    "校园实践": "other",
    "志愿者经历": "other",
    "志愿服务": "other",
    "社会实践": "other",
    "奖励情况": "other",
    "家庭成员": "other",
}

_EN_SECTION_ALIASES: dict[str, str] = {
    "personal information": "basic",
    "personal info": "basic",
    "basic information": "basic",
    "contact": "basic",
    "contact information": "basic",
    "contact details": "basic",
    "objective": "job_intent",
    "career objective": "job_intent",
    "job intention": "job_intent",
    "job objective": "job_intent",
    "employment objective": "job_intent",
    "education": "education",
    "education background": "education",
    "educational background": "education",
    "academic background": "education",
    "work experience": "work",
    "working experience": "work",
    "employment history": "work",
    "professional experience": "work",
    "work history": "work",
    "experience": "work",
    "internship": "internship",
    "internship experience": "internship",
    "internships": "internship",
    "practicum": "internship",
    "projects": "projects",
    "project experience": "projects",
    "project experiences": "projects",
    "research experience": "projects",
    "skills": "skills",
    "professional skills": "skills",
    "technical skills": "skills",
    "core competencies": "skills",
    "skill": "skills",
    "certificates": "certs",
    "certifications": "certs",
    "certificate": "certs",
    "licenses": "certs",
    "honors": "certs",
    "awards": "certs",
    "qualifications": "certs",
    "self-evaluation": "self_eval",
    "self evaluation": "self_eval",
    "self-assessment": "self_eval",
    "self assessment": "self_eval",
    "summary": "self_eval",
    "profile": "self_eval",
    "about me": "self_eval",
    "personal summary": "self_eval",
    "coursework": "other",
    "courses": "other",
    "interests": "other",
    "hobbies": "other",
    "languages": "other",
    "training": "other",
    "activities": "other",
}

_ZH_SECTION_INDEX: dict[str, str] = {_norm_key(k): v for k, v in _ZH_SECTION_ALIASES.items()}
_ZH_SECTION_KEYS_BY_LEN: tuple[str, ...] = tuple(sorted(_ZH_SECTION_INDEX, key=len, reverse=True))
_EN_SECTION_INDEX: dict[str, str] = {re.sub(r"\s+", " ", k.lower()): v for k, v in _EN_SECTION_ALIASES.items()}

_COMPANY_KWS_CJK: tuple[str, ...] = tuple(
    sorted(
        (
            "有限公司", "股份公司", "分公司", "公司", "集团", "事务所", "医院", "检验所",
            "检验中心", "实验室", "门诊部", "卫生院", "保健院", "疾控中心", "研究院",
            "研究所", "银行", "学校", "学院", "大学", "诊所", "药房", "血站", "防疫站",
            "科技", "生物", "医疗", "中心",
        ),
        key=len,
        reverse=True,
    )
)
_EN_COMPANY_RE = re.compile(
    r"\b(co\.?|ltd\.?|company|group|hospital|laboratory|lab|center|centre|institute|academy|university|college|bank|clinic|diagnostics|biotech)\b",
    re.IGNORECASE,
)
_EN_COMPANY_SUFFIX_RE = re.compile(
    r"(?:co|ltd|inc|corp|llc|company|group|hospital|laboratory|lab|center|centre|institute|university|college|bank|clinic|academy)\.?$",
    re.IGNORECASE,
)

_POSITION_KWS_CJK: tuple[str, ...] = (
    "工程师", "技术员", "检验师", "检验士", "技师", "主管", "经理", "专员", "助理",
    "实习生", "实习", "见习", "护士", "会计", "出纳", "销售", "代表", "顾问", "医生",
    "医师", "主任", "组长", "班长", "文员", "客服", "运营", "采购", "检验", "分析",
    "开发", "设计", "教师", "老师", "操作员", "质检员", "技术",
)
_EN_POSITION_RE = re.compile(
    r"\b(engineer|technician|technologist|manager|specialist|assistant|supervisor|intern|nurse|accountant|sales|doctor|physician|director|analyst|developer|designer|consultant|operator|officer|clerk|coordinator|leader)\b",
    re.IGNORECASE,
)
_EN_POSITION_MODIFIERS = frozenset(
    {
        "senior", "junior", "sr", "jr", "lead", "staff", "principal", "chief", "head",
        "assistant", "deputy", "vice", "software", "backend", "frontend", "front", "full",
        "stack", "data", "machine", "learning", "ai", "python", "java", "golang", "go",
        "sql", "test", "testing", "automation", "qa", "devops", "cloud", "security",
        "network", "product", "project", "marketing", "operations", "customer", "sales",
        "medical", "laboratory", "clinical", "lab", "quality", "service", "support",
    }
)

_CN_NUM = {"零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}
_PUA_RE = re.compile(r"[\ue000-\uf8ff]")


def _clean_line(line: str) -> str:
    """单行清洗：去 Word 私有区符号 / Markdown 前缀 / 项目符号 / 多余空白。"""
    t = (line or "").replace("\t", " ").strip()
    if not t:
        return ""
    t = _PUA_RE.sub("", t)
    t = _LEAD_MARK_RE.sub("", t)
    t = t.replace("**", "").replace("__", "")
    t = re.sub(r"\s+", " ", t).strip()
    return t


def _clean_inline(text: str) -> str:
    t = (text or "").strip()
    t = re.sub(r"\s+", " ", t)
    return t.strip(" \t:：|｜,，、;；")


def _cn_to_int(token: str) -> Optional[int]:
    token = (token or "").strip()
    if not token:
        return None
    if token.isdigit():
        return int(token)
    if token in _CN_NUM:
        return _CN_NUM[token]
    if token.startswith("十"):
        rest = _CN_NUM.get(token[1:], 0) if len(token) > 1 else 0
        return 10 + rest
    if token.endswith("十"):
        head = _CN_NUM.get(token[0], 0)
        return head * 10
    if len(token) == 2 and token[0] in _CN_NUM and token[1] in _CN_NUM:
        return _CN_NUM[token[0]] * 10 + _CN_NUM[token[1]]
    return None


def _today() -> _dt.date:
    return _dt.date.today()


def _month_index(date_str: str) -> int:
    return int(date_str[:4]) * 12 + int(date_str[5:7])


def _range_info(match: re.Match[str]) -> dict[str, Any]:
    today = _today()
    sy = int(match.group("sy"))
    sm = match.group("sm")
    if match.group("present"):
        py = match.group("py")
        if py:
            ey = int(py)
            em = match.group("pm") or "12"
            present = False
            end_missing = match.group("pm") is None
        else:
            ey, em = today.year, today.month
            present = True
            end_missing = False
    else:
        ey = int(match.group("ey"))
        em = match.group("em") or "12"
        present = False
        end_missing = match.group("em") is None
    start = f"{sy:04d}-{int(sm or 1):02d}"
    end = f"{ey:04d}-{int(em):02d}"
    return {
        "start": start,
        "end": end,
        "present": present,
        "start_missing": sm is None,
        "end_missing": end_missing,
    }


def parse_chinese_integer(text: str) -> int | None:
    """Parse a Chinese integer using the field extraction rules."""
    return _cn_to_int(text)


def find_date_ranges(text: str) -> Iterator[re.Match[str]]:
    """Yield date ranges in textual order, including their offsets."""
    return _RANGE_RE.finditer(text)


def is_date_range(text: str) -> bool:
    """Check whether the entire text is a date range."""
    return _RANGE_RE.fullmatch(text) is not None


def parse_month_interval_info(
    text: str, *, allow_year_lower_bound: bool = False
) -> tuple[int, int, bool] | None:
    """Return ``(start, end, is_open_present)`` half-open month interval."""
    match = _RANGE_RE.fullmatch(text)
    if match is None:
        return None
    info = _range_info(match)
    if info["start_missing"] or info["end_missing"]:
        if not allow_year_lower_bound:
            return None
        sy = int(info["start"][:4])
        ey = int(info["end"][:4])
        start = _month_index(f"{sy:04d}-12") if info["start_missing"] else _month_index(info["start"])
        end = (_month_index(f"{ey:04d}-01") if info["end_missing"] else _month_index(info["end"])) + 1
        return (start, end, bool(info["present"])) if start < end else None
    start = _month_index(info["start"])
    end = _month_index(info["end"]) + 1
    return (start, end, bool(info["present"])) if start < end else None


def parse_month_interval(text: str, *, allow_year_lower_bound: bool = False) -> tuple[int, int] | None:
    """Return a half-open month interval [start, end) for a date range.

    When ``allow_year_lower_bound`` is True, ranges missing month precision
    use a strict mathematical lower bound (e.g., ``2021-2024`` -> ``2021.12``
    to ``2024.01``, at least 26 months) without overestimating duration.
    """
    parsed = parse_month_interval_info(text, allow_year_lower_bound=allow_year_lower_bound)
    return None if parsed is None else (parsed[0], parsed[1])


def _match_section_header(line: str) -> Optional[str]:
    t = _clean_line(line)
    if not t:
        return None
    t = _LEAD_NUMBER_RE.sub("", t).strip()
    t = t.rstrip(":：").strip()
    if not t:
        return None
    compact = re.sub(r"\s+", "", t).lower()
    if len(t) <= 15 and compact in _ZH_SECTION_INDEX:
        return _ZH_SECTION_INDEX[compact]
    en_key = re.sub(r"\s+", " ", t.lower()).strip()
    if len(t) <= 42 and en_key in _EN_SECTION_INDEX:
        return _EN_SECTION_INDEX[en_key]
    if len(t) <= 48:
        for name in _ZH_SECTION_KEYS_BY_LEN:
            if compact.startswith(name):
                rest = compact[len(name):]
                if rest and not re.search(r"[\u4e00-\u9fff]", rest):
                    return _ZH_SECTION_INDEX[name]
                break
    return None


def _has_company_kw(text: str) -> bool:
    if not text:
        return False
    if _EN_COMPANY_RE.search(text):
        return True
    return any(kw in text for kw in _COMPANY_KWS_CJK)


def _has_position_kw(text: str) -> bool:
    if not text:
        return False
    if _EN_POSITION_RE.search(text):
        return True
    return any(kw in text for kw in _POSITION_KWS_CJK)


def _clean_company_token(token: str) -> str:
    t = _clean_inline(token)
    t = re.sub(r"(?<=[\u4e00-\u9fff])[0-9]+$", "", t)
    t = re.sub(r"\((?:[^()]*)\)$", "", t) if re.fullmatch(r".*\([^()]*\)", t) and len(t) > 12 else t
    return _clean_inline(t)


_DEPT_TOKEN_RE = re.compile(r"(部|科|组|中心|团队|实验室|办公室)$")
_POSITION_TAIL_RE = re.compile(
    r"(经理|主管|总监|专员|工程师|科学家|研究员|主任|助理|顾问|负责人|组长|分析师"
    r"|架构师|设计师|医师|技师|护士|代表|实习生|总裁|总经理)$"
)


def _split_cjk_token(token: str) -> tuple[str, str]:
    t = _clean_inline(token)
    if not t:
        return "", ""
    best: Optional[tuple[int, int]] = None
    for keyword in _COMPANY_KWS_CJK:
        start = 0
        while True:
            idx = t.find(keyword, start)
            if idx < 0:
                break
            end = idx + len(keyword)
            if best is None or idx > best[0] or (idx == best[0] and end > best[1]):
                best = (idx, end)
            start = idx + 1
    if best:
        end = best[1]
        rest = t[end:]
        rest_clean = _clean_inline(rest)
        if not rest_clean:
            return _clean_company_token(t), ""
        if re.fullmatch(r"[\(（].*[\)）]", rest_clean):
            return _clean_company_token(t + ""), ""
        if _has_position_kw(rest_clean) and not _has_company_kw(rest_clean):
            return _clean_company_token(t[:end]), _clean_company_token(rest_clean)
        if len(rest_clean) <= 4 and not _has_position_kw(rest_clean):
            return _clean_company_token(t), ""
        return _clean_company_token(t), ""
    if _has_position_kw(t):
        return "", _clean_company_token(t)
    return "", ""


def _split_header_piece(piece: str) -> tuple[str, str]:
    piece = _clean_inline(piece)
    if not piece:
        return "", ""
    has_latin = bool(re.search(r"[A-Za-z]", piece))
    if has_latin and not _CJK_CHAR_RE.search(piece):
        if _EN_COMPANY_SUFFIX_RE.search(piece):
            return _clean_inline(piece), ""
        words = piece.split()
        pos_idx = next(
            (idx for idx, word in enumerate(words) if _EN_POSITION_RE.search(word)), -1
        )
        if pos_idx > 0:
            start = pos_idx
            while start > 0 and words[start - 1].strip(" ,.").lower() in _EN_POSITION_MODIFIERS:
                start -= 1
            if start > 0:
                company = " ".join(words[:start]).strip(" ,.")
                position = " ".join(words[start:]).strip(" ,.")
                return _clean_inline(company), _clean_inline(position)
        if _EN_POSITION_RE.search(piece):
            return "", _clean_inline(piece)
        if _EN_COMPANY_RE.search(piece):
            return _clean_inline(piece), ""
        return _clean_inline(piece), ""
    tokens = [tok for tok in re.split(r"\s+", piece) if tok]
    if len(tokens) <= 1:
        return _split_cjk_token(tokens[0] if tokens else piece)
    company = ""
    position = ""
    leftovers: list[str] = []
    for tok in tokens:
        c, p = _split_cjk_token(tok)
        if c and not company:
            company = c
        elif p and not position:
            position = p
        elif not c and not p:
            leftovers.append(tok)
    for tok in leftovers:
        if not company:
            company = _clean_company_token(tok)
        elif not position:
            position = _clean_company_token(tok)
    return company, position


def _split_paren_piece(match: re.Match[str]) -> str:
    """把标题行里的括号内容当分隔符：「科技（生信主管，2023-2024）」→「科技|生信主管，2023-2024|」。"""
    inner = match.group(1)
    if re.search(r"(公司|有限|集团|大学|医院|科技|技术|生物|股份|研究|中心)", inner):
        return match.group(0)
    return "|" + inner + "|"


def _split_company_position(text: str) -> tuple[str, str]:
    """从「公司 / 职位」混杂的标题行里拆出 (company, position)。"""
    text = _clean_inline(text)
    if not text:
        return "", ""
    text = re.sub(r"[【】\[\]〔〕]", " ", text)
    text = re.sub(r"[（(]([^（）()]{0,20})[)）]", _split_paren_piece, text)
    pieces = [p for p in (_clean_inline(x) for x in re.split(r"[|｜]", text)) if p]
    company = ""
    position = ""
    for piece in pieces:
        c, p = _split_header_piece(piece)
        if c and not company:
            company = c
        if p and not position:
            position = p
    if len(pieces) >= 2:
        core = [p for p in pieces if not _DEPT_TOKEN_RE.search(p)]
        if len(core) >= 2 and _POSITION_TAIL_RE.search(core[-1]):
            first, last = core[0], core[-1]
            if first != last and "（" not in last and "(" not in last and len(last) <= 16:
                if not company or company == last:
                    company = _clean_company_token(first)
                position = _clean_company_token(last)
    if len(pieces) >= 2 and not company:
        for piece in pieces:
            if position and piece == position:
                continue
            if _DEPT_TOKEN_RE.search(piece) or _has_position_kw(piece):
                continue
            company = _clean_company_token(piece)
            break
    if len(pieces) >= 2 and not position:
        for piece in reversed(pieces):
            if piece == company or _DEPT_TOKEN_RE.search(piece):
                continue
            if _has_position_kw(piece):
                position = _clean_company_token(piece)
                break
    if position:
        position = position.strip("（）()…、,，;；:：")
    return company, position


__all__ = [
    "find_date_ranges",
    "is_date_range",
    "parse_chinese_integer",
    "parse_month_interval",
    "parse_month_interval_info",
]
