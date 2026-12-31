"""Deterministic checks for the duration of cited, relevant experience."""

from collections.abc import Mapping, Sequence
from decimal import Decimal
import math
import re
from typing import Any

from match.resume.text_parsing import find_date_ranges, parse_chinese_integer, parse_month_interval_info
from match.resume.quote_location import normalize_source_text

_NUMBER = r"\d{1,2}(?:\.\d+)?|[一二两三四五六七八九十]+"
_UNIT = r"年|个?月"
_QUANTITY = rf"(?<![\d.])({_NUMBER})\s*({_UNIT})"
_RANGE = re.compile(rf"(?<![\d.])({_NUMBER})\s*({_UNIT})?\s*[-~〜–—至到]\s*{_QUANTITY}")
_MINIMUM = re.compile(
    rf"(?:至少|不少于|不低于|最低|(?<![不未])满)\s*{_QUANTITY}|{_QUANTITY}\s*(?:及以上|以上|起)",
)
_TENURE_REQUIREMENT = re.compile(rf"(?:^|具备|具有|拥有|要求)\s*{_QUANTITY}[^,。;\n]{{0,22}}经验")
_CLAIM = re.compile(
    rf"(?:^\s*[-•]?|具备|具有|拥有|已有|有|积累|(?:工作年限|从业年限|从业背景|工作经验)\s*[:：]?)\s*{_QUANTITY}(?!半|期|度)[^,。;\n]{{0,24}}(?:经验|从业年限|经历|工作经验|从业经历)"
    rf"|(?:从事|从业|任职|工作|开发|维护|管理|销售|分析|交付)\s*[^,。;\n]{{0,16}}?"
    rf"(?:累计|共计|已满|满|达)?\s*{_QUANTITY}(?!半|期|度)"
    rf"(?:以上|及以上|余|多)?(?=\s*[,、。;\n]|\s*$)"
)
_UNCONFIRMED_DURATION = re.compile(r"不足|不到|不满|未满|未达|少于|不超过|以内|以下|最多|计划|预计|未来|希望")
_NON_TENURE = re.compile(rf"(?:最近|近|过去|前)\s*(?:{_NUMBER})\s*(?:{_UNIT})|周期|奖学金|随访|每年|每月|合同期|质保")
_EXPERIENCE_TEXT = re.compile(r"经验|经历|实践|从业|年限|工作|实习")
_COUNTING_ASSUMPTION = re.compile(
    rf"(?<![不非])(?:累计|连续)(?=\s*(?:{_QUANTITY}|(?:相关)?(?:工作|从业)?经验(?:时长|年限)|至少|不少于|不低于|满))"
)
_HALF_CLAIM = re.compile(
    rf"(?:^\s*[-•]?|具备|具有|拥有|已有|有|积累|(?:工作年限|从业年限|从业背景|工作经验)\s*[:：]?)\s*(?:(?P<half_yr>{_NUMBER})\s*年\s*半|(?P<just_half>半)\s*年)(?!期|度)[^,。;\n]{{0,24}}(?:经验|从业年限|经历|工作经验|从业经历)"
)
_HEADER_SECTIONS = {"summary", "basic", "unknown", "other", "self_eval", "self_evaluation"}
_HEADER_COLON_CLAIM = re.compile(
    rf"(?:工作年限|从业年限|从业背景|工作经验)\s*[:：]\s*{_QUANTITY}(?!半|期|度)"
)
_HEADER_COLON_HALF_CLAIM = re.compile(
    rf"(?:工作年限|从业年限|从业背景|工作经验)\s*[:：]\s*(?:(?P<half_yr>{_NUMBER})\s*年\s*半|(?P<just_half>半)\s*年)(?!期|度)"
)
_HEADER_CLAIM = re.compile(
    rf"(?:工作年限|从业年限|从业背景|工作经验)\s*[:：]\s*{_QUANTITY}(?!半|期|度)"
    rf"|(?:^|[，,；;。|｜\s]|具备|具有|拥有|已有)\s*[-•]?\s*{_QUANTITY}(?!半|期|度)\s*(?:相关|科研服务|工作|从业|行业|生信|临床)?(?:经验|经历|年限)"
)
_HEADER_HALF_CLAIM = re.compile(
    rf"(?:工作年限|从业年限|从业背景|工作经验)\s*[:：]\s*(?:(?P<half_yr>{_NUMBER})\s*年\s*半|(?P<just_half>半)\s*年)(?!期|度)"
    rf"|(?:^|[，,；;。|｜\s]|具备|具有|拥有|已有)\s*[-•]?\s*(?:(?P<h_yr>{_NUMBER})\s*年\s*半|(?P<h_just>半)\s*年)(?!期|度)\s*(?:相关|科研服务|工作|从业|行业|生信|临床)?(?:经验|经历|年限)"
)
_EXPERIENCE_SECTIONS = {"work", "internship", "project"}
_GRAD_EDU_RE = re.compile(r"博士|硕士|研究生|ph\.?\s*d|master|m\.?sc|doctor", re.IGNORECASE)
_WORK_CONTEXT_RE = re.compile(
    r"公司|医院|研究院|研究所|实验室|中心|工程师|经理|主管|总监|专员|分析师|研究员|技术员|开发|产品|顾问|实习"
)
_UNDERGRAD_EDU_RE = re.compile(r"本科|学士|大专|专科|高中|中学")
_CJK_DATE_SPACE = re.compile(r"(?<=\d)\s+(?=[年月])|(?<=[年月])\s+(?=\d)")


def _merge_spans(spans: list[tuple[int, int]]) -> int:
    total, previous_end = 0, 0
    for start, end in sorted(spans):
        total += max(0, end - max(start, previous_end))
        previous_end = max(previous_end, end)
    return total


def _extract_half_months(pattern: re.Pattern[str], text: str) -> list[int]:
    out: list[int] = []
    for match in pattern.finditer(text):
        gd = match.groupdict()
        if gd.get("just_half") or gd.get("h_just"):
            out.append(6)
        else:
            yr = gd.get("half_yr") or gd.get("h_yr")
            if yr:
                base = Decimal(yr) if yr[0].isdigit() else (parse_chinese_integer(yr) or 0)
                out.append(math.floor(base * 12) + 6)
    return out


def _add_parsed_spans(
    text: str, closed_spans: list[tuple[int, int]], open_spans: list[tuple[int, int]]
) -> bool:
    compact = _CJK_DATE_SPACE.sub("", text)
    parsed = parse_month_interval_info(compact, allow_year_lower_bound=True)
    if parsed is not None:
        (open_spans if parsed[2] else closed_spans).append((parsed[0], parsed[1]))
        return True
    found = False
    for match in find_date_ranges(compact):
        parsed = parse_month_interval_info(match.group(0), allow_year_lower_bound=True)
        if parsed is not None:
            (open_spans if parsed[2] else closed_spans).append((parsed[0], parsed[1]))
            found = True
    return found


def _months(quantity: str, unit: str) -> int | Decimal:
    number = Decimal(quantity) if quantity[0].isdigit() else parse_chinese_integer(quantity)
    return (number or 0) * (12 if unit == "年" else 1)


def explicit_required_tenure_months(text: str) -> int | None:
    """只接受明确写成下限的相关经验，供岗位起草提议门槛。"""
    normalized = normalize_source_text(text)
    if (
        not re.search(r"经验|从业年限|工作年限", normalized)
        or re.search(r"优先|加分|更佳|优先考虑", normalized)
        or _NON_TENURE.search(normalized) or _UNCONFIRMED_DURATION.search(normalized)
    ):
        return None
    thresholds = {
        math.ceil(_months(quantity, unit))
        for match in _MINIMUM.finditer(normalized)
        for quantity, unit in [tuple(value for value in match.groups() if value is not None)]
    }
    return next(iter(thresholds)) if len(thresholds) == 1 else None


def remove_unstated_counting(text: str, cited_text: str) -> str:
    """从最低年限判定中移除源文没有规定的累计或连续假设。"""
    def replace(match):
        if match.group() in cited_text:
            return match.group()
        before = text[:match.start()]
        if before.rstrip().endswith(("不要求", "无需", "不限", "不限定", "未规定", "是否", "可以", "可", "允许")):
            return match.group()
        return "具有" if before.endswith("领域") and _MINIMUM.match(text, match.end()) else ""

    return _COUNTING_ASSUMPTION.sub(replace, text)


def minimum_experience_months(criterion: Mapping[str, Any]) -> int | None:
    facts = criterion["evidence_standard"]["required_facts"]
    sources = [ref["quote"] for ref in criterion["source_refs"]]
    texts = [criterion["definition"], *facts, *sources]
    if not any(_EXPERIENCE_TEXT.search(text) for text in texts):
        return None
    thresholds = set()
    for text in texts:
        normalized = normalize_source_text(text)
        for match in _RANGE.finditer(normalized):
            lower, lower_unit, _, upper_unit = match.groups()
            if months := math.ceil(_months(lower, lower_unit or upper_unit)):
                thresholds.add(months)
        normalized = _RANGE.sub(" ", normalized)
        matches = list(_MINIMUM.finditer(normalized)) or list(_TENURE_REQUIREMENT.finditer(normalized))
        for match in matches:
            quantity, unit = (group for group in match.groups() if group is not None)
            if months := math.ceil(_months(quantity, unit)):
                thresholds.add(months)
    return next(iter(thresholds)) if len(thresholds) == 1 else None


def cited_experience_months(
    evidence: Sequence[Mapping[str, Any]], segments: Mapping[str, Mapping[str, Any]],
) -> int:
    grad_exp_ids = {
        seg["experience_id"]
        for seg in segments.values()
        if seg.get("section") == "education"
        and seg.get("experience_id")
        and _GRAD_EDU_RE.search(str(seg.get("text") or ""))
    }
    qualified_ids = set()
    cited_claim_months: list[int] = []
    header_claim_months: list[int] = []
    date_refs = []
    explicit_date_exp_ids = set()
    closed_spans: list[tuple[int, int]] = []
    open_present_spans: list[tuple[int, int]] = []

    for seg in segments.values():
        if seg.get("segment_kind") == "experience_date":
            continue
        sec = seg.get("section")
        if sec in _HEADER_SECTIONS or sec == "work":
            raw_hdr = normalize_source_text(str(seg.get("text") or ""))
            flat_hdr = re.sub(r"(?<=[\u4e00-\u9fff])\s*\n\s*(?=[\u4e00-\u9fff])", "", raw_hdr)
            flat_hdr = re.sub(r"\s*\n\s*", " ", flat_hdr)
            if not _UNCONFIRMED_DURATION.search(flat_hdr) and not _NON_TENURE.search(flat_hdr):
                claim_pat = _HEADER_CLAIM if sec in _HEADER_SECTIONS else _HEADER_COLON_CLAIM
                half_pat = _HEADER_HALF_CLAIM if sec in _HEADER_SECTIONS else _HEADER_COLON_HALF_CLAIM
                for match in claim_pat.finditer(flat_hdr):
                    quantity, unit = (group for group in match.groups() if group is not None)
                    header_claim_months.append(math.floor(_months(quantity, unit)))
                header_claim_months.extend(_extract_half_months(half_pat, flat_hdr))

    for item in evidence:
        ref = item["source_ref"]
        segment = segments[ref["segment_id"]]
        quote = normalize_source_text(ref["quote"])
        seg_text = str(segment.get("text") or "")
        is_grad_edu = segment.get("section") == "education" and (
            segment.get("experience_id") in grad_exp_ids
            or bool(_GRAD_EDU_RE.search(quote))
            or bool(_GRAD_EDU_RE.search(seg_text))
        )
        is_work_quote = bool(_WORK_CONTEXT_RE.search(quote))
        is_pure_undergrad_edu = (
            bool(_UNDERGRAD_EDU_RE.search(seg_text))
            and not bool(_WORK_CONTEXT_RE.search(seg_text))
            and not bool(_GRAD_EDU_RE.search(seg_text))
        )
        is_unknown_work = segment.get("section") == "unknown" and not is_pure_undergrad_edu and (
            bool(_WORK_CONTEXT_RE.search(seg_text)) or bool(_GRAD_EDU_RE.search(seg_text)) or len(evidence) >= 2
        )
        counts_as_exp = segment.get("section") in _EXPERIENCE_SECTIONS or is_grad_edu or is_work_quote or is_unknown_work
        if segment.get("segment_kind") == "experience_date":
            full_date = normalize_source_text(segment["text"])
            if quote and quote in full_date:
                exp_id = segment["experience_id"]
                date_refs.append((exp_id, full_date))
                explicit_date_exp_ids.add(exp_id)
                if counts_as_exp and exp_id:
                    qualified_ids.add(exp_id)
                elif counts_as_exp and not exp_id:
                    _add_parsed_spans(full_date, closed_spans, open_present_spans)
        else:
            if counts_as_exp and segment.get("experience_id"):
                qualified_ids.add(segment["experience_id"])
            flat_quote = re.sub(r"(?<=[\u4e00-\u9fff])\s*\n\s*(?=[\u4e00-\u9fff])", "", quote)
            flat_quote = re.sub(r"\s*\n\s*", " ", flat_quote)
            if not _UNCONFIRMED_DURATION.search(flat_quote) and not _NON_TENURE.search(flat_quote):
                for match in _CLAIM.finditer(flat_quote):
                    quantity, unit = (group for group in match.groups() if group is not None)
                    cited_claim_months.append(math.floor(_months(quantity, unit)))
                cited_claim_months.extend(_extract_half_months(_HALF_CLAIM, flat_quote))
                if counts_as_exp:
                    has_inline_date = _add_parsed_spans(quote, closed_spans, open_present_spans)
                    if has_inline_date and segment.get("experience_id"):
                        explicit_date_exp_ids.add(segment["experience_id"])

    # 若模型已引用某段经历的职责、且该经历下存在唯一 experience_date 且模型未显式引用，则自动关联
    dates_by_exp: dict[str, list[str]] = {}
    for seg in segments.values():
        if seg.get("segment_kind") == "experience_date" and seg.get("experience_id"):
            dates_by_exp.setdefault(seg["experience_id"], []).append(normalize_source_text(seg["text"]))
    for exp_id in qualified_ids - explicit_date_exp_ids:
        unique_dates = dates_by_exp.get(exp_id, [])
        if len(unique_dates) == 1:
            date_refs.append((exp_id, unique_dates[0]))

    for experience_id, quote in date_refs:
        if experience_id in qualified_ids:
            _add_parsed_spans(quote, closed_spans, open_present_spans)

    closed_total = _merge_spans(closed_spans)
    all_spans_total = _merge_spans([*closed_spans, *open_present_spans])
    explicit_months = max(cited_claim_months) if cited_claim_months else 0
    if cited_claim_months:
        self_claim: int | None = max(cited_claim_months)
    elif open_present_spans and header_claim_months:
        self_claim = max(header_claim_months)
    else:
        self_claim = None

    # Guardrail: open-ended `至今` extrapolation must not override a shorter explicit self-reported tenure claim.
    if open_present_spans and self_claim is not None and self_claim < all_spans_total:
        return max(self_claim, closed_total)
    return max(explicit_months, all_spans_total)
