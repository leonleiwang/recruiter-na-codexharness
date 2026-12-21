import base64
import hashlib
import io
import quopri
import struct
import zipfile
from email import policy
from email.message import EmailMessage
from pathlib import Path

import pytest
from docx import Document

from rn.resume_intake import mail_parser, storage
from rn.resume_intake.mail_parser import MailParseError, parse_attachments
from rn.resume_intake.storage import BlobStorageError, store_attachment


PDF = b"%PDF-1.7\n%%EOF\n"


def _email(*attachments):
    mail = EmailMessage()
    mail["From"] = "synthetic@example.invalid"
    mail["Subject"] = "合成测试"
    mail.set_content("合成正文 https://example.invalid/resume.pdf")
    for name, payload in attachments:
        mail.add_attachment(payload, maintype="application", subtype="octet-stream", filename=name)
    return mail


def _docx():
    stream = io.BytesIO()
    document = Document()
    document.add_paragraph("合成测试文档")
    document.save(stream)
    return stream.getvalue()


def _ole_document(stream_name="WordDocument"):
    """Create a synthetic CFB directory and a regular (non-mini) data stream."""
    end, free, fat_marker = 0xFFFFFFFE, 0xFFFFFFFF, 0xFFFFFFFD
    header = bytearray(512)
    header[:8] = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    struct.pack_into("<5H", header, 24, 0x3E, 3, 0xFFFE, 9, 6)
    struct.pack_into("<9I", header, 40, 0, 1, 0, 0, 4096, end, 0, end, 0)
    struct.pack_into("<109I", header, 76, 1, *([free] * 108))

    def entry(name, kind, child, start, size):
        raw = bytearray(128)
        encoded = (name + "\0").encode("utf-16-le")
        raw[:len(encoded)] = encoded
        struct.pack_into("<HBBIII", raw, 64, len(encoded), kind, 1, free, free, child)
        struct.pack_into("<IQ", raw, 116, start, size)
        return raw

    directory = entry("Root Entry", 5, 1, end, 0) + entry(stream_name, 2, free, 2, 4096) + bytes(256)
    fat = struct.pack("<128I", end, fat_marker, *range(3, 10), end, *([free] * 118))
    return bytes(header) + directory + fat + b"\xec\xa5" + bytes(4094)


def _zip(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in entries.items():
            archive.writestr(name, payload)
    return stream.getvalue()


def _wire_pdf(disposition):
    return (
        b"From: synthetic@example.invalid\r\n"
        b"Content-Type: application/pdf\r\n"
        b"Content-Disposition: " + disposition + b"\r\n"
        b"Content-Transfer-Encoding: base64\r\n\r\n" + base64.b64encode(PDF) + b"\r\n"
    )


@pytest.mark.parametrize(
    "disposition",
    [
        b'attachment; filename="=?UTF-8?B?56eA5Y6G?=.pdf"',
        b"attachment; filename*=UTF-8''%E7%A7%80%E5%8E%86.pdf",
        b"attachment; filename*0*=UTF-8''%E7%A7%80;\r\n filename*1*=%E5%8E%86.pdf",
    ],
)
def test_decodes_chinese_filenames_from_mime_headers(disposition):
    [item] = parse_attachments(_wire_pdf(disposition))
    assert (item.part_number, item.original_filename, item.status, item.payload) == ("1", "秀历.pdf", "accepted", PDF)


def test_nested_multipart_multiple_attachments_and_named_inline():
    mail = _email(("应聘.pdf", PDF), ("应聘.PDF", PDF), ("职位.txt", b"not a resume document"))
    body = next(mail.iter_parts())
    body.add_alternative("<p>synthetic</p>", subtype="html")
    html = list(body.iter_parts())[-1]
    html.add_related(PDF, maintype="application", subtype="pdf", disposition="inline", filename="作品集.pdf")
    assert list(html.iter_parts())[-1].get_content_disposition() == "inline"

    items = list(parse_attachments(mail.as_bytes(policy=policy.SMTP)))

    assert [item.part_number for item in items] == ["1.2.2", "2", "3", "4"]
    assert [item.original_filename for item in items] == ["作品集.pdf", "应聘.pdf", "应聘.PDF", "职位.txt"]
    assert [item.status for item in items] == ["accepted", "accepted", "accepted", "unsupported"]
    assert items[-1].payload is None
    assert items[-1].size_bytes == len(b"not a resume document")


def test_body_only_message_never_becomes_an_attachment(capsys):
    mail = _email()
    assert list(parse_attachments(mail.as_bytes())) == []
    assert capsys.readouterr() == ("", "")


def test_forwarded_message_is_not_traversed_and_missing_filename_is_recorded():
    mail = _email((None, PDF))
    mail.add_attachment(_email(("内层.pdf", PDF)), filename="forwarded.eml")
    unnamed_forward = EmailMessage()
    unnamed_forward.set_type("message/rfc822")
    unnamed_forward.set_payload([_email(("内层二.pdf", PDF))])
    mail.attach(unnamed_forward)

    items = list(parse_attachments(mail.as_bytes()))

    assert [(item.original_filename, item.status, item.reason) for item in items] == [
        (None, "invalid", "missing_filename"),
        ("forwarded.eml", "unsupported", "embedded_message_or_container"),
        (None, "unsupported", "embedded_message_or_container"),
    ]
    assert all(item.payload is None for item in items)


def test_recognizes_pdf_ole_doc_and_docx_by_structure(monkeypatch):
    doc, docx = _ole_document(), _docx()
    mail = _email(("a.pdf", PDF), ("b.DOC", doc), ("c.docx", docx))

    def no_decompression(*args, **kwargs):
        pytest.fail("DOCX preflight must not open ZIP members")

    monkeypatch.setattr(zipfile.ZipFile, "open", no_decompression)
    items = list(parse_attachments(mail.as_bytes()))

    assert [(item.format, item.status) for item in items] == [
        ("pdf", "accepted"), ("doc", "accepted"), ("docx", "accepted"),
    ]
    assert [item.payload for item in items] == [PDF, doc, docx]


def test_rejects_mismatches_and_nested_archives_without_extraction():
    nested = _zip({"hidden.docx": _docx(), "other.txt": b"synthetic"})
    items = list(parse_attachments(_email(
        ("wrong.pdf", b"not a PDF"),
        ("wrong.doc", _ole_document("Workbook")),
        ("broken.doc", _ole_document()[:512]),
        ("wrapper.docx", nested),
        ("wrong.docx", PDF),
        ("nested.zip", nested),
    ).as_bytes()))

    assert [item.reason for item in items] == [
        "invalid_file_structure", "invalid_file_structure", "invalid_file_structure",
        "invalid_file_structure", "invalid_file_structure", "unsupported_extension",
    ]
    assert all(item.payload is None for item in items)


def test_size_limit_uses_decoded_bytes_and_allows_other_attachments():
    mail = _email(("exact.pdf", PDF), ("over.pdf", PDF + b"x"), ("last.pdf", PDF))
    raw = mail.as_bytes()
    items = list(parse_attachments(raw, max_bytes=len(PDF), max_message_bytes=len(raw)))

    assert [(item.original_filename, item.size_bytes, item.status) for item in items] == [
        ("exact.pdf", len(PDF), "accepted"),
        ("over.pdf", len(PDF) + 1, "too_large"),
        ("last.pdf", len(PDF), "accepted"),
    ]
    assert items[1].payload is None


def test_oversize_message_is_rejected_before_mime_parsing(monkeypatch):
    raw = _email(("a.pdf", PDF)).as_bytes()

    def no_parser(*args, **kwargs):
        pytest.fail("oversize messages must be rejected before MIME parsing")

    monkeypatch.setattr(mail_parser, "BytesParser", no_parser)
    with pytest.raises(MailParseError, match="^MESSAGE_TOO_LARGE$"):
        list(parse_attachments(raw, max_message_bytes=len(raw) - 1))


def test_malformed_transfer_encoding_cannot_pass_as_a_pdf():
    raw = _wire_pdf(b'attachment; filename="a.pdf"')
    broken_base64 = raw.replace(base64.b64encode(PDF), b"!" + base64.b64encode(PDF))
    unknown_encoding = raw.replace(b"Transfer-Encoding: base64", b"Transfer-Encoding: made-up")
    for broken in (broken_base64, unknown_encoding):
        [item] = parse_attachments(broken)
        assert item.status == "invalid"
        assert item.reason == "invalid_transfer_encoding"
        assert item.payload is None


def test_quoted_printable_attachment_preserves_binary_content():
    payload = b"%PDF-1.7\r\n\xff="
    raw = _wire_pdf(b'attachment; filename="a.pdf"')
    raw = raw.replace(b"Transfer-Encoding: base64", b"Transfer-Encoding: quoted-printable")
    raw = raw.removesuffix(base64.b64encode(PDF) + b"\r\n") + quopri.encodestring(payload)

    [item] = parse_attachments(raw, max_bytes=len(payload))

    assert (item.status, item.size_bytes, item.payload) == ("accepted", len(payload), payload)


def test_malicious_and_duplicate_names_are_metadata_only(tmp_path, capsys):
    root = tmp_path / "attachments"
    names = ("../../escape.pdf", r"..\..\outside.pdf", "C:/outside.pdf", "CON.pdf", "CON.pdf")
    items = list(parse_attachments(_email(*((name, PDF) for name in names)).as_bytes()))

    blobs = [store_attachment(root, item.payload) for item in items if item.status == "accepted"]

    digest = hashlib.sha256(PDF).hexdigest()
    expected_path = Path("blobs", digest[:2], digest)
    assert [item.original_filename for item in items] == list(names)
    assert len({item.part_number for item in items}) == len(names)
    assert len(blobs) == len(names)
    assert all(blob.sha256 == digest and blob.relative_path == expected_path and blob.size_bytes == len(PDF) for blob in blobs)
    assert [entry for entry in tmp_path.rglob("*") if entry.is_file()] == [root / expected_path]
    assert (root / expected_path).read_bytes() == PDF
    assert capsys.readouterr() == ("", "")
    assert "CON.pdf" not in repr(items)
    assert "%PDF" not in repr(items)


def test_different_payload_with_the_same_name_has_distinct_blob_paths(tmp_path):
    raw = _email(("简历.pdf", PDF), ("简历.pdf", PDF + b"x")).as_bytes()
    items = list(parse_attachments(raw))
    first, second = [store_attachment(tmp_path, item.payload) for item in items]
    assert first.relative_path != second.relative_path
    assert (tmp_path / first.relative_path).read_bytes() == PDF
    assert (tmp_path / second.relative_path).read_bytes() == PDF + b"x"


def test_existing_blob_is_checked_for_corruption(tmp_path):
    blob = store_attachment(tmp_path, PDF)
    file = tmp_path / blob.relative_path
    file.write_bytes(b"x" * len(PDF))
    with pytest.raises(BlobStorageError, match="^ATTACHMENT_BLOB_CONTENT_MISMATCH$"):
        store_attachment(tmp_path, PDF)
    assert file.read_bytes() == b"x" * len(PDF)


def test_failed_publish_cleans_temporary_file_and_can_retry(tmp_path, monkeypatch):
    def fail_publish(source, target):
        assert Path(source).read_bytes() == PDF
        assert not Path(target).exists()
        raise OSError("simulated failed publish")

    with monkeypatch.context() as patch:
        patch.setattr(storage.os, "rename" if storage.os.name == "nt" else "link", fail_publish)
        with pytest.raises(OSError, match="simulated failed publish"):
            store_attachment(tmp_path, PDF)
    assert not any(entry.is_file() for entry in tmp_path.rglob("*"))
    blob = store_attachment(tmp_path, PDF)
    assert (tmp_path / blob.relative_path).read_bytes() == PDF


def test_storage_rejects_preexisting_redirect_to_outside_directory(tmp_path):
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    try:
        (root / "blobs").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, "winerror", None) in {5, 1314}:
            pytest.skip("Windows process cannot create a directory symlink")
        raise
    with pytest.raises(BlobStorageError, match="^ATTACHMENT_STORAGE_REDIRECTED$"):
        store_attachment(root, PDF)
    assert not any(outside.iterdir())
