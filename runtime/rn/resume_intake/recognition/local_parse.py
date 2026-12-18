"""Extract document text locally from the approved BOSS attachment list."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from time import monotonic
from typing import Any

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.hyperlink import Hyperlink

from rn.resume_screening.ingest import document, ocr

from .__main__ import _staged_directory
from .features import FeatureInputError, ReviewRow, build_features
from .screening import BatchInputError, approved_rows


TEXT_SCHEMA = "resume-intake-local-text/1"
STATUS_LABELS = {"parsed": "已提取", "partial": "部分提取", "empty": "未提取到文本", "error": "解析失败"}
LOCAL_OCR_NAMES = {"windows-ocr", "tesseract"}


def _extract(
    row: ReviewRow, engines: list[ocr.OcrEngine], text_dir: Path,
) -> dict[str, Any]:
    started = monotonic()
    result: dict[str, Any] = {
        "schema_version": TEXT_SCHEMA,
        "attachment_id": row.features["attachment_id"],
        "original_filename": row.original_filename,
        "source_path": str(row.local_path),
        "source_sha256": row.sha256,
        "format": row.features["attachment"]["format"],
        "status": "error",
        "page_count": None,
        "engines": [],
        "ocr_pages": [],
        "warnings": [],
        "error_code": None,
        "error_detail": None,
        "text_chars": 0,
        "text_file": None,
        "text_sha256": None,
    }
    try:
        source = row.local_path.read_bytes()
        if hashlib.sha256(source).hexdigest() != row.sha256:
            raise BatchInputError("LOCAL_PARSE_SOURCE_HASH_MISMATCH")
        doc = document.load_bytes(source, row.local_path.name, ocr_engine=engines)
    except BatchInputError as exc:
        result["error_code"] = str(exc)
    except ocr.OcrUnavailableError as exc:
        result.update(error_code="LOCAL_PARSE_OCR_UNAVAILABLE", error_detail=str(exc))
    except (OSError, ValueError, RuntimeError) as exc:
        result.update(error_code="LOCAL_PARSE_DOCUMENT_FAILED", error_detail=str(exc))
    else:
        pages = doc.meta.get("pages", [])
        result.update(
            page_count=doc.page_count, engines=doc.engines, ocr_pages=doc.meta.get("ocr_pages", []),
            warnings=doc.warnings, document_meta=doc.meta, text_chars=len(doc.text),
        )
        if doc.text.strip():
            partial = doc.media_type == "pdf" and (
                len(pages) < doc.page_count or any(page.get("error") or not page.get("chars") for page in pages)
                or any("OCR 未识别到文本" in warning for warning in doc.warnings)
            )
            result["status"] = "partial" if partial else "parsed"
            filename = row.local_path.name + ".txt"
            destination = text_dir / filename
            if destination.exists():
                if not re.fullmatch(r"[0-9a-f]{24}", result["attachment_id"]):
                    raise BatchInputError("LOCAL_PARSE_INVALID_ATTACHMENT_ID")
                destination = text_dir / result["attachment_id"] / filename
                destination.parent.mkdir()
            raw = doc.text.encode("utf-8")
            destination.write_bytes(raw)
            result["text_file"] = destination.relative_to(text_dir.parent).as_posix()
            result["text_sha256"] = hashlib.sha256(raw).hexdigest()
        else:
            result["status"] = "empty"
    result["elapsed_ms"] = round((monotonic() - started) * 1000)
    return result


def _cell_text(value: str) -> str:
    return ILLEGAL_CHARACTERS_RE.sub(lambda match: f"\\u{ord(match[0]):04x}", value)[:32767]


def _write_text_section(sheet, row: dict[str, Any], raw: bytes, review_row: int) -> int:
    sheet.append([_cell_text(row["original_filename"]), "返回核对表"])
    heading_row = sheet.max_row
    name, back = sheet[heading_row]
    name.data_type = "s"
    name.font = Font(name="Microsoft YaHei", bold=True, color="FFFFFF")
    name.fill = PatternFill("solid", fgColor="25415A")
    back.hyperlink = Hyperlink(ref=back.coordinate, location=f"'本地文本解析'!A{review_row}")
    back.style = "Hyperlink"
    for line in raw.decode("utf-8").split("\n"):
        # Bound display height for unusual long lines; the separate TXT keeps the exact bytes.
        for start in range(0, max(1, len(line)), 900):
            segment = line[start:start + 900]
            sheet.append([_cell_text(segment)])
            cell = sheet.cell(sheet.max_row, 1)
            cell.data_type = "s"
            cell.font = Font(name="Microsoft YaHei", size=10)
            cell.alignment = Alignment(wrap_text=True, vertical="top")
            sheet.row_dimensions[cell.row].height = 17 * max(1, (len(segment) + 49) // 50)
    sheet.append([""])
    return heading_row


def _write_workbook(path: Path, output: Path, rows: list[dict[str, Any]]) -> None:
    headings = (
        "原附件名", "打开附件", "打开完整文本", "状态", "引擎", "文档页数", "OCR 页",
        "文本字符数", "耗时（毫秒）", "错误码", "告警或异常详情", "附件 ID", "原附件路径", "文本文件路径",
    )
    widths = (54, 13, 17, 16, 25, 13, 16, 15, 17, 34, 64, 27, 62, 62)
    workbook = Workbook()
    try:
        sheet = workbook.active
        sheet.title = "本地文本解析"
        texts = workbook.create_sheet("完整文本")
        texts.column_dimensions["A"].width = 110
        texts.column_dimensions["B"].width = 16
        texts.sheet_view.showGridLines = False
        sheet.append(headings)
        for cell, width in zip(sheet[1], widths):
            cell.font = Font(name="Microsoft YaHei", bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="25415A")
            sheet.column_dimensions[cell.column_letter].width = width
        for row in rows:
            details = "；".join([*row["warnings"], *([row["error_detail"]] if row["error_detail"] else [])])
            text_file = row["text_file"]
            text_path = output / text_file if text_file else None
            values = [
                row["original_filename"], "打开附件", "打开完整文本" if text_file else "无文本",
                STATUS_LABELS[row["status"]], "、".join(row["engines"]), row["page_count"],
                "、".join(map(str, row["ocr_pages"])), row["text_chars"], row["elapsed_ms"], row["error_code"],
                details, row["attachment_id"], row["source_path"], str(text_path) if text_path else None,
            ]
            sheet.append([_cell_text(value) if isinstance(value, str) else value for value in values])
            cells = sheet[sheet.max_row]
            for cell in cells:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
                cell.font = Font(name="Microsoft YaHei", size=10)
            # Excel on Windows can misdecode percent-encoded Chinese file:// paths.
            cells[1].hyperlink = row["source_path"]
            cells[1].style = "Hyperlink"
            if text_file:
                extracted = (path.parent / text_file).resolve()
                if not extracted.is_relative_to(path.parent.resolve() / "原文"):
                    raise BatchInputError("LOCAL_PARSE_INVALID_TEXT_PATH")
                raw = extracted.read_bytes()
                if hashlib.sha256(raw).hexdigest() != row["text_sha256"]:
                    raise BatchInputError("LOCAL_PARSE_TEXT_HASH_MISMATCH")
                text_row = _write_text_section(texts, row, raw, sheet.max_row)
                cells[2].hyperlink = Hyperlink(ref=cells[2].coordinate, location=f"'完整文本'!A{text_row}")
                cells[2].style = "Hyperlink"
        sheet.freeze_panes = "D2"
        sheet.auto_filter.ref = sheet.dimensions
        workbook.save(path)
    finally:
        workbook.close()


def parse_local_batch(
    rows: list[ReviewRow], output: Path, *, engines: list[ocr.OcrEngine],
) -> dict[str, Any]:
    if not rows:
        raise BatchInputError("LOCAL_PARSE_EMPTY_BATCH")
    output = output.absolute()
    start = monotonic()
    with _staged_directory(output) as staged:
        texts = staged / "原文"
        texts.mkdir()
        parsed = [_extract(row, engines, texts) for row in rows]
        with (staged / "解析记录.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
            for row in parsed:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        _write_workbook(staged / "本地解析核对.xlsx", output, parsed)
        summary = {
            "mode": "local",
            "attachments": len(parsed),
            "statuses": dict(Counter(row["status"] for row in parsed)),
            "engines": dict(Counter(engine for row in parsed for engine in row["engines"])),
            "available_ocr_engines": [engine.name for engine in engines],
            "with_warnings": sum(bool(row["warnings"]) for row in parsed),
            "ocr_pages": sum(len(row["ocr_pages"]) for row in parsed),
            "pages": sum(row["page_count"] or 0 for row in parsed),
            "text_files": sum(row["text_file"] is not None for row in parsed),
            "text_chars": sum(row["text_chars"] for row in parsed),
            "elapsed_ms": round((monotonic() - start) * 1000),
        }
        (staged / "汇总.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="仅本地提取获准的 BOSS 直聘附件原文")
    for name in ("state-db", "review-files", "manifest", "output-dir"):
        parser.add_argument("--" + name, required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        rows = build_features(args.state_db, args.review_files)
        selected = approved_rows(rows, args.manifest, expected_count=26)
        engines = [engine for engine in ocr.build_default_engines() if engine.name in LOCAL_OCR_NAMES]
        summary = parse_local_batch(selected, args.output_dir, engines=engines)
    except (BatchInputError, FeatureInputError) as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("LOCAL_PARSE_IO_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return int(summary["statuses"].get("parsed", 0) != summary["attachments"])


if __name__ == "__main__":
    raise SystemExit(main())
