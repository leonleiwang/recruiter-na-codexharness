"""单层简历分段和逐字引文定位。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
import re
from typing import Any

from .text_parsing import find_date_ranges, is_date_range
from ..ingest.document import DocumentText
from .quote_location import locate_quote, normalize_source_text, QuoteMatchError
from .source_layout import (
    _DATE_LABEL,
    _EXPERIENCE_SECTIONS,
    _Line,
    _experience_context,
    _field_text,
    _fingerprint,
    _heading,
    _is_unmarked_heading,
    _raw_lines,
    _section_runs,
    _sha256,
    _structured_groups,
)


SCHEMA_VERSION = "resume-segments/1.0"
_OCR_ENGINES = {"windows-ocr", "rapidocr", "tesseract"}
_PUBLICATION_START = re.compile(r"^(?:<AUTHORS>\s*\S|(?:论文)?(?:题名|标题)\s*[:：]\s*\S|\[\d+\]\s*\S)", re.I)


def _paragraphs(
    section: str, lines: list[_Line], excluded_starts: set[int],
) -> Iterator[tuple[int, int, tuple[int, int] | None]]:
    first = last = None
    anchor_start = anchor_end = None
    anchor_keys: set[str] = set()
    anchor_has_body = False
    for index, line in enumerate(lines):
        context = _experience_context(section, line) if section in _EXPERIENCE_SECTIONS | {"education"} else {}
        next_line = lines[index + 1] if index + 1 < len(lines) else None
        after_blank = index > 0 and not lines[index - 1].label
        uncertain_heading = (
            section != "education"
            and anchor_start is not None and anchor_has_body and not context
            and _is_unmarked_heading(line)
            and (
                after_blank or next(find_date_ranges(line.label), None)
                or (next_line is not None and (
                    next_line.bullet or is_date_range(_DATE_LABEL.sub("", next_line.label))
                ))
            )
        )
        publication_start = section == "publications" and _PUBLICATION_START.match(line.label)
        if (not line.label or line.bullet or context or uncertain_heading or publication_start) and first is not None:
            anchor = None if anchor_start is None else (anchor_start, anchor_end)
            yield first.start, last.end, anchor
            first = last = None
        if not line.label:
            if line.start in excluded_starts:
                if anchor_start is not None and not anchor_has_body:
                    yield anchor_start, anchor_end, None
                anchor_start = anchor_end = None
                anchor_keys = set()
                anchor_has_body = False
            continue
        if context:
            if anchor_start is None or anchor_has_body or not anchor_keys.isdisjoint(context):
                if anchor_start is not None and not anchor_has_body:
                    yield anchor_start, anchor_end, None
                anchor_start = line.start
                anchor_keys = set()
            anchor_end = line.end
            anchor_keys.update(context)
            anchor_has_body = False
            continue
        if uncertain_heading:
            anchor_start = anchor_end = None
            anchor_keys = set()
        if first is None:
            first = line
        last = line
        anchor_has_body = True
    if first is not None:
        anchor = None if anchor_start is None else (anchor_start, anchor_end)
        yield first.start, last.end, anchor
    elif anchor_start is not None and not anchor_has_body:
        yield anchor_start, anchor_end, None


def _segment(
    text: str, section: str, source_ref: dict, start: int, end: int, context_label: str | None,
    *, context_span: tuple[int, int] | None = None,
) -> dict:
    identity = [SCHEMA_VERSION, source_ref, start, end]
    seg = {
        "segment_id": "SEG-" + _fingerprint(identity)[:24],
        "section": section,
        "source_ref": source_ref.copy(),
        "text": text,
        "start": start,
        "end": end,
        "context_label": context_label,
    }
    if context_label and context_span is not None:
        seg["context_start"] = context_span[0]
        seg["context_end"] = context_span[1]
    return seg


def _review_lines(lines: list[_Line], excluded: set[int]) -> Iterator[_Line]:
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.start in excluded:
            yield _Line(line.start, line.end, "", line.indented)
            index += 1
            continue
        normalized = normalize_source_text(line.label)
        label = normalized if _heading(normalized) else line.label
        if not _heading(label) and 0 < len(normalized) <= 3 and normalized.isalpha():
            combined = normalized
            for end in range(index + 1, min(index + 4, len(lines))):
                tail = lines[end]
                if tail.start in excluded or not 0 < len(tail.label) <= 3:
                    break
                combined += tail.label
                if _heading(combined) in _EXPERIENCE_SECTIONS | {"education"}:
                    line = _Line(line.start, tail.end, combined, line.indented)
                    label = combined
                    index = end
                    break
        yield _Line(line.start, line.end, label, line.indented)
        index += 1


def _parsed_segments(
    raw: str, kind: str, digest: str, uncertain_order: bool,
    *, experience_evidence: bool, excluded_line_numbers: set[int],
) -> Iterator[dict]:
    raw_lines = list(_raw_lines(raw))
    excluded = {line.start for idx, line in enumerate(raw_lines) if idx in excluded_line_numbers}
    lines = _review_lines(raw_lines, excluded) if experience_evidence or excluded else iter(raw_lines)
    runs = (("unknown", None, list(lines)),) if uncertain_order else _section_runs(lines)
    reference = {"kind": kind, "source_hash": digest}
    date_sources: dict[tuple[int, int], str | None] = {}
    for section, _, body in runs:
        for start, end, anchor in _paragraphs(section, body, excluded):
            label = raw[anchor[0]:anchor[1]] if anchor else None
            segment = _segment(raw[start:end], section, reference, start, end, label, context_span=anchor)
            if experience_evidence and anchor and label:
                if anchor not in date_sources:
                    date_sources[anchor] = None
                    for match in find_date_ranges(normalize_source_text(label)):
                        try:
                            left, right, _ = locate_quote(label, match[0], normalize=True, tolerant=False)
                        except QuoteMatchError:
                            continue
                        left, right = anchor[0] + left, anchor[0] + right
                        date = _segment(raw[left:right], section, reference, left, right, None)
                        if date_sources[anchor] is None:
                            date_sources[anchor] = date["segment_id"]
                        yield {**date, "experience_id": date_sources[anchor], "segment_kind": "experience_date"}
                experience_id = date_sources[anchor]
                if experience_id is not None:
                    segment["experience_id"] = experience_id
            yield segment


def _field_segments(fields: Mapping[str, Any]) -> Iterator[dict]:
    for section, path, context, items in _structured_groups(fields):
        label = context.get("title") or context.get("company") or context.get("position")
        for key, value in items:
            text = _field_text(value)
            if text is not None:
                field_path = path if key is None else [*path, key]
                reference = {"kind": "structured_field", "path": field_path, "source_hash": _sha256(text)}
                yield _segment(text, section, reference, 0, len(text), label)


def build_resume_segments(
    source: str | Mapping[str, Any] | DocumentText, *, redacted: bool = False,
    experience_evidence: bool = False, excluded_line_numbers: set[int] | None = None,
) -> dict:
    """保留解析全文，用原文区间或字段路径输出独立自然段。"""
    warnings = []
    uncertain_order = False
    fields: Mapping[str, Any] = {}
    if isinstance(source, DocumentText):
        raw = source.text
        warnings.extend(source.warnings)
        uncertain_order = bool(
            source.meta.get("ocr_pages") or source.meta.get("ocr_frames")
            or _OCR_ENGINES.intersection(source.engines)
            or (source.media_type == "image" and raw)
        )
    elif isinstance(source, Mapping):
        fields = source
        raw = source.get("raw_text")
    elif isinstance(source, str):
        raw = source
    else:
        raise ValueError("简历输入必须是原文、字段映射或已解析文档")
    if raw is not None and not isinstance(raw, str):
        raise ValueError("简历 raw_text 必须是字符串")
    if uncertain_order:
        warnings.append("ocr_order_unverified")

    if raw and raw.strip():
        digest = _sha256(raw)
        parsed_kind = "redacted_text" if redacted else "parsed_text"
        segments = list(_parsed_segments(
            raw, parsed_kind, digest, uncertain_order, experience_evidence=experience_evidence,
            excluded_line_numbers=excluded_line_numbers or set(),
        ))
    else:
        if redacted:
            raise ValueError("标记为脱敏原文时需要提供非空文本")
        raw = None
        segments = list(_field_segments(fields))
        digest = _fingerprint([segment["source_ref"] for segment in segments])
    if not segments:
        warnings.append("no_segment_source")
    return {
        "schema_version": SCHEMA_VERSION, "raw_text": raw, "source_fingerprint": digest,
        "segments": segments, "warnings": list(dict.fromkeys(warnings)),
    }


def resolve_segment_quote(
    report: Mapping[str, Any], segment_id: str, quote: str, *, start: int | None = None, end: int | None = None,
    normalize: bool = False, allow_cross_segment: bool = False,
) -> dict:
    """校验原文。传入段内坐标，返回解析文本或字段内坐标。"""
    segment = next((row for row in report["segments"] if row["segment_id"] == segment_id), None)
    if segment is None:
        raise ValueError("未知简历段落 ID")
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError("引文必须是非空原文")
    text = segment["text"]
    reference = segment["source_ref"]
    base, segment_end = segment["start"], segment["end"]
    if reference["kind"] == "structured_field":
        if base != 0 or segment_end != len(text) or _sha256(text) != reference["source_hash"]:
            raise ValueError("段落与字段原文不符")
    else:
        original = report["raw_text"]
        if not isinstance(original, str) or not 0 <= base < segment_end <= len(original) or original[base:segment_end] != text:
            raise ValueError("段落与解析原文不符")
    tier = None
    if start is None and end is None:
        try:
            start, end, tier = locate_quote(text, quote, normalize=normalize)
        except QuoteMatchError as exc:
            context_label = segment.get("context_label")
            c_base = segment.get("context_start")
            c_end_bound = segment.get("context_end")
            if (
                exc.reason == "source_quote_not_found"
                and reference["kind"] != "structured_field"
                and isinstance(context_label, str) and context_label
                and type(c_base) is int and type(c_end_bound) is int
                and not is_date_range(normalize_source_text(quote))
            ):
                original = report["raw_text"]
                if (
                    not isinstance(original, str)
                    or not 0 <= c_base < c_end_bound <= len(original)
                    or original[c_base:c_end_bound] != context_label
                ):
                    raise ValueError("段落标题与解析原文不符") from None
                try:
                    c_start, c_end, tier = locate_quote(context_label, quote, normalize=normalize)
                except QuoteMatchError as c_exc:
                    if c_exc.reason != "source_quote_not_found":
                        raise
                else:
                    return {
                        **reference, "segment_id": segment_id, "quote": context_label[c_start:c_end],
                        "start": c_base + c_start, "end": c_base + c_end,
                        **({"tier": tier} if tier is not None else {}),
                    }
            if (
                allow_cross_segment
                and exc.reason == "source_quote_not_found"
                and not is_date_range(normalize_source_text(quote))
            ):
                hits: list[tuple[dict, int, int, str]] = []
                ambiguous = False
                for other in report["segments"]:
                    if other["segment_id"] == segment_id or other.get("segment_kind") == "experience_date":
                        continue
                    try:
                        o_start, o_end, o_tier = locate_quote(other["text"], quote, normalize=normalize)
                    except QuoteMatchError as o_exc:
                        if o_exc.reason == "source_quote_ambiguous":
                            ambiguous = True
                            break
                        continue
                    hits.append((other, o_start, o_end, o_tier))
                    if len(hits) > 1:
                        break
                if not ambiguous and len(hits) == 1:
                    other, o_start, o_end, o_tier = hits[0]
                    o_ref = other["source_ref"]
                    o_base, o_end_bound = other["start"], other["end"]
                    if o_ref["kind"] != "structured_field":
                        original = report["raw_text"]
                        if not isinstance(original, str) or not 0 <= o_base < o_end_bound <= len(original) or original[o_base:o_end_bound] != other["text"]:
                            raise ValueError("跨段定位段落与解析原文不符") from None
                    return {
                        **o_ref, "segment_id": other["segment_id"], "quote": other["text"][o_start:o_end],
                        "start": o_base + o_start, "end": o_base + o_end,
                        **({"tier": o_tier} if o_tier is not None else {}),
                    }
            raise
    elif type(start) is not int or type(end) is not int or not 0 <= start < end <= len(text) or text[start:end] != quote:
        raise ValueError("引文区间与段落原文不符")
    return {
        **reference, "segment_id": segment_id, "quote": text[start:end],
        "start": base + start, "end": base + end,
        **({"tier": tier} if tier is not None else {}),
    }
