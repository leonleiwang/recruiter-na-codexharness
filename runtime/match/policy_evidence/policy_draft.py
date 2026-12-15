"""JD + 岗位画像 → 可人工审批的 Policy 草稿生成（§5 / §6 / §10）。"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from pathlib import Path
import re
from typing import Any

from match.llm.providers import StructuredModel
from match.resume.quote_location import normalize_source_text

from .alternatives import has_alternative_risk, prefill_alternative_issue
from .config import RunConfig, invoke_structured_model
from .contracts import (
    FULL_POLICY_DRAFT_SCHEMA_VERSION,
    FULL_POLICY_REVIEW_SCHEMA_VERSION,
    FULL_POLICY_SCHEMA_VERSION,
    POLICY_BACKGROUND_FIELDS,
    POLICY_INDEX_NAMES,
    POLICY_DRAFT_SCHEMA_VERSION,
    POLICY_REVIEW_SCHEMA_VERSION,
    POLICY_SCHEMA_VERSION,
    POLICY_V2_SCHEMA_VERSION,
    PolicyEvidenceError,
    canonical_json,
    compute_draft_hash,
    generate_opaque_id,
    validate_opaque_id,
    validate_policy_draft,
)
from .experience import explicit_required_tenure_months, remove_unstated_counting
from .prompts import (
    FULL_POLICY_DRAFT_MODEL_SCHEMA,
    FULL_POLICY_DRAFT_PROMPT_VERSION,
    FULL_POLICY_DRAFT_TASK,
    POLICY_DRAFT_MODEL_SCHEMA,
    POLICY_DRAFT_PROMPT_VERSION,
    POLICY_DRAFT_TASK,
)
from .source import (
    OR_MARKER_RE,
    contains_sensitive_text,
    has_substantive_text,
    locate_source_ref,
    prepare_source_bundle,
    uncovered_spans,
)
from .policy_v2_builder import POLICY_V2_DRAFT_SCHEMA_VERSION, build_policy_v2_draft

_MODEL_CRIT_KEYS = frozenset({
    "local_ref",
    "name",
    "dimension",
    "definition",
    "level",
    "decision_mode",
    "action",
    "object",
    "qualifiers",
    "evidence_standard",
    "source_quotes",
})
_MODEL_GROUP_KEYS = frozenset({"operator", "member_refs", "source_quotes", "rationale"})
_MODEL_ISSUE_KEYS = frozenset({"kind", "message", "source_quotes"})
_MODEL_QUOTE_KEYS = frozenset({"source_id", "quote"})
_JD_ORDINAL = re.compile(r"^\s*(\d+)\.(?=\S)")


def _jd_requirement_quotes(criteria, clauses):
    requirements = [clause for clause in clauses if clause["source_kind"] == "jd" and clause["section"] == "requirement"]
    numbered = [(clause, match) for clause in requirements if (match := _JD_ORDINAL.match(clause["text"]))]
    ordinals = {}
    if (
        len(numbered) >= 2
        and [int(match[1]) for _, match in numbered] == list(range(1, len(numbered) + 1))
        and any(not clause["text"][match.end()].isdigit() for clause, match in numbered)
    ):
        ordinals = {(clause["source_id"], clause["start"]): match.end() for clause, match in numbered}
    for criterion in criteria:
        yield criterion, [
            ref["quote"][ordinals.get((ref["source_id"], ref["start"]), 0):]
            for ref in criterion["source_refs"]
            if any(
                clause["source_id"] == ref["source_id"] and clause["start"] <= ref["start"] and ref["end"] <= clause["end"]
                for clause in requirements
            )
        ]


def _propose_experience_gates(criteria, clauses, issues, policy_id):
    ids = []
    for criterion, quotes in _jd_requirement_quotes(criteria, clauses):
        if (
            criterion["dimension"] != "experience" or criterion["level"] != "must"
            or criterion["decision_mode"] not in ("resume_evidence", "hard_gate")
            or criterion["group_id"] is not None
        ):
            continue
        minimum = explicit_required_tenure_months(criterion["definition"])
        supported = {value for quote in quotes if (value := explicit_required_tenure_months(quote))}
        if not minimum or supported != {minimum}:
            continue
        standard = criterion["evidence_standard"]
        rule_thresholds = {
            value for text in (*standard["required_facts"], standard["direct_rule"])
            if text and (value := explicit_required_tenure_months(text))
        }
        if rule_thresholds != {minimum}:
            continue
        criterion["decision_mode"] = "hard_gate"
        ids.append(criterion["criterion_id"])
        citations = " ".join(ref["quote"] for ref in criterion["source_refs"])
        count_fields = [
            (criterion, "definition"), (standard, "direct_rule"), (standard, "partial_rule"), (standard, "contradiction_rule"),
        ]
        changed = False
        for item, field in count_fields:
            if item[field]:
                revised = remove_unstated_counting(item[field], citations)
                changed |= revised != item[field]
                item[field] = revised
        facts = [remove_unstated_counting(fact, citations) for fact in standard["required_facts"]]
        changed |= facts != standard["required_facts"]
        if changed:
            standard["required_facts"] = facts
            refs = criterion["source_refs"]
            message = "原文明确最低经验年限，但未规定被预填的计时方式。累计、连续和实习计入口径由 HR 确认。"
            existing = next((issue for issue in issues if issue["kind"] == "ambiguity"
                             and any(term in issue["message"] for term in ("累计", "连续", "实习", "年限口径"))
                             and any(
                                 ref["source_id"] == other["source_id"]
                                 and ref["start"] < other["end"] and other["start"] < ref["end"]
                                 for ref in refs for other in issue["source_refs"]
                             )), None)
            if existing:
                existing["message"] = f"{existing['message']} {message}"
            else:
                issues.append({
                    "issue_id": generate_opaque_id("ISS", [policy_id, criterion["criterion_id"], "tenure_counting"]),
                    "kind": "ambiguity", "message": message, "source_refs": list(refs),
                })
    return ids
_MODEL_EXAMPLE_KEYS = frozenset({"text", "relation", "rationale"})


def _locate_quote_list(
    raw_quotes: Any,
    sources_by_id: Mapping[str, Mapping[str, Any]],
    allowed_ranges_by_source: Mapping[str, list[tuple[int, int]]],
    *,
    non_empty: bool,
    label: str,
) -> list[dict[str, Any]]:
    if not isinstance(raw_quotes, list) or (non_empty and not raw_quotes):
        raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"{label}.source_quotes 必须是非空数组")
    refs: list[dict[str, Any]] = []
    for idx, q in enumerate(raw_quotes):
        if not isinstance(q, Mapping) or set(q.keys()) != _MODEL_QUOTE_KEYS:
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"{label}.source_quotes[{idx}] 结构非法")
        ref = locate_source_ref(sources_by_id, str(q["source_id"]), q["quote"])
        allowed = allowed_ranges_by_source.get(ref["source_id"], [])
        if not any(c_start <= ref["start"] and ref["end"] <= c_end for c_start, c_end in allowed):
            raise PolicyEvidenceError(
                "SOURCE_INVALID",
                f"{label}.source_quotes[{idx}] 引用了未获准送模或已隔离的来源区间",
            )
        refs.append(ref)
    return refs


def prepare_policy_draft(
    jd: str | Mapping[str, Any],
    profile: str | Mapping[str, Any] | None = None,
    *,
    role_id: str,
    role_name: str | None = None,
    policy_id: str | None = None,
    profile_id: str | None = None,
    department: str | None = None,
    base_version: int | None = None,
    full_policy: bool = False,
    schema_version: str | None = None,
    artifact_dir: str | Path | None = None,
    model: StructuredModel | None = None,
    config: RunConfig | None = None,
) -> dict[str, Any]:
    """根据授权的 JD 与可选画像，调用受控模型起草待人工审批的 Policy 草稿。

    服务端负责：
    - 生成所有不透明 ID（policy_id / draft_id / criterion_id / group_id / issue_id / example_id）
    - 通过程序定位器计算精确 Unicode [start, end) 坐标与来源 hash
    - 强制 review_status='pending'，模型不得自称已审批
    """
    if schema_version in ("2.0", POLICY_V2_SCHEMA_VERSION, POLICY_V2_DRAFT_SCHEMA_VERSION):
        if full_policy:
            raise PolicyEvidenceError("SCHEMA_INVALID", "Policy 2.0 与 full_policy 的 1.1 选择冲突")
        return build_policy_v2_draft(
            jd, profile, role_id=role_id, role_name=role_name, policy_id=policy_id, profile_id=profile_id,
            department=department, base_version=base_version, model=model, config=config, artifact_dir=artifact_dir,
        )["draft"]
    if schema_version in ("1.1", FULL_POLICY_SCHEMA_VERSION, FULL_POLICY_DRAFT_SCHEMA_VERSION):
        full_policy = True
    elif schema_version is not None and (full_policy or schema_version not in
                                          ("1.0", POLICY_SCHEMA_VERSION, POLICY_DRAFT_SCHEMA_VERSION)):
        raise PolicyEvidenceError("SCHEMA_INVALID", "Policy 草稿 Schema 未知或与 full_policy 冲突")
    if artifact_dir is not None:
        raise PolicyEvidenceError("SCHEMA_INVALID", "artifact_dir 仅适用于 Policy 2.0 草稿")
    valid_role_id = validate_opaque_id(role_id, "role_id")
    if base_version is not None and (type(base_version) is not int or base_version < 1):
        raise PolicyEvidenceError("SCHEMA_INVALID", "base_version 必须为 null 或 >= 1 的整数")

    resolved_role_name = role_name
    if not resolved_role_name and isinstance(jd, Mapping):
        for key in ("role_name", "title", "job_name"):
            val = jd.get(key)
            if isinstance(val, str) and val.strip():
                resolved_role_name = val.strip()
                break
    if not resolved_role_name:
        resolved_role_name = valid_role_id

    resolved_profile_id = profile_id
    if resolved_profile_id is None and isinstance(profile, Mapping):
        raw_pid = profile.get("profile_id")
        if isinstance(raw_pid, str) and raw_pid.strip():
            resolved_profile_id = raw_pid.strip()

    policy_profile_id = resolved_profile_id if full_policy else profile_id
    valid_policy_id = (
        validate_opaque_id(policy_id, "policy_id")
        if policy_id is not None
        else generate_opaque_id("POL", [valid_role_id, policy_profile_id or ""])
    )
    schema_version = FULL_POLICY_DRAFT_SCHEMA_VERSION if full_policy else POLICY_DRAFT_SCHEMA_VERSION
    bundle = prepare_source_bundle(jd, profile)
    sources = bundle["sources"]
    sources_by_id = {s["source_id"]: s for s in sources}

    cfg = config or RunConfig(
        provider_id=getattr(model, "provider_id", "offline") if model is not None else "offline",
        model_id=getattr(model, "model_id", "offline") if model is not None else "offline",
        model_version=getattr(model, "model_version", None) if model is not None else None,
        prompt_version=FULL_POLICY_DRAFT_PROMPT_VERSION if full_policy else POLICY_DRAFT_PROMPT_VERSION,
        schema_version=schema_version,
    )

    # 送模 payload 统一数据边界：不发送原始全文、不发送原始 source_path，并对所有外发元数据做敏感信息筛选
    allowed_ranges_by_source: dict[str, list[tuple[int, int]]] = {}
    criterion_ranges_by_source: dict[str, list[tuple[int, int]]] = {}
    for cl in bundle["clauses"]:
        source_id = cl["source_id"]
        interval = (cl["start"], cl["end"])
        allowed_ranges_by_source.setdefault(source_id, []).append(interval)
        if not full_policy or cl["section"] != "background":
            criterion_ranges_by_source.setdefault(source_id, []).append(interval)

    outbound_role_name = valid_role_id if contains_sensitive_text(resolved_role_name) else resolved_role_name
    outbound_profile_id = (
        None
        if resolved_profile_id is None or contains_sensitive_text(resolved_profile_id)
        else resolved_profile_id
    )

    payload = {
        "role_id": valid_role_id,
        "role_name": outbound_role_name,
        "profile_id": outbound_profile_id,
        "sources": [
            {
                "source_id": s["source_id"],
                "kind": s["kind"],
            }
            for s in sources
        ],
        "clauses": [
            {
                "clause_id": cl["clause_id"],
                "source_id": cl["source_id"],
                "source_kind": cl["source_kind"],
                "section": cl["section"],
                "text": normalize_source_text(cl["text"]),
            }
            for cl in bundle["clauses"]
        ],
    }
    if contains_sensitive_text(canonical_json(payload)):
        raise PolicyEvidenceError("SOURCE_INVALID", "送模 payload 仍包含未脱敏敏感信息，已阻断发送")

    task = FULL_POLICY_DRAFT_TASK if full_policy else POLICY_DRAFT_TASK
    model_schema = FULL_POLICY_DRAFT_MODEL_SCHEMA if full_policy else POLICY_DRAFT_MODEL_SCHEMA
    prompt_version = FULL_POLICY_DRAFT_PROMPT_VERSION if full_policy else cfg.prompt_version
    parsed, _meta = invoke_structured_model(model, task, payload, model_schema, cfg)

    if set(parsed) != set(model_schema["required"]):
        raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", "草稿模型响应的顶层字段与 schema 不匹配")

    raw_criteria = parsed["criteria"]
    raw_groups = parsed["groups"]
    raw_issues = parsed["issues"]
    if not isinstance(raw_criteria, list) or not isinstance(raw_groups, list) or not isinstance(raw_issues, list):
        raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", "criteria / groups / issues 必须均为数组")

    proposed_criteria: list[dict[str, Any]] = []
    local_ref_to_cid: dict[str, str] = {}

    for idx, item in enumerate(raw_criteria):
        if not isinstance(item, Mapping) or set(item.keys()) != _MODEL_CRIT_KEYS:
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"criteria[{idx}] 字段不匹配")
        local_ref = item["local_ref"]
        if not isinstance(local_ref, str) or not local_ref.strip():
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"criteria[{idx}].local_ref 必须是非空字符串")
        if local_ref in local_ref_to_cid:
            raise PolicyEvidenceError("DUPLICATE_CRITERION", f"模型返回重复 local_ref: {local_ref}")

        source_refs = _locate_quote_list(
            item["source_quotes"], sources_by_id, criterion_ranges_by_source,
            non_empty=True, label=f"criteria[{idx}]",
        )

        raw_std = item["evidence_standard"]
        if not isinstance(raw_std, Mapping):
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"criteria[{idx}].evidence_standard 必须是对象")
        raw_examples = raw_std.get("examples")
        if not isinstance(raw_examples, list):
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"criteria[{idx}].evidence_standard.examples 必须是数组")

        examples: list[dict[str, Any]] = []
        for ex_idx, ex in enumerate(raw_examples):
            if not isinstance(ex, Mapping) or set(ex.keys()) != _MODEL_EXAMPLE_KEYS:
                raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"criteria[{idx}].examples[{ex_idx}] 字段不匹配")
            examples.append({
                "example_id": f"EX-{idx + 1:02d}-{ex_idx + 1:02d}",
                "text": ex["text"],
                "relation": ex["relation"],
                "rationale": ex["rationale"],
            })

        cid = generate_opaque_id("CR", [valid_policy_id, idx, local_ref, source_refs])
        local_ref_to_cid[local_ref] = cid
        proposed_criteria.append({
            "criterion_id": cid,
            "name": item["name"],
            "dimension": item["dimension"],
            "definition": item["definition"],
            "level": item["level"],
            "decision_mode": item["decision_mode"],
            "action": item["action"],
            "object": item["object"],
            "qualifiers": item["qualifiers"],
            "evidence_standard": {
                "required_facts": raw_std.get("required_facts"),
                "allowed_evidence_kinds": raw_std.get("allowed_evidence_kinds"),
                "direct_rule": raw_std.get("direct_rule"),
                "partial_rule": raw_std.get("partial_rule"),
                "related_rule": raw_std.get("related_rule"),
                "contradiction_rule": raw_std.get("contradiction_rule"),
                "examples": examples,
            },
            "source_refs": source_refs,
            "group_id": None,
            "external_capability_id": None,
            "review_status": "pending",
            "revision_note": None,
        })

    crit_by_id = {c["criterion_id"]: c for c in proposed_criteria}
    proposed_groups: list[dict[str, Any]] = []
    for g_idx, grp in enumerate(raw_groups):
        if not isinstance(grp, Mapping) or set(grp.keys()) != _MODEL_GROUP_KEYS:
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"groups[{g_idx}] 字段不匹配")
        member_refs = grp["member_refs"]
        if not isinstance(member_refs, list) or len(member_refs) < 2:
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"groups[{g_idx}].member_refs 至少需要 2 项")
        cids: list[str] = []
        for mref in member_refs:
            if mref not in local_ref_to_cid:
                raise PolicyEvidenceError("UNKNOWN_CRITERION", f"groups[{g_idx}] 引用了未知 local_ref: {mref!r}")
            cids.append(local_ref_to_cid[mref])

        g_refs = _locate_quote_list(
            grp["source_quotes"], sources_by_id, criterion_ranges_by_source,
            non_empty=True, label=f"groups[{g_idx}]",
        )
        gid = generate_opaque_id("GRP", [valid_policy_id, g_idx, grp["operator"], cids])
        for cid in cids:
            if crit_by_id[cid]["group_id"] is not None:
                raise PolicyEvidenceError("UNRESOLVED_GROUP", f"判据 {cid} 跨多个组合，需人工拆解确认")
            crit_by_id[cid]["group_id"] = gid
        proposed_groups.append({
            "group_id": gid,
            "operator": grp["operator"],
            "criterion_ids": cids,
            "source_refs": g_refs,
            "rationale": grp["rationale"],
        })

    issues: list[dict[str, Any]] = list(bundle["issues"])
    seen_iids = {i["issue_id"] for i in issues}
    for i_idx, issue in enumerate(raw_issues):
        if not isinstance(issue, Mapping) or set(issue.keys()) != _MODEL_ISSUE_KEYS:
            raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"issues[{i_idx}] 字段不匹配")
        i_refs = _locate_quote_list(
            issue["source_quotes"], sources_by_id, allowed_ranges_by_source,
            non_empty=False, label=f"issues[{i_idx}]",
        )
        iid = generate_opaque_id("ISS", [valid_policy_id, i_idx, issue["kind"], issue["message"], i_refs])
        if iid in seen_iids:
            iid = generate_opaque_id("ISS", [iid, i_idx])
        seen_iids.add(iid)
        issues.append({
            "issue_id": iid,
            "kind": issue["kind"],
            "message": issue["message"],
            "source_refs": i_refs,
        })

    # 普通模型 issue 不能代替漏抽项的处理，后者在冻结时须有判据或排除记录。
    def merge_followups(ref, kinds):
        merged = []
        for issue in list(issues):
            source_refs = issue["source_refs"]
            if issue["kind"] in kinds and source_refs and all(
                item["source_id"] == ref["source_id"] and ref["start"] <= item["start"] < item["end"] <= ref["end"]
                for item in source_refs
            ):
                merged.append(issue["message"])
                issues.remove(issue)
        return " ".join(dict.fromkeys(merged))

    covered_refs: list[dict[str, Any]] = []
    for crit in proposed_criteria:
        covered_refs.extend(crit["source_refs"])
    for grp in proposed_groups:
        covered_refs.extend(grp["source_refs"])
    for cl in bundle["clauses"]:
        if cl["section"] == "background":
            continue
        cl_sid = cl["source_id"]
        cl_start, cl_end = cl["start"], cl["end"]
        src_doc = sources_by_id[cl_sid]
        if (
            full_policy and cl["source_kind"] == "jd" and cl["section"] == "unspecified"
            and not src_doc["content"][:cl_start].strip()
            and normalize_source_text(cl["text"]).strip() == normalize_source_text(resolved_role_name).strip()
        ):
            continue
        overlaps = [
            (ref["start"], ref["end"])
            for ref in covered_refs
            if ref["source_id"] == cl_sid and ref["start"] < cl_end and cl_start < ref["end"]
        ]
        if not overlaps:
            uncovered_ref = {
                "source_id": cl_sid,
                "source_hash": src_doc["content_sha256"],
                "start": cl_start,
                "end": cl_end,
                "quote": src_doc["content"][cl_start:cl_end],
            }
            iid = generate_opaque_id("ISS", [valid_policy_id, "uncovered_clause", cl_sid, cl_start, cl_end])
            if iid in seen_iids:
                iid = generate_opaque_id("ISS", [iid, len(issues)])
            seen_iids.add(iid)
            message = f"来源条款未被判据或问题覆盖（section={cl['section']}），请人工补充判据或明确排除。"
            if full_policy:
                detail = merge_followups(uncovered_ref, ("role_boundary", "alternative_scope", "missing_or_group"))
                message = f"来源条款尚无对应判据（section={cl['section']}），请确认是否补充判据或排除。"
                if detail:
                    message = f"{message} {detail}"
            issues.append({
                "issue_id": iid,
                "kind": "uncovered_clause",
                "message": message,
                "source_refs": [uncovered_ref],
            })
            if full_policy:
                continue
        else:
            for g_start, g_end in uncovered_spans(cl_start, cl_end, overlaps):
                raw_gap = src_doc["content"][g_start:g_end]
                gap_for_coverage = OR_MARKER_RE.sub("", raw_gap) if full_policy else raw_gap
                if has_substantive_text(gap_for_coverage, starts_clause=g_start == cl_start):
                    # 去掉残余片段首尾空白以得到干净引用区间
                    g_lead = len(raw_gap) - len(raw_gap.lstrip())
                    g_trail = len(raw_gap) - len(raw_gap.rstrip())
                    rs = g_start + g_lead
                    re_ = g_end - g_trail
                    gap_ref = {
                        "source_id": cl_sid,
                        "source_hash": src_doc["content_sha256"],
                        "start": rs,
                        "end": re_,
                        "quote": src_doc["content"][rs:re_],
                    }
                    iid = generate_opaque_id("ISS", [valid_policy_id, "uncovered_clause", cl_sid, rs, re_])
                    if iid in seen_iids:
                        iid = generate_opaque_id("ISS", [iid, len(issues)])
                    seen_iids.add(iid)
                    issues.append({
                        "issue_id": iid,
                        "kind": "uncovered_clause",
                        "message": f"复合条款存在未覆盖的独立要求片段（section={cl['section']}），请人工补充判据或明确排除。",
                        "source_refs": [gap_ref],
                    })

        if OR_MARKER_RE.search(normalize_source_text(cl["text"])):
            legacy_group_present = not full_policy and any(
                grp["operator"] in ("or", "unresolved")
                and any(
                    ref["source_id"] == cl_sid and ref["start"] < cl_end and cl_start < ref["end"]
                    for ref in grp["source_refs"]
                )
                for grp in proposed_groups
            )
            if legacy_group_present:
                continue
            or_ref = {
                "source_id": cl_sid,
                "source_hash": src_doc["content_sha256"],
                "start": cl_start,
                "end": cl_end,
                "quote": src_doc["content"][cl_start:cl_end],
            }
            iid = generate_opaque_id("ISS", [valid_policy_id, "missing_or_group", cl_sid, cl_start, cl_end])
            if iid in seen_iids:
                iid = generate_opaque_id("ISS", [iid, len(issues)])
            seen_iids.add(iid)
            issue = {
                "issue_id": iid, "kind": "missing_or_group",
                "message": "原文含「或」。请确认替代范围，以及应放在单条判据内还是由多条判据组成组合。",
                "source_refs": [or_ref],
            }
            if full_policy:
                issue = prefill_alternative_issue(issue, proposed_criteria, proposed_groups)
                if issue["kind"] == "missing_or_group" and not has_alternative_risk(
                    or_ref, proposed_criteria, proposed_groups, issues,
                ):
                    continue
                detail = merge_followups(issue["source_refs"][0], ("alternative_scope",))
                if detail:
                    issue["message"] = f"{issue['message']} {detail}"
            issues.append(issue)

    full_policy_fields: dict[str, Any] = {}
    if full_policy:
        proposed_experience_gates = _propose_experience_gates(proposed_criteria, bundle["clauses"], issues, valid_policy_id)
        for field in POLICY_BACKGROUND_FIELDS:
            background = parsed[field]
            label = f"proposed_{field}"
            if background is None:
                full_policy_fields[label] = None
                continue
            if not isinstance(background, Mapping) or set(background) != {"text", "source_quotes"}:
                raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"{field} 必须为带引文的背景对象或 null")
            text = background["text"]
            if not isinstance(text, str) or not text.strip() or contains_sensitive_text(text):
                raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"{field}.text 必须为非空且已脱敏的文本")
            refs = _locate_quote_list(
                background["source_quotes"], sources_by_id, allowed_ranges_by_source,
                non_empty=True, label=field,
            )
            full_policy_fields[label] = {"text": text, "source_refs": refs}

        for prefix in POLICY_INDEX_NAMES:
            refs_field = f"{prefix}_refs"
            local_refs = parsed[refs_field]
            if not isinstance(local_refs, list) or any(
                not isinstance(ref, str) or ref not in local_ref_to_cid for ref in local_refs
            ):
                raise PolicyEvidenceError("MODEL_INVALID_OUTPUT", f"{refs_field} 必须为已生成的判据 local_ref 数组")
            criterion_ids = [local_ref_to_cid[ref] for ref in local_refs]
            if prefix == "hard_filter":
                criterion_ids.extend(cid for cid in proposed_experience_gates if cid not in criterion_ids)
            full_policy_fields[f"proposed_{prefix}_ids"] = criterion_ids

    draft_id = generate_opaque_id(
        "DRF",
        [valid_policy_id, base_version, bundle["source_bundle_sha256"], prompt_version, cfg.model_id],
    )
    draft: dict[str, Any] = {
        "schema_version": schema_version,
        "draft_id": draft_id,
        "policy_id": valid_policy_id,
        "base_version": base_version,
        "role_id": valid_role_id,
        "role_name": resolved_role_name,
        "profile_id": resolved_profile_id,
        "department": department,
        "sources": sources,
        "proposed_criteria": proposed_criteria,
        "proposed_groups": proposed_groups,
        "issues": issues,
        "draft_sha256": "",
        "build_provenance": {
            "provider": cfg.provider_id,
            "model_id": cfg.model_id,
            "model_version": cfg.model_version,
            "prompt_version": prompt_version,
            "source_bundle_sha256": bundle["source_bundle_sha256"],
        },
        "state": "pending_review",
        **full_policy_fields,
    }
    draft["draft_sha256"] = compute_draft_hash(draft)
    return validate_policy_draft(draft, verify_hash=True)


def build_review_template(
    draft: Mapping[str, Any],
    *,
    reviewed_by: str = "REPLACE_WITH_REVIEWER_ID",
    jd_ir: Mapping[str, Any] | None = None,
    validation: Mapping[str, Any] | None = None,
    review_kind: str | None = None,
) -> dict[str, Any]:
    """根据已校验的 PolicyDraft 生成对应版本的待人工确认审批模板。

    模板所有决策默认为 pending、reviewed_at 为 null，未经人工实际编辑签批无法直接冻结。
    """
    if isinstance(draft, Mapping) and draft.get("schema_version") == POLICY_V2_DRAFT_SCHEMA_VERSION:
        from .policy_v2_review import build_v2_review_template

        return build_v2_review_template(draft, jd_ir, validation, review_kind=review_kind, reviewed_by=reviewed_by)
    valid_draft = validate_policy_draft(draft)
    full_policy = valid_draft["schema_version"] == FULL_POLICY_DRAFT_SCHEMA_VERSION
    decisions: list[dict[str, Any]] = []
    for crit in valid_draft["proposed_criteria"]:
        decisions.append({
            "criterion_id": crit["criterion_id"],
            "action": "pending",
            "revised_criterion": None,
            "reason": None,
        })

    group_decisions: list[dict[str, Any]] = []
    for grp in valid_draft["proposed_groups"]:
        group_decisions.append({
            "group_id": grp["group_id"],
            "action": "pending",
            "revised_group": None,
            "reason": None,
        })

    issue_resolutions: list[dict[str, Any]] = [
        {
            "issue_id": issue["issue_id"],
            "action": "pending",
            "reason": "请填写人工核实结论",
            "source_refs": list(issue["source_refs"]),
        }
        for issue in valid_draft["issues"]
    ]

    full_policy_fields: dict[str, Any] = {}
    if full_policy:
        full_policy_fields["background_decisions"] = {
            field: {
                "action": "pending",
                "background": deepcopy(valid_draft[f"proposed_{field}"]),
                "reason": None,
            }
            for field in POLICY_BACKGROUND_FIELDS
        }
        for name in POLICY_INDEX_NAMES:
            full_policy_fields[f"{name}_review"] = {
                "action": "pending",
                "criterion_ids": list(valid_draft[f"proposed_{name}_ids"]),
                "reason": None,
            }

    return {
        "schema_version": FULL_POLICY_REVIEW_SCHEMA_VERSION if full_policy else POLICY_REVIEW_SCHEMA_VERSION,
        "draft_id": valid_draft["draft_id"],
        "draft_sha256": valid_draft["draft_sha256"],
        "reviewed_by": reviewed_by,
        "decisions": decisions,
        "group_decisions": group_decisions,
        "issue_resolutions": issue_resolutions,
        "added_criteria": [],
        "added_groups": [],
        "reviewed_at": None,
        **full_policy_fields,
    }
