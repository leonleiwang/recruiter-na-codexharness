"""Idempotent one-way sync engine: MySQL (source of truth) -> DingTalk Notable."""
from __future__ import annotations

import time
from typing import Any

from rn.notable_sync.reader import SHEET_ORDER, SHEET_PRIMARY_KEYS, SHEET_SCHEMAS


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

        report: dict[str, dict[str, int]] = {}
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

        return {
            "dry_run": False,
            "sheets": report,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        }
