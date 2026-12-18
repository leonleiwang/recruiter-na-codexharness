import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from email.message import EmailMessage

import pytest
from openpyxl import load_workbook

from rn.resume_intake.config import MailboxConfig
from rn.resume_intake.mail_parser import parse_message
from rn.resume_intake.recognition.__main__ import main
from rn.resume_intake.recognition.features import FeatureInputError, ReviewRow, _hits, _mail_features, build_features
from rn.resume_intake.recognition.screening import screen_attachments
from rn.resume_intake.state import IntakeState
from rn.resume_intake.storage import store_attachment


STAMP = datetime(2026, 12, 1, tzinfo=timezone.utc)
PDF = b"%PDF-1.7\n%%EOF\n"
FORMULA_NAME = "=投递_13800138000.pdf"


def _stage(tmp_path):
    state_db = tmp_path / "state.sqlite3"
    review = tmp_path / "按原文件名查看"
    review.mkdir()
    settings = MailboxConfig("mock", "imap.example.invalid", 993, "mailbox@example.invalid", "mock", "INBOX")
    with closing(sqlite3.connect(state_db)) as db:
        state = IntakeState(db, settings)
        state.initialize(initialized_at=STAMP, cutoff=STAMP, uidvalidity=5, history_upper_uid=2)
        state.record_window(uidvalidity=5, previous_uid=0, through_uid=2, found=[(uid, STAMP) for uid in (1, 2)])
        inputs = (
            (1, "test@mail.zhipin.com", "模拟姓名应聘【BOSS直聘】", (FORMULA_NAME, "报价清单.zip", "说明.pdf")),
            (2, "test@zhipin.com.example.invalid", "模拟企业通知", ("普通.pdf",)),
        )
        for uid, sender, subject, names in inputs:
            mail = EmailMessage()
            mail["From"], mail["Subject"] = sender, subject
            mail.set_content("这个正文不得进入特征")
            for name in names:
                mail.add_attachment(PDF, maintype="application", subtype="octet-stream", filename=name)
            message = parse_message(mail.as_bytes())
            results = []
            for item in message.attachments:
                blob = None
                if item.payload is not None:
                    (review / item.original_filename).write_bytes(item.payload)
                    blob = store_attachment(tmp_path / "capture", item.payload)
                results.append((item, blob))
            state.record_result(5, uid, status="complete", error=None, at=STAMP, message=message, attachments=results)
    return state_db, review


def test_feature_rows_keep_attachment_identity_and_use_only_minimal_metadata(tmp_path):
    state_db, review = _stage(tmp_path)
    before = state_db.read_bytes()

    rows = build_features(state_db, review)

    assert state_db.read_bytes() == before
    assert len(rows) == 3
    assert len({row.features["attachment_id"] for row in rows}) == 3
    first = next(row for row in rows if row.original_filename == FORMULA_NAME)
    assert first.local_path == review / FORMULA_NAME
    assert first.features["mail"]["body_status"] == "missing"
    assert first.features["mail"]["body_features"] is None
    assert first.features["mail"]["source_channel"] == "boss"
    assert first.features["mail"]["template_hits"] == ["boss_bracketed_application"]
    assert first.features["attachment"]["filename_hits"] == ["application_term", "contact_pattern"]
    assert first.features["same_message"] == {
        "other_attachments": 2, "status_counts": {"stored": 1, "unsupported": 1},
        "other_filename_hits": ["report_or_contract"],
    }
    assert next(row for row in rows if row.uid == 2).features["mail"]["source_channel"] == "unknown"
    exported = json.dumps([row.features for row in rows], ensure_ascii=False)
    for private in ("13800138000", "test@", "模拟姓名", "这个正文", str(review), "普通.pdf"):
        assert private not in exported


def test_cli_exports_text_cells_and_openable_verified_file_links(tmp_path, capsys):
    state_db, review = _stage(tmp_path)
    output = tmp_path / "review"
    arguments = ["--state-db", str(state_db), "--review-files", str(review), "--output-dir", str(output)]

    assert main(arguments) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["attachments"] == summary["body_missing"] == 3
    workbook = load_workbook(output / "附件特征核对.xlsx")
    try:
        sheet = workbook["附件特征"]
        assert sheet.max_row == 4
        assert sheet["A2"].value == FORMULA_NAME
        assert sheet["A2"].data_type == "s"
        assert sheet["B2"].hyperlink.target == str(review / FORMULA_NAME)
        assert sheet["I2"].value == "缺失"
    finally:
        workbook.close()
    assert len((output / "features.jsonl").read_text(encoding="utf-8").splitlines()) == 3
    assert main(arguments) == 2
    assert capsys.readouterr().err == "FEATURE_OUTPUT_DIRECTORY_EXISTS\n"


def test_missing_or_changed_local_file_does_not_publish_review(tmp_path, capsys):
    state_db, review = _stage(tmp_path)
    for path in review.iterdir():
        path.write_bytes(b"changed")
    output = tmp_path / "review"

    assert main(["--state-db", str(state_db), "--review-files", str(review), "--output-dir", str(output)]) == 2
    assert capsys.readouterr().err == "FEATURE_ATTACHMENT_LINK_UNVERIFIED\n"
    assert not output.exists()


def _screen_input(tmp_path, *, channel, source_evidence="sender_domain", template=True, fmt="pdf", size=1024):
    return ReviewRow(
        5, 1, "2", "说明.pdf", tmp_path / "说明.pdf",
        {
            "attachment_id": "opaque-id",
            "mail": {
                "source_channel": channel,
                "source_evidence": source_evidence,
                "template_hits": ["boss_bracketed_application"] if template and channel == "boss" else [],
                "subject_platform_markers": [channel] if template else [],
                "subject_hits": ["application_term"] if template else [],
            },
            "attachment": {"format": fmt, "size_bytes": size, "filename_hits": []},
        },
    )


@pytest.mark.parametrize(
    ("options", "decision", "reason"),
    [
        ({"channel": "boss"}, "pass", "channel_template_attachment_match"),
        ({"channel": "moka"}, "exclude", "channel_not_allowed"),
        ({"channel": "unknown"}, "exclude", "source_channel_unknown"),
        ({"channel": "boss", "source_evidence": "subject_marker"}, "exclude", "sender_domain_unverified"),
        ({"channel": "boss", "template": False}, "exclude", "application_template_unverified"),
        ({"channel": "boss", "fmt": "zip"}, "exclude", "attachment_not_supported"),
        ({"channel": "boss", "size": 0}, "exclude", "attachment_not_supported"),
    ],
)
def test_default_screen_requires_allowed_domain_template_and_attachment(tmp_path, options, decision, reason):
    [result] = screen_attachments([_screen_input(tmp_path, **options)])
    assert (result.decision, result.reason) == (decision, reason)


def test_allowlist_can_add_known_platform_without_accepting_subject_only(tmp_path):
    moka = _screen_input(tmp_path, channel="moka")
    claimed_moka = _screen_input(tmp_path, channel="moka", source_evidence="subject_marker")
    allowed = frozenset({"boss", "moka"})
    results = screen_attachments([moka, claimed_moka], allowed_channels=allowed)
    assert [result.decision for result in results] == ["pass", "exclude"]
    assert results[0].as_record(allowed)["allowed_channels"] == ["boss", "moka"]
    with pytest.raises(FeatureInputError, match="SCREEN_INVALID_CHANNEL_ALLOWLIST"):
        screen_attachments([moka], allowed_channels=frozenset({"unknown"}))


@pytest.mark.parametrize(
    ("sender", "subject", "filename", "fmt", "decision", "reason"),
    [
        ("notice@mail.server.jysd.cn", "职位申请", "某学校-某同学-职位申请.pdf", "pdf", "pass", "channel_template_attachment_match"),
        ("notice@MAIL.SERVER.JYSD.CN", "应聘通知", "某同学-职位申请.pdf", "pdf", "pass", "channel_template_attachment_match"),
        ("notice@other.jysd.cn", "职位申请", "职位申请.pdf", "pdf", "exclude", "source_channel_unknown"),
        ("notice@sub.mail.server.jysd.cn", "职位申请", "职位申请.pdf", "pdf", "exclude", "source_channel_unknown"),
        ("notice@mail.server.jysd.cn.example.invalid", "职位申请", "职位申请.pdf", "pdf", "exclude", "source_channel_unknown"),
        ("notice@mail.server.jysd.cn", "会议通知", "职位申请.pdf", "pdf", "exclude", "application_template_unverified"),
        ("notice@mail.server.jysd.cn", "职位申请", "会议通知.pdf", "pdf", "exclude", "application_filename_unverified"),
        ("notice@mail.server.jysd.cn", "职位申请", "职位申请.docx", "docx", "exclude", "attachment_not_supported"),
    ],
)
def test_new_campus_channel_requires_exact_domain_and_both_signals(tmp_path, sender, subject, filename, fmt, decision, reason):
    row = ReviewRow(
        5, 1, "2", filename, tmp_path / filename,
        {
            "attachment_id": "campus-1",
            "mail": _mail_features({"sender": sender, "subject": subject}, ()),
            "attachment": {"format": fmt, "size_bytes": 1024, "filename_hits": _hits(filename)},
        },
    )
    [result] = screen_attachments([row])
    assert (result.decision, result.reason) == (decision, reason)
    if decision == "pass":
        assert screen_attachments([row], allowed_channels=frozenset({"boss"}))[0].reason == "channel_not_allowed"


def test_screen_export_keeps_both_lists_and_source_db_unchanged(tmp_path, capsys):
    state_db, review = _stage(tmp_path)
    before = state_db.read_bytes()
    output = tmp_path / "screen"

    assert main([
        "--state-db", str(state_db), "--review-files", str(review), "--output-dir", str(output), "--screen",
    ]) == 0

    actual = json.loads(capsys.readouterr().out)
    assert actual["passed"] == 2
    assert actual["excluded"] == 1
    assert actual["allowed_channels"] == ["boss", "campus_jysd"]
    assert state_db.read_bytes() == before
    records = [json.loads(line) for line in (output / "screening.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [record["decision"] for record in records] == ["pass", "pass", "exclude"]
    workbook = load_workbook(output / "附件渠道筛选核对.xlsx")
    try:
        assert workbook.sheetnames == ["通过", "排除"]
        assert workbook["通过"]["A2"].value == FORMULA_NAME
        assert workbook["通过"]["A2"].data_type == "s"
        assert workbook["通过"]["B2"].hyperlink.target == str(review / FORMULA_NAME)
        assert workbook["通过"]["C2"].value == "发件域、投递模板和附件格式符合规则"
        assert workbook["排除"]["A2"].value == "普通.pdf"
        assert workbook["排除"]["C2"].value == "来源渠道无法确认"
    finally:
        workbook.close()
    assert len((output / "通过清单.jsonl").read_text(encoding="utf-8").splitlines()) == 2
    assert len((output / "排除清单.jsonl").read_text(encoding="utf-8").splitlines()) == 1
