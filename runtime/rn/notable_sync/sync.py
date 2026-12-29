"""Idempotent one-way sync engine: MySQL (source of truth) -> DingTalk Notable."""
from __future__ import annotations

import hashlib
from pathlib import Path
import sys
import time
from typing import Any

from rn.notable_sync.reader import SHEET_ORDER, SHEET_PRIMARY_KEYS, SHEET_SCHEMAS

RESUME_ATTACHMENT_COLUMN = "简历原件"
RESUME_DIGEST_COLUMN = "原件指纹"


def _has_attachment(value: Any) -> bool:
    if isinstance(value, list):
        return len(value) > 0
    if isinstance(value, dict):
        return bool(value)
    return bool(str(value or "").strip())


def _normalize_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        return str(value.get("text") or value.get("name") or "").strip()
    if isinstance(value, list):
        return "、".join(_normalize_cell(x) for x in value if _normalize_cell(x))
    return str(value).strip()


class NotableSyncEngine:
    """One-way, idempotent upsert engine keyed by MySQL primary keys."""

    def __init__(self, reader: Any, client: Any | None = None) -> None:
        self.reader = reader
        self.client = client

    def _ensure_sheet_and_fields(self, sheet_name: str, columns: tuple[str, ...]) -> str:
        assert self.client is not None
        sheets = self.client.list_sheets()
        target = next((s for s in sheets if str(s.get("name") or "").strip() == sheet_name), None)
        if target is None:
            field_defs = [{"name": col, "type": "text", "property": {}} for col in columns]
            created = self.client.create_sheet(sheet_name, field_defs)
            sheet_id = str(created.get("id") or created.get("sheetId") or "").strip()
            if not sheet_id:
                sheets = self.client.list_sheets()
                target = next((s for s in sheets if str(s.get("name") or "").strip() == sheet_name), None)
                sheet_id = str((target or {}).get("id") or "").strip()
            if not sheet_id:
                raise RuntimeError(f"NOTABLE_SHEET_ID_MISSING:{sheet_name}")
            return sheet_id

        sheet_id = str(target.get("id") or "").strip()
        existing_fields = {
            str(f.get("name") or "").strip()
            for f in self.client.list_fields(sheet_id)
        }
        for col in columns:
            if col not in existing_fields:
                self.client.create_field(sheet_id, col, field_type="text")
        return sheet_id

    def _sync_resume_attachments(self, sheet_id: str) -> dict[str, int]:
        assert self.client is not None
        att_map = self.reader.read_resume_attachments()
        if not att_map:
            return {"eligible": 0, "uploaded": 0, "skipped": 0, "failed": 0}

        existing_fields = {
            str(f.get("name") or "").strip()
            for f in self.client.list_fields(sheet_id)
        }
        if RESUME_ATTACHMENT_COLUMN not in existing_fields:
            self.client.create_field(sheet_id, RESUME_ATTACHMENT_COLUMN, field_type="attachment")

        if RESUME_DIGEST_COLUMN not in existing_fields:
            self.client.create_field(sheet_id, RESUME_DIGEST_COLUMN, field_type="text")

        current_records = self.client.list_all_records(sheet_id)
        uploaded = 0
        skipped = 0
        failed = 0
        pending: list[dict[str, Any]] = []

        def _flush() -> None:
            nonlocal uploaded, failed
            if not pending:
                return
            batch = list(pending)
            pending.clear()
            try:
                written = self.client.update_records(sheet_id, batch, batch_size=10)
                uploaded += written
                failed += len(batch) - written
            except Exception as exc:
                failed += len(batch)
                print(
                    f"[notable-sync] attachment_batch_error count={len(batch)} err={type(exc).__name__}:{exc}",
                    file=sys.stderr,
                    flush=True,
                )

        for rec in current_records:
            rec_id = str(rec.get("id") or "").strip()
            fields = rec.get("fields") or {}
            pk_val = _normalize_cell(fields.get(SHEET_PRIMARY_KEYS["简历表"]))
            spec = att_map.get(pk_val)
            if not rec_id or spec is None:
                continue
            try:
                digest = spec.get("file_sha256")
                if not digest:
                    digest = hashlib.sha256(Path(spec["file_path"]).read_bytes()).hexdigest()
                if (_has_attachment(fields.get(RESUME_ATTACHMENT_COLUMN))
                        and _normalize_cell(fields.get(RESUME_DIGEST_COLUMN)) == digest):
                    skipped += 1
                    continue
                token = self.client.upload_attachment(
                    spec["file_path"],
                    spec["file_name"],
                    spec.get("mime_type") or None,
                )
                if not token:
                    raise RuntimeError("EMPTY_ATTACHMENT_TOKEN")
            except Exception as exc:
                failed += 1
                print(
                    f"[notable-sync] attachment_error resume_id={pk_val} err={type(exc).__name__}:{exc}",
                    file=sys.stderr,
                    flush=True,
                )
                continue
            pending.append({
                "id": rec_id,
                "fields": {RESUME_ATTACHMENT_COLUMN: [{"fileToken": token}], RESUME_DIGEST_COLUMN: digest},
            })
            if len(pending) >= 10:
                _flush()

        _flush()
        return {
            "eligible": len(att_map),
            "uploaded": uploaded,
            "skipped": skipped,
            "failed": failed,
        }

    def sync_once(self, *, dry_run: bool = False) -> dict[str, Any]:
        started = time.perf_counter()
        tables = self.reader.read_all()

        if dry_run:
            return {
                "dry_run": True,
                "sheets": {
                    name: {
                        "source_count": len(tables.get(name) or []),
                        "columns": list(SHEET_SCHEMAS[name]),
                    }
                    for name in SHEET_ORDER
                },
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
            }

        if self.client is None:
            raise ValueError("NOTABLE_CLIENT_REQUIRED")

        report: dict[str, Any] = {}
        for sheet_name in SHEET_ORDER:
            columns = SHEET_SCHEMAS[sheet_name]
            pk_col = SHEET_PRIMARY_KEYS[sheet_name]
            desired_rows = list(tables.get(sheet_name) or [])

            sheet_id = self._ensure_sheet_and_fields(sheet_name, columns)
            existing_records = self.client.list_all_records(sheet_id)

            existing_by_pk: dict[str, tuple[str, dict[str, str]]] = {}
            for rec in existing_records:
                rec_id = str(rec.get("id") or "").strip()
                fields = rec.get("fields") or {}
                pk_val = _normalize_cell(fields.get(pk_col))
                if rec_id and pk_val:
                    existing_by_pk[pk_val] = (
                        rec_id,
                        {col: _normalize_cell(fields.get(col)) for col in columns},
                    )

            to_create: list[dict[str, Any]] = []
            to_update: list[dict[str, Any]] = []
            unchanged = 0

            for row in desired_rows:
                pk_val = _normalize_cell(row.get(pk_col))
                if not pk_val:
                    continue
                desired_fields = {col: _normalize_cell(row.get(col)) for col in columns}
                prev = existing_by_pk.get(pk_val)
                if prev is None:
                    to_create.append({"fields": desired_fields})
                else:
                    rec_id, prev_fields = prev
                    if prev_fields == desired_fields:
                        unchanged += 1
                    else:
                        to_update.append({"id": rec_id, "fields": desired_fields})

            created = self.client.create_records(sheet_id, to_create) if to_create else 0
            updated = self.client.update_records(sheet_id, to_update) if to_update else 0
            report[sheet_name] = {
                "source": len(desired_rows),
                "created": created,
                "updated": updated,
                "unchanged": unchanged,
            }
            if (
                sheet_name == "简历表"
                and hasattr(self.client, "upload_attachment")
                and hasattr(self.reader, "read_resume_attachments")
            ):
                attachments = self._sync_resume_attachments(sheet_id)
                report[sheet_name]["attachments"] = attachments
                if attachments["failed"]:
                    raise RuntimeError(f"RESUME_ATTACHMENT_SYNC_FAILED:{attachments['failed']}")

        return {
            "dry_run": False,
            "sheets": report,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
