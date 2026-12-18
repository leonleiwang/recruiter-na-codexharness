import hashlib
import json
from pathlib import Path

import fitz
from docx import Document
from openpyxl import load_workbook

from rn.resume_intake.recognition.features import ReviewRow
from rn.resume_intake.recognition.local_parse import parse_local_batch
from rn.resume_screening.ingest.document import DocumentText


def _row(path: Path, index: int) -> ReviewRow:
    return ReviewRow(
        1, index, "2", path.name, path,
        {"attachment_id": f"{index:024x}", "attachment": {"format": path.suffix[1:]}},
        hashlib.sha256(path.read_bytes()).hexdigest(),
    )


def _records(output: Path) -> list[dict]:
    return [json.loads(line) for line in (output / "解析记录.jsonl").read_text(encoding="utf-8").splitlines()]


def test_real_local_pdf_and_docx_text_are_saved_and_linked(tmp_path):
    pdf_path = tmp_path / "=模拟.pdf"
    with fitz.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 85), "Synthetic resume text long enough for the existing PDF text engine.")
        page = pdf.new_page()
        page.insert_text((72, 85), "Final page of this synthetic resume must also be saved.")
        pdf.save(pdf_path)
    docx_path = tmp_path / "模拟.docx"
    docx = Document()
    docx.add_paragraph("模拟文档全文")
    docx.add_paragraph("第二段内容")
    docx.save(docx_path)
    output = tmp_path / "result"

    summary = parse_local_batch([_row(pdf_path, 1), _row(docx_path, 2)], output, engines=[])

    assert summary["statuses"] == {"parsed": 2}
    assert summary["engines"] == {"pymupdf": 1, "python-docx": 1}
    first, second = _records(output)
    assert first["page_count"] == 2
    assert "Final page" in (output / first["text_file"]).read_text(encoding="utf-8")
    assert "第二段内容" in (output / second["text_file"]).read_text(encoding="utf-8")
    for row in (first, second):
        assert hashlib.sha256((output / row["text_file"]).read_bytes()).hexdigest() == row["text_sha256"]
    workbook = load_workbook(output / "本地解析核对.xlsx")
    try:
        sheet = workbook["本地文本解析"]
        assert sheet["A2"].data_type == "s"
        assert sheet["B2"].hyperlink.target == str(pdf_path)
        assert sheet["N2"].value == str(output / first["text_file"])
        link = sheet["C2"].hyperlink
        assert link.target is None
        assert link.location == "'完整文本'!A1"
        text_sheet = workbook["完整文本"]
        assert text_sheet["A1"].value == pdf_path.name and text_sheet["A1"].data_type == "s"
        assert "Synthetic resume text" in text_sheet["A2"].value
        assert "Final page" in text_sheet["A3"].value
        assert text_sheet["B1"].hyperlink.location == "'本地文本解析'!A2"
    finally:
        workbook.close()


def test_missing_ocr_is_recorded_and_next_file_still_parses(tmp_path):
    scanned = tmp_path / "blank.pdf"
    with fitz.open() as pdf:
        pdf.new_page()
        pdf.save(scanned)
    document = tmp_path / "valid.docx"
    docx = Document()
    docx.add_paragraph("可读取的合成文档")
    docx.save(document)
    output = tmp_path / "result"

    summary = parse_local_batch([_row(scanned, 1), _row(document, 2)], output, engines=[])

    assert summary["statuses"] == {"error": 1, "parsed": 1}
    first, second = _records(output)
    assert first["error_code"] == "LOCAL_PARSE_OCR_UNAVAILABLE"
    assert first["error_detail"]
    assert first["text_file"] is None
    assert second["text_file"].endswith(".txt")


def test_incomplete_extraction_preserves_available_text_and_warning(tmp_path, monkeypatch):
    source = tmp_path / "capture.pdf"
    source.write_bytes(b"synthetic")
    output = tmp_path / "result"
    monkeypatch.setattr(
        "rn.resume_intake.recognition.local_parse.document.load_bytes",
        lambda *args, **kwargs: DocumentText(
            "", source.name, "pdf", "第一页仍可用\n", 2, ["pymupdf"],
            ["PDF 第 2 页渲染失败"], {"pages": [{"chars": 6}, {"chars": 0, "error": "render"}]},
        ),
    )

    summary = parse_local_batch([_row(source, 1)], output, engines=[])

    [row] = _records(output)
    assert summary["statuses"] == {"partial": 1}
    assert row["warnings"] == ["PDF 第 2 页渲染失败"]
    assert (output / row["text_file"]).read_bytes() == "第一页仍可用\n".encode()
