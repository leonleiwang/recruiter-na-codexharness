"""核对草稿保留的替代条件，并定位能证明选择关系的原文范围。"""

import re

from match.resume.quote_location import normalize_source_text

from .source import OR_MARKER_RE, has_substantive_text

OR_REVIEW_KINDS = ("missing_or_group", "single_criterion_or", "cross_criterion_or")
_JOINER = re.compile(r"或者|或|\bor\b", re.I)
_ONE_OF = re.compile(r"满足其一|任一|任选其?一|之一|二选一")
_OPTION_PREFIX = "替代项:"


def _contains(outer, inner):
    return (
        outer["source_id"] == inner["source_id"]
        and outer["start"] <= inner["start"] < inner["end"] <= outer["end"]
    )


def _overlap(left, right):
    return left["source_id"] == right["source_id"] and left["start"] < right["end"] and right["start"] < left["end"]


def _choice_scope(clause, candidate):
    if not _contains(clause, candidate):
        return False
    start = candidate["start"] - clause["start"]
    end = candidate["end"] - clause["start"]
    before, after = clause["quote"][:start], clause["quote"][end:]
    delimiters = (",", "，", ";", "；")
    if has_substantive_text(before, starts_clause=True) and not before.rstrip().endswith(delimiters):
        return False
    if has_substantive_text(after, starts_clause=False) and not after.lstrip().startswith(delimiters):
        return False
    return (
        # A narrowed quote must include every alternative marker in the clause.
        not OR_MARKER_RE.search(normalize_source_text(before + " " + after))
        and bool(_JOINER.search(normalize_source_text(candidate["quote"])))
        # A quote starting with the connector only contains the right-hand branch.
        and not _JOINER.match(normalize_source_text(candidate["quote"]).strip())
    )


def _options(criterion):
    qualifiers = [normalize_source_text(value).strip() for value in criterion["qualifiers"]]
    options = [value[len(_OPTION_PREFIX):].strip() for value in qualifiers if value.startswith(_OPTION_PREFIX)]
    if len(options) < 2 or not all(options) or len({v.casefold() for v in options}) != len(options):
        return []
    return options


def _narrow_to_options(clause, options):
    quote = clause["quote"]
    hits = [list(re.finditer(re.escape(option), quote, re.I)) for option in options]
    if not hits or any(len(matches) != 1 for matches in hits):
        return None
    first = min(matches[0].start() for matches in hits)
    last = max(matches[0].end() for matches in hits)
    left = max(quote.rfind(delimiter, 0, first) for delimiter in "，,；;") + 1
    right = re.search(r"[，,；;]", quote[last:])
    end = last + right.start() if right else len(quote)
    part = quote[left:end].strip()
    start = left + len(quote[left:end]) - len(quote[left:end].lstrip())
    return {**clause, "quote": part, "start": clause["start"] + start, "end": clause["start"] + start + len(part)}


def single_alternatives(criterion, scope):
    options = _options(criterion)
    if not options:
        return []
    quote = normalize_source_text(scope["quote"]).casefold()
    spans = []
    for option in options:
        key = option.casefold()
        start = quote.find(key)
        if start < 0 or quote.find(key, start + len(key)) >= 0:
            return []
        spans.append((start, start + len(key)))
    spans.sort()
    if quote[:spans[0][0]].rstrip().endswith("、") or quote[spans[-1][1]:].lstrip().startswith("、"):
        return []
    for left, right in zip(spans, spans[1:]):
        if left[1] > right[0]:
            return []
        gap = quote[left[1]:right[0]]
        if "、" in gap and has_substantive_text(_JOINER.sub("", gap), starts_clause=False):
            return []
    if not any(left[1] <= marker.start() and marker.end() <= right[0]
               for marker in _JOINER.finditer(quote) for left, right in zip(spans, spans[1:])):
        return []
    standard = criterion["evidence_standard"]

    def states_choice(text):
        text = normalize_source_text(text).casefold() if text else ""
        return bool(_ONE_OF.search(text)) and all(option.casefold() in text for option in options)

    if (
        states_choice(criterion["definition"])
        and states_choice(standard["direct_rule"])
        and any(states_choice(fact) for fact in standard["required_facts"])
    ):
        return options
    return []


def compatible_alternative_members(member_ids, by_id):
    modes = {by_id[cid]["decision_mode"] for cid in member_ids}
    levels = {by_id[cid]["level"] for cid in member_ids}
    return not ({"hard_gate", "preference"}.issubset(modes) or {"must", "preferred"}.issubset(levels))


def classify_alternatives(clause, criteria, groups):
    """返回有原文和口径支撑的单条或跨条方案；其余情况由人工核对。"""
    matches = {}
    for criterion in criteria:
        options = _options(criterion)
        if not options:
            continue
        narrowed = _narrow_to_options(clause, options)
        for scope in (*criterion["source_refs"], narrowed):
            if not scope or not _choice_scope(clause, scope):
                continue
            if not any(_contains(ref, scope) for ref in criterion["source_refs"]):
                continue
            if any(
                other["criterion_id"] != criterion["criterion_id"]
                and any(
                    _contains(scope, ref)
                    or (_overlap(scope, ref) and any(
                        option.casefold() in normalize_source_text(other["definition"]).casefold() for option in options
                    ))
                    for ref in other["source_refs"]
                )
                for other in criteria
            ):
                continue
            covered_options = single_alternatives(criterion, scope)
            if covered_options:
                key = ("single_criterion_or", criterion["criterion_id"])
                if key not in matches or len(scope["quote"]) < len(matches[key][1]["quote"]):
                    matches[key] = (key[0], scope, [criterion["criterion_id"]], covered_options)

    by_id = {row["criterion_id"]: row for row in criteria}
    for group in groups:
        if group["operator"] != "or":
            continue
        members = group["criterion_ids"]
        if not compatible_alternative_members(members, by_id):
            continue
        for scope in group["source_refs"]:
            if not _choice_scope(clause, scope):
                continue
            branches = [
                [ref for ref in by_id[cid]["source_refs"] if _contains(scope, ref) and not _JOINER.search(ref["quote"])]
                for cid in members
            ]
            if any(len(refs) != 1 for refs in branches):
                continue
            spans = sorted((refs[0]["start"], refs[0]["end"]) for refs in branches)
            if any(left[1] > right[0] for left, right in zip(spans, spans[1:])):
                continue
            if not any(_JOINER.search(scope["quote"][left[1] - scope["start"]:right[0] - scope["start"]])
                       for left, right in zip(spans, spans[1:])):
                continue
            if any(
                row["criterion_id"] not in members and any(_overlap(scope, ref) for ref in row["source_refs"])
                for row in criteria
            ):
                continue
            matches[("cross_criterion_or", group["group_id"])] = ("cross_criterion_or", scope, members, [])
    return next(iter(matches.values())) if len(matches) == 1 else None


def prefill_alternative_issue(issue, criteria, groups):
    if issue["kind"] != "missing_or_group" or len(issue["source_refs"]) != 1:
        return issue
    classified = classify_alternatives(issue["source_refs"][0], criteria, groups)
    if not classified:
        return issue
    kind, scope = classified[:2]
    message = (
        "单条判据的定义、必须事实和直接支撑已覆盖所列替代项，请核对适用口径。"
        if kind == "single_criterion_or" else "多条替代判据已预填为「满足其一」组合，请核对成员及原文范围。"
    )
    return {**issue, "kind": kind, "message": message, "source_refs": [scope]}


def has_alternative_risk(scope, criteria, groups, issues=()):
    """存在影响判定口径的结构信号时才生成额外待办。"""
    if any(
        issue["kind"] == "alternative_scope" and any(_overlap(scope, ref) for ref in issue["source_refs"])
        for issue in issues
    ):
        return True
    if any(
        group["operator"] in ("or", "unresolved") and any(_overlap(scope, ref) for ref in group["source_refs"])
        for group in groups
    ):
        return True
    if any(
        _options(row) and any(_overlap(scope, ref) for ref in row["source_refs"])
        for row in criteria
    ):
        return True
    citations = [
        (row["criterion_id"], ref) for row in criteria for ref in row["source_refs"]
        if _contains(scope, ref) and not _JOINER.search(ref["quote"])
    ]
    return any(
        first != second and left["end"] <= scope["start"] + marker.start()
        and scope["start"] + marker.end() <= right["start"]
        for marker in _JOINER.finditer(scope["quote"])
        for first, left in citations for second, right in citations
    )
