import base64
import hashlib
import json
from decimal import Decimal
from unittest.mock import MagicMock, Mock

import pytest
import requests
from openpyxl import load_workbook

from rn.resume_intake.recognition.features import ReviewRow
from rn.resume_intake.recognition.parse_batch import (
    BatchInputError,
    approved_rows,
    export_batch,
    main,
    prepare,
    run_batch,
)
from rn.resume_intake.recognition.parser_api import ENDPOINT, ParseAttempt, ParserConfig, ResumeParserClient
from rn.resume_intake.recognition.screening import DEFAULT_ALLOWED_CHANNELS, screen_attachments


PDF = b"%PDF-1.7\n%%EOF\n"
RAW = b'{ "status": {"code": 200}, "result": {"name": "Synthetic", "education_objs": [{"edu_degree": "BSc"}]} }\n'
CONFIG = ParserConfig(ENDPOINT, "synthetic-appcode", Decimal("0.2"))


def _row(tmp_path, name="=模拟.pdf", *, channel="boss", identity="id-1"):
    file = tmp_path / name
    file.write_bytes(PDF)
    return ReviewRow(
        3, 1, "2", name, file,
        {
            "attachment_id": identity,
            "mail": {
                "source_channel": channel, "source_evidence": "sender_domain",
                "template_hits": ["boss_bracketed_application"],
            },
            "attachment": {"format": "pdf", "size_bytes": len(PDF)},
        },
        hashlib.sha256(PDF).hexdigest(),
    )


def _response(http, body=b"", headers=None):
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = http
    response.headers = headers or {}
    response.iter_content.return_value = iter((body,))
    return response


def test_only_approved_boss_rows_may_be_submitted(tmp_path):
    rows = [_row(tmp_path), _row(tmp_path, "moka.pdf", channel="moka", identity="id-2")]
    manifest = tmp_path / "screening.jsonl"
    entries = [entry.as_record(DEFAULT_ALLOWED_CHANNELS) for entry in screen_attachments(rows)]
    manifest.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    assert approved_rows(rows, manifest, expected_count=1) == rows[:1]
    with pytest.raises(BatchInputError, match="PARSER_APPROVED_COUNT_MISMATCH"):
        approved_rows(rows, manifest, expected_count=26)
    entries[-1]["decision"] = "pass"
    manifest.write_text("\n".join(json.dumps(entry) for entry in entries), encoding="utf-8")
    with pytest.raises(BatchInputError, match="PARSER_SCREEN_MANIFEST_MISMATCH"):
        approved_rows(rows, manifest, expected_count=1)


def test_throttle_retry_uses_same_content_and_success_is_reused_across_delivery_and_restart(tmp_path):
    first, second = _row(tmp_path), _row(tmp_path, "第二次投递.pdf", identity="id-2")
    batch = prepare([first, second], CONFIG)
    assert batch[0].key == batch[1].key
    session = Mock()
    session.post.side_effect = [_response(429, headers={"Retry-After": "2"}), _response(200, RAW)]
    client = ResumeParserClient(CONFIG, session)
    wait = Mock()
    db = tmp_path / "ledger.sqlite3"

    results, dispatched = run_batch(batch, ledger_path=db, send=client.send, wait=wait)

    assert dispatched == 2
    assert [(row["status"], row["new_calls"], row["reused"]) for row in results] == [
        ("success", 2, False), ("success", 0, True),
    ]
    wait.assert_called_once_with(2)
    url = session.post.call_args.args[0]
    options = session.post.call_args.kwargs
    payload = json.loads(options["data"])
    assert url == ENDPOINT and options["headers"]["Authorization"] == "APPCODE synthetic-appcode"
    assert options["verify"] and options["allow_redirects"] is False and options["timeout"] == (5, 45)
    assert payload["file_name"].endswith(".pdf") and "模拟" not in payload["file_name"]
    assert payload["need_avatar"] == 0 and base64.b64decode(payload["file_cont"]) == PDF
    assert results[0]["attempts"][-1]["response"] == RAW
    assert results[0]["fields"]["education_objs"] and not results[0]["fields"]["phone"]

    next_results, next_calls = run_batch(batch, ledger_path=db, send=Mock(side_effect=AssertionError))
    assert next_calls == 0 and all(row["reused"] for row in next_results)
    summary = export_batch(tmp_path / "report", results, dispatched, CONFIG, 120)
    assert summary["success_rate"] == 1.0 and summary["estimated_cny_if_all_requests_billed"] == "0.4"
    assert summary["actual_billed_cny"] is None
    [raw_path] = list((tmp_path / "report" / "raw").iterdir())
    assert raw_path.read_bytes() == RAW
    workbook = load_workbook(tmp_path / "report" / "简历解析核对.xlsx")
    try:
        assert workbook["解析记录"]["A2"].data_type == "s"
        assert workbook["解析记录"]["C2"].hyperlink.target == raw_path.as_uri()
        assert workbook["汇总"]["B7"].value == 1
    finally:
        workbook.close()


@pytest.mark.parametrize(
    ("upstream", "expected"),
    [
        (requests.ReadTimeout(), "remote_unknown"),
        (_response(503), "remote_unknown"),
        (_response(200, b'{"status":{"code":312},"result":{}}'), "provider_error"),
        (_response(200, b'{"status":{"code":200},"result":[]}'), "invalid_response"),
    ],
)
def test_ambiguous_or_invalid_result_is_recorded_without_resending(tmp_path, upstream, expected):
    session = Mock()
    session.post.side_effect = [upstream]
    prepared = prepare([_row(tmp_path)], CONFIG)
    db = tmp_path / "ledger.sqlite3"
    rows, requests_this_run = run_batch(prepared, ledger_path=db, send=ResumeParserClient(CONFIG, session).send)
    assert requests_this_run == 1
    assert rows[0]["status"] == expected
    assert run_batch(prepared, ledger_path=db, send=Mock(side_effect=AssertionError))[1] == 0


def test_connect_retry_is_bounded_and_interrupted_request_is_not_repeated(tmp_path):
    prepared = prepare([_row(tmp_path)], CONFIG)
    wait = Mock()
    send = Mock(return_value=ParseAttempt("connect_timeout"))
    rows, dispatched = run_batch(prepared, ledger_path=tmp_path / "retry.sqlite3", send=send, wait=wait)
    assert dispatched == 3 and rows[0]["status"] == "connect_timeout"
    assert [call.args[0] for call in wait.call_args_list] == [1, 2]

    class SimulatedCrash(BaseException):
        pass

    interrupted_db = tmp_path / "interrupted.sqlite3"
    with pytest.raises(SimulatedCrash):
        run_batch(prepared, ledger_path=interrupted_db, send=Mock(side_effect=SimulatedCrash))
    recovered, calls = run_batch(prepared, ledger_path=interrupted_db, send=Mock(side_effect=AssertionError))
    assert calls == 0 and recovered[0]["status"] == "in_flight_or_interrupted"


def test_cli_requires_company_authorization_before_network_or_creating_a_ledger(tmp_path, capsys, monkeypatch):
    session = Mock(side_effect=AssertionError("no HTTP client may be constructed"))
    monkeypatch.setattr(requests, "Session", session)
    args = [
        "--state-db", str(tmp_path / "no.sqlite3"), "--review-files", str(tmp_path / "files"),
        "--manifest", str(tmp_path / "manifest"), "--ledger", str(tmp_path / "ledger.sqlite3"),
        "--output-dir", str(tmp_path / "results"),
    ]
    assert main(args) == 2
    assert capsys.readouterr().err == "PARSER_COMPANY_AUTHORIZATION_REQUIRED\n"
    session.assert_not_called()
    assert not (tmp_path / "ledger.sqlite3").exists()


def test_auth_error_halts_other_files_without_resending_success(tmp_path):
    first = _row(tmp_path)
    second = _row(tmp_path, "另一份.pdf", identity="id-2")
    second.local_path.write_bytes(PDF + b"2")
    second = ReviewRow(
        second.uidvalidity, second.uid, second.part_number, second.original_filename, second.local_path,
        second.features, hashlib.sha256(second.local_path.read_bytes()).hexdigest(),
    )
    send = Mock(return_value=ParseAttempt("http_error", 403))
    rows, calls = run_batch(
        prepare([first, second], CONFIG), ledger_path=tmp_path / "ledger.sqlite3", send=send,
    )
    assert calls == 1
    assert [row["status"] for row in rows] == ["http_error", "service_configuration_error"]
