"""JD 与岗位画像来源契约、条款整理与逐字引用定位（§6 步骤 1–2）。

完全独立于旧 registry 流程：不加载全局能力注册表，不自动归并能力词。
"""

from __future__ import annotations

from collections.abc import Mapping
import re
from typing import Any

from match.resume.quote_location import QuoteMatchError, locate_quote, normalize_source_text

from .contracts import (
    PolicyEvidenceError,
    generate_opaque_id,
    sha256_json,
    sha256_text,
)

# 敏感个人信息/联系方式检测（避免真实个人身份进入 Policy 草稿）
_SENSITIVE_RE = re.compile(
    r"[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}"
    r"|(?<!\d)1[3-9]\d(?:[- \t]?\d{4}){2}(?!\d)"
    r"|(?<!\d)\d{17}[\dXx](?!\d)"
    r"|(?:联系人|姓名|手机号|联系电话|微信号|住址|身份证)\s*[:：]\s*(?!<[^>\n]{1,24}>)[^\s，,;；]+",
    re.I,
)

_SECTION_HEADINGS = (
    ("requirement", re.compile(r"^(?:要求|任职要求|岗位要求|任职资格|资格要求|基本要求|能力要求|加分项|优先条件)\s*[:：]?\s*$")),
    ("responsibility", re.compile(r"^(?:职责|岗位职责|工作职责|主要职责|工作内容|职责描述)\s*[:：]?\s*$")),
    ("background", re.compile(r"^(?:公司简介|团队介绍|岗位背景|部门介绍|福利待遇|薪资福利)\s*[:：]?\s*$")),
    ("unspecified", re.compile(r"^(?:职位介绍|岗位介绍)\s*[:：]?\s*$")),
)
_PREFERENCE_HEADING = re.compile(r"^(?:加分项|优先条件)\s*[:：]?\s*$")
_STRUCTURED_SECTIONS = {
    "requirements": "requirement", "qualifications": "requirement",
    "responsibilities": "responsibility", "duties": "responsibility",
    "preferences": "preference", "background": "background",
}

_SUBCLAUSE_SEP_RE = re.compile(r"[；;。]+")
OR_MARKER_RE = re.compile(r"(?:或者|或|任选其?一|二选一|满足其一|之一|\bor\b)", re.I)
_LIST_PREFIX_RE = re.compile(r"^\s*(?:\d+(?:\.(?!\d)|[、)）])|[（(]\d+[)）]|[-•*·])\s*")
_NON_SUBSTANTIVE_RE = re.compile(r"""[\s,，、;；.。!！?？:：()（）\[\]【】"'“”‘’\-—·•*]+""")


def has_substantive_text(text: str, *, starts_clause: bool) -> bool:
    if starts_clause:
        text = _LIST_PREFIX_RE.sub("", text)
    return bool(_NON_SUBSTANTIVE_RE.sub("", text))


def uncovered_spans(start: int, end: int, intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Return gaps in the requested range after subtracting the cited intervals."""
    gaps: list[tuple[int, int]] = []
    cursor = start
    for left, right in sorted(intervals):
        if right <= cursor:
            continue
        if left >= end:
            break
        if left > cursor:
            gaps.append((cursor, left))
        cursor = max(cursor, right)
    if cursor < end:
        gaps.append((cursor, end))
    return gaps


def contains_sensitive_text(text: str) -> bool:
    """检测文本是否包含未脱敏的个人联系方式或敏感身份信息。"""
    return bool(_SENSITIVE_RE.search(text) or _SENSITIVE_RE.search(normalize_source_text(text)))


def make_source_document(
    content: str,
    *,
    kind: str,
    source_path: str,
    source_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(content, str) or not content.strip():
        raise PolicyEvidenceError("SOURCE_INVALID", f"来源内容不能为空 ({source_path})")
    digest = sha256_text(content)
    prefix = {"jd": "SRC-JD", "profile": "SRC-PF", "human_amendment": "SRC-HA"}.get(kind)
    if prefix is None:
        raise PolicyEvidenceError("SOURCE_INVALID", f"不支持的来源类型: {kind!r}")
    sid = source_id or generate_opaque_id(prefix, [kind, source_path, digest])
    return {
        "source_id": sid,
        "kind": kind,
        "content": content,
        "content_sha256": digest,
        "source_path": source_path,
    }


def _extract_structured_jd_sources(jd_obj: Mapping[str, Any]) -> list[dict[str, Any]]:
    """从内部结构化 JD 抽取来源文档；保留原始路径，不隐式丢弃内容。"""
    sources: list[dict[str, Any]] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, str) and node.strip():
            sources.append(make_source_document(node, kind="jd", source_path=path))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, Mapping):
            for key, val in node.items():
                if key in {"jd_id", "request_id", "profile_id", "created_at", "updated_at", "schema_version"}:
                    continue
                _walk(val, f"{path}.{key}")

    _walk(jd_obj, "jd")
    if not sources:
        raise PolicyEvidenceError("SOURCE_INVALID", "结构化 JD 未包含任何非空文本来源")
    return sources


def _extract_profile_sources(profile: str | Mapping[str, Any]) -> list[dict[str, Any]]:
    if isinstance(profile, str):
        return [make_source_document(profile, kind="profile", source_path="profile.text")]
    if not isinstance(profile, Mapping):
        raise PolicyEvidenceError("SOURCE_INVALID", "岗位画像必须是文本或 JSON 对象")

    sources: list[dict[str, Any]] = []

    def _walk(node: Any, path: str) -> None:
        if isinstance(node, str) and node.strip():
            sources.append(make_source_document(node, kind="profile", source_path=path))
        elif isinstance(node, list):
            for idx, item in enumerate(node):
                _walk(item, f"{path}[{idx}]")
        elif isinstance(node, Mapping):
            for key, val in node.items():
                if key in {"profile_id", "role_id", "version", "schema_version", "updated_at"}:
                    continue
                _walk(val, f"{path}.{key}")

    _walk(profile, "profile")
    if not sources:
        raise PolicyEvidenceError("SOURCE_INVALID", "岗位画像未包含任何非空文本来源")
    return sources


def _semantic_section(source_path: str) -> str:
    for segment in reversed(source_path.split(".")[1:]):
        key = segment.partition("[")[0].strip()
        if _PREFERENCE_HEADING.fullmatch(key):
            return "preference"
        if key.casefold() in _STRUCTURED_SECTIONS:
            return _STRUCTURED_SECTIONS[key.casefold()]
        for section, pattern in _SECTION_HEADINGS:
            if pattern.fullmatch(key):
                return section
    return "unspecified"


def _split_clauses(
    source_doc: Mapping[str, Any], *, semantic_sections: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按自然行拆分条款并记录精确 Unicode [start, end) 偏移与段落角色。"""
    content: str = source_doc["content"]
    sid: str = source_doc["source_id"]
    shash: str = source_doc["content_sha256"]

    clauses: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    section = _semantic_section(source_doc["source_path"]) if semantic_sections else "unspecified"
    cursor = 0
    lines = content.splitlines(keepends=True)

    for raw_line in lines:
        line_start = cursor
        cursor += len(raw_line)
        stripped = raw_line.strip()
        if not stripped:
            continue

        lead_ws = len(raw_line) - len(raw_line.lstrip())
        trail_ws = len(raw_line) - len(raw_line.rstrip())
        start = line_start + lead_ws
        end = line_start + len(raw_line) - trail_ws
        text = content[start:end]
        normalized_line = normalize_source_text(text)

        if semantic_sections and _PREFERENCE_HEADING.match(normalized_line):
            section = "preference"
            continue

        matched_heading = False
        for sec_name, pattern in _SECTION_HEADINGS:
            if pattern.match(normalized_line):
                section = sec_name
                matched_heading = True
                break
        if matched_heading:
            continue

        if _SENSITIVE_RE.search(text) or _SENSITIVE_RE.search(normalized_line):
            issues.append({
                "issue_id": generate_opaque_id("ISS", [sid, start, end, "sensitive"]),
                "kind": "sensitive_content_filtered",
                "message": "检测到疑似个人联系或身份敏感信息，已隔离不送入能力抽取，请人工核实是否排除。",
                "source_refs": [{
                    "source_id": sid,
                    "source_hash": shash,
                    "start": start,
                    "end": end,
                    "quote": text,
                }],
            })
            continue

        # 按分号/句号拆分同行的多条独立要求，保留句尾标点与精确 Unicode [start, end) 偏移
        sub_cursor = 0
        for sep_match in _SUBCLAUSE_SEP_RE.finditer(text):
            seg_end = sep_match.end()
            seg_raw = text[sub_cursor:seg_end]
            if seg_raw.strip():
                s_lead = len(seg_raw) - len(seg_raw.lstrip())
                s_trail = len(seg_raw) - len(seg_raw.rstrip())
                c_start = start + sub_cursor + s_lead
                c_end = start + seg_end - s_trail
                clauses.append({
                    "clause_id": generate_opaque_id("CL", [sid, c_start, c_end]),
                    "source_id": sid,
                    "source_kind": source_doc["kind"],
                    "source_path": source_doc["source_path"],
                    "section": section,
                    "start": c_start,
                    "end": c_end,
                    "text": content[c_start:c_end],
                })
            sub_cursor = sep_match.end()
        if sub_cursor < len(text):
            seg_raw = text[sub_cursor:]
            if seg_raw.strip():
                s_lead = len(seg_raw) - len(seg_raw.lstrip())
                s_trail = len(seg_raw) - len(seg_raw.rstrip())
                c_start = start + sub_cursor + s_lead
                c_end = start + len(text) - s_trail
                clauses.append({
                    "clause_id": generate_opaque_id("CL", [sid, c_start, c_end]),
                    "source_id": sid,
                    "source_kind": source_doc["kind"],
                    "source_path": source_doc["source_path"],
                    "section": section,
                    "start": c_start,
                    "end": c_end,
                    "text": content[c_start:c_end],
                })

    return clauses, issues


def prepare_source_bundle(
    jd: str | Mapping[str, Any],
    profile: str | Mapping[str, Any] | None = None,
    *,
    semantic_sections: bool = False,
) -> dict[str, Any]:
    """整理 JD 与画像为不可变来源清单、条款列表与前置待核实 issues。

    规则（§1 & §6）：
    - 文本 JD 可搭配可选画像；
    - 结构化 JD 禁止重复叠加外部画像（防止口径冲突与重复注入）。
    """
    if isinstance(jd, Mapping) and profile is not None:
        raise PolicyEvidenceError("SOURCE_INVALID", "结构化 JD 禁止叠加外部岗位画像")

    sources: list[dict[str, Any]] = []
    if isinstance(jd, str):
        sources.append(make_source_document(jd, kind="jd", source_path="jd.text"))
        if profile is not None:
            sources.extend(_extract_profile_sources(profile))
    elif isinstance(jd, Mapping):
        sources.extend(_extract_structured_jd_sources(jd))
    else:
        raise PolicyEvidenceError("SOURCE_INVALID", "JD 必须是文本字符串或结构化 JSON 对象")

    # 确保 source_id 全局唯一
    seen_sids: set[str] = set()
    for src in sources:
        if src["source_id"] in seen_sids:
            raise PolicyEvidenceError("SOURCE_INVALID", f"来源文档存在重复 source_id: {src['source_id']}")
        seen_sids.add(src["source_id"])

    clauses: list[dict[str, Any]] = []
    issues: list[dict[str, Any]] = []
    for src in sources:
        src_clauses, src_issues = _split_clauses(src, semantic_sections=semantic_sections)
        clauses.extend(src_clauses)
        issues.extend(src_issues)

    if not clauses:
        raise PolicyEvidenceError("SOURCE_INVALID", "过滤后没有可供抽取的非空岗位条款")

    bundle_sha256 = sha256_json([
        {"source_id": s["source_id"], "kind": s["kind"], "content_sha256": s["content_sha256"], "source_path": s["source_path"]}
        for s in sources
    ])
    return {
        "sources": sources,
        "clauses": clauses,
        "issues": issues,
        "source_bundle_sha256": bundle_sha256,
    }


def policy_source_clauses(
    sources: list[dict[str, Any]],
) -> dict[str, list[dict[str, Any]]]:
    """重建各来源的可用条款和段落角色，排除已隔离的文本。"""
    return {source["source_id"]: _split_clauses(source)[0] for source in sources}


def locate_source_ref(
    sources_by_id: Mapping[str, Mapping[str, Any]],
    source_id: str,
    quote: str,
) -> dict[str, Any]:
    """使用程序定位器计算精确 Unicode [start, end) 坐标，绝不采信模型自报 offset。"""
    if source_id not in sources_by_id:
        raise PolicyEvidenceError("SOURCE_INVALID", f"未知来源 ID: {source_id}")
    source_doc = sources_by_id[source_id]
    try:
        start, end, _tier = locate_quote(source_doc["content"], quote, tolerant=False, normalize=True)
    except QuoteMatchError as exc:
        if exc.reason == "source_quote_ambiguous":
            raise PolicyEvidenceError("QUOTE_AMBIGUOUS", f"引文在来源 {source_id} 中出现多次，无法唯一定位") from None
        raise PolicyEvidenceError("QUOTE_INVALID", f"引文在来源 {source_id} 中不存在: {quote!r}") from None
    return {
        "source_id": source_id,
        "source_hash": source_doc["content_sha256"],
        "start": start,
        "end": end,
        "quote": source_doc["content"][start:end],
    }
