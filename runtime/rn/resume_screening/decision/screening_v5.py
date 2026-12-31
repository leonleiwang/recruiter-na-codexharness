"""Recruiter-Na v5 Candidate Decision screening service.

This is the active candidate-screening path for v5. It deliberately contains
no formal candidate score calculation. LLM output is semantic evidence only;
final pass/fail and recommendation ordering are deterministic Python.
"""
from __future__ import annotations

import json
import copy
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from match.policy_evidence import RunConfig, review_document
from match.policy_evidence.contracts import compute_snapshot_hash
from match.policy_evidence.policy_v2_runtime import V2_REVIEW_PROMPT_VERSION
from match.policy_evidence.recall_queries import load_recall_queries
from rn.resume_screening.decision.candidate_decision_v5 import decide_candidate, recommendation_order_key
from rn.resume_screening.decision.tiering import assign_candidate_tiers
from rn.resume_screening.decision.criteria_adapter_v5 import build_actual_criteria, load_inspection_technician_policy, supports_inspection_technician
from rn.resume_screening.decision.decision_evidence_evaluator import DecisionEvidenceEvaluator, validate_decision_evidence_contract
from rn.resume_screening.decision.evidence_grounding import repair_decision_grounding, validate_decision_grounding
from rn.resume_screening.decision.job_contract_v3 import normalize_resume_facts
from rn.resume_screening.decision.policy_decision_adapter import build_document_input_from_resume, decide_from_policy_report
from rn.resume_screening.decision.label_condenser import condense_criterion_labels, fallback_short_label
from rn.resume_screening.decision.policy_model_bridge import FallbackStructuredModel
from rn.resume_screening.decision.policy_registry import PolicyRegistry, PolicyRoute
from rn.resume_screening.decision.vector_recall import vector_recall
from rn.progress import emit_progress
from rn.resume_screening.analysis.jd_card_tags import match_jd_card_tags

ROOT = Path(__file__).resolve().parents[4]


class UnsupportedScreeningPolicy(RuntimeError):
    def __init__(self, code: str = "SCREENING_POLICY_UNSUPPORTED_ROLE"):
        super().__init__(code)
        self.code = code


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _profile_for_request(request: dict[str, Any], profile_repo: Any) -> Any | None:
    match = (request.get("request") or {}).get("profile_match") or {}
    if match.get("status") != "MATCHED":
        return None
    pid = str(match.get("profile_id") or "")
    return profile_repo.get(pid) if pid and hasattr(profile_repo, "get") else None


def _matches_city(row: dict[str, Any], city: str) -> bool:
    """候选人现居地或期望城市是否命中政策声明的硬性城市。

    只用于「池内优先排序」，不做排除：外地候选人仍然保留在池里（可能被补位），
    但不会挤掉本地候选人进 LLM 评估的名额。
    """
    if not city:
        return False
    for key in ("location", "expected_location", "current_city", "expected_city"):
        if city in str(row.get(key) or ""):
            return True
    return False


def _recommendation_reasons(criteria: dict[str, Any], assessment: dict[str, Any], decision: dict[str, Any]) -> list[str]:
    out: list[str] = []
    defs = {str(x.get("criterion_id") or ""): x for x in (criteria.get("criteria") or [])}
    for signal in decision.get("preference_signals") or []:
        cid = str(signal.get("criterion_id") or "")
        definition = defs.get(cid) or {}
        # 特质项（抗压/细心/责任心/积极主动/持续学习）的结论只能在面试中确认，
        # 不能作为"为什么推荐这个人"的理由进推荐依据；它仍然可能进面试重点。
        if definition.get("dimension") == "trait":
            continue
        text = str(signal.get("evidence") or signal.get("reason") or "").strip()
        label = str(signal.get("item") or "加分项")
        rendered = f"{label}：{text}" if text else label
        if rendered not in out:
            out.append(rendered)
    for row in assessment.get("criteria_assessments") or []:
        cid = str(row.get("criterion_id") or "")
        definition = defs.get(cid) or {}
        # 推荐依据只能由简历能确凿支撑的能力/经历/资格给出：
        # - trait 一律不进；
        # - 非 resume_evidence（interview_verify/hard_gate）也不进。
        if definition.get("dimension") == "trait" or definition.get("decision_mode") != "resume_evidence":
            continue
        if row.get("criterion_result") != "satisfied" or row.get("evidence_status") != "confirmed":
            continue
        evidence = row.get("evidence") or []
        quote = str((evidence[0] if evidence else {}).get("text") or "").strip()
        label = str(definition.get("name") or cid)
        rendered = f"{label}：{quote}" if quote else label
        if rendered not in out:
            out.append(rendered)
    return out[:4]


def evaluate_candidate_v5(
    resume: dict[str, Any], *, request: dict[str, Any], profile: Any | None,
    evaluator: Any | None = None, criteria: dict[str, Any] | None = None,
    trace_dir: str | Path | None = None,
) -> dict[str, Any]:
    evaluator = evaluator or DecisionEvidenceEvaluator.from_env()
    actual = criteria or build_actual_criteria(request, profile)
    facts = normalize_resume_facts(resume)
    trace = Path(trace_dir) if trace_dir is not None else None
    if trace:
        trace.mkdir(parents=True, exist_ok=True)
        _write_json(trace / "resume_facts.json", facts)

    started = time.perf_counter()
    timing: dict[str, Any] = {
        "schema_version": "5.0.2",
        "candidate_id": facts.get("candidate_id"),
        "status": "running",
        "llm_evaluation_ms": 0,
        "contract_validation_ms": 0,
        "grounding_repair_ms": 0,
        "grounding_validation_ms": 0,
        "decision_ms": 0,
        "total_ms": 0,
    }
    try:
        t0 = time.perf_counter()
        evidence = evaluator.evaluate(actual, facts)
        timing["llm_evaluation_ms"] = round((time.perf_counter() - t0) * 1000, 3)

        t0 = time.perf_counter()
        evidence = validate_decision_evidence_contract(actual, facts, evidence)
        timing["contract_validation_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        if trace:
            _write_json(trace / "decision_evidence_raw.json", evidence)

        t0 = time.perf_counter()
        evidence, repair_report = repair_decision_grounding(facts, evidence)
        # Repair may downgrade definitive outcomes; validate the repaired contract
        # before deterministic decision logic consumes it.
        evidence = validate_decision_evidence_contract(actual, facts, evidence)
        timing["grounding_repair_ms"] = round((time.perf_counter() - t0) * 1000, 3)

        t0 = time.perf_counter()
        grounding = validate_decision_grounding(facts, evidence)
        timing["grounding_validation_ms"] = round((time.perf_counter() - t0) * 1000, 3)
        if grounding.get("status") != "GROUNDED":
            raise RuntimeError("DECISION_EVIDENCE_GROUNDING_FAILED:" + ",".join(grounding.get("errors") or []))

        t0 = time.perf_counter()
        decision = decide_candidate(actual, evidence, facts)
        decision["candidate_summary"] = {
            "degree": facts.get("degree"),
            "current_company": facts.get("current_company"),
            "current_position": facts.get("current_position"),
            "total_work_years": facts.get("total_work_years"),
            "location": facts.get("location"),
        }
        # Internal source reference only: it lets the authorized selection flow
        # retrieve the original file without exposing a path or identifier in
        # the manager-facing response.
        decision["source_resume_ref"] = str(resume.get("source_resume_ref") if resume.get("_intake_reference") else resume.get("_mysql_uid") or resume.get("source_resume_ref") or "")
        if resume.get("resume_id"):
            decision["resume_id"] = str(resume.get("resume_id"))
        decision["recommendation_reasons"] = _recommendation_reasons(actual, evidence, decision)
        # Display-only JD rule matching. Keep the v5 decision/tag fields intact
        # for recommendation_order_key and never consume auxiliary vetoes.
        decision["jd_tag_summary"] = match_jd_card_tags(request.get("jd") or {}, facts, actual)
        timing["decision_ms"] = round((time.perf_counter() - t0) * 1000, 3)

        if trace:
            _write_json(trace / "decision_evidence.json", evidence)
            _write_json(trace / "grounding_repair.json", repair_report)
            _write_json(trace / "decision_evidence_validation.json", grounding)
            _write_json(trace / "candidate_decision.json", decision)
            _write_json(trace / "jd_tag_matching.json", decision["jd_tag_summary"])
            _write_json(trace / "state.json", {
                "schema_version": "5.0.2",
                "candidate_id": facts.get("candidate_id"),
                "state": "DECISION_COMPLETE",
                "transitions": ["RESUME_FACTS_READY", "DECISION_EVIDENCE_READY", "GROUNDING_REPAIRED", "EVIDENCE_GROUNDED", "DECISION_COMPLETE"],
            })
        timing["status"] = "complete"
        return decision
    except Exception as exc:
        timing["status"] = "failed"
        timing["error"] = str(exc)
        raise
    finally:
        timing["total_ms"] = round((time.perf_counter() - started) * 1000, 3)
        if trace:
            _write_json(trace / "timing.json", timing)


def _positive_int_env(name: str, default: int) -> int:
    """读一个「正整数」环境变量,非法或 <=0 时回落到 default。

    三个筛选参数此前只有 RECRUITER_SCREEN_GATHER_MULTIPLIER 有 ValueError 兜底,
    RECRUITER_SCREEN_POOL_LIMIT 没有:填错一次服务直接起不来并抛栈,填 0 则
    整池为空 —— 表现为「筛选没有候选人」,比报错更难查。
    """
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _fmt_duration(seconds: float) -> str:
    total = max(1, int(round(seconds)))
    if total < 60:
        return f"{total}秒"
    mins, secs = divmod(total, 60)
    return f"{mins}分{secs}秒" if secs else f"{mins}分钟"


def _policy_timeout_seconds() -> float:
    """Policy 2.0 单模型调用超时（秒）：保底 70s，避免旧 .env 中的 30s 误压低。"""
    explicit = (os.environ.get("RECRUITER_POLICY_TIMEOUT_SECONDS") or "").strip()
    if explicit:
        try:
            value = int(explicit)
            if value > 0:
                return float(value)
        except ValueError:
            pass
    return float(max(70, _positive_int_env("RECRUITER_DECISION_TIMEOUT_SECONDS", 70)))


def _screening_engine(
    explicit_engine: str | None,
    *,
    has_legacy_evaluator: bool,
    has_policy_inputs: bool,
) -> str:
    if explicit_engine:
        engine = explicit_engine.strip()
    elif (os.environ.get("RECRUITER_SCREENING_ENGINE") or "").strip():
        engine = os.environ["RECRUITER_SCREENING_ENGINE"].strip()
    elif has_legacy_evaluator and not has_policy_inputs:
        engine = "v5_legacy"
    else:
        engine = "policy_evidence"
    if engine not in {"policy_evidence", "v5_legacy"}:
        raise ValueError(f"Unsupported RECRUITER_SCREENING_ENGINE: {engine!r}")
    return engine


def _is_temp_policy_snapshot(policy_snapshot: dict[str, Any] | None) -> bool:
    if not isinstance(policy_snapshot, dict):
        return False
    pid = str(policy_snapshot.get("policy_id") or "")
    reviewed_by = str((policy_snapshot.get("approval") or {}).get("reviewed_by") or "")
    return (
        reviewed_by.startswith("session_temp:")
        or reviewed_by.startswith("temp:")
        or pid.startswith("POL-TMP-")
    )


def _resolve_review_kind(explicit_kind: str | None, policy_snapshot: dict[str, Any] | None = None) -> str:
    if explicit_kind:
        return explicit_kind.strip()
    if _is_temp_policy_snapshot(policy_snapshot):
        approval = (policy_snapshot or {}).get("approval") or {}
        snap_kind = str(approval.get("review_kind") or "").strip()
        if snap_kind in {"developer_experiment", "business_approval"}:
            return snap_kind
    return (os.environ.get("RECRUITER_POLICY_REVIEW_KIND") or "business_approval").strip()


def _sanitize_temp_policy_snapshot(policy_snapshot: dict[str, Any]) -> dict[str, Any]:
    """Strip draft-only build_provenance keys from legacy saved temp policy snapshots."""
    if not _is_temp_policy_snapshot(policy_snapshot):
        return policy_snapshot
    prov = policy_snapshot.get("build_provenance")
    if not isinstance(prov, dict) or not any(k in prov for k in ("group_basis", "revision_history")):
        return policy_snapshot
    cleaned_prov = {k: v for k, v in prov.items() if k not in {"group_basis", "revision_history"}}
    cleaned = {**policy_snapshot, "build_provenance": cleaned_prov}
    cleaned["snapshot_sha256"] = compute_snapshot_hash(cleaned)
    return cleaned


def _policy_verification_passes() -> int:
    consistency = (os.environ.get("RECRUITER_DECISION_CONSISTENCY") or "strict").strip().casefold()
    return 1 if consistency == "off" else 2


def evaluate_candidate_policy_evidence(
    resume: dict[str, Any],
    *,
    request: dict[str, Any],
    policy_snapshot: dict[str, Any],
    model: Any | None = None,
    review_kind: str | None = None,
    trace_dir: str | Path | None = None,
) -> dict[str, Any]:
    active_model = model or FallbackStructuredModel.from_env()
    facts = normalize_resume_facts(resume)
    trace = Path(trace_dir) if trace_dir is not None else None
    if trace:
        trace.mkdir(parents=True, exist_ok=True)
        _write_json(trace / "resume_facts.json", facts)

    started = time.perf_counter()
    timing: dict[str, Any] = {
        "schema_version": "0.3",
        "engine": "policy_evidence",
        "candidate_id": facts.get("candidate_id"),
        "status": "running",
        "review_ms": 0,
        "decision_ms": 0,
        "total_ms": 0,
    }
    try:
        uses_network = bool(getattr(active_model, "uses_network", False))
        doc_input = build_document_input_from_resume(resume, facts, authorized_for_network=uses_network)
        verification_passes = _policy_verification_passes()
        cfg = RunConfig(
            provider_id=str(getattr(active_model, "provider_id", "offline") or "offline"),
            model_id=str(getattr(active_model, "model_id", "offline") or "offline"),
            model_version=getattr(active_model, "model_version", None),
            prompt_version=V2_REVIEW_PROMPT_VERSION,
            schema_version="match-policy-evidence/1.3",
            mode="ternary",
            verification_passes=verification_passes,
            call_budget=4 if verification_passes == 2 else None,
            max_input_chars=_positive_int_env("RECRUITER_POLICY_MAX_INPUT_CHARS", 80000),
            text_authorized=True,
            network_authorized=uses_network,
            timeout_seconds=_policy_timeout_seconds(),
        )
        effective_snapshot = _sanitize_temp_policy_snapshot(policy_snapshot)
        t0 = time.perf_counter()
        report = review_document(
            effective_snapshot,
            doc_input,
            model=active_model,
            config=cfg,
            mode="ternary",
            review_kind=_resolve_review_kind(review_kind, effective_snapshot),
        )
        timing["review_ms"] = round((time.perf_counter() - t0) * 1000, 3)

        t0 = time.perf_counter()
        decision = decide_from_policy_report(effective_snapshot, report, facts, request=request)
        decision["candidate_summary"] = {
            "degree": facts.get("degree"),
            "current_company": facts.get("current_company"),
            "current_position": facts.get("current_position"),
            "total_work_years": facts.get("total_work_years"),
            "location": facts.get("location"),
        }
        decision["source_resume_ref"] = str(resume.get("source_resume_ref") if resume.get("_intake_reference") else resume.get("_mysql_uid") or resume.get("source_resume_ref") or "")
        if resume.get("resume_id"):
            decision["resume_id"] = str(resume.get("resume_id"))
        timing["decision_ms"] = round((time.perf_counter() - t0) * 1000, 3)

        if trace:
            _write_json(trace / "review_report.json", report)
            _write_json(trace / "candidate_decision.json", decision)
            _write_json(trace / "state.json", {
                "schema_version": "0.3",
                "engine": "policy_evidence",
                "candidate_id": facts.get("candidate_id"),
                "state": "DECISION_COMPLETE",
            })
        timing["status"] = "complete"
        return decision
    except Exception as exc:
        timing["status"] = "failed"
        timing["error"] = str(exc)
        raise
    finally:
        timing["total_ms"] = round((time.perf_counter() - started) * 1000, 3)
        if trace:
            _write_json(trace / "timing.json", timing)


class HiringDecisionScreeningService:
    def __init__(
        self,
        *,
        resume_repo: Any,
        profile_repo: Any,
        jd_repo: Any,
        evaluator: Any | None = None,
        policy_registry: PolicyRegistry | None = None,
        policy_model: Any | None = None,
        engine: str | None = None,
        review_kind: str | None = None,
        run_root: str | Path | None = None,
        pool_limit: int | None = None,
        keyword_slots: int | None = None,
        intake_source=None,
    ):
        self.resumes = resume_repo
        self.intake_source = intake_source
        self.profiles = profile_repo
        self.jds = jd_repo
        self.engine = _screening_engine(
            engine,
            has_legacy_evaluator=evaluator is not None,
            has_policy_inputs=(policy_registry is not None or policy_model is not None),
        )
        self._legacy_evaluator = evaluator
        self.policy_registry = policy_registry or PolicyRegistry()
        vector_index = os.environ.get("RECRUITER_VECTOR_RECALL_INDEX", "").strip()
        self.vector_index = Path(vector_index) if vector_index else None
        self._policy_model = policy_model
        self.review_kind = review_kind
        self.run_root = Path(run_root) if run_root is not None else ROOT / "workspace" / "runs"
        # Interactive screening must remain bounded even when the library grows.
        # Retrieval chooses a small candidate pool; only that pool enters the
        # expensive semantic-evidence queue for this turn.
        if pool_limit:
            self.pool_limit = max(1, int(pool_limit))
        elif intake_source is not None:
            intake_env = (os.environ.get("RECRUITER_INTAKE_POOL_LIMIT") or "").strip()
            if intake_env:
                self.pool_limit = _positive_int_env("RECRUITER_INTAKE_POOL_LIMIT", 30)
            else:
                self.pool_limit = max(30, _positive_int_env("RECRUITER_SCREEN_POOL_LIMIT", 30))
        else:
            self.pool_limit = _positive_int_env("RECRUITER_SCREEN_POOL_LIMIT", 12)
        keyword_slots = int(os.environ.get("RECRUITER_SCREEN_KEYWORD_SLOTS") or "2") if keyword_slots is None else keyword_slots
        if keyword_slots < 0:
            raise ValueError("RECRUITER_SCREEN_KEYWORD_SLOTS must be non-negative")
        self.keyword_slots = min(keyword_slots, self.pool_limit)

    @property
    def evaluator(self) -> Any:
        if self._legacy_evaluator is None:
            self._legacy_evaluator = DecisionEvidenceEvaluator.from_env()
        return self._legacy_evaluator

    def _get_policy_model(self) -> Any:
        if self._policy_model is None:
            self._policy_model = FallbackStructuredModel.from_env()
        return self._policy_model

    def _pool(
        self, request: dict[str, Any], profile: Any | None, *,
        route: PolicyRoute | None = None, policy_snapshot: dict[str, Any] | None = None,
        recall: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        fields = (request.get("request") or {}).get("fields") or {}
        queries = [str(fields.get("position_title") or request.get("position_title") or "").strip()]
        if profile is not None:
            queries.append(str(getattr(profile, "name", "") or ""))
        if route is not None:
            hard_city = str(fields.get("location") or route.default_location or "").strip()
        else:
            policy = load_inspection_technician_policy()
            queries.extend(str(x).strip() for x in (policy.get("retrieval_queries") or []) if str(x).strip())
            hard_city = str((policy.get("hard_filters") or {}).get("location") or "").strip()
        # 有硬性城市时多召回一些，做城市优先排序后再截断到 pool_limit。
        gather_limit = self.pool_limit
        if hard_city:
            multiplier = _positive_int_env("RECRUITER_SCREEN_GATHER_MULTIPLIER", 3)
            gather_limit = max(self.pool_limit, self.pool_limit * multiplier)
        if route is not None and self.vector_index is not None:
            gather_limit = max(gather_limit, self.pool_limit + self.keyword_slots)

        # 逐个检索词收集，再**轮询合并**。不能按顺序填满：第一个词往往是
        # position_title（如「检验技术员」），MySQL 侧要求精确子串命中，召回的
        # 人里可能一个杭州的都没有，而池位一旦被它填满，后面「医学检验」这类
        # 召回更广的词就再没机会贡献候选人。
        # 另外 MySQL 侧是 ORDER BY id DESC 后截断，杭州候选人（如周清）可能落在
        # 第 80 位，因此按城市探测时要把单次召回放宽，并在**每个检索词内部**先把
        # 命中城市的候选人提到前面，这样轮询取前几层就能取到他们。
        retrieval_limit = gather_limit
        if hard_city:
            probe_limit = _positive_int_env("RECRUITER_SCREEN_CITY_PROBE_LIMIT", 200)
            retrieval_limit = max(retrieval_limit, probe_limit)

        # New intake schema scopes candidates strictly by applied position pool.
        # When no vector index is configured, bypass legacy keyword filtering so
        # every eligible candidate in the pool reaches semantic policy evaluation.
        if hasattr(self.resumes, "eligible_candidates") and self.vector_index is None:
            eligible = list(self.resumes.eligible_candidates())
            if hard_city:
                eligible = ([r for r in eligible if _matches_city(r, hard_city)]
                            + [r for r in eligible if not _matches_city(r, hard_city)])
            if recall is not None:
                recall.update(
                    mode="position_pool_direct",
                    vector_fallback_reason="VECTOR_INDEX_NOT_CONFIGURED",
                    pool_candidates=len(eligible),
                )
            return eligible[: self.pool_limit]

        vector_rows = None
        if route is not None and self.vector_index is None and hasattr(self.resumes,"vectors") and recall is not None:
            recall["vector_fallback_reason"] = "VECTOR_INDEX_NOT_CONFIGURED"
        if route is not None:
            generated = load_recall_queries(policy_snapshot) if policy_snapshot is not None else None
            keyword_queries = [term.lower() for term in generated["keyword_queries"]] if generated else route.retrieval_queries
            if generated and recall is not None:
                recall["query_source"] = "automatic_cache"
            if self.vector_index is not None:
                if policy_snapshot is None:
                    raise ValueError("VECTOR_RECALL_POLICY_REQUIRED")
                if hasattr(self.resumes, "vectors"):
                    try:
                        vector_rows = self.resumes.vectors(self.vector_index, policy_snapshot, retrieval_limit)
                    except (OSError, ValueError, TypeError, KeyError) as exc:
                        if recall is not None:
                            recall["vector_fallback_reason"] = str(exc) if isinstance(exc,ValueError) and str(exc).startswith("VECTOR_") else "VECTOR_INDEX_UNAVAILABLE"
                else:
                    vector_rows = vector_recall(self.vector_index, policy_snapshot, self.resumes, limit=retrieval_limit)
            queries.extend(keyword_queries)

        per_query: list[list[dict[str, Any]]] = []
        hybrid = vector_rows is not None
        if hybrid and self.keyword_slots == 0:
            queries = []
        for query in [q for q in queries if q]:
            try:
                rows = self.resumes.search_candidates(query, limit=retrieval_limit)
            except Exception:
                if hybrid or hasattr(self.resumes, "vectors"):
                    raise
                rows = []
            rows = list(rows)
            if hard_city:
                rows = ([r for r in rows if _matches_city(r, hard_city)]
                        + [r for r in rows if not _matches_city(r, hard_city)])
            per_query.append(rows)

        collected: list[dict[str, Any]] = []
        seen: set[str] = set()
        depth = 0
        while len(collected) < gather_limit and any(depth < len(rows) for rows in per_query):
            for rows in per_query:
                if depth >= len(rows):
                    continue
                row = rows[depth]
                cid = str((row.get("source_resume_ref") or row.get("_mysql_uid") if hybrid else None)
                          or row.get("candidate_id") or row.get("resume_id") or row.get("name") or "")
                if not cid or cid in seen:
                    continue
                seen.add(cid)
                collected.append(row)
                if len(collected) >= gather_limit:
                    break
            depth += 1

        if recall is not None:
            recall.update(mode="keyword", keyword_candidates=len(collected))
        if vector_rows is not None:
            if hard_city:
                vector_rows.sort(key=lambda row: not _matches_city(row, hard_city))
            def row_key(row):
                return row.get("source_resume_ref") if hasattr(self.resumes, "vectors") else row["_mysql_uid"]
            baseline_ids = {row_key(row) for row in vector_rows[:self.pool_limit]}
            supplements = [row for row in collected if row_key(row) not in baseline_ids][:self.keyword_slots]
            selected = [*vector_rows[:self.pool_limit - len(supplements)], *supplements]
            ids = [row_key(row) for row in selected]
            current = ({key:self.resumes.get(key) for key in ids} if hasattr(self.resumes,"vectors") else
                       {row["_mysql_uid"]: row for row in self.resumes.get_candidates_by_mysql_ids(ids)})
            collected = [
                current[resume_id] for resume_id, row in zip(ids, selected)
                if resume_id in current and current[resume_id] and current[resume_id].get("raw_text") == row.get("raw_text")
            ]
            if recall is not None:
                recall.update(mode="maxp_with_keyword_supplement", vector_candidates=len(vector_rows),
                              keyword_slots=self.keyword_slots,
                              keyword_supplements=len({row_key(row) for row in collected}
                                                      & {row_key(row) for row in supplements}),
                              unique_candidates=len(collected))
            return collected

        if not collected:
            if recall is not None:
                recall["empty_query_fallback"] = True
            for row in self.resumes.search_candidates("", limit=gather_limit):
                cid = str(row.get("candidate_id") or row.get("resume_id") or row.get("name") or "")
                if cid and cid not in seen:
                    seen.add(cid)
                    collected.append(row)
                    if len(collected) >= gather_limit:
                        break

        if hard_city and len(collected) > self.pool_limit:
            matched = [r for r in collected if _matches_city(r, hard_city)]
            others = [r for r in collected if not _matches_city(r, hard_city)]
            collected = matched + others

        return collected[: self.pool_limit]

    def screen_request(self, request: dict[str, Any], *, retry_only: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        payload = request.get("request") or {}
        temp = payload.get("temp_policy_snapshot")
        if temp:
            from rn.agent.temp_policy import contains_sensitive_criteria
            if contains_sensitive_criteria(temp):
                raise ValueError("TEMP_POLICY_BLOCKED")
            if not temp.get("snapshot_sha256") or payload.get("temp_policy_confirmed_hash") != temp["snapshot_sha256"]:
                raise ValueError("TEMP_POLICY_CONFIRMATION_REQUIRED")
        screening_started = time.perf_counter()
        request_id = str(request.get("request_id") or "")
        profile = _profile_for_request(request, self.profiles)
        route: PolicyRoute | None = None
        policy_snapshot: dict[str, Any] | None = None
        actual: dict[str, Any] | None = None

        frozen_policy = self.intake_source.frozen_policy(request, retry_only is not None) if self.intake_source is not None else None
        if self.engine == "policy_evidence":
            if frozen_policy is not None:
                if "snapshot_sha256" not in frozen_policy:
                    raise ValueError("FROZEN_ENGINE_CHANGED")
                saved_route = request["request"]["intake_snapshot"].get("route")
                if saved_route is None:
                    raise ValueError("FROZEN_ROUTE_MISSING")
                route, policy_snapshot = PolicyRoute.from_dict(saved_route), frozen_policy
            else:
                temp_snap = (request.get("request") or {}).get("temp_policy_snapshot")
                if isinstance(temp_snap, dict) and temp_snap.get("snapshot_sha256"):
                    route = PolicyRoute(
                        policy_id=str(temp_snap["policy_id"]),
                        version=int(temp_snap.get("version") or 1),
                        profile_ids=(),
                        titles=(str(request.get("position_title") or ""),),
                        retrieval_queries=(),
                    )
                    policy_snapshot = temp_snap
                else:
                    resolved = self.policy_registry.resolve(request, profile)
                    if resolved is None:
                        raise UnsupportedScreeningPolicy()
                    route, policy_snapshot = resolved
            active_model = None
        else:
            if frozen_policy is None and not supports_inspection_technician(request, profile):
                raise UnsupportedScreeningPolicy()
            actual = None
            if frozen_policy is not None:
                if "snapshot_sha256" in frozen_policy:
                    raise ValueError("FROZEN_ENGINE_CHANGED")
                actual = frozen_policy
            else:
                actual = build_actual_criteria(request, profile)
            active_model = None

        binding = None
        service = self
        if self.intake_source is not None:
            scoped = self.intake_source.scope(request, policy_snapshot if policy_snapshot is not None else actual,
                                             retry=retry_only is not None, route=route)
            service = copy.copy(self)
            service.resumes = scoped
            binding = scoped.binding
        resume_count = int(service.resumes.count())
        recall: dict[str, Any] = {"mode": "retry"}
        if retry_only is None:
            if binding is not None and "pool_refs" in binding:
                pool = [service.resumes.get(ref) for ref in binding["pool_refs"]]
                if any(row is None for row in pool):
                    raise ValueError("FROZEN_POOL_INVALID")
                recall["mode"] = "frozen"
            else:
                pool = service._pool(request, profile, route=route, policy_snapshot=policy_snapshot, recall=recall)
                if binding is not None and self.intake_source.requests is not None:
                    binding = self.intake_source.requests.bind_intake_pool(request["owner_staff_id"],request_id,binding,
                                                                         [r["source_resume_ref"] for r in pool])
                    pool = [service.resumes.get(ref) for ref in binding["pool_refs"]]
        else:
            pool = []
            for pending in retry_only[:self.pool_limit]:
                cid, ref = pending["candidate_id"], pending["source_resume_ref"]
                try:
                    record = service.resumes.get_candidate(ref) if ref.isdigit() else service.resumes.get(ref)
                    row = getattr(record, "raw", record) or {}
                    if str(row.get("candidate_id") or row.get("resume_id") or "") != cid:
                        row = {}
                except Exception:
                    row = {}
                pool.append(row or {"candidate_id": cid, "_retry_missing": True, "_retry_ref": ref})
        if pool and self.engine == "policy_evidence":
            active_model = self._get_policy_model()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        run_dir = self.run_root / f"{stamp}-{request_id}-{time.time_ns()}-decision"
        run_dir.mkdir(parents=True, exist_ok=True)
        if self.engine == "policy_evidence":
            assert policy_snapshot is not None
            _write_json(run_dir / "data_sources.json", {
                "schema_version": "0.3",
                "engine": "policy_evidence",
                "request_id": request_id,
                "policy": {
                    "policy_id": policy_snapshot["policy_id"],
                    "version": policy_snapshot["version"],
                    "snapshot_sha256": policy_snapshot["snapshot_sha256"],
                },
                "profile": {"matched": bool(profile), "profile_id": getattr(profile, "profile_id", None)},
                "resume": {"count": resume_count, "candidate_pool_count": len(pool)},
                "recall": recall,
            })
            _write_json(run_dir / "request_snapshot.json", request)
            _write_json(run_dir / "policy_snapshot.json", policy_snapshot)
        else:
            assert actual is not None
            _write_json(run_dir / "data_sources.json", {
                "schema_version": "5.0.2",
                "engine": "v5_legacy",
                "request_id": request_id,
                "policy": {"policy_id": actual.get("policy_id"), "authority": "RECRUITER_V2.3_ACCEPTED"},
                "profile": {"matched": bool(profile), "profile_id": getattr(profile, "profile_id", None)},
                "resume": {"count": resume_count, "candidate_pool_count": len(pool)},
            })
            _write_json(run_dir / "request_snapshot.json", request)
            _write_json(run_dir / "decision_policy.json", load_inspection_technician_policy())
            _write_json(run_dir / "actual_criteria.json", actual)
        emit_progress("RESUME_FETCH", f"已建立 {len(pool)} 人候选池，开始逐份执行候选人决策…", current=0, total=len(pool))

        decisions: list[dict[str, Any]] = []
        failures: list[dict[str, Any]] = []
        workers = max(1, int(os.environ.get("RECRUITER_DECISION_WORKERS", "4")))

        def one(index_resume: tuple[int, dict[str, Any]]) -> tuple[int, dict[str, Any] | None, dict[str, Any] | None, float]:
            idx, resume = index_resume
            cid = str(resume.get("candidate_id") or resume.get("resume_id") or f"candidate-{idx}")
            candidate_started = time.perf_counter()
            try:
                if resume.get("_retry_missing"):
                    raise RuntimeError("PENDING_RESUME_UNAVAILABLE")
                if self.engine == "policy_evidence":
                    assert policy_snapshot is not None
                    result = evaluate_candidate_policy_evidence(
                        resume,
                        request=request,
                        policy_snapshot=policy_snapshot,
                        model=active_model,
                        review_kind=self.review_kind,
                        trace_dir=run_dir / "candidates" / cid,
                    )
                else:
                    result = evaluate_candidate_v5(
                        resume,
                        request=request,
                        profile=profile,
                        evaluator=self.evaluator,
                        criteria=actual,
                        trace_dir=run_dir / "candidates" / cid,
                    )
                if binding is None:
                    from rn.resume_delivery import capture_legacy_proof
                    result.update(capture_legacy_proof(resume))
                result["_pool_index"] = idx
                elapsed_ms = round((time.perf_counter() - candidate_started) * 1000, 3)
                return idx, result, None, elapsed_ms
            except Exception as exc:
                elapsed_ms = round((time.perf_counter() - candidate_started) * 1000, 3)
                failure = {
                    "candidate_id": cid,
                    "name": resume.get("name"),
                    "evaluation_status": "FAILED",
                    "source_resume_ref": str(resume.get("source_resume_ref") or resume.get("_retry_ref") or resume.get("_mysql_uid") or resume.get("resume_id") or cid),
                    "error": str(exc),
                    "elapsed_ms": elapsed_ms,
                }
                _write_json(run_dir / "candidates" / cid / "technical_failure.json", failure)
                print(
                    f"[screening] candidate_failed request={request_id} cid={cid} err={type(exc).__name__}: {exc}",
                    file=sys.stderr,
                    flush=True,
                )
                return idx, None, failure, elapsed_ms

        completed = 0
        candidate_elapsed_ms: list[float] = []
        if pool:
            with ThreadPoolExecutor(max_workers=min(workers, len(pool))) as executor:
                futures = [executor.submit(one, item) for item in enumerate(pool, 1)]
                for future in as_completed(futures):
                    _, decision, failure, elapsed_ms = future.result()
                    candidate_elapsed_ms.append(elapsed_ms)
                    if decision is not None:
                        decisions.append(decision)
                    if failure is not None:
                        failures.append(failure)
                    completed += 1
                    elapsed_s = time.perf_counter() - screening_started
                    if completed < len(pool):
                        eta_s = (elapsed_s / completed) * (len(pool) - completed)
                        progress_text = f"正在评估候选人 {completed}/{len(pool)}（已用 {_fmt_duration(elapsed_s)}，预计还需约 {_fmt_duration(eta_s)}）…"
                    else:
                        progress_text = f"正在评估候选人 {completed}/{len(pool)}（已用 {_fmt_duration(elapsed_s)}），即将生成推荐结果…"
                    emit_progress(
                        "CANDIDATE_DECISION",
                        progress_text,
                        current=completed, total=len(pool),
                    )

        passed = [x for x in decisions if x.get("decision") == "pass"]
        rejected = [x for x in decisions if x.get("decision") == "fail"]
        passed.sort(key=lambda x: recommendation_order_key(x, int(x.get("_pool_index") or 0)))
        rejected.sort(key=lambda x: int(x.get("_pool_index") or 0))
        failures.sort(key=lambda x: str(x.get("candidate_id") or ""))

        recommendations: list[dict[str, Any]] = []
        for order, item in enumerate(passed, 1):
            if self.engine == "policy_evidence":
                matched_tag_count = int(item.get("matched_tag_count") or 0)
                matched_tag_names = list(item.get("matched_tag_names") or [])
                tag_statuses = list(item.get("tag_statuses") or [])
                applicable_tag_count = int(item.get("applicable_tag_count") or 0)
                tag_match_source = str(item.get("tag_match_source") or "policy_evidence")
            else:
                tag_view = item["jd_tag_summary"]
                matched_tag_count = tag_view["matched_tag_count"]
                matched_tag_names = tag_view["matched_tag_names"]
                tag_statuses = []
                applicable_tag_count = tag_view["applicable_tag_count"]
                tag_match_source = tag_view["source"]
            recommendations.append({
                "recommendation_order": order,
                "candidate_id": item.get("candidate_id"),
                "name": item.get("name"),
                "decision": "pass",
                "readiness": (
                    "needs_verification"
                    if int(item.get("unconfirmed_hard_filter_count") or 0) > 0
                    else "ready"
                ) if (self.engine == "policy_evidence" or "unconfirmed_hard_filter_count" in item) else (
                    "needs_verification" if item.get("needs_verification") else "ready"
                ),
                "needs_verification": item.get("needs_verification") or [],
                "interview_focus": item.get("interview_focus") or [],
                "preference_signals": item.get("preference_signals") or [],
                "recommendation_reasons": item.get("recommendation_reasons") or [],
                "source_resume_ref": item.get("source_resume_ref") or "",
                **({"resume_id": str(item["resume_id"])} if item.get("resume_id") else {}),
                **({k:item[k] for k in ("source_namespace","source_file_sha256")} if item.get("source_file_sha256") else {}),
                "matched_tag_count": matched_tag_count,
                "matched_tag_names": matched_tag_names,
                "tag_statuses": tag_statuses,
                "applicable_tag_count": applicable_tag_count,
                "tag_match_source": tag_match_source,
                "confirmed_resume_evidence_count": int(item.get("confirmed_resume_evidence_count") or 0),
                **(
                    {
                        "ranking_schema": str(item.get("ranking_schema") or "policy_v2_cap_first"),
                        "confirmed_must_mismatch_count": int(item.get("confirmed_must_mismatch_count") or 0),
                        "confirmed_core_capability_count": int(item.get("confirmed_core_capability_count") or 0),
                        "unconfirmed_hard_filter_count": int(item.get("unconfirmed_hard_filter_count") or 0),
                        "positive_partial_must_count": int(item.get("positive_partial_must_count") or 0),
                        "substantive_needs_verification_count": int(
                            item.get("substantive_needs_verification_count")
                            if item.get("substantive_needs_verification_count") is not None
                            else len(item.get("needs_verification") or [])
                        ),
                    }
                    if item.get("ranking_schema") == "policy_v2_cap_first"
                    or "confirmed_must_mismatch_count" in item
                    else {}
                ),
                # 学历/资格证/工作地点单独一行展示，不混进「符合标签」。
                "hard_check_summary": item.get("hard_check_summary") or {},
                "summary": item.get("candidate_summary") or {},
            })

        rejected_candidates = []
        for item in rejected:
            rejected_candidates.append({
                "candidate_id": item.get("candidate_id"),
                "name": item.get("name"),
                "decision": "fail",
                "fail_reasons": item.get("fail_reasons") or [],
                "veto_items": item.get("veto_items") or [],
                **({"resume_id": str(item["resume_id"])} if item.get("resume_id") else {}),
                "matched_tag_count": int(item.get("matched_tag_count") or 0),
                "applicable_tag_count": int(item.get("applicable_tag_count") or 0),
                "tag_statuses": list(item.get("tag_statuses") or []),
                "hard_check_summary": item.get("hard_check_summary") or {},
                "recommendation_reasons": item.get("recommendation_reasons") or [],
                "needs_verification": item.get("needs_verification") or [],
                "interview_focus": item.get("interview_focus") or [],
                "summary": item.get("candidate_summary") or {},
            })

        tier_model = None
        try:
            tier_model = self._get_policy_model()
        except Exception:
            tier_model = None
        tier_info = assign_candidate_tiers(
            recommendations,
            rejected_candidates,
            policy_snapshot=policy_snapshot,
            model=tier_model,
            position_title=str(request.get("position_title") or ""),
            llm_refine=False,
        )
        _tier_rank = {"T1": 0, "T2": 1, "T3": 1, "LOW": 2}
        recommendations.sort(
            key=lambda item: (
                _tier_rank.get(str(item.get("final_tier") or "T2").upper(), 3),
                0
                if (
                    str(item.get("final_tier") or "").upper() in {"T2", "T3"}
                    and str(item.get("tier_highlight") or "").strip()
                )
                else 1,
            )
        )
        for idx, item in enumerate(recommendations, 1):
            item["recommendation_order"] = idx

        criterion_names: list[str] = []
        for rec in recommendations:
            for entry in (rec.get("tag_statuses") or []):
                if isinstance(entry, dict) and entry.get("name"):
                    criterion_names.append(str(entry["name"]))
            for raw_name in (rec.get("matched_tag_names") or []):
                if raw_name:
                    criterion_names.append(str(raw_name))
        if isinstance(policy_snapshot, dict):
            for crit in (policy_snapshot.get("criteria") or []):
                if isinstance(crit, dict) and crit.get("name"):
                    criterion_names.append(str(crit["name"]))
        short_labels = condense_criterion_labels(criterion_names, model=tier_model)
        hard_filter_names: list[str] = []
        if isinstance(policy_snapshot, dict):
            hard_id_set = set(policy_snapshot.get("hard_filter_ids") or [])
            for crit in (policy_snapshot.get("criteria") or []):
                if not isinstance(crit, dict):
                    continue
                cid = str(crit.get("criterion_id") or "")
                if cid not in hard_id_set:
                    continue
                raw_name = str(crit.get("name") or "").strip()
                if raw_name:
                    hard_filter_names.append(short_labels.get(raw_name) or fallback_short_label(raw_name, max_len=10))

        screening_elapsed_ms = round((time.perf_counter() - screening_started) * 1000, 3)
        performance = {
            "worker_count": min(workers, len(pool)) if pool else 0,
            "screening_elapsed_ms": screening_elapsed_ms,
            "candidate_elapsed_ms": candidate_elapsed_ms,
            "candidate_max_elapsed_ms": max(candidate_elapsed_ms) if candidate_elapsed_ms else 0,
        }
        snapshot = {
            "schema_version": "5.0.2",
            "request_id": request_id,
            "resume_count": resume_count,
            "candidate_pool_count": len(pool),
            "attempted_candidate_ids": [str(r.get("candidate_id") or r.get("resume_id") or "") for r in pool],
            "evaluated_count": len(decisions),
            "pass_count": len(recommendations),
            "reject_count": len(rejected_candidates),
            "technical_failure_count": len(failures),
            "recommendations": recommendations,
            "rejected_candidates": rejected_candidates,
            "failures": failures,
            "performance": performance,
            "short_labels": short_labels,
            "hard_filter_names": hard_filter_names,
            **tier_info,
        }
        if binding is not None:
            snapshot["intake_binding"] = binding
            snapshot["recall"] = recall
        _write_json(run_dir / "decision_snapshot.json", snapshot)
        emit_progress(
            "DONE",
            f"候选人决策完成：{len(recommendations)} 人可推荐，{len(rejected_candidates)} 人不通过，{len(failures)} 人技术评估失败。",
            current=len(pool), total=len(pool), status="done",
        )
        return {**snapshot, "trace_dir": str(run_dir)}
