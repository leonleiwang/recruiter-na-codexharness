"""原文行、章节标题和结构化字段的定位工具。"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .text_parsing import (
    _CJK_CHAR_RE,
    _COMPANY_KWS_CJK,
    _EN_COMPANY_SUFFIX_RE,
    _EN_POSITION_RE,
    _POSITION_KWS_CJK,
    _RANGE_RE,
    _has_company_kw,
    _has_position_kw,
    _match_section_header,
    _split_company_position,
)

_EXPERIENCE_SECTIONS = {"work", "internship", "project"}
_SECTION_NAMES = {"projects": "project", "certs": "certificates", "self_eval": "self_evaluation"}
_EXTRA_HEADINGS = {
    "主修课程": "coursework", "相关课程": "coursework", "专业课程": "coursework",
    "课程": "coursework", "coursework": "coursework", "relevant coursework": "coursework",
    "兴趣": "interests", "兴趣爱好": "interests", "个人爱好": "interests",
    "爱好": "interests", "interests": "interests", "hobbies": "interests",
    "技能与证书": "skills_and_certificates", "技能及证书": "skills_and_certificates",
    "skills and certifications": "skills_and_certificates",
    "文章发表情况": "publications", "文章发表": "publications", "发表文章": "publications",
    "论文发表": "publications", "发表论文": "publications", "代表论文": "publications",
    "publications": "publications", "selected publications": "publications",
}
_INTENT_KEYS = {
    "意向岗位", "意向职位", "期望岗位", "期望职位", "应聘岗位", "应聘职位",
    "求职方向", "期望工作地点", "期望城市", "desired position",
}
_BULLET = re.compile(r"^(?:[-*+]\s+|[•·●○■□▪◆◇]|(?:\(?\d+\)|\d+[.、:](?!\d))\s*)")
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s+")
_PROJECT_LABEL = re.compile(
    r"^(?:(?:项目名称|project name)\s*[:：]\s*(?P<name>.+)"
    r"|(?P<numbered>项目[一二三四五六七八九十\d]+)(?:(?:\s*[:：]\s*|\s+)(?P<title>.+))?)$",
    re.I,
)
_WORK_LABEL = re.compile(
    r"^(公司名称|公司|工作单位|实习单位|单位|职位|岗位|职务|company|employer|job title|position)"
    r"\s*[:：]\s*(.+)$", re.I,
)
_POSITION_KEYS = {"职位", "岗位", "职务", "job title", "position"}
_DATE_LABEL = re.compile(r"^(?:工作时间|实习时间|项目时间|起止时间|时间|dates?)\s*[:：]\s*", re.I)
_COMMA_WORK_CONTEXT = re.compile(r"^\s*[,，]\s*([^,，;；]+)[,，]\s*([^,，;；]+)")
# These prefixes also reject headings. Keep role prefixes such as 开发 and 设计 out.
_PROSE = re.compile(
    rf"^(?:{_RANGE_RE.pattern}\s*年?\s*)?"
    r"(?:负责|参与|协助|熟悉|掌握|完成|使用|进行|维护|学习|具有|具备|从事|"
    r"执行|编写|记录|熟练|驻点|曾|在|未|无|建立|搭建|优化|主导|"
    r"推动|牵头|引入|落地|制定|完善|提升)"
)
_PROSE_PUNCTUATION = re.compile(r"[。！？；，、:;!?]")
_ROLE_SUFFIXES = tuple(word for word in _POSITION_KWS_CJK if word not in ("分析", "技术", "检验", "开发", "设计"))
_LINE_BREAKS = "\r\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"


@dataclass(frozen=True)
class _Line:
    start: int
    end: int
    label: str  # Recognition form only. Output always slices the original text.
    indented: bool

    @property
    def bullet(self) -> bool:
        return bool(_BULLET.match(self.label))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _fingerprint(value: Any) -> str:
    return _sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")))


def _raw_lines(text: str) -> Iterator[_Line]:
    start = 0
    for raw in text.splitlines(keepends=True):
        content = raw.rstrip(_LINE_BREAKS)
        label = unicodedata.normalize("NFKC", content).strip()
        yield _Line(start, start + len(content), label, content.startswith((" ", "\t", "\u3000")))
        start += len(raw)


def _heading(label: str) -> str | None:
    name = _MARKDOWN_HEADING.sub("", label).lower().strip().rstrip(":").strip()
    extra = _EXTRA_HEADINGS.get(name) or _EXTRA_HEADINGS.get(name.replace(" ", ""))
    section = extra or _match_section_header(label)
    return _SECTION_NAMES.get(section, section)


def _section_runs(lines: Iterator[_Line]) -> Iterator[tuple[str, _Line | None, list[_Line]]]:
    section, heading, body = "unknown", None, []
    for line in lines:
        # Numbered section headings are also supported by the existing field extractor.
        found = _heading(line.label)
        markdown = _MARKDOWN_HEADING.match(line.label)
        if found or (markdown and (
            section not in _EXPERIENCE_SECTIONS or not _experience_context(section, line)
        )):
            if body:
                yield section, heading, body
            section, heading, body = found or "unknown", line, [] if found else [line]
            continue
        key, sep, value = _BULLET.sub("", line.label, count=1).partition(":")
        if sep and value.strip():
            key = key.strip().lower()
            inline = "job_intent" if key in _INTENT_KEYS else _heading(key)
            if inline:
                if body:
                    yield section, heading, body
                yield inline, None, [line]
                heading, body = None, []
                continue
        body.append(line)
    if body:
        yield section, heading, body


def _is_headline(label: str) -> bool:
    return bool(
        label and len(label) <= 80
        and not _PROSE.match(label) and not _PROSE_PUNCTUATION.search(label)
    )


def _is_unmarked_heading(line: _Line) -> bool:
    return not line.bullet and not line.indented and _is_headline(line.label)


def _is_role(label: str) -> bool:
    return bool(label and (
        label.endswith(_ROLE_SUFFIXES) or _EN_POSITION_RE.fullmatch(label.split()[-1])
    ))


def _experience_context(section: str, line: _Line) -> dict[str, str]:
    label = _BULLET.sub("", _MARKDOWN_HEADING.sub("", line.label), count=1)
    if section == "project":
        project = _PROJECT_LABEL.fullmatch(label)
        if project:
            return {"title": (project["name"] or project["title"] or project["numbered"]).strip()}
    elif section != "education":
        work = _WORK_LABEL.fullmatch(label)
        if work:
            key = "position" if work[1].lower() in _POSITION_KEYS else "company"
            return {key: work[2].strip()}

    # A date at the start of an enumerated responsibility is part of its text.
    if line.bullet:
        return {}
    label = _DATE_LABEL.sub("", label)
    # Test date-prefixed duties before removing the range, which can leave a leading 年.
    if _PROSE.match(label):
        return {}
    date = _RANGE_RE.search(label)
    if section != "project" and date and date.start() == 0:
        columns = _COMMA_WORK_CONTEXT.match(label[date.end():])
        if columns:
            company, position = (part.strip() for part in columns.groups())
            if _is_headline(company) and _is_headline(position) and _has_company_kw(company) and _is_role(position):
                return {"date_range": date[0].strip(), "company": company, "position": position}
    name = label
    if date:
        name = (label[:date.start()] + " " + label[date.end():]).strip(" -|()[]【】:")
    if name and not _is_headline(name):
        return {}
    context = {"date_range": date[0].strip()} if date else {}
    if section == "education":
        return context
    if section == "project":
        if date and name:
            context["title"] = name
        return context
    if _has_company_kw(name) or _has_position_kw(name):
        # Tabs, repeated spaces and pipes are common column separators. Use the
        # last role column, since the preceding one may contain a department.
        columns = [part.strip() for part in re.split(r"\s*\|\s*|\s{2,}", name) if part.strip()]
        company, position = _split_company_position(name)
        if len(columns) > 1 and _is_role(columns[-1]):
            company, position = columns[0], columns[-1]
        if company and (
            company.endswith(_COMPANY_KWS_CJK) or _EN_COMPANY_SUFFIX_RE.search(company) or _is_role(position)
        ):
            context["company"] = company
        if _is_role(position):
            context["position"] = position
    # A date plus prose with no recognized organization/role isn't an anchor.
    return context if not name or "company" in context or "position" in context else {}


_EDUCATION_FIELDS = ("level", "degree", "school", "major", "graduation_year")
_WORK_FIELDS = ("company", "position", "start_date", "end_date", "description")
_PROJECT_FIELDS = ("name", "start_date", "end_date", "description")
_STRUCTURED_SECTIONS = {
    "skills": "skills", "certifications": "certificates", "self_evaluation": "self_evaluation",
    "expected_position": "job_intent", "expected_city": "job_intent",
}
_INTERN = re.compile(r"实习|见习|\bintern(?:ship)?\b", re.I)


def _field_text(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value
    if type(value) is int:
        return str(value)
    return None


def _structured_groups(fields: Mapping[str, Any]) -> Iterator[tuple]:
    education = fields.get("education")
    if isinstance(education, Mapping):
        yield "education", ["education"], {}, [(key, education.get(key)) for key in _EDUCATION_FIELDS]
    for key, selected in (("work_experiences", _WORK_FIELDS), ("projects", _PROJECT_FIELDS)):
        entries = fields.get(key)
        if not isinstance(entries, (list, tuple)):
            continue
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping):
                continue
            if key == "projects":
                section, labels = "project", {"title": "name", "start_date": "start_date", "end_date": "end_date"}
            else:
                position = _field_text(entry.get("position")) or ""
                section = "internship" if _INTERN.search(position) else "work"
                labels = {name: name for name in _WORK_FIELDS if name != "description"}
            context = {
                name: value for name, field in labels.items()
                if (value := _field_text(entry.get(field))) is not None
            }
            yield section, [key, index], context, [(name, entry.get(name)) for name in selected]
    for key, section in _STRUCTURED_SECTIONS.items():
        value = fields.get(key)
        items = list(enumerate(value)) if isinstance(value, (list, tuple)) else [(None, value)]
        yield section, [key], {}, items


_NEWLINE = re.compile(rf"\r\n|[{_LINE_BREAKS}]")
_HORIZONTAL_SPACE = re.compile(r"[^\S\n]+")
_ZERO_WIDTH_CHARS = frozenset("\u200b\u200c\u200d\u2060\ufeff")


def _is_ignored_layout_char(ch: str) -> bool:
    """忽略零宽控制符与字体图标私有区（PUA）字符，保持原文坐标映射精确。"""
    return ch in _ZERO_WIDTH_CHARS or (0xE000 <= ord(ch) <= 0xF8FF)


def _normalize(text: str) -> tuple[str, list[list[int]]]:
    """Fold text for lexical matching and map each character to its segment-local raw interval."""
    chars, spans = [], []
    index = 0
    while index < len(text):
        newline = _NEWLINE.match(text, index)
        end = newline.end() if newline else index + 1
        if not newline and _is_ignored_layout_char(text[index]):
            index = end
            continue
        folded = "\n" if newline else unicodedata.normalize("NFKC", text[index])
        chars.extend(folded)
        spans.extend([[index, end]] * len(folded))
        index = end

    folded_text = "".join(chars)
    normalized, offsets = [], []
    cursor = 0
    for gap in _HORIZONTAL_SPACE.finditer(folded_text):
        left, right = gap.span()
        normalized.append(folded_text[cursor:left])
        offsets.extend(spans[cursor:left])
        if left and right < len(folded_text):
            previous, following = folded_text[left - 1], folded_text[right]
            cjk_gap = _CJK_CHAR_RE.fullmatch(previous) and _CJK_CHAR_RE.fullmatch(following)
            if not cjk_gap and previous != "\n" and following != "\n":
                normalized.append(" ")
                offsets.append([spans[left][0], spans[right - 1][1]])
        cursor = right
    normalized.append(folded_text[cursor:])
    offsets.extend(spans[cursor:])
    return "".join(normalized), offsets


def _normalized_span(offsets: list[list[int]], start: int, end: int) -> tuple[int, int]:
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(offsets):
        raise ValueError("归一化区间为空或越界")
    # Two normalized characters from one original glyph cannot be cited separately.
    if (start and offsets[start - 1][1] > offsets[start][0]) or (
        end < len(offsets) and offsets[end - 1][1] > offsets[end][0]
    ):
        raise ValueError("归一化区间截断了同一原文字符")
    return offsets[start][0], offsets[end - 1][1]
