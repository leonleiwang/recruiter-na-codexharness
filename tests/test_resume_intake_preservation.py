"""P2 MIME and storage tests, no live mailbox or model."""
from email import policy
from email.message import EmailMessage
import hashlib

import pytest

from rn.resume_intake.config import load_config
from rn.resume_intake.mail_parser import MailParseError
from rn.resume_intake.message import archive, probe
from rn.resume_intake.storage import BlobStorageError, location, verified_bytes


def config(root):
    return load_config(dict(MAILBOX_USERNAME="test", MAILBOX_PASSWORD="fake", MAILBOX_IMAP_HOST="mock.invalid",
                            RESUME_INTAKE_STORAGE_DIR=str(root), RESUME_INTAKE_MAX_ATTACHMENT_BYTES="64"))


def test_nested_eml(tmp_path):
    root = EmailMessage()
    root["From"] = "test@example.invalid"
    root["Date"] = "Fri, 18 Dec 2026 09:00:00 +0800"
    root.set_content("<head>title</head><p>Hello</p><script>secret</script>", subtype="html")
    nested = EmailMessage()
    nested.make_mixed()
    pdf = b"%PDF-1.7\nExample"
    nested.add_attachment(pdf, maintype="application", subtype="pdf", filename="../../safe.pdf")
    nested.add_attachment(b"too big"*20, maintype="application", subtype="pdf", filename="large.pdf")
    nested.add_attachment(b"other", maintype="application", subtype="octet-stream", filename="other.pdf")
    embedded = EmailMessage()
    embedded.set_content("do not use this body")
    embedded.add_attachment(pdf, maintype="application", subtype="pdf", filename="inside.pdf")
    nested.add_attachment(embedded)
    root.make_mixed()
    root.attach(nested)
    raw = root.as_bytes(policy=policy.SMTP)
    meta, files = archive(raw, config(tmp_path))
    assert meta["body_text"] == "Hello" and meta["body_status"] == "HTML_TO_TEXT"
    assert meta["mail_date"].hour == 1
    assert [x["mime_part_number"] for x in files] == ["2.1","2.2","2.3","2.4"]
    first, large, mismatch, attached = files
    assert first["process_status"] == "COLLECTED"
    assert verified_bytes(tmp_path, "blobs", first["storage_key"], first["file_sha256"]) == pdf
    assert large["classification_reason"] == "ATTACHMENT_OVERSIZE" and "storage_key" not in large
    assert mismatch["process_status"] == "REVIEW_REQUIRED"
    assert attached["classification_reason"] == "EMBEDDED_CONTAINER" and "storage_key" not in attached
    assert verified_bytes(tmp_path, "eml", meta["eml_storage_key"], meta["eml_sha256"]) == raw
    assert not list(tmp_path.rglob("*.pdf"))


def test_cid_inline_is_not_a_business_attachment(tmp_path):
    msg = EmailMessage()
    msg.set_content("hello")
    msg.add_attachment(b"img", maintype="image", subtype="png", filename="logo.png",
                       disposition="inline", cid="<inline>")
    with pytest.raises(MailParseError, match="NO_ATTACHMENT"):
        archive(msg.as_bytes(), config(tmp_path))
    assert not list(tmp_path.iterdir())


def test_probe_before_any_payload():
    class Fake:
        def fetch_bodystructure(self, epoch, uid):
            return b'(("TEXT" "PLAIN")(("APPLICATION" "PDF") "MIXED") "MIXED")'

        def fetch_section(self, epoch, uid, section, **kwargs):
            return {"HEADER": b"Content-Type: multipart/mixed",
                    "1.MIME": b"Content-Type: text/plain",
                    "2.MIME": b"Content-Type: multipart/mixed",
                    "2.1.MIME": b"Content-Disposition: attachment"}[section]
    assert probe(Fake(), 1, 1)


def test_no_redirect_or_forged_key(tmp_path):
    sha = hashlib.sha256(b"test").hexdigest()
    for group in ("../", "/abs", "blobs/../../"):
        with pytest.raises(BlobStorageError):
            location(tmp_path, group, sha)
    with pytest.raises(BlobStorageError):
        verified_bytes(tmp_path, "blobs", "../fake", sha)


def test_preserve_ole_and_docx(tmp_path):
    from dataclasses import replace
    from test_resume_intake_attachments import _email, _ole_document, _docx
    docs = [("a.doc", _ole_document()), ("b.docx", _docx())]
    cfg = replace(config(tmp_path), max_attachment_bytes=1024*1024)
    _, rows = archive(_email(*docs).as_bytes(), cfg)
    assert [r["detected_file_type"] for r in rows] == ["doc", "docx"]
    for row, (_, data) in zip(rows, docs):
        assert verified_bytes(tmp_path, "blobs", row["storage_key"], row["file_sha256"]) == data

def test_p3_local_text_and_doc_boundary():
    from rn.resume_intake.processing import local_text
    from rn.resume_intake.queue import StageFailure
    from test_resume_intake_attachments import _docx, _ole_document
    assert local_text({"detected_file_type":"docx"}, _docx())["complete"]
    with pytest.raises(StageFailure, match="DOC_CONVERSION_REQUIRED"):
        local_text({"detected_file_type":"doc"}, _ole_document())
