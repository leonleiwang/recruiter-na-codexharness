"""Review issue classification and conservative deduplication for Policy 2.0."""

from __future__ import annotations

from collections import Counter
import re

from match.resume.quote_location import normalize_source_text
from match.resume.text_parsing import parse_chinese_integer

SYSTEM_ISSUES = frozenset({"criterion_incomplete", "unmapped_ir_requirement", "unmapped_source_clause", "no_criteria"})
_CROSS_STAGE_KINDS = frozenset({"ambiguous_requirement", "scope_ambiguity", "logic_ambiguity", "logic_mismatch"})
_NOTE_SUFFIX = re.compile(r"[,，.。;； ]*需人工(?:澄清|确认|复核)[.。;； ]*$")
_NUMBER = r"(?:[0-9]+(?:\.[0-9]+)?|[零一二两三四五六七八九十百千]+)"
_COMPARISON = re.compile(
    rf"(?<![\d.])(?:(?P<gte>至少|不少于|不低于)|(?P<gt>超过|大于)|(?P<lte>最多|不超过)|(?P<lt>不足|少于))?\s*"
    rf"(?P<value>{_NUMBER})\s*(?P<unit>年|个?月|篇|人|家|项|次)\s*(?P<suffix>及以上|以上|及以下|以下|起)?"
)
_UNCERTAIN_NUMBER = re.compile(r"(?<=\d)\s*[-~至到—－～]\s*\d|约|左右|近似|不足以|未满")
_TEAM_SCALE = re.compile(rf"(?P<value>{_NUMBER})\s*人(?:体量|规模)")
_ENUMERATED_BOUNDARY = re.compile(r"[。；;]?\s*\n\s*(?:\d+[、.．）)]|[（(]\d+[）)])\s*")
_ONE_OF = re.compile(r"任[一选]|至少[其一1一]|满足其一|二选一|任选其?一|其中之一|以下.{0,12}之一|下列.{0,12}之一|满足一[项条]|择一")
_EDUCATION = re.compile(r"学历|学位")
_WORK = re.compile(r"(?:工作|从业)经验")


def issue_bucket(issue: dict) -> str:
    if issue["severity"] != "blocking":
        return "guidance"
    return "system" if issue["kind"] in SYSTEM_ISSUES else "business"


def issue_counts(issues: list[dict]) -> dict[str, int]:
    counts = Counter(issue_bucket(issue) for issue in issues)
    return {key: counts[key] for key in ("business", "system", "guidance")}


def duplicate_of(issue: dict, original_issues: list[dict]) -> dict | None:
    """Merge only repeated questions with identical meaning and matching source spans."""
    def signature(row):
        text = normalize_source_text(row["message"]).strip()
        return _NOTE_SUFFIX.sub("", text).rstrip(".。;；,， ")
    def covers(a, b):
        return a["source_id"] == b["source_id"] and a["start"] <= b["start"] and b["end"] <= a["end"]

    if issue["kind"] not in _CROSS_STAGE_KINDS or not issue["source_refs"] or not issue["related_ids"]:
        return None
    target_sig = signature(issue)
    for prior in original_issues:
        if (prior["kind"] not in _CROSS_STAGE_KINDS or not prior["source_refs"]
                or issue_bucket(prior) != issue_bucket(issue)):
            continue
        prior_sig = signature(prior)
        same_or_prefix = (
            prior_sig == target_sig
            or (min(len(prior_sig), len(target_sig)) >= 12 and (
                target_sig.startswith(prior_sig) or prior_sig.startswith(target_sig)
            ))
        )
        if not same_or_prefix:
            continue
        if (set(prior["related_ids"]) == set(issue["related_ids"])
                and all(any(covers(q, p) or covers(p, q) for p in prior["source_refs"]) for q in issue["source_refs"])
                and all(any(covers(q, p) or covers(p, q) for q in issue["source_refs"]) for p in prior["source_refs"])):
            return prior
    return None


def _magnitude(text):
    if text == "千":
        return 1000
    return float(text) if text[0].isdigit() else parse_chinese_integer(text)


def _unit_value(value, unit):
    if unit in ("年", "月", "个月"):
        return value * (12 if unit == "年" else 1), "月"
    return value, unit


def correct_comparator(number: dict) -> None:
    """中文原文明示「以上」时，保留包含下界的比较符。"""
    match = _COMPARISON.match(normalize_source_text(number["source_ref"]["quote"]).strip())
    if (number["operator"] == "gt" and number["upper_value"] is None and match
            and not match["gt"] and match["suffix"] in ("及以上", "以上")
            and _magnitude(match["value"]) == number["value"] and match["unit"] == number["unit"]):
        number["operator"] = "gte"


def preserves_number(definition: str, number: dict) -> bool:
    """Recognize unambiguous equivalent quantities without relaxing ranges or scope."""
    normalized = normalize_source_text(definition)
    if normalize_source_text(number["source_ref"]["quote"]) in normalized:
        return True
    if number["operator"] not in ("gte", "gt", "lte", "lt", "eq") or _UNCERTAIN_NUMBER.search(normalized):
        return False
    if number["value"] is None:
        return False
    scope = number.get("scope")
    if scope:
        def comparable(text):
            return re.sub(r"[/／、\s]", "", normalize_source_text(text))
        if comparable(scope) not in comparable(definition):
            return False
    expected = (number["operator"], *_unit_value(number["value"], number["unit"]))
    comparisons = set()
    for match in _COMPARISON.finditer(normalized):
        quantity = _magnitude(match["value"])
        if quantity is None:
            continue
        comparison = next((key for key in ("gte", "gt", "lte", "lt") if match[key]), None)
        suffix = match["suffix"]
        if suffix and comparison:
            return False
        operation = comparison or ("gte" if suffix in ("及以上", "以上", "起") else "lte" if suffix else "eq")
        comparisons.add((operation, *_unit_value(quantity, match["unit"])))
    # Multi-measure definitions need review instead of guessing which bound applies.
    if comparisons == {expected}:
        return True
    if not comparisons and expected[0] == "eq" and expected[2] == "人":
        scales = list(_TEAM_SCALE.finditer(normalized))
        return len(scales) == 1 and _magnitude(scales[0]["value"]) == expected[1]
    return False


def is_independent_education_work_group(group: dict, units: dict, kinds: dict, sources: dict) -> bool:
    """Recognize the narrow case of an OR invented across separately numbered requirements."""
    members = group["member_ids"]
    if (group["operator"] != "or" or len(members) != 2 or group["conditions"] or any(group["qualifiers"].values())
            or {kinds.get(rid) for rid in members} != {"education", "work_experience"}
            or any(rid not in units or len(units[rid]["source_refs"]) != 1 for rid in members)):
        return False
    refs = [units[rid]["source_refs"][0] for rid in members]
    if refs[0]["source_id"] != refs[1]["source_id"]:
        return False
    left, right = sorted(refs, key=lambda ref: ref["start"])
    content = sources[left["source_id"]]["content"]
    if not _ENUMERATED_BOUNDARY.fullmatch(content[left["end"]:right["start"]]):
        return False
    # An explicit choice introduction can apply to a numbered list.
    start_of_line = content.rfind("\n", 0, left["start"]) + 1
    if not re.fullmatch(r"\s*(?:\d+[、.．）)]|[（(]\d+[）)])\s*", content[start_of_line:left["start"]]):
        return False
    return not _ONE_OF.search(content)


def correct_independent_requirement_groups(ir: dict, sources: dict) -> list[dict]:
    units = {unit["requirement_id"]: unit for unit in ir["requirements"]}
    kinds = {}
    for rid, unit in units.items():
        if (unit["clause_type"] != "requirement" or unit["conditions"]
                or unit["explicit_level"] == "preferred" or unit["polarity"] != "affirmative"):
            continue
        quote = unit["source_text"]
        if _EDUCATION.search(quote) and not _WORK.search(quote):
            kinds[rid] = "education"
        elif _WORK.search(quote) and not _EDUCATION.search(quote):
            kinds[rid] = "work_experience"
    corrections = []
    for group in ir["logic_groups"]:
        if not is_independent_education_work_group(group, units, kinds, sources):
            continue
        group["operator"] = "and"
        resolved = []
        for issue in ir["issues"]:
            message = issue["message"]
            if (issue["kind"] == "logic_ambiguity" and group["group_id"] in issue["related_ids"]
                    and set(issue["related_ids"]) <= {group["group_id"], *group["member_ids"]}
                    and "学历" in message and "经验" in message and "并列" in message
                    and not re.search(r"累计|年限作用域|范围冲突", message)):
                resolved.append(dict(issue))
                issue.update(severity="warning", message="已按 JD 独立编号保留学历与经验为并列要求。")
        corrections.append({"group_id": group["group_id"], "previous_operator": "or", "operator": "and",
                            "reason": "学历和经验分别列为独立编号条款，经验方向的或不跨条款。",
                            "resolved_issues": resolved})
    return corrections


def interview_evidence_standard(definition: str) -> dict:
    """A non-automated evidence boundary when interview is already the sole channel."""
    return {
        "required_facts": [f"面试中核实与「{definition.rstrip('。')}」直接相关的本人行为和具体事例。"],
        "partial_rule": "泛泛自评或缺少本人职责、行动和情境的事例，仅供面试追问。",
        "contradiction_rule": "已核实的具体事实明确与该要求冲突才构成反证，未提及或尚未核实不构成反证。",
    }
