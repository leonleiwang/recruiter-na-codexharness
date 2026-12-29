"""Task-scoped recruitment reads from immutable intake artifacts."""
from dataclasses import asdict
from datetime import datetime, timezone
import json
import re
import uuid

from .db.facts import canonical, digest, ReviewRequired
from .db.store import one
from .storage import location, verified_bytes


class PositionRequired(ValueError):
    def __init__(self, message="POSITION_REQUIRED", *, candidates=None):
        super().__init__(message)
        self.candidates = list(candidates or [])


POSITION_MATCH_SCHEMA = {
    "type": "object",
    "properties": {
        "matched_position_ids": {"type": "array", "items": {"type": "integer"}},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string"},
    },
    "required": ["matched_position_ids", "confidence", "reason"],
    "additionalProperties": False,
}


def identify_position_from_jd(jd_text, active_positions, *, model, title_hint=""):
    """Ask the LLM which active database position(s) match an incoming JD."""
    if not active_positions or not (str(jd_text or "").strip() or str(title_hint or "").strip()):
        return {"matched_position_ids": [], "confidence": "low", "reason": "NO_JD_OR_POSITIONS"}
    valid_ids = {int(p["id"]) for p in active_positions}
    payload = {
        "title_hint": str(title_hint or "").strip(),
        "jd_text": str(jd_text or "").strip()[:4000],
        "active_positions": [
            {"id": int(p["id"]), "position_name": p["position_name"], "app_count": int(p.get("app_count") or 0)}
            for p in active_positions
        ],
    }
    prompt = (
        "根据输入的岗位 JD（及可选标题提示），从活跃岗位列表中判断最匹配的 1 个或多个岗位 ID。"
        "若同一岗位存在不同时期命名变体可多选；无合适岗位则返回空数组。严格只返回 JSON。"
    )
    raw = model.generate(prompt, payload, POSITION_MATCH_SCHEMA, timeout_seconds=45)
    matched = [int(pid) for pid in (raw.get("matched_position_ids") or []) if int(pid) in valid_ids]
    matched = list(dict.fromkeys(matched))
    confidence = str(raw.get("confidence") or "low")
    if confidence not in ("high", "medium", "low"):
        confidence = "low"
    return {"matched_position_ids": matched, "confidence": confidence, "reason": str(raw.get("reason") or "")}


def _extract_jd_text(request, policy):
    jd = request.get("jd")
    if isinstance(jd, str) and jd.strip():
        return jd.strip()
    if isinstance(jd, dict):
        parts = [str(jd.get(k) or "").strip() for k in ("title", "summary", "responsibilities", "requirements", "text")]
        if isinstance(jd.get("responsibilities"), list):
            parts.append("\n".join(str(x) for x in jd["responsibilities"]))
        if isinstance(jd.get("requirements"), list):
            parts.append("\n".join(str(x) for x in jd["requirements"]))
        combined = "\n".join(p for p in parts if p)
        if combined:
            return combined
    payload = request.get("request") or {}
    if isinstance(payload.get("jd_text"), str) and payload["jd_text"].strip():
        return payload["jd_text"].strip()
    if isinstance(policy, dict):
        sources = policy.get("sources") or []
        content = "\n\n".join(str(s.get("content") or "") for s in sources if s.get("kind") == "jd").strip()
        if content:
            return content
    return ""


def project(ref, facts, source_ref):
    education = facts.get("education_objs") or []
    def names(rows, key):
        return [r.get(key) or r.get("name") or r.get("value") for r in rows or []
                if r.get(key) or r.get("name") or r.get("value")]
    def experiences(rows):
        return [{**r, "start_date":r.get("start"), "end_date":r.get("end")} for r in rows or []]
    return {
        "candidate_id": "INTAKE-"+ref.namespace.rsplit("/",1)[-1]+"-"+ref.candidate_id,
        "resume_id":ref.resume_id, "application_id":ref.application_id, "position_id":ref.position_id,
        "source_resume_ref":source_ref, "_intake_reference":asdict(ref),
        "name":facts.get("name"), "degree":facts.get("degree"),
        "education":{"level":facts.get("degree"),"school":facts.get("college"),"major":facts.get("major"),
                     "graduation_date":facts.get("grad_time"),"experiences":education},
        "location":facts.get("current_city"), "expected_location":facts.get("expected_city"),
        "total_work_years":float(facts["work_year"]) if facts.get("work_year") is not None else None,
        "current_company":facts.get("work_company"),"current_position":facts.get("work_position"),
        "work_experiences":experiences(facts.get("job_exp_objs")), "projects":experiences(facts.get("proj_exp_objs")),
        "certifications":names(facts.get("cert_objs"),"cert_name"),"skills":names(facts.get("skills_objs"),"skill_name"),
        "raw_text":facts["raw_text"], "resume_source":ref.namespace,
    }


class ScopedResumes:
    def __init__(self, store, binding):
        self.store, self.binding = store, binding
        self.snapshot = store.restore(binding["task_id"], binding["key"])
        self.excluded = set(binding.get("shown_candidate_ids",[]))
        self.rows = {}
        for ref in self.snapshot.members:
            token = f'intake-ref/1/{binding["key"]}/{ref.application_id}'
            self.rows[token] = project(ref, store.artifacts.read(ref.fact_sha256), token)

    def count(self):
        return len(self.rows)

    def eligible_candidates(self, limit=None):
        rows = [row for row in self.rows.values() if row["candidate_id"] not in self.excluded]
        return rows if limit is None else rows[:limit]

    def search_candidates(self, query, limit=20):
        q = query.casefold().strip()
        rows = []
        for row in self.rows.values():
            if row["candidate_id"] in self.excluded:
                continue
            if not q or q in row["raw_text"].casefold():
                rows.append(row)
                if len(rows) == limit:
                    break
        return rows

    def get(self, key):
        return self.rows.get(key)

    get_candidate = get

    def vectors(self, path, policy, limit):
        """Version + fact digest must match the entire current eligible set."""
        from rn.resume_screening.decision.vector_recall import _route_key, MODEL
        index = json.loads(path.read_text(encoding="utf8"))
        if index.get("schema_version") != "rn-intake-vector/1" or index.get("model") != MODEL or index.get("namespace") != self.store.namespace:
            raise ValueError("VECTOR_INDEX_NAMESPACE_OR_SCHEMA")
        ranked = index.get("rankings", {}).get(_route_key(policy))
        if not isinstance(ranked,list) or len(set(ranked)) != len(ranked):
            raise ValueError("VECTOR_INDEX_POLICY")
        ranked_ids = set(ranked)
        keys = {r["_intake_reference"]["resume_id"]:r for r in self.rows.values()}
        fingerprints = index.get("fingerprints",{})
        missing = [k for k,r in keys.items() if k not in ranked_ids or fingerprints.get(k) != r["_intake_reference"]["fact_sha256"]]
        if missing:
            raise ValueError(f"VECTOR_COVERAGE_INCOMPLETE:{len(missing)}")
        return [keys[k] for k in ranked if k in keys and keys[k]["candidate_id"] not in self.excluded][:limit]


class IntakeScreeningSource:
    def __init__(self, store, requests=None, *, position_matcher=None):
        self.store, self.requests = store, requests
        self.position_matcher = position_matcher

    def browse_position(self, position_id: int, *, months: int | None = 6):
        """Read-only browsing of a position pool without requiring a frozen Policy."""
        return self.store.list_position_candidates(int(position_id), months=months)

    def frozen_policy(self, request, retry=False):
        binding = (request.get("request") or {}).get("intake_snapshot")
        if not binding or ((request.get("status") == "WAITING_HR_SOURCING" or bool(request.get("_refresh_intake_snapshot"))) and not retry):
            return None
        policy = self.store.artifacts.read(binding["policy_sha256"])
        if digest(canonical(policy)) != binding["policy_sha256"]:
            raise ValueError("FROZEN_POLICY_INVALID")
        return policy

    def scope(self, request, policy, retry=False, route=None):
        payload = request.get("request") or {}
        fields = payload.get("fields") or {}
        binding = payload.get("intake_snapshot")
        policy_hash = digest(canonical(policy))
        fresh = not binding or ((request.get("status") == "WAITING_HR_SOURCING" or bool(request.get("_refresh_intake_snapshot"))) and not retry)
        if retry and not binding:
            raise ValueError("RETRY_SNAPSHOT_MISSING")
        if fresh:
            title = fields.get("position_title") or request.get("position_title")
            try:
                pid = fields.get("position_id") or payload.get("position_id")
                matched_by_llm = False
                if pid is None:
                    if title:
                        try:
                            pid = self.store.position(title, create=False)
                        except (ValueError, ReviewRequired):
                            pid = None
                    if pid is None:
                        if self.position_matcher is None:
                            raise PositionRequired("POSITION_REQUIRED")
                        active = self.store.active_positions()
                        jd_text = _extract_jd_text(request, policy)
                        match = self.position_matcher(jd_text, active, title_hint=title or "")
                        matched_ids = list(match.get("matched_position_ids") or [])
                        if match.get("confidence") == "high" and len(matched_ids) == 1:
                            pid = int(matched_ids[0])
                            matched_by_llm = True
                        else:
                            suggested = [p for p in active if int(p["id"]) in set(matched_ids)]
                            raise PositionRequired("请确认实际投递岗位", candidates=suggested)
                if type(pid) not in (int,str) or not str(pid).isdigit() or int(pid)<1:
                    raise PositionRequired("POSITION_REQUIRED")
                pid = int(pid)
                if title and not matched_by_llm and self.store.position(title, create=False) != pid:
                    raise PositionRequired("POSITION_MISMATCH")
                months = fields.get("resume_window_months", payload.get("resume_window_months",6))
                if months == "all":
                    months = None
                task = request["request_id"] + "-" + uuid.uuid4().hex
                self.store.artifacts.put(policy)
                key = self.store.freeze(task, pid, datetime.now(timezone.utc), policy_hash, months)
            except PositionRequired:
                raise
            except (ValueError, ReviewRequired) as exc:
                raise PositionRequired("请核对实际投递岗位及时间范围") from exc
            new = {"task_id":task,"key":key,"position_id":str(pid),"policy_sha256":policy_hash,
                   "namespace":self.store.namespace,"shown_candidate_ids":list(request.get("recommended_candidate_ids") or []),
                   "route":asdict(route) if route is not None else None}
            if self.requests is not None:
                binding = self.requests.bind_intake_snapshot(request["owner_staff_id"],request["request_id"],binding,new,
                    expected_revision=request.get("request", {}).get("screening_revision", 0))
            else:
                binding = new
                payload["intake_snapshot"] = binding
                request["request"] = payload
        scope = ScopedResumes(self.store,binding)
        if scope.snapshot.policy_sha256 != policy_hash or scope.snapshot.position_id != binding["position_id"]:
            raise ValueError("FROZEN_POLICY_OR_POSITION_CHANGED")
        return scope

    def delivery(self, request, token, candidate_id):
        match = re.fullmatch(r"intake-ref/1/([0-9a-f]{64})/([1-9][0-9]*)",token)
        if not match:
            raise ValueError("INVALID_INTAKE_REFERENCE")
        payload = request.get("request") or {}
        bindings = [payload.get("intake_snapshot"), *(payload.get("intake_snapshot_history") or [])]
        binding = next((b for b in bindings if b and b["key"]==match[1]),None)
        if not binding or binding["namespace"] != self.store.namespace:
            raise ValueError("SNAPSHOT_NOT_AUTHORIZED")
        snapshot = self.store.restore(binding["task_id"], binding["key"])
        ref = next((r for r in snapshot.members if r.application_id == match[2]),None)
        if not ref or candidate_id != project(ref,self.store.artifacts.read(ref.fact_sha256),token)["candidate_id"]:
            raise ValueError("REFERENCE_CANDIDATE_MISMATCH")
        source = self.store.resolve(ref,task_id=binding["task_id"],snapshot_key=binding["key"])
        path = location(self.store.artifacts.root,"blobs",ref.file_sha256)
        verified_bytes(self.store.artifacts.root,"blobs",source["storage_key"],ref.file_sha256)
        return {"_mysql_source_file_path":str(path),"_mysql_file_name":source["original_filename"],
                "expected_sha256":ref.file_sha256}


def build_intake_index(rows, policies, *, transport, namespace):
    """Use existing MaxP builder with namespaced version IDs and exact fact fingerprints."""
    from rn.resume_screening.decision.vector_recall import build_vector_index
    rows = list(rows)
    by_id = {}
    for row in rows:
        ref = row["_intake_reference"]
        if ref["namespace"] != namespace:
            raise ValueError("FOREIGN_INDEX_REFERENCE")
        if ref["resume_id"] in by_id:
            if by_id[ref["resume_id"]]["_intake_reference"]["fact_sha256"] != ref["fact_sha256"]:
                raise ValueError("INDEX_REVISION_CONFLICT")
            continue
        by_id[ref["resume_id"]] = row
    index = build_vector_index(({**r,"name":r.get("name") or "", "_mysql_uid":int(k)}
                                for k,r in by_id.items()),policies,transport=transport)
    return {"schema_version":"rn-intake-vector/1","namespace":namespace,"model":index["model"],
            "fingerprints":{k:by_id[k]["_intake_reference"]["fact_sha256"] for k in index["fingerprints"]},
            "rankings":{k:[str(i) for i in v] for k,v in index["rankings"].items()}}
