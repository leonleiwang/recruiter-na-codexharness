"""Formal Policy 2.0 lifecycle service for DingTalk JD upload & Notable light approval.

This module intentionally has zero MySQL/pymysql dependencies so it can run in
both the IM bridge and standalone policy-sync processes.
"""
from __future__ import annotations

import copy
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from match.ingest.document import OcrUnavailableError, load_document
from match.policy_evidence.config import RunConfig
from match.policy_evidence.contracts import (
    PolicyEvidenceError,
    compute_draft_hash,
    generate_opaque_id,
    parse_strict_json,
    utc_now_rfc3339,
)
from match.policy_evidence.policy_store import _atomic_write_json, freeze_policy
from match.policy_evidence.policy_v2 import resolve_policy_v2_rule
from match.policy_evidence.policy_v2_builder import build_policy_v2_draft
from match.policy_evidence.policy_v2_review import build_v2_review_template, revise_v2_draft
from match.policy_evidence.policy_v2_review_export import export_v2_review
from rn.resume_screening.decision.policy_registry import (
    PolicyRegistry,
    PolicyRoute,
    _normalize_title,
)

STATUS_TO_NOTABLE: dict[str, str] = {
    "auto_active_pending_review": "自动生效-待抽检",
    "active": "已复核",
    "pending_blocking_review": "待确认（有阻塞项）",
    "disabled": "已停用",
}

_NOTABLE_TO_STATUS: dict[str, str] = {
    "自动生效-待抽检": "auto_active_pending_review",
    "自动生效": "auto_active_pending_review",
    "待抽检": "auto_active_pending_review",
    "已复核": "active",
    "已生效": "active",
    "生效": "active",
    "通过": "active",
    "已通过": "active",
    "待确认（有阻塞项）": "pending_blocking_review",
    "待确认(有阻塞项)": "pending_blocking_review",
    "待确认": "pending_blocking_review",
    "待审核": "pending_blocking_review",
    "已停用": "disabled",
    "停用": "disabled",
    "下线": "disabled",
    "已下线": "disabled",
}

_TITLE_SUFFIX_RE = re.compile(
    r"[\s_\-]*(?:JD|jd|岗位说明书|职位说明书|任职要求|招聘需求|岗位需求|岗位职责|V\d+|v\d+)+$"
)
_QUERY_SPLIT_RE = re.compile(r"[\s,，;；/、\n]+")


def parse_notable_status(label: Any) -> str | None:
    text = str(label or "").strip()
    if not text:
        return None
    if text in _NOTABLE_TO_STATUS:
        return _NOTABLE_TO_STATUS[text]
    normalized = text.replace("(", "（").replace(")", "）")
    if normalized in _NOTABLE_TO_STATUS:
        return _NOTABLE_TO_STATUS[normalized]
    if text in STATUS_TO_NOTABLE:
        return text
    return None


def is_policy_admin_allowed(owner: str) -> bool:
    """Optional allowlist for formal Policy registration/management.

    Returns True when RECRUITER_HR_POLICY_ADMINS is empty/unset (current rollout).
    """
    import os

    raw = (os.environ.get("RECRUITER_HR_POLICY_ADMINS") or "").strip()
    if not raw:
        return True
    allowed = {
        item.strip().casefold().removeprefix("dingtalk:")
        for item in raw.split(",")
        if item.strip()
    }
    norm = str(owner or "").strip().casefold().removeprefix("dingtalk:")
    return norm in allowed


def _reviewer_id(owner_staff_id: str) -> str:
    cleaned = str(owner_staff_id or "").strip()
    if not cleaned:
        return "dingtalk:unknown_hr"
    if cleaned.startswith("dingtalk:") or cleaned.startswith("notable:"):
        return cleaned
    return f"dingtalk:{cleaned}"


def _unwrap_single_model(model: Any) -> Any:
    if getattr(model, "max_requests_per_generate", 1) == 1:
        return model
    models = getattr(model, "_models", None)
    if isinstance(models, list) and models:
        return models[0]
    return model


def infer_position_title(jd_text: str, *, filename: str = "") -> str:
    if filename:
        stem = Path(str(filename)).stem.strip()
        stem = _TITLE_SUFFIX_RE.sub("", stem).strip(" _-·")
        if stem and 1 < len(stem) <= 40:
            return stem
    for raw_line in str(jd_text or "").splitlines():
        line = raw_line.strip().lstrip("#*-• ").strip()
        if not line:
            continue
        match = re.match(r"^(?:岗位名称|职位名称|招聘岗位|岗位|职位)[：:]\s*(.+)$", line)
        if match:
            candidate = match.group(1).strip()
            if 1 < len(candidate) <= 40:
                return candidate
        if 2 <= len(line) <= 28 and not any(ch in line for ch in "。；;，,"):
            cleaned = _TITLE_SUFFIX_RE.sub("", line).strip(" _-·")
            if cleaned:
                return cleaned
        break
    return "未命名岗位"


def extract_jd_from_file(file_path: str | Path, *, original_filename: str = "") -> dict[str, Any]:
    """Extract plain JD text from DOCX, PDF, TXT, MD, or image files."""
    path = Path(file_path)
    if not path.is_file():
        raise ValueError("未找到上传的文件")
    warnings: list[str] = []
    text = ""
    try:
        doc = load_document(path)
        text = str(doc.text or "").strip()
        warnings = list(doc.warnings or ())
    except OcrUnavailableError as exc:
        raise ValueError("当前环境暂不支持图片/扫描件 OCR，请上传 DOCX/PDF/TXT 或直接粘贴 JD 文本") from exc
    except Exception as exc:
        if path.suffix.lower() == ".pdf":
            try:
                from pypdf import PdfReader

                reader = PdfReader(str(path))
                pages = [(page.extract_text() or "").strip() for page in reader.pages]
                text = "\n\n".join(p for p in pages if p).strip()
                if text:
                    warnings.append("pdf_fallback:pypdf")
            except Exception:
                text = ""
        if not text:
            msg = str(exc).strip()
            if ".doc" in path.suffix.lower() and path.suffix.lower() != ".docx":
                raise ValueError("暂不支持旧版 .doc 格式，请另存为 .docx、.pdf 或直接粘贴 JD 文本") from exc
            raise ValueError(f"文件读取失败：{msg or type(exc).__name__}") from exc

    if not text:
        raise ValueError("文件中未能提取到有效文本，请确认不是空白文件或纯加密文档")
    return {
        "text": text,
        "warnings": warnings,
        "inferred_title": infer_position_title(text, filename=original_filename or path.name),
    }


def _short_def(text: str, limit: int = 120) -> str:
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(clean) <= limit:
        return clean
    return clean[: limit - 1] + "…"


def _numbered(items: list[str], *, empty: str = "无") -> str:
    if not items:
        return empty
    return "\n".join(f"{idx}. {item}" for idx, item in enumerate(items, 1))


def build_policy_human_view(
    snapshot_or_draft: Mapping[str, Any],
    *,
    jd_text: str = "",
) -> dict[str, Any]:
    """Build HR-friendly simplified view from either a frozen snapshot or a pending draft."""
    is_draft = "proposed_criteria" in snapshot_or_draft
    criteria = list((snapshot_or_draft.get("proposed_criteria") if is_draft else snapshot_or_draft.get("criteria")) or [])
    hard_ids = set((snapshot_or_draft.get("proposed_hard_filter_ids") if is_draft else snapshot_or_draft.get("hard_filter_ids")) or [])
    red_ids = set((snapshot_or_draft.get("proposed_red_line_ids") if is_draft else snapshot_or_draft.get("red_line_ids")) or [])
    exclusions = list((snapshot_or_draft.get("proposed_exclusions") if is_draft else snapshot_or_draft.get("exclusions")) or [])
    raw_desc = snapshot_or_draft.get("proposed_description") if is_draft else snapshot_or_draft.get("description")
    description = raw_desc.get("text") if isinstance(raw_desc, Mapping) else (str(raw_desc or "").strip())

    hard_items: list[str] = []
    focus_items: list[str] = []
    bonus_items: list[str] = []
    red_items: list[str] = []

    for row in criteria:
        if not isinstance(row, Mapping):
            continue
        cid = str(row.get("criterion_id") or "")
        name = str(row.get("name") or "").strip()
        if not name:
            continue
        definition = _short_def(str(row.get("definition") or ""), limit=100)
        line = f"{name}：{definition}" if definition and definition != name else name
        level = str(row.get("level") or "must")
        if cid in red_ids:
            red_items.append(f"【红线】{line}")
        elif cid in hard_ids:
            hard_items.append(line)
        elif level == "preferred":
            bonus_items.append(line)
        else:
            focus_items.append(line)

    for exc in exclusions:
        if not isinstance(exc, Mapping):
            continue
        reason = _short_def(str(exc.get("reason") or ""), limit=100)
        if reason:
            line = f"【排除】{reason}"
            if line not in red_items:
                red_items.append(line)

    blocking_issues: list[dict[str, str]] = []
    warning_issues: list[dict[str, str]] = []
    issue_lines: list[str] = []
    for iss in (snapshot_or_draft.get("issues") or []):
        if not isinstance(iss, Mapping):
            continue
        severity = str(iss.get("severity") or "warning")
        message = str(iss.get("message") or "").strip()
        if not message:
            continue
        entry = {
            "issue_id": str(iss.get("issue_id") or ""),
            "kind": str(iss.get("kind") or ""),
            "message": message,
        }
        if severity == "blocking":
            blocking_issues.append(entry)
            issue_lines.append(f"【阻塞】{message}")
        else:
            warning_issues.append(entry)
            issue_lines.append(f"【提示】{message}")

    summary = description.strip() if description else ""
    if not summary:
        source_text = str(jd_text or "").strip()
        if not source_text:
            for src in (snapshot_or_draft.get("sources") or []):
                if isinstance(src, Mapping) and str(src.get("content") or "").strip():
                    source_text = str(src["content"]).strip()
                    break
        summary = _short_def(source_text, limit=350) if source_text else "无"

    return {
        "hard_requirements": hard_items,
        "evaluation_focus": focus_items,
        "bonus_items": bonus_items,
        "red_lines_and_exclusions": red_items,
        "blocking_issues": blocking_issues,
        "warning_issues": warning_issues,
        "hard_requirements_text": _numbered(hard_items),
        "evaluation_focus_text": _numbered(focus_items),
        "bonus_items_text": _numbered(bonus_items),
        "red_lines_and_exclusions_text": _numbered(red_items),
        "issues_alert_text": "\n".join(issue_lines) if issue_lines else "无",
        "jd_summary_text": summary,
        "total_criteria_count": len(criteria),
    }


def _derive_retrieval_queries(title: str, snapshot_or_draft: Mapping[str, Any]) -> tuple[str, ...]:
    queries: list[str] = []
    clean_title = str(title or "").strip()
    if clean_title:
        queries.append(clean_title)
        stripped = re.sub(r"[（(][^）)]*[）)]", "", clean_title).strip()
        if stripped and stripped not in queries:
            queries.append(stripped)
    criteria = list(
        snapshot_or_draft.get("criteria")
        or snapshot_or_draft.get("proposed_criteria")
        or []
    )
    for row in criteria[:6]:
        if isinstance(row, Mapping):
            name = str(row.get("name") or "").strip()
            if name and len(name) <= 16 and name not in queries:
                queries.append(name)
        if len(queries) >= 6:
            break
    return tuple(queries)


def _merge_titles(existing: tuple[str, ...], position_title: str, aliases: list[str] | None = None) -> tuple[str, ...]:
    out: list[str] = []
    for raw in [position_title, *(aliases or []), *existing]:
        norm = _normalize_title(raw)
        if norm and norm not in out:
            out.append(norm)
    return tuple(out)


def parse_alias_list(raw: Any) -> list[str]:
    if isinstance(raw, (list, tuple)):
        items = [str(x) for x in raw]
    else:
        items = _QUERY_SPLIT_RE.split(str(raw or ""))
    out: list[str] = []
    for item in items:
        norm = _normalize_title(item)
        if norm and norm not in out:
            out.append(norm)
    return out


def ensure_review_export(
    store_root: str | Path,
    policy_id: str,
    *,
    version: int | None = None,
    pending_bundle: Mapping[str, Any] | None = None,
) -> Path | None:
    """Export (or return cached) review.xlsx for a frozen version or pending draft."""
    root = Path(store_root)
    if version is not None:
        out_dir = root / policy_id / "exports" / f"v{int(version):04d}"
        xlsx_path = out_dir / "review.xlsx"
        if xlsx_path.is_file():
            return xlsx_path
        ver_path = root / policy_id / "versions" / f"{int(version):04d}.json"
        if not ver_path.is_file():
            return None
        try:
            snap = parse_strict_json(ver_path.read_bytes())
            approval_id = str((snap.get("approval") or {}).get("approval_id") or "").strip()
            review_kind = str((snap.get("approval") or {}).get("review_kind") or "business_approval").strip()
            if not approval_id:
                return None
            inputs_path = root / policy_id / "review_inputs" / f"{approval_id}.json"
            if not inputs_path.is_file():
                return None
            inputs = parse_strict_json(inputs_path.read_bytes())
            export_v2_review(
                inputs["draft"],
                inputs["jd_ir"],
                inputs["validation"],
                review_kind=review_kind,
                output_dir=out_dir,
            )
            return xlsx_path if xlsx_path.is_file() else None
        except Exception:
            return None

    if isinstance(pending_bundle, Mapping):
        draft = pending_bundle.get("draft")
        jd_ir = pending_bundle.get("jd_ir")
        validation = pending_bundle.get("validation")
        if not (isinstance(draft, Mapping) and isinstance(jd_ir, Mapping) and isinstance(validation, Mapping)):
            return None
        draft_id = str(draft.get("draft_id") or "pending").strip()
        out_dir = root / policy_id / "exports" / f"pending-{draft_id}"
        xlsx_path = out_dir / "review.xlsx"
        if xlsx_path.is_file():
            return xlsx_path
        try:
            export_v2_review(draft, jd_ir, validation, review_kind="business_approval", output_dir=out_dir)
            return xlsx_path if xlsx_path.is_file() else None
        except Exception:
            return None
    return None


def _pending_bundle_path(store_root: Path, policy_id: str, draft_id: str) -> Path:
    return store_root / policy_id / "pending" / f"{draft_id}.json"


def _find_criterion(criteria: list[dict[str, Any]], target: str) -> dict[str, Any] | None:
    q = str(target or "").strip().casefold()
    if not q:
        return None
    for c in criteria:
        if str(c.get("criterion_id") or "").casefold() == q or str(c.get("name") or "").strip().casefold() == q:
            return c
    for c in criteria:
        name = str(c.get("name") or "").strip().casefold()
        if q in name or (name and name in q):
            return c
    return None


def _set_basis_rule(
    basis: dict[str, Any],
    *,
    requirement_kind: str,
    explicit_level: str | None,
    explicit_hard: bool,
    allows_exception: bool,
) -> None:
    rule = resolve_policy_v2_rule(
        requirement_kind=requirement_kind,
        explicit_level=explicit_level,
        explicit_hard=explicit_hard,
        allows_exception=allows_exception,
    )
    basis["requirement_kind"] = requirement_kind
    basis["explicit_level"] = explicit_level
    basis["explicit_hard"] = explicit_hard
    basis["allows_exception"] = allows_exception
    basis["basis"] = rule["basis"]
    basis["prohibition_ref"] = None
    basis["prohibited_fact"] = None


def _default_notable_pusher(registry: PolicyRegistry, policy_ids: set[str]) -> dict[str, Any]:
    import os

    base_id = (os.environ.get("DINGTALK_NOTABLE_BASE_ID") or "").strip()
    if not base_id:
        return {"skipped": True, "reason": "DINGTALK_NOTABLE_BASE_ID_MISSING"}
    from rn.notable_sync.__main__ import _build_client
    from rn.notable_sync.policy_sync import PolicyNotableSyncEngine

    client = _build_client()
    engine = PolicyNotableSyncEngine(registry, client)
    return engine.sync_once(direction="push", target_policy_ids=policy_ids)


class PolicyLifecycleService:
    """Manage formal Policy 2.0 registration, upgrades, adjustments, and status changes."""

    def __init__(
        self,
        *,
        registry: PolicyRegistry | None = None,
        notable_pusher: Callable[[set[str]], dict[str, Any]] | None = None,
        reviewer_fn: Callable[..., dict[str, Any]] | None = None,
    ) -> None:
        self.registry = registry or PolicyRegistry()
        self._notable_pusher = notable_pusher
        self._reviewer_fn = reviewer_fn

    def _save_semantic_review_audit(self, policy_id: str, label: str, payload: dict[str, Any]) -> None:
        try:
            target = self.registry.store_root / policy_id / "semantic_reviews" / f"{label}.json"
            serializable = {
                k: v for k, v in payload.items()
                if k not in {"final_draft", "final_validation"}
            }
            _atomic_write_json(target, serializable, allow_overwrite=True)
        except Exception:
            pass

    def _push_notable(self, policy_ids: set[str]) -> dict[str, Any]:
        if not policy_ids:
            return {"skipped": True}
        try:
            if self._notable_pusher is not None:
                return dict(self._notable_pusher(policy_ids) or {})
            return _default_notable_pusher(self.registry, policy_ids)
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}:{exc}"}

    def _upsert_route(self, updated_route: PolicyRoute) -> None:
        self.registry.reload()
        routes = self.registry.routes(include_inactive=True)
        new_routes: list[PolicyRoute] = []
        replaced = False
        for route in routes:
            if route.policy_id == updated_route.policy_id:
                new_routes.append(updated_route)
                replaced = True
            else:
                new_routes.append(route)
        if not replaced:
            new_routes.append(updated_route)
        self.registry.save_routes(new_routes)

    def load_pending_bundle(self, policy_id: str, draft_id: str) -> dict[str, Any] | None:
        if not policy_id or not draft_id:
            return None
        path = _pending_bundle_path(self.registry.store_root, policy_id, draft_id)
        if not path.is_file():
            return None
        data = parse_strict_json(path.read_bytes())
        return data if isinstance(data, dict) else None

    def _save_pending_bundle(self, policy_id: str, draft_id: str, bundle: dict[str, Any]) -> Path:
        path = _pending_bundle_path(self.registry.store_root, policy_id, draft_id)
        _atomic_write_json(path, bundle, allow_overwrite=True)
        return path

    def _load_frozen_inputs(self, policy_id: str, version: int) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any]]:
        snap = self.registry.store.load_snapshot(policy_id, version=version)
        approval_id = str(snap["approval"]["approval_id"])
        inputs_path = self.registry.store_root / policy_id / "review_inputs" / f"{approval_id}.json"
        if not inputs_path.is_file():
            raise PolicyEvidenceError("SOURCE_INVALID", f"Policy {policy_id} v{version} 缺少归档复核材料")
        inputs = parse_strict_json(inputs_path.read_bytes())
        return snap, inputs["draft"], inputs["jd_ir"], inputs["validation"]

    def check_existing_matches(self, position_title: str) -> list[dict[str, Any]]:
        self.registry.reload()
        matches = self.registry.find_similar_routes(position_title, include_inactive=True)
        return [
            {
                "match_kind": kind,
                "policy_id": route.policy_id,
                "titles": list(route.titles),
                "version": route.version,
                "status": route.status,
                "notable_status": STATUS_TO_NOTABLE.get(route.status, route.status),
                "default_location": route.default_location,
            }
            for kind, route in matches
        ]

    def _build_review_decision(
        self,
        draft: dict[str, Any],
        jd_ir: dict[str, Any],
        validation: dict[str, Any],
        *,
        owner_staff_id: str,
        auth_tag: str,
        resolve_blocking: bool = False,
        resolution_reason: str = "",
    ) -> dict[str, Any]:
        reviewed_at = utc_now_rfc3339()
        reviewer = _reviewer_id(owner_staff_id)
        review = build_v2_review_template(
            draft,
            jd_ir,
            validation,
            review_kind="business_approval",
            reviewed_by=reviewer,
        )
        review["reviewed_at"] = reviewed_at
        review["business_authorization_ref"] = f"{auth_tag}:{reviewer}:{reviewed_at}"
        review["confirmed"] = True
        review["confirm_all"] = True
        if resolve_blocking:
            issues_by_id = {str(i["issue_id"]): i for i in (draft.get("issues") or []) if isinstance(i, Mapping)}
            safe_reason = str(resolution_reason or "").strip() or f"HR({reviewer}) 确认放行阻塞项"
            for row in review["issue_resolutions"]:
                iss = issues_by_id.get(str(row["issue_id"]))
                if iss and iss.get("severity") == "blocking":
                    row["action"] = "resolve"
                    row["reason"] = safe_reason
        return review

    def register_policy_from_jd(
        self,
        jd_text: str,
        *,
        position_title: str = "",
        owner_staff_id: str,
        model: Any,
        mode: str = "auto",
        target_policy_id: str = "",
        aliases: list[str] | None = None,
        default_location: str = "",
        force_publish: bool = False,
    ) -> dict[str, Any]:
        text = str(jd_text or "").strip()
        if not text:
            raise ValueError("JD_TEXT_REQUIRED")
        title = str(position_title or "").strip() or infer_position_title(text)
        eff_mode = str(mode or "auto").strip().lower()
        target_pid = str(target_policy_id or "").strip()

        self.registry.reload()
        existing: PolicyRoute | None = None
        if target_pid:
            existing = self.registry.find_route_by_policy_id(target_pid, include_inactive=True)
            if existing is None:
                return {"status": "POLICY_NOT_FOUND", "policy_id": target_pid}
            if eff_mode == "auto":
                eff_mode = "upgrade"
        elif eff_mode == "auto":
            matches = self.check_existing_matches(title)
            if matches:
                return {
                    "status": "CONFLICT_CONFIRM_REQUIRED",
                    "position_title": title,
                    "existing_policies": matches,
                }
            eff_mode = "create_new"
        elif eff_mode == "upgrade":
            exact = [r for k, r in self.registry.find_similar_routes(title, include_inactive=True) if k == "exact"]
            if len(exact) == 1:
                existing = exact[0]
            else:
                matches = self.check_existing_matches(title)
                if not matches:
                    eff_mode = "create_new"
                else:
                    return {
                        "status": "CONFLICT_CONFIRM_REQUIRED",
                        "position_title": title,
                        "existing_policies": matches,
                    }

        now = utc_now_rfc3339()
        if eff_mode == "upgrade" and existing is not None:
            policy_id = existing.policy_id
            versions = self.registry.store.list_versions(policy_id)
            base_version = versions[-1] if versions else None
            if base_version is not None:
                prev_snap = self.registry.store.load_snapshot(policy_id, version=base_version)
                role_id = str(prev_snap.get("role_id") or generate_opaque_id("ROLE", [policy_id]))
            else:
                role_id = generate_opaque_id("ROLE", [policy_id])
        else:
            policy_id = generate_opaque_id("POL", [title, now])
            role_id = generate_opaque_id("ROLE", [policy_id])
            base_version = None

        single = _unwrap_single_model(model)
        cfg = RunConfig(
            provider_id=str(getattr(single, "provider_id", "offline") or "offline"),
            model_id=str(getattr(single, "model_id", "offline") or "offline"),
            model_version=getattr(single, "model_version", None),
            network_authorized=bool(getattr(single, "uses_network", False)),
            text_authorized=True,
            max_input_chars=40000,
            timeout_seconds=70.0,
        )
        built = build_policy_v2_draft(
            text,
            role_id=role_id,
            role_name=title,
            policy_id=policy_id,
            base_version=base_version,
            model=single,
            config=cfg,
        )
        draft = built["draft"]
        jd_ir = built["jd_ir"]
        validation = built["validation"]

        # Optional lightweight semantic Reviewer + 1-round controlled local auto-repair.
        import os

        reviewer_enabled = (os.environ.get("RECRUITER_POLICY_REVIEWER_ENABLED") or "true").strip().lower() not in {
            "false", "0", "off", "no",
        }
        semantic_review: dict[str, Any] | None = None
        review_notes = ""
        semantic_blocking: list[dict[str, Any]] = []
        if reviewer_enabled and (self._reviewer_fn is not None or callable(getattr(single, "generate", None))):
            if self._reviewer_fn is not None:
                semantic_review = self._reviewer_fn(
                    draft, jd_ir, validation, model=single, owner_staff_id=owner_staff_id,
                )
            else:
                from rn.policy_reviewer import run_review_and_controlled_repair

                semantic_review = run_review_and_controlled_repair(
                    draft, jd_ir, validation, model=single, owner_staff_id=owner_staff_id,
                )
            if isinstance(semantic_review, dict):
                draft = semantic_review.get("final_draft") or draft
                validation = semantic_review.get("final_validation") or validation
                review_notes = str(semantic_review.get("summary_text") or "").strip()
                semantic_blocking = [
                    i for i in (semantic_review.get("remaining_blocking_issues") or [])
                    if isinstance(i, Mapping)
                ]

        blocking_issues = [
            i for i in (draft.get("issues") or [])
            if isinstance(i, Mapping) and i.get("severity") == "blocking"
        ]
        all_blocking_count = len(blocking_issues) + len(semantic_blocking)

        def _semantic_summary() -> dict[str, Any] | None:
            if not isinstance(semantic_review, dict):
                return None
            return {
                "outcome": semantic_review.get("outcome"),
                "repair_rounds": semantic_review.get("repair_rounds", 0),
                "repaired_count": len(semantic_review.get("diff") or []),
                "diff": list(semantic_review.get("diff") or []),
                "remaining_issues": list(semantic_review.get("remaining_issues") or []),
                "summary_text": review_notes,
            }

        if all_blocking_count == 0 or force_publish:
            review = self._build_review_decision(
                draft,
                jd_ir,
                validation,
                owner_staff_id=owner_staff_id,
                auth_tag="dingtalk-policy-confirm" if force_publish else "dingtalk-policy-autopublish",
                resolve_blocking=bool(blocking_issues and force_publish),
            )
            snapshot = freeze_policy(
                draft,
                review=review,
                store=self.registry.store,
                expected_base_version=base_version,
                jd_ir=jd_ir,
                validation=validation,
                review_kind="business_approval",
            )
            if isinstance(semantic_review, dict):
                self._save_semantic_review_audit(policy_id, f"v{int(snapshot['version']):04d}", semantic_review)
            human_view = build_policy_human_view(snapshot, jd_text=text)
            route_status = "active" if force_publish else "auto_active_pending_review"
            merged_titles = _merge_titles(existing.titles if existing else (), title, aliases)
            queries = existing.retrieval_queries if (existing and existing.retrieval_queries) else _derive_retrieval_queries(title, snapshot)
            new_route = PolicyRoute(
                policy_id=policy_id,
                version=int(snapshot["version"]),
                profile_ids=existing.profile_ids if existing else (),
                titles=merged_titles,
                retrieval_queries=queries,
                default_location=str(default_location or (existing.default_location if existing else "")).strip(),
                status=route_status,
                hr_note=existing.hr_note if existing else "",
                uploaded_by=str(owner_staff_id or "").strip(),
                updated_at=now,
                source_jd_summary=human_view["jd_summary_text"],
                blocking_issues_count=0,
                pending_draft_id="",
                review_notes=review_notes,
            )
            self._upsert_route(new_route)
            ensure_review_export(self.registry.store_root, policy_id, version=int(snapshot["version"]))
            sync_res = self._push_notable({policy_id})
            out_pub: dict[str, Any] = {
                "status": "PUBLISHED",
                "policy_id": policy_id,
                "version": int(snapshot["version"]),
                "route_status": route_status,
                "notable_status": STATUS_TO_NOTABLE[route_status],
                "position_title": title,
                "titles": list(merged_titles),
                "human_view": human_view,
                "notable_sync": sync_res,
            }
            sr = _semantic_summary()
            if sr is not None:
                out_pub["semantic_review"] = sr
            return out_pub

        # Has blocking issues: save pending bundle without freezing/activating.
        bundle = {
            "draft": draft,
            "jd_ir": jd_ir,
            "validation": validation,
            "jd_text": text,
            "created_by": str(owner_staff_id or "").strip(),
            "created_at": now,
        }
        if isinstance(semantic_review, dict):
            self._save_semantic_review_audit(policy_id, f"pending-{draft['draft_id']}", semantic_review)
        self._save_pending_bundle(policy_id, draft["draft_id"], bundle)
        ensure_review_export(self.registry.store_root, policy_id, pending_bundle=bundle)
        human_view = build_policy_human_view(draft, jd_text=text)
        merged_titles = _merge_titles(existing.titles if existing else (), title, aliases)
        queries = existing.retrieval_queries if (existing and existing.retrieval_queries) else _derive_retrieval_queries(title, draft)
        if existing is not None and existing.version is not None:
            # Keep existing active version live while attaching pending upgrade draft.
            new_route = PolicyRoute(
                policy_id=policy_id,
                version=existing.version,
                profile_ids=existing.profile_ids,
                titles=merged_titles,
                retrieval_queries=queries,
                default_location=str(default_location or existing.default_location).strip(),
                status=existing.status,
                hr_note=existing.hr_note,
                uploaded_by=str(owner_staff_id or existing.uploaded_by).strip(),
                updated_at=now,
                source_jd_summary=existing.source_jd_summary or human_view["jd_summary_text"],
                blocking_issues_count=all_blocking_count,
                pending_draft_id=draft["draft_id"],
                review_notes=review_notes,
            )
        else:
            new_route = PolicyRoute(
                policy_id=policy_id,
                version=None,
                profile_ids=existing.profile_ids if existing else (),
                titles=merged_titles,
                retrieval_queries=queries,
                default_location=str(default_location or (existing.default_location if existing else "")).strip(),
                status="pending_blocking_review",
                hr_note=existing.hr_note if existing else "",
                uploaded_by=str(owner_staff_id or "").strip(),
                updated_at=now,
                source_jd_summary=human_view["jd_summary_text"],
                blocking_issues_count=all_blocking_count,
                pending_draft_id=draft["draft_id"],
                review_notes=review_notes,
            )
        self._upsert_route(new_route)
        sync_res = self._push_notable({policy_id})
        combined_blocking = list(human_view["blocking_issues"]) + [
            {
                "issue_id": str(i.get("issue_id") or ""),
                "kind": str(i.get("category") or ""),
                "message": str(i.get("reason") or ""),
            }
            for i in semantic_blocking
        ]
        out_pend: dict[str, Any] = {
            "status": "PENDING_BLOCKING_REVIEW",
            "policy_id": policy_id,
            "draft_id": draft["draft_id"],
            "position_title": title,
            "route_status": new_route.status,
            "notable_status": STATUS_TO_NOTABLE.get(new_route.status, new_route.status),
            "blocking_issues": combined_blocking,
            "human_view": human_view,
            "notable_sync": sync_res,
        }
        sr = _semantic_summary()
        if sr is not None:
            out_pend["semantic_review"] = sr
        return out_pend

    def publish_pending_policy(
        self,
        policy_id: str,
        *,
        owner_staff_id: str,
        resolution_reason: str = "",
        source: str = "dingtalk",
        push_notable: bool = True,
    ) -> dict[str, Any]:
        self.registry.reload()
        route = self.registry.find_route_by_policy_id(policy_id, include_inactive=True)
        if route is None:
            return {"status": "POLICY_NOT_FOUND", "policy_id": policy_id}
        if not route.pending_draft_id:
            return {"status": "NO_PENDING_DRAFT", "policy_id": policy_id}
        bundle = self.load_pending_bundle(policy_id, route.pending_draft_id)
        if bundle is None:
            return {"status": "PENDING_DRAFT_MISSING", "policy_id": policy_id, "draft_id": route.pending_draft_id}

        draft = copy.deepcopy(bundle["draft"])
        jd_ir = bundle["jd_ir"]
        validation = copy.deepcopy(bundle["validation"])
        versions = self.registry.store.list_versions(policy_id)
        current_latest = versions[-1] if versions else None
        if draft.get("base_version") != current_latest:
            draft["base_version"] = current_latest
            draft["draft_id"] = generate_opaque_id("DRF", [policy_id, current_latest, draft["draft_sha256"], utc_now_rfc3339()])
            draft["draft_sha256"] = compute_draft_hash(draft)
            validation["draft_sha256"] = draft["draft_sha256"]

        safe_reason = str(resolution_reason or "").strip() or (
            f"HR 在钉钉多维表审批通过放行 ({owner_staff_id})"
            if source == "notable"
            else f"HR({owner_staff_id}) 在钉钉确认放行阻塞项"
        )
        review = self._build_review_decision(
            draft,
            jd_ir,
            validation,
            owner_staff_id=owner_staff_id,
            auth_tag=f"{source}-policy-approve",
            resolve_blocking=True,
            resolution_reason=safe_reason,
        )
        snapshot = freeze_policy(
            draft,
            review=review,
            store=self.registry.store,
            expected_base_version=current_latest,
            jd_ir=jd_ir,
            validation=validation,
            review_kind="business_approval",
        )
        old_pending_path = _pending_bundle_path(self.registry.store_root, policy_id, route.pending_draft_id)
        old_pending_path.unlink(missing_ok=True)
        now = utc_now_rfc3339()
        human_view = build_policy_human_view(snapshot, jd_text=str(bundle.get("jd_text") or ""))
        new_route = PolicyRoute(
            policy_id=policy_id,
            version=int(snapshot["version"]),
            profile_ids=route.profile_ids,
            titles=route.titles,
            retrieval_queries=route.retrieval_queries or _derive_retrieval_queries(snapshot.get("role_name") or "", snapshot),
            default_location=route.default_location,
            status="active",
            hr_note=route.hr_note,
            uploaded_by=route.uploaded_by or str(owner_staff_id or "").strip(),
            updated_at=now,
            source_jd_summary=route.source_jd_summary or human_view["jd_summary_text"],
            blocking_issues_count=0,
            pending_draft_id="",
        )
        self._upsert_route(new_route)
        ensure_review_export(self.registry.store_root, policy_id, version=int(snapshot["version"]))
        sync_res = self._push_notable({policy_id}) if push_notable else {"skipped": True}
        return {
            "status": "PUBLISHED",
            "policy_id": policy_id,
            "version": int(snapshot["version"]),
            "route_status": "active",
            "notable_status": STATUS_TO_NOTABLE["active"],
            "position_title": snapshot.get("role_name") or (route.titles[0] if route.titles else policy_id),
            "human_view": human_view,
            "notable_sync": sync_res,
        }

    def adjust_registered_policy(
        self,
        policy_id: str,
        *,
        operations: list[dict[str, Any]],
        owner_staff_id: str,
        reason: str = "",
        resolve_blocking: bool = False,
        model: Any | None = None,
    ) -> dict[str, Any]:
        self.registry.reload()
        route = self.registry.find_route_by_policy_id(policy_id, include_inactive=True)
        if route is None:
            return {"status": "POLICY_NOT_FOUND", "policy_id": policy_id}
        ops = [op for op in (operations or []) if isinstance(op, dict)]
        if not ops:
            return {"status": "NO_OPERATIONS", "policy_id": policy_id}

        add_ops = [op for op in ops if str(op.get("op") or "").strip().lower() == "add"]
        other_ops = [op for op in ops if str(op.get("op") or "").strip().lower() != "add"]

        if add_ops:
            if model is None:
                return {"status": "MODEL_REQUIRED_FOR_ADD", "policy_id": policy_id}
            # Reconstruct JD text from pending bundle or latest frozen snapshot sources.
            source_text = ""
            if route.pending_draft_id:
                bundle = self.load_pending_bundle(policy_id, route.pending_draft_id)
                if bundle:
                    source_text = str(bundle.get("jd_text") or "")
                    if not source_text:
                        for s in (bundle["draft"].get("sources") or []):
                            if isinstance(s, Mapping) and str(s.get("content") or "").strip():
                                source_text = str(s["content"]).strip()
                                break
            elif route.version is not None:
                snap = self.registry.store.load_snapshot(policy_id, version=route.version)
                for s in (snap.get("sources") or []):
                    if isinstance(s, Mapping) and str(s.get("content") or "").strip():
                        source_text = str(s["content"]).strip()
                        break
            additions: list[str] = []
            for op in add_ops:
                cname = str(op.get("criterion") or op.get("name") or "").strip()
                defn = str(op.get("definition") or cname).strip()
                lvl = str(op.get("level") or "must").strip().lower()
                prefix = "硬性要求：" if lvl == "hard" else ("加分项：" if lvl == "bonus" else "要求：")
                if defn:
                    additions.append(f"- {prefix}{defn}")
            combined_jd = (source_text.rstrip() + "\n\n【HR补充要求】\n" + "\n".join(additions)).strip()
            title = route.titles[0] if route.titles else policy_id
            reg_res = self.register_policy_from_jd(
                combined_jd,
                position_title=title,
                owner_staff_id=owner_staff_id,
                model=model,
                mode="upgrade",
                target_policy_id=policy_id,
                force_publish=resolve_blocking,
            )
            if not other_ops or reg_res.get("status") not in {"PUBLISHED", "PENDING_BLOCKING_REVIEW"}:
                return reg_res
            # Fall through to apply remaining non-add ops on the newly created version/draft.
            self.registry.reload()
            route = self.registry.find_route_by_policy_id(policy_id, include_inactive=True)
            assert route is not None

        # Load base draft/ir/validation (pending draft preferred, else latest frozen version).
        jd_text = ""
        is_pending = bool(route.pending_draft_id)
        if is_pending:
            bundle = self.load_pending_bundle(policy_id, route.pending_draft_id)
            if bundle is None:
                return {"status": "PENDING_DRAFT_MISSING", "policy_id": policy_id}
            orig_draft = copy.deepcopy(bundle["draft"])
            jd_ir = bundle["jd_ir"]
            orig_validation = copy.deepcopy(bundle["validation"])
            jd_text = str(bundle.get("jd_text") or "")
            base_version = orig_draft.get("base_version")
        elif route.version is not None:
            snap, orig_draft, jd_ir, orig_validation = self._load_frozen_inputs(policy_id, route.version)
            orig_draft = copy.deepcopy(orig_draft)
            orig_validation = copy.deepcopy(orig_validation)
            base_version = int(route.version)
            orig_draft["base_version"] = base_version
            orig_draft["draft_id"] = generate_opaque_id(
                "DRF", [policy_id, base_version, orig_draft["draft_sha256"], utc_now_rfc3339()]
            )
            orig_draft["draft_sha256"] = compute_draft_hash(orig_draft)
            orig_validation["draft_sha256"] = orig_draft["draft_sha256"]
            for s in (snap.get("sources") or []):
                if isinstance(s, Mapping) and str(s.get("content") or "").strip():
                    jd_text = str(s["content"]).strip()
                    break
        else:
            return {"status": "NO_EDITABLE_POLICY", "policy_id": policy_id}

        criteria = copy.deepcopy(orig_draft["proposed_criteria"])
        hard_ids = [str(x) for x in (orig_draft.get("proposed_hard_filter_ids") or [])]
        red_ids = [str(x) for x in (orig_draft.get("proposed_red_line_ids") or [])]
        groups = copy.deepcopy(orig_draft.get("proposed_groups") or [])
        exclusions = copy.deepcopy(orig_draft.get("proposed_exclusions") or [])
        criterion_basis = copy.deepcopy(orig_draft["build_provenance"]["criterion_basis"])
        group_basis = copy.deepcopy(orig_draft["build_provenance"]["group_basis"])
        basis_by_cid = {str(b["criterion_id"]): b for b in criterion_basis}
        ir_units_by_id = {
            str(u["requirement_id"]): u
            for u in (jd_ir.get("requirements") or [])
            if isinstance(u, Mapping) and u.get("requirement_id")
        }

        def _locked_explicit_level(basis_entry: Mapping[str, Any]) -> str | None:
            for rid in (basis_entry.get("requirement_ids") or []):
                unit = ir_units_by_id.get(str(rid))
                if unit is None:
                    continue
                lvl = "preferred" if unit.get("clause_type") == "preference" else unit.get("explicit_level")
                if lvl is not None:
                    return str(lvl)
            return None

        notes: list[str] = []
        removed_any = False

        for op_item in other_ops:
            op = str(op_item.get("op") or "").strip().lower()
            target_name = str(op_item.get("criterion") or op_item.get("name") or "").strip()
            crit = _find_criterion(criteria, target_name)
            if crit is None:
                notes.append(f"未找到判据：{target_name}")
                continue
            cid = str(crit["criterion_id"])
            cname = str(crit.get("name") or cid)
            basis_row = basis_by_cid[cid]
            locked_lvl = _locked_explicit_level(basis_row)
            if op == "set_hard":
                eff_level = locked_lvl or "must"
                if locked_lvl == "preferred":
                    notes.append(f"判据「{cname}」原文为明示偏好，已设为硬门槛")
                crit["level"] = "must" if locked_lvl is None else locked_lvl
                if cid not in hard_ids:
                    hard_ids.append(cid)
                red_ids = [x for x in red_ids if x != cid]
                _set_basis_rule(
                    basis_row,
                    requirement_kind="other",
                    explicit_level=eff_level,
                    explicit_hard=True,
                    allows_exception=False,
                )
                notes.append(f"设为硬门槛：{cname}")
            elif op == "set_focus":
                eff_level = locked_lvl or "must"
                crit["level"] = "must" if locked_lvl is None else locked_lvl
                hard_ids = [x for x in hard_ids if x != cid]
                red_ids = [x for x in red_ids if x != cid]
                _set_basis_rule(
                    basis_row,
                    requirement_kind="other",
                    explicit_level=eff_level,
                    explicit_hard=False,
                    allows_exception=False,
                )
                notes.append(f"设为重点评估项：{cname}")
            elif op == "set_bonus":
                eff_level = locked_lvl or "preferred"
                crit["level"] = "preferred" if locked_lvl is None else locked_lvl
                hard_ids = [x for x in hard_ids if x != cid]
                red_ids = [x for x in red_ids if x != cid]
                _set_basis_rule(
                    basis_row,
                    requirement_kind="other",
                    explicit_level=eff_level,
                    explicit_hard=False,
                    allows_exception=False,
                )
                if locked_lvl and locked_lvl != "preferred":
                    notes.append(f"已移出硬门槛：{cname}（原文明确要求必需，若需改为加分项请重传修订后的 JD）")
                else:
                    notes.append(f"设为加分项：{cname}")
            elif op == "remove":
                removed_req_ids = list(basis_row.get("requirement_ids") or [])
                removed_refs = copy.deepcopy(crit.get("source_refs") or [])
                if removed_req_ids and removed_refs:
                    exclusions.append({
                        "reason": str(reason or "").strip() or f"HR 钉钉微调移除判据「{cname}」",
                        "requirement_ids": removed_req_ids,
                        "source_refs": removed_refs,
                    })
                criteria = [c for c in criteria if str(c["criterion_id"]) != cid]
                hard_ids = [x for x in hard_ids if x != cid]
                red_ids = [x for x in red_ids if x != cid]
                basis_by_cid.pop(cid, None)
                removed_any = True
                # Rebuild groups & clear dissolved group_id pointers.
                new_groups: list[dict[str, Any]] = []
                dissolved_cids: set[str] = set()
                for grp in groups:
                    members = [m for m in (grp.get("criterion_ids") or []) if m != cid]
                    if len(members) >= 2:
                        grp["criterion_ids"] = members
                        new_groups.append(grp)
                    else:
                        dissolved_cids.update(members)
                for c in criteria:
                    if str(c.get("criterion_id")) in dissolved_cids or c.get("group_id") not in {g["group_id"] for g in new_groups}:
                        c["group_id"] = None
                groups = new_groups
                # Update group_basis entries to keep Policy 2.0 invariants satisfied.
                for gb in group_basis:
                    remaining = [c_id for c_id in (gb.get("criterion_ids") or []) if c_id != cid]
                    gb["criterion_ids"] = remaining
                    if not remaining:
                        gb["disposition"] = "excluded"
                        gb["group_id"] = None
                    elif len(remaining) == 1:
                        gb["disposition"] = "in_definition"
                        gb["group_id"] = None
                    elif gb.get("group_id") not in {g["group_id"] for g in groups}:
                        gb["group_id"] = None
                notes.append(f"已移除：{cname}")

        if not criteria:
            return {"status": "CANNOT_REMOVE_ALL_CRITERIA", "policy_id": policy_id, "changes": notes}

        criterion_basis = [basis_by_cid[str(c["criterion_id"])] for c in criteria]
        changes: dict[str, Any] = {
            "proposed_criteria": criteria,
            "proposed_hard_filter_ids": hard_ids,
            "proposed_red_line_ids": red_ids,
            "criterion_basis": criterion_basis,
        }
        if removed_any:
            changes["proposed_groups"] = groups
            changes["proposed_exclusions"] = exclusions
            changes["group_basis"] = group_basis

        now = utc_now_rfc3339()
        reviewer = _reviewer_id(owner_staff_id)
        revision = {
            "draft_sha256": orig_draft["draft_sha256"],
            "reviewed_by": reviewer,
            "reviewed_at": now,
            "reason": str(reason or "").strip() or ("HR 钉钉微调判据：" + "；".join(notes)),
            "changes": changes,
        }
        revised_draft, revised_validation = revise_v2_draft(orig_draft, jd_ir, orig_validation, revision)
        blocking_issues = [
            i for i in (revised_draft.get("issues") or [])
            if isinstance(i, Mapping) and i.get("severity") == "blocking"
        ]

        if not blocking_issues or resolve_blocking:
            versions = self.registry.store.list_versions(policy_id)
            expected_base = versions[-1] if versions else None
            review = self._build_review_decision(
                revised_draft,
                jd_ir,
                revised_validation,
                owner_staff_id=owner_staff_id,
                auth_tag="dingtalk-policy-revise",
                resolve_blocking=bool(blocking_issues and resolve_blocking),
                resolution_reason=reason or "HR 在钉钉微调并确认放行",
            )
            snapshot = freeze_policy(
                revised_draft,
                review=review,
                store=self.registry.store,
                expected_base_version=expected_base,
                jd_ir=jd_ir,
                validation=revised_validation,
                review_kind="business_approval",
            )
            if is_pending:
                _pending_bundle_path(self.registry.store_root, policy_id, route.pending_draft_id).unlink(missing_ok=True)
            human_view = build_policy_human_view(snapshot, jd_text=jd_text)
            new_route = PolicyRoute(
                policy_id=policy_id,
                version=int(snapshot["version"]),
                profile_ids=route.profile_ids,
                titles=route.titles,
                retrieval_queries=route.retrieval_queries,
                default_location=route.default_location,
                status="active",
                hr_note=route.hr_note,
                uploaded_by=str(owner_staff_id or route.uploaded_by).strip(),
                updated_at=now,
                source_jd_summary=route.source_jd_summary or human_view["jd_summary_text"],
                blocking_issues_count=0,
                pending_draft_id="",
            )
            self._upsert_route(new_route)
            ensure_review_export(self.registry.store_root, policy_id, version=int(snapshot["version"]))
            sync_res = self._push_notable({policy_id})
            return {
                "status": "PUBLISHED",
                "policy_id": policy_id,
                "version": int(snapshot["version"]),
                "route_status": "active",
                "notable_status": STATUS_TO_NOTABLE["active"],
                "changes": notes,
                "human_view": human_view,
                "notable_sync": sync_res,
            }

        # Still has unresolved blocking issues: replace pending bundle.
        if is_pending:
            _pending_bundle_path(self.registry.store_root, policy_id, route.pending_draft_id).unlink(missing_ok=True)
        bundle = {
            "draft": revised_draft,
            "jd_ir": jd_ir,
            "validation": revised_validation,
            "jd_text": jd_text,
            "created_by": str(owner_staff_id or route.uploaded_by).strip(),
            "created_at": now,
        }
        self._save_pending_bundle(policy_id, revised_draft["draft_id"], bundle)
        ensure_review_export(self.registry.store_root, policy_id, pending_bundle=bundle)
        human_view = build_policy_human_view(revised_draft, jd_text=jd_text)
        new_route = PolicyRoute(
            policy_id=policy_id,
            version=route.version,
            profile_ids=route.profile_ids,
            titles=route.titles,
            retrieval_queries=route.retrieval_queries,
            default_location=route.default_location,
            status=route.status,
            hr_note=route.hr_note,
            uploaded_by=str(owner_staff_id or route.uploaded_by).strip(),
            updated_at=now,
            source_jd_summary=route.source_jd_summary or human_view["jd_summary_text"],
            blocking_issues_count=len(blocking_issues),
            pending_draft_id=revised_draft["draft_id"],
        )
        self._upsert_route(new_route)
        sync_res = self._push_notable({policy_id})
        return {
            "status": "PENDING_BLOCKING_REVIEW",
            "policy_id": policy_id,
            "draft_id": revised_draft["draft_id"],
            "changes": notes,
            "blocking_issues": human_view["blocking_issues"],
            "human_view": human_view,
            "notable_sync": sync_res,
        }

    def promote_temp_policy(
        self,
        snapshot: Mapping[str, Any],
        *,
        jd_text: str,
        position_title: str,
        owner_staff_id: str,
        model: Any,
        mode: str = "auto",
        target_policy_id: str = "",
        aliases: list[str] | None = None,
        default_location: str = "",
    ) -> dict[str, Any]:
        """Promote a session-scoped temp policy snapshot into a formal Policy 2.0 record."""
        base_text = str(jd_text or "").strip()
        if not base_text:
            for src in (snapshot.get("sources") or []):
                if isinstance(src, Mapping) and src.get("kind") != "human_amendment" and str(src.get("content") or "").strip():
                    base_text = str(src["content"]).strip()
                    break
        amendments = [
            str(src.get("content") or "").strip()
            for src in (snapshot.get("sources") or [])
            if isinstance(src, Mapping) and src.get("kind") == "human_amendment" and str(src.get("content") or "").strip()
        ]
        if amendments:
            missing = [a for a in amendments if a not in base_text]
            if missing:
                base_text = (base_text + "\n\n【HR补充要求】\n" + "\n".join(f"- {m}" for m in missing)).strip()
        return self.register_policy_from_jd(
            base_text,
            position_title=position_title or str(snapshot.get("role_name") or ""),
            owner_staff_id=owner_staff_id,
            model=model,
            mode=mode,
            target_policy_id=target_policy_id,
            aliases=aliases,
            default_location=default_location,
        )

    def update_policy_status_or_metadata(
        self,
        policy_id: str,
        *,
        status: str | None = None,
        titles: list[str] | None = None,
        default_location: str | None = None,
        hr_note: str | None = None,
        owner_staff_id: str = "",
        push_notable: bool = True,
    ) -> dict[str, Any]:
        self.registry.reload()
        route = self.registry.find_route_by_policy_id(policy_id, include_inactive=True)
        if route is None:
            return {"status": "POLICY_NOT_FOUND", "policy_id": policy_id}
        new_status = status if status is not None else route.status
        new_titles = _merge_titles((), titles[0], titles[1:]) if titles else route.titles
        new_location = str(default_location).strip() if default_location is not None else route.default_location
        new_note = str(hr_note).strip() if hr_note is not None else route.hr_note
        updated_route = PolicyRoute(
            policy_id=route.policy_id,
            version=route.version,
            profile_ids=route.profile_ids,
            titles=new_titles,
            retrieval_queries=route.retrieval_queries,
            default_location=new_location,
            status=new_status,
            hr_note=new_note,
            uploaded_by=route.uploaded_by or str(owner_staff_id or "").strip(),
            updated_at=utc_now_rfc3339(),
            source_jd_summary=route.source_jd_summary,
            blocking_issues_count=route.blocking_issues_count,
            pending_draft_id=route.pending_draft_id,
            review_notes=route.review_notes,
        )
        self._upsert_route(updated_route)
        sync_res = self._push_notable({policy_id}) if push_notable else {"skipped": True}
        return {
            "status": "UPDATED",
            "policy_id": policy_id,
            "route_status": updated_route.status,
            "notable_status": STATUS_TO_NOTABLE.get(updated_route.status, updated_route.status),
            "titles": list(updated_route.titles),
            "default_location": updated_route.default_location,
            "hr_note": updated_route.hr_note,
            "notable_sync": sync_res,
        }
