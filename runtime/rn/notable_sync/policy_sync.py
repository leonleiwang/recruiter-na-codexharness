"""Bidirectional DingTalk Notable sync engine for the 岗位Policy表 sheet.

- Pull phase: reads HR-editable columns (审批状态 / 匹配别名 / 默认城市 / HR备注)
  from Notable and updates local registry.json. When a pending-blocking Policy
  is changed to 已复核/已生效 in Notable, automatically freezes & activates it.
- Push phase: ensures all local Policies (including the existing 7) appear in
  岗位Policy表 with simplified human-readable columns and review.xlsx attachments.
"""
from __future__ import annotations

import hashlib
import json
import sys
import time
from pathlib import Path
from typing import Any

from match.policy_evidence.contracts import utc_now_rfc3339
from rn.notable_sync.sync import _has_attachment, _normalize_cell
from rn.policy_lifecycle import (
    STATUS_TO_NOTABLE,
    PolicyLifecycleService,
    build_policy_human_view,
    ensure_review_export,
    parse_alias_list,
    parse_notable_status,
)
from rn.resume_screening.decision.policy_registry import PolicyRegistry, PolicyRoute

POLICY_SHEET_NAME = "岗位Policy表"
POLICY_PK_COLUMN = "Policy ID"
POLICY_ATTACHMENT_COLUMN = "完整复核材料"

POLICY_SHEET_COLUMNS: tuple[str, ...] = (
    "Policy ID",
    "岗位名称",
    "审批状态",
    "当前版本",
    "硬门槛",
    "重点评估项",
    "加分项",
    "红线/排除项",
    "待关注/阻塞提醒",
    "匹配别名",
    "默认城市",
    "原JD摘要",
    "HR备注",
    "来源/上传人",
    "最近更新时间",
)

HR_EDITABLE_COLUMNS: frozenset[str] = frozenset({
    "审批状态",
    "匹配别名",
    "默认城市",
    "HR备注",
})


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


class PolicyNotableSyncEngine:
    """Bidirectional sync between PolicyRegistry/store and Notable 岗位Policy表."""

    def __init__(
        self,
        registry: PolicyRegistry,
        client: Any | None = None,
        *,
        lifecycle: PolicyLifecycleService | None = None,
        state_path: Path | None = None,
    ) -> None:
        self.registry = registry
        self.client = client
        self.lifecycle = lifecycle or PolicyLifecycleService(registry=registry, notable_pusher=lambda _ids: {"skipped": True})
        self.state_path = Path(state_path) if state_path else (registry.store_root / ".notable_policy_sync_state.json")

    def _load_state(self) -> dict[str, str]:
        if not self.state_path.is_file():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            att = data.get("attachments") if isinstance(data, dict) else None
            return {str(k): str(v) for k, v in att.items()} if isinstance(att, dict) else {}
        except Exception:
            return {}

    def _save_state(self, attachments: dict[str, str]) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"attachments": attachments, "updated_at": utc_now_rfc3339()}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            tmp.replace(self.state_path)
        except Exception:
            pass

    def _ensure_sheet_and_fields(self) -> str:
        assert self.client is not None
        sheets = self.client.list_sheets()
        target = next((s for s in sheets if str(s.get("name") or "").strip() == POLICY_SHEET_NAME), None)
        if target is None:
            field_defs = [{"name": col, "type": "text", "property": {}} for col in POLICY_SHEET_COLUMNS]
            created = self.client.create_sheet(POLICY_SHEET_NAME, field_defs)
            sheet_id = str(created.get("id") or created.get("sheetId") or "").strip()
            if not sheet_id:
                sheets = self.client.list_sheets()
                target = next((s for s in sheets if str(s.get("name") or "").strip() == POLICY_SHEET_NAME), None)
                sheet_id = str((target or {}).get("id") or "").strip()
            if not sheet_id:
                raise RuntimeError(f"NOTABLE_SHEET_ID_MISSING:{POLICY_SHEET_NAME}")
        else:
            sheet_id = str(target.get("id") or "").strip()
            existing_fields = {
                str(f.get("name") or "").strip()
                for f in self.client.list_fields(sheet_id)
            }
            for col in POLICY_SHEET_COLUMNS:
                if col not in existing_fields:
                    self.client.create_field(sheet_id, col, field_type="text")

        if hasattr(self.client, "upload_attachment"):
            existing_fields = {
                str(f.get("name") or "").strip()
                for f in self.client.list_fields(sheet_id)
            }
            if POLICY_ATTACHMENT_COLUMN not in existing_fields:
                self.client.create_field(sheet_id, POLICY_ATTACHMENT_COLUMN, field_type="attachment")
        return sheet_id

    def _build_row(self, route: PolicyRoute) -> tuple[dict[str, str], Path | None]:
        pid = route.policy_id
        position_title = route.titles[0] if route.titles else pid
        jd_text = ""
        human_view: dict[str, Any] | None = None
        export_path: Path | None = None

        if route.pending_draft_id and route.status == "pending_blocking_review":
            bundle = self.lifecycle.load_pending_bundle(pid, route.pending_draft_id)
            if bundle:
                jd_text = str(bundle.get("jd_text") or "")
                human_view = build_policy_human_view(bundle["draft"], jd_text=jd_text)
                position_title = str(bundle["draft"].get("role_name") or position_title)
                export_path = ensure_review_export(self.registry.store_root, pid, pending_bundle=bundle)
        elif route.version is not None:
            try:
                snap = self.registry.store.load_snapshot(pid, version=route.version)
                human_view = build_policy_human_view(snap)
                position_title = str(snap.get("role_name") or position_title)
                export_path = ensure_review_export(self.registry.store_root, pid, version=route.version)
            except Exception:
                human_view = None

        if route.pending_draft_id and route.status != "pending_blocking_review":
            # Active policy with a pending upgrade draft blocked on issues: surface alert.
            bundle = self.lifecycle.load_pending_bundle(pid, route.pending_draft_id)
            if bundle:
                pending_view = build_policy_human_view(bundle["draft"], jd_text=str(bundle.get("jd_text") or ""))
                if human_view is None:
                    human_view = pending_view
                else:
                    human_view["issues_alert_text"] = (
                        f"（新版升级草稿有阻塞项待确认，当前仍运行 v{route.version}）\n"
                        + pending_view["issues_alert_text"]
                    )
                export_path = ensure_review_export(self.registry.store_root, pid, pending_bundle=bundle) or export_path

        if human_view is None:
            human_view = {
                "hard_requirements_text": "无",
                "evaluation_focus_text": "无",
                "bonus_items_text": "无",
                "red_lines_and_exclusions_text": "无",
                "issues_alert_text": "无",
                "jd_summary_text": route.source_jd_summary or "无",
            }

        if route.review_notes:
            base_alert = str(human_view.get("issues_alert_text") or "").strip()
            if not base_alert or base_alert == "无":
                human_view["issues_alert_text"] = route.review_notes
            elif route.review_notes not in base_alert:
                human_view["issues_alert_text"] = f"{base_alert}\n{route.review_notes}"

        version_label = f"v{route.version}" if route.version is not None else "待发布"
        if route.pending_draft_id and route.version is not None:
            version_label = f"v{route.version}（新草稿待审）"

        row = {
            "Policy ID": pid,
            "岗位名称": position_title,
            "审批状态": STATUS_TO_NOTABLE.get(route.status, route.status),
            "当前版本": version_label,
            "硬门槛": human_view["hard_requirements_text"],
            "重点评估项": human_view["evaluation_focus_text"],
            "加分项": human_view["bonus_items_text"],
            "红线/排除项": human_view["red_lines_and_exclusions_text"],
            "待关注/阻塞提醒": human_view["issues_alert_text"],
            "匹配别名": "、".join(route.titles),
            "默认城市": route.default_location,
            "原JD摘要": route.source_jd_summary or human_view["jd_summary_text"],
            "HR备注": route.hr_note,
            "来源/上传人": route.uploaded_by or "历史存量",
            "最近更新时间": route.updated_at or "",
        }
        return row, export_path

    def sync_once(
        self,
        *,
        direction: str = "both",
        target_policy_ids: set[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        started = time.perf_counter()
        self.registry.reload()
        all_routes = self.registry.routes(include_inactive=True)
        selected_routes = [
            r for r in all_routes
            if target_policy_ids is None or r.policy_id in target_policy_ids
        ]

        if dry_run:
            return {
                "dry_run": True,
                "direction": direction,
                "sheet": POLICY_SHEET_NAME,
                "policy_count": len(selected_routes),
                "columns": list(POLICY_SHEET_COLUMNS),
                "policies": [
                    {
                        "policy_id": r.policy_id,
                        "titles": list(r.titles),
                        "version": r.version,
                        "status": r.status,
                    }
                    for r in selected_routes
                ],
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        if self.client is None:
            raise ValueError("NOTABLE_CLIENT_REQUIRED")

        sheet_id = self._ensure_sheet_and_fields()
        existing_records = self.client.list_all_records(sheet_id)
        existing_by_pk: dict[str, tuple[str, dict[str, str], Any]] = {}
        for rec in existing_records:
            rec_id = str(rec.get("id") or "").strip()
            fields = rec.get("fields") or {}
            pk_val = _normalize_cell(fields.get(POLICY_PK_COLUMN))
            if rec_id and pk_val:
                existing_by_pk[pk_val] = (
                    rec_id,
                    {col: _normalize_cell(fields.get(col)) for col in POLICY_SHEET_COLUMNS},
                    fields.get(POLICY_ATTACHMENT_COLUMN),
                )

        pulled_updates = 0
        promoted_ids: set[str] = set()
        rejected_transitions: set[str] = set()

        # Pull phase: sync HR-editable columns from Notable back to registry.json.
        if direction in {"both", "pull"}:
            route_by_id = {r.policy_id: r for r in all_routes}
            registry_dirty = False
            for pid, (_rec_id, fields, _att) in existing_by_pk.items():
                if target_policy_ids is not None and pid not in target_policy_ids:
                    continue
                route = route_by_id.get(pid)
                if route is None:
                    continue

                notable_status_raw = fields.get("审批状态", "")
                parsed_status = parse_notable_status(notable_status_raw)
                notable_note = fields.get("HR备注", "")
                notable_location = fields.get("默认城市", "")
                notable_aliases = parse_alias_list(fields.get("匹配别名", ""))

                # Promote pending blocking draft if HR flipped status to active/approved in Notable.
                promote_attempted = False
                if (
                    route.pending_draft_id
                    and parsed_status == "active"
                ):
                    promote_attempted = True
                    try:
                        res = self.lifecycle.publish_pending_policy(
                            pid,
                            owner_staff_id="notable_hr",
                            resolution_reason=notable_note or "HR 在钉钉多维表审批通过放行",
                            source="notable",
                            push_notable=False,
                        )
                        if res.get("status") == "PUBLISHED":
                            promoted_ids.add(pid)
                            pulled_updates += 1
                            self.registry.reload()
                            updated_r = self.registry.find_route_by_policy_id(pid, include_inactive=True)
                            if updated_r is not None:
                                route_by_id[pid] = updated_r
                                route = updated_r
                    except Exception as exc:
                        print(
                            f"[policy-sync] promote_error policy_id={pid} err={type(exc).__name__}:{exc}",
                            file=sys.stderr,
                            flush=True,
                        )

                new_status = parsed_status if parsed_status is not None else route.status
                # Never regress an already-promoted active policy or flip a failed promotion to active.
                if promote_attempted:
                    new_status = route.status
                    if pid not in promoted_ids:
                        rejected_transitions.add(pid)
                if new_status in {"active", "auto_active_pending_review"} and route.version is None:
                    new_status = "pending_blocking_review" if route.pending_draft_id else route.status
                    rejected_transitions.add(pid)
                new_titles = tuple(notable_aliases) if notable_aliases else route.titles
                new_location = notable_location
                new_note = notable_note

                if (
                    new_status != route.status
                    or new_titles != route.titles
                    or new_location != route.default_location
                    or new_note != route.hr_note
                ):
                    route_by_id[pid] = PolicyRoute(
                        policy_id=route.policy_id,
                        version=route.version,
                        profile_ids=route.profile_ids,
                        titles=new_titles,
                        retrieval_queries=route.retrieval_queries,
                        default_location=new_location,
                        status=new_status,
                        hr_note=new_note,
                        uploaded_by=route.uploaded_by,
                        updated_at=utc_now_rfc3339(),
                        source_jd_summary=route.source_jd_summary,
                        blocking_issues_count=route.blocking_issues_count,
                        pending_draft_id=route.pending_draft_id,
                        review_notes=route.review_notes,
                    )
                    pulled_updates += 1
                    registry_dirty = True

            if registry_dirty:
                ordered = [route_by_id[r.policy_id] for r in all_routes]
                self.registry.save_routes(ordered)

        if direction == "pull":
            return {
                "dry_run": False,
                "direction": direction,
                "pulled_updates": pulled_updates,
                "promoted_from_notable": sorted(promoted_ids),
            "rejected_transitions": sorted(rejected_transitions),
                "created": 0,
                "updated": 0,
                "unchanged": 0,
                "attachments": {"uploaded": 0, "skipped": 0, "failed": 0},
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        # Push phase: write local Policies to Notable.
        self.registry.reload()
        refreshed_routes = [
            r for r in self.registry.routes(include_inactive=True)
            if target_policy_ids is None or r.policy_id in target_policy_ids
        ]
        to_create: list[dict[str, Any]] = []
        to_update: list[dict[str, Any]] = []
        unchanged = 0
        export_paths: dict[str, Path] = {}

        for route in refreshed_routes:
            desired_fields, exp_path = self._build_row(route)
            if exp_path is not None:
                export_paths[route.policy_id] = exp_path
            prev = existing_by_pk.get(route.policy_id)
            if prev is None:
                to_create.append({"fields": desired_fields})
                continue
            rec_id, prev_fields, _att = prev
            if direction == "push":
                changed_cols = {col: val for col, val in desired_fields.items() if prev_fields.get(col, "") != val}
            else:
                # In bidirectional sync, preserve HR-editable cells unless just promoted.
                changed_cols = {
                    col: val
                    for col, val in desired_fields.items()
                    if (col not in HR_EDITABLE_COLUMNS or (col == "审批状态" and route.policy_id in (promoted_ids | rejected_transitions)))
                    and prev_fields.get(col, "") != val
                }
            if changed_cols:
                to_update.append({"id": rec_id, "fields": changed_cols})
            else:
                unchanged += 1

        created = self.client.create_records(sheet_id, to_create) if to_create else 0
        updated = self.client.update_records(sheet_id, to_update) if to_update else 0

        # Attachment phase: upload review.xlsx once per version/draft hash.
        att_stats = {"uploaded": 0, "skipped": 0, "failed": 0}
        if hasattr(self.client, "upload_attachment") and export_paths:
            state = self._load_state()
            state_dirty = False
            latest_records = self.client.list_all_records(sheet_id) if created > 0 else existing_records
            rec_map = {
                _normalize_cell((rec.get("fields") or {}).get(POLICY_PK_COLUMN)): rec
                for rec in latest_records
            }
            for pid, exp_path in export_paths.items():
                rec = rec_map.get(pid)
                if not rec or not exp_path.is_file():
                    continue
                rec_id = str(rec.get("id") or "").strip()
                has_att = _has_attachment((rec.get("fields") or {}).get(POLICY_ATTACHMENT_COLUMN))
                try:
                    file_sha = f"{exp_path.parent.name}:{_sha256_file(exp_path)}"
                    if has_att and state.get(pid) == file_sha:
                        att_stats["skipped"] += 1
                        continue
                    token = self.client.upload_attachment(
                        exp_path,
                        f"{pid}_review.xlsx",
                        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    )
                    self.client.update_records(
                        sheet_id,
                        [{"id": rec_id, "fields": {POLICY_ATTACHMENT_COLUMN: [{"fileToken": token}]}}],
                        batch_size=10,
                    )
                    state[pid] = file_sha
                    state_dirty = True
                    att_stats["uploaded"] += 1
                except Exception as exc:
                    att_stats["failed"] += 1
                    print(
                        f"[policy-sync] attachment_error policy_id={pid} err={type(exc).__name__}:{exc}",
                        file=sys.stderr,
                        flush=True,
                    )
            if state_dirty:
                self._save_state(state)

        return {
            "dry_run": False,
            "direction": direction,
            "pulled_updates": pulled_updates,
            "promoted_from_notable": sorted(promoted_ids),
            "rejected_transitions": sorted(rejected_transitions),
            "created": created,
            "updated": updated,
            "unchanged": unchanged,
            "attachments": att_stats,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
