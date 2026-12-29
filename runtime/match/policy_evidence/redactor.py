"""纯本地确定性文本脱敏工具（不联网、不调 LLM，§0.3 / §11）。

将简历或 JD 原文中的个人联系方式与敏感身份属性替换为标准占位符
（如 <MAIL> / <PHONE> / <ID> / <NAME> / <GENDER> / <AGE> / <WECHAT> / <ADDR>），
并用 contains_sensitive_text 做二次复检，确保输出可安全通过联网送模护栏。
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
from typing import Any

from match.ingest.document import load_document
from match.resume.quote_location import normalize_source_text

from .contracts import PolicyEvidenceError, sha256_text
from .source import contains_sensitive_text

_PLACEHOLDER_GUARD = r"(?!<[^>\n]{1,24}>)"
_LABEL_SEPARATOR = r"([^\S\r\n]*[:：][^\S\r\n]*)"

# 顺序敏感：先替换明确格式（邮箱/身份证/手机号），再替换带标签的身份与联系字段
_REDACTION_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "email",
        re.compile(r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", re.I),
        "<MAIL>",
    ),
    (
        "id_card",
        re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
        "<ID>",
    ),
    (
        "phone",
        re.compile(r"(?<!\d)(?:\+?86[- \t]?)?1[3-9]\d(?:[- \t\u00a0]?\d{4}){2}(?!\d)"),
        "<PHONE>",
    ),
    (
        "name_label",
        re.compile(rf"(?i)(姓\s*名|\bname\b){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜/]+"),
        r"\1\2<NAME>",
    ),
    (
        "contact_label",
        re.compile(rf"(?i)(联\s*系\s*人|联\s*系\s*方\s*式|联\s*系\s*电\s*话|手\s*机\s*号?){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜]+"),
        r"\1\2<CONTACT>",
    ),
    (
        "wechat_label",
        re.compile(rf"(?i)(微\s*信\s*号?|\bwechat\b){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜]+"),
        r"\1\2<WECHAT>",
    ),
    (
        "gender_label",
        re.compile(rf"(?i)(性\s*别|\bgender\b|\bsex\b){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜]+"),
        r"\1\2<GENDER>",
    ),
    (
        "age_label",
        re.compile(rf"(?i)(年\s*龄|\bage\b){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜]+"),
        r"\1\2<AGE>",
    ),
    (
        "birth_label",
        re.compile(rf"(?i)(出生日期|出生年月|生日){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜]+"),
        r"\1\2<BIRTH>",
    ),
    (
        "ethnicity_label",
        re.compile(rf"(民\s*族){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜]+"),
        r"\1\2<ETHNICITY>",
    ),
    (
        "address_label",
        re.compile(rf"(?i)(住\s*址|现居地|居住地|家庭住址|户籍|籍贯|通讯地址){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\n，,;；|｜]+"),
        r"\1\2<ADDR>",
    ),
    (
        "id_label",
        re.compile(rf"(?i)(身份证号?){_LABEL_SEPARATOR}{_PLACEHOLDER_GUARD}[^\s，,;；|｜]+"),
        r"\1\2<ID>",
    ),
    (
        "inline_gender_age",
        re.compile(r"(?:(?<=^)|(?<=[\s|｜/，,]))(?:男|女)\s*[|｜/]\s*\d{2}\s*岁(?=$|[\s|｜/，,])", re.M),
        "<GENDER> | <AGE>",
    ),
    (
        "delimited_gender",
        re.compile(r"(?<!\w)[男女](?!\w)"),
        "<GENDER>",
    ),
    (
        "standalone_age",
        re.compile(r"(?<!\d)(?:1[6-9]|[2-6]\d|70)\s*岁(?!\d)"),
        "<AGE>",
    ),
    (
        "hukou_phrase",
        re.compile(r"(?:户籍|户口|籍贯)(?:所在地|在|为|地)?\s*[:：]?\s*[\u4e00-\u9fff]{2,8}|[\u4e00-\u9fff]{1,4}(?:户籍|户口|籍贯)"),
        "<ADDR>",
    ),
    (
        "marital_status",
        re.compile(r"婚后育有[一二三四两\d]+[个名]?[子女孩]|计划怀孕|备孕中?|已婚已育|已婚未育|未婚未育|已婚|未婚|离异|丧偶|已育|未育"),
        "<MARITAL>",
    ),
    (
        "standalone_ethnicity",
        re.compile(r"(?<![\u4e00-\u9fff])(?:汉|回|满|蒙古|藏|维吾尔|苗|彝|壮|布依|朝鲜|侗|瑶|白|土家|哈尼|哈萨克|傣|黎|傈僳|佤|畲|高山|拉祜|水|东乡|纳西|景颇|柯尔克孜|土|达斡尔|仫佬|羌|布朗|撒拉|毛南|仡佬|锡伯|阿昌|普米|塔吉克|怒|乌孜别克|俄罗斯|鄂温克|德昂|保安|裕固|京|塔塔尔|独龙|鄂伦春|赫哲|门巴|珞巴|基诺)族(?!群|谱|裔)"),
        "<ETHNICITY>",
    ),
    (
        "birth_year_phrase",
        re.compile(r"(?:19|20)\d{2}\s*年(?:\s*\d{1,2}\s*月)?\s*(?:出生|生(?![\u4e00-\u9fff]))"),
        "<BIRTH>",
    ),
)

# 简历首行常见孤立中文姓名行（2–4 个汉字，前后无标点，不含常见标题词）
_HEADING_ALLOWLIST = frozenset({
    "个人简历", "简历", "求职简历", "基本信息", "个人信息", "教育背景", "教育经历",
    "工作经历", "工作经验", "项目经历", "项目经验", "实习经历", "专业技能",
    "自我评价", "求职意向", "任职要求", "岗位职责", "岗位描述", "资格证书",
    "荣誉奖项", "科研成果", "发表论文", "语言能力", "校内经历",
})
_SOLO_NAME_LINE_RE = re.compile(r"^[\u4e00-\u9fff]{2,4}$")
_PERSONAL_HEADINGS = {"个人简历", "简历", "求职简历", "基本信息", "个人信息"}
_FIELD_MASKS = {
    "姓名": "NAME", "性别": "GENDER", "年龄": "AGE", "出生日期": "BIRTH", "出生年月": "BIRTH",
    "生日": "BIRTH", "民族": "ETHNICITY", "联系方式": "CONTACT", "联系电话": "PHONE",
    "手机": "PHONE", "手机号": "PHONE", "电话": "PHONE", "电子邮箱": "MAIL", "邮箱": "MAIL",
    "住址": "ADDR", "家庭住址": "ADDR", "户籍": "ADDR", "籍贯": "ADDR", "微信号": "WECHAT",
    "身份证号": "ID", "身份证": "ID",
}
_PLACEHOLDER_LINE = re.compile(
    r"^(?:\(\+?86\)\s*)?<(?:NAME|GENDER|AGE|BIRTH|ETHNICITY|CONTACT|PHONE|MAIL|ADDR|WECHAT|ID)>$"
)
_GENDER_LINE = re.compile(r"^[男女](?:\s*(?:<AGE>|\d{1,3}岁))?$")


def _field_value_matches(value: str, mask: str) -> bool:
    if _PLACEHOLDER_LINE.fullmatch(value):
        return True
    patterns = {
        "NAME": _SOLO_NAME_LINE_RE.pattern, "GENDER": r"[男女]", "AGE": r"\d{1,3}\s*岁?",
        "BIRTH": r"\d{4}[./年-]\d{1,2}(?:[./月-]\d{1,2})?[月日]?",
        "ETHNICITY": r"[\u4e00-\u9fff]{1,7}",
        "PHONE": r"\+?[\d() -]{7,20}", "MAIL": r"\S+@\S+",
        "CONTACT": r"(?:\S+@\S+|\+?[\d() -]{7,20})",
        "ID": r"\d{17}[\dXx]", "WECHAT": r"[\w-]{2,30}",
    }
    if mask == "ADDR":
        return bool(re.search(r"省|市|区|县|路|街|号|社区", value))
    return bool(re.fullmatch(patterns[mask], value))


def _identity_rows(lines: list[str]) -> tuple[set[int], dict[int, str]]:
    """Locate table labels and their values without joining unrelated lines."""
    view = [normalize_source_text(line).strip() for line in lines]
    private: set[int] = set()
    replacements: dict[int, str] = {}
    for i, line in enumerate(view):
        if _PLACEHOLDER_LINE.fullmatch(line) or _GENDER_LINE.fullmatch(line):
            private.add(i)
            if _GENDER_LINE.fullmatch(line):
                replacements[i] = "<GENDER>" + (" <AGE>" if len(line) > 1 else "")
            continue
        label, separator, value = line.partition(":")
        label = label.replace(" ", "")
        mask = _FIELD_MASKS.get(label)
        value_index = i + 1
        if mask is None and not separator and 0 < len(label) <= 2 and i + 1 < len(view):
            tail = view[i + 1].rstrip(":").strip()
            if 0 < len(tail) <= 3:
                mask = _FIELD_MASKS.get(label + tail)
                value_index += 1
        if mask is None:
            continue
        if separator and value.strip():
            if _field_value_matches(value.strip(), mask):
                private.add(i)
            continue
        if value_index >= len(view):
            continue
        candidate = view[value_index]
        if candidate in _HEADING_ALLOWLIST or not _field_value_matches(candidate, mask):
            continue
        private.update(range(i, value_index + 1))
        if not _PLACEHOLDER_LINE.fullmatch(candidate):
            replacements[value_index] = f"<{mask}>"
    return private, replacements


def private_resume_line_numbers(text: str) -> set[int]:
    lines = text.splitlines()
    private = _identity_rows(lines)[0]
    for idx, line in enumerate(lines):
        pieces = [part.strip() for part in normalize_source_text(line).split("|") if part.strip()]
        if len(pieces) > 1 and len(_identity_rows(pieces)[0]) == len(pieces):
            private.add(idx)
    return private


def redact_text(
    text: str,
    *,
    mask_header_name: bool = True,
) -> dict[str, Any]:
    """对单段文本执行确定性脱敏，返回脱敏文本、命中统计及复检状态。"""
    if not isinstance(text, str):
        raise PolicyEvidenceError("SOURCE_INVALID", "待脱敏内容必须是字符串")

    counts: Counter[str] = Counter()
    result = text

    for rule_name, pattern, repl in _REDACTION_RULES:
        result, n = pattern.subn(repl, result)
        if n > 0:
            counts[rule_name] += n

    lines = result.splitlines(keepends=True)
    private, cross_line_replacements = _identity_rows(lines)
    for idx, replacement in cross_line_replacements.items():
        suffix = lines[idx][len(lines[idx].rstrip("\r\n")):]
        lines[idx] = replacement + suffix
        counts["identity_field_layout"] += 1
    if mask_header_name:
        for idx in range(min(5, len(lines))):
            stripped = lines[idx].strip()
            if stripped.rstrip(":：") in _HEADING_ALLOWLIST - _PERSONAL_HEADINGS or stripped == "<NAME>":
                break
            if idx in private or stripped.rstrip(":：") in _FIELD_MASKS:
                continue
            if _SOLO_NAME_LINE_RE.fullmatch(stripped) and stripped not in _HEADING_ALLOWLIST:
                suffix = lines[idx][len(lines[idx].rstrip("\r\n")):]
                lines[idx] = f"<NAME>{suffix}"
                counts["header_solo_name"] += 1
                break
    result = "".join(lines)

    residual_sensitive = contains_sensitive_text(result)
    return {
        "redacted_text": result,
        "redacted_sha256": sha256_text(result),
        "replacements": dict(counts),
        "total_replacements": sum(counts.values()),
        "passed_sensitive_check": not residual_sensitive,
    }


def redact_file(
    src_path: str | Path,
    dst_path: str | Path,
    *,
    mask_header_name: bool = True,
) -> dict[str, Any]:
    """解析本地文件（.txt/.md/.pdf/.docx/图片），执行脱敏并输出 UTF-8 纯文本。"""
    src = Path(src_path)
    if not src.exists() or not src.is_file():
        raise PolicyEvidenceError("SOURCE_INVALID", f"源文件不存在: {src}")

    if src.suffix.lower() in {".txt", ".md", ".text"}:
        raw_text = src.read_text(encoding="utf-8", errors="strict")
        warnings: list[str] = []
    else:
        doc = load_document(src)
        raw_text = doc.text
        warnings = list(doc.warnings)

    res = redact_text(raw_text, mask_header_name=mask_header_name)
    dst = Path(dst_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(res["redacted_text"], encoding="utf-8")

    return {
        "source_name": src.name,
        "output_file": str(dst),
        "char_count": len(res["redacted_text"]),
        "redacted_sha256": res["redacted_sha256"],
        "replacements": res["replacements"],
        "total_replacements": res["total_replacements"],
        "passed_sensitive_check": res["passed_sensitive_check"],
        "ingest_warnings": warnings,
    }
