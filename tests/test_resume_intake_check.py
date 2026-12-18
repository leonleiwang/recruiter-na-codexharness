import imaplib
import os
import ssl
from unittest.mock import Mock, call

import pytest

from rn.resume_intake.__main__ import main
from rn.resume_intake import mail_client


@pytest.fixture(autouse=True)
def mock_mailbox(monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("MAILBOX_", "RESUME_INTAKE_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("MAILBOX_IMAP_HOST", "imap.example.invalid")
    monkeypatch.setenv("MAILBOX_USERNAME", "test@example.invalid")
    monkeypatch.setenv("MAILBOX_PASSWORD", "test-auth-value")

    session = Mock(spec=imaplib.IMAP4_SSL)
    replies = {"UIDVALIDITY": [b"17"], "UIDNEXT": [b"42"]}
    session.login.return_value = ("OK", [b"logged in"])
    session.select.return_value = ("OK", [b"9"])
    session.response.side_effect = lambda code: (code, replies.get(code, [None]))
    session.uid.return_value = ("OK", [b"41"])
    session.logout.return_value = ("BYE", [b"logged out"])
    factory = Mock(return_value=session)
    monkeypatch.setattr(mail_client, "BoundedImapSSL", factory)
    return factory, session, replies


def test_explicit_check_only_uses_read_only_operations(mock_mailbox, capsys):
    factory, session, _ = mock_mailbox

    assert main(["--check"]) == 0

    assert factory.call_args.args == ("imap.example.invalid", 993)
    tls_context = factory.call_args.kwargs["ssl_context"]
    assert tls_context.check_hostname
    assert tls_context.verify_mode == ssl.CERT_REQUIRED
    assert factory.call_args.kwargs["timeout"] > 0
    assert session.method_calls == [
        call.login('"test@example.invalid"', "test-auth-value"),
        call.select('"INBOX"', readonly=True),
        call.response("READ-WRITE"),
        call.response("UIDVALIDITY"),
        call.response("UIDNEXT"),
        call.uid("SEARCH", None, "UID", "41:41"),
        call.logout(),
    ]
    assert capsys.readouterr() == ("IMAP_CHECK_OK\n", "")


def test_empty_inbox_uses_a_single_bounded_probe(mock_mailbox):
    _, session, replies = mock_mailbox
    replies["UIDNEXT"] = [b"1"]
    session.uid.return_value = ("OK", [b""])

    assert main(["--check"]) == 0
    session.uid.assert_called_once_with("SEARCH", None, "UID", "1:1")


@pytest.mark.parametrize("visible_uid", [b"41", b""])
def test_missing_uidnext_checks_only_highest_visible_uid(mock_mailbox, capsys, visible_uid):
    _, session, replies = mock_mailbox
    del replies["UIDNEXT"]
    session.select.return_value = ("OK", [b"9" if visible_uid else b"0"])
    session.fetch.return_value = ("OK", [b"9 (UID 41)"])
    session.uid.return_value = ("OK", [visible_uid])

    assert main(["--check"]) == 0
    session.select.assert_called_once_with('"INBOX"', readonly=True)
    if visible_uid:
        session.fetch.assert_called_once_with("9", "(UID)")
        session.uid.assert_called_once_with("SEARCH", None, "UID", "41:41")
    else:
        session.fetch.assert_not_called()
        session.uid.assert_called_once_with("SEARCH", None, "UID", "1:1")
    assert capsys.readouterr() == ("IMAP_CHECK_OK\n", "")


def test_missing_uidnext_rejects_ambiguous_highest_uid_reply(mock_mailbox, capsys):
    _, session, replies = mock_mailbox
    del replies["UIDNEXT"]
    session.fetch.return_value = ("OK", [b"9 (UID 12)", b"9 (UID 41)"])

    assert main(["--check"]) == 1
    session.fetch.assert_called_once_with("9", "(UID)")
    session.uid.assert_not_called()
    assert capsys.readouterr() == ("", "IMAP_INVALID_HIGHEST_UID_RESPONSE\n")


def test_missing_uidnext_requires_valid_exists_before_fetching_any_metadata(mock_mailbox, capsys):
    _, session, replies = mock_mailbox
    del replies["UIDNEXT"]
    session.select.return_value = ("OK", [None])

    assert main(["--check"]) == 1
    session.fetch.assert_not_called()
    session.uid.assert_not_called()
    assert capsys.readouterr() == ("", "IMAP_INVALID_EXISTS\n")


def test_quotes_configured_folder_and_encodes_imap_mailbox_name(mock_mailbox, monkeypatch):
    _, session, _ = mock_mailbox
    monkeypatch.setenv("MAILBOX_FOLDER", 'HR/"简历"&')

    assert main(["--check"]) == 0
    session.select.assert_called_once_with(r'"HR/\"&e4BThg-\"&-"', readonly=True)


@pytest.mark.parametrize("enabled", [None, "true"])
def test_no_flag_does_not_access_network(mock_mailbox, monkeypatch, enabled):
    factory, _, _ = mock_mailbox
    if enabled is not None:
        monkeypatch.setenv("RESUME_INTAKE_ENABLED", enabled)
    assert main([]) == 0
    factory.assert_not_called()


def test_missing_config_fails_before_attempting_a_connection(mock_mailbox, monkeypatch, capsys):
    factory, _, _ = mock_mailbox
    monkeypatch.delenv("MAILBOX_PASSWORD")
    assert main(["--check"]) == 2
    factory.assert_not_called()
    assert capsys.readouterr() == ("", "MISSING_CONFIG MAILBOX_PASSWORD\n")


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ssl.SSLCertVerificationError("server detail"), "IMAP_CERTIFICATE_INVALID"),
        (ssl.SSLError("server detail"), "IMAP_TLS_FAILED"),
        (TimeoutError("server detail"), "IMAP_CONNECTION_FAILED"),
    ],
)
def test_connection_failures_use_safe_error_codes(mock_mailbox, capsys, failure, code):
    factory, session, _ = mock_mailbox
    factory.side_effect = failure
    assert main(["--check"]) == 1
    assert capsys.readouterr() == ("", f"{code}\n")
    assert session.method_calls == []


def test_authentication_failure_logs_out_without_reporting_server_response(mock_mailbox, capsys):
    _, session, _ = mock_mailbox
    session.login.side_effect = imaplib.IMAP4.error("test@example.invalid test-auth-value")

    assert main(["--check"]) == 1
    assert capsys.readouterr() == ("", "IMAP_AUTH_FAILED\n")
    session.select.assert_not_called()
    session.logout.assert_called_once_with()


def test_folder_rejection_stops_before_search(mock_mailbox, capsys):
    _, session, _ = mock_mailbox
    session.select.return_value = ("NO", [b"server response"])
    assert main(["--check"]) == 1
    assert capsys.readouterr() == ("", "IMAP_FOLDER_UNAVAILABLE\n")
    session.uid.assert_not_called()
    session.logout.assert_called_once_with()


@pytest.mark.parametrize(
    ("response", "value", "code"),
    [
        ("READ-WRITE", [b""], "IMAP_FOLDER_NOT_READ_ONLY"),
        ("UIDVALIDITY", [None], "IMAP_INVALID_UIDVALIDITY"),
        ("UIDVALIDITY", [b"0"], "IMAP_INVALID_UIDVALIDITY"),
        ("UIDNEXT", [b"4294967296"], "IMAP_INVALID_UIDNEXT"),
        ("UIDNEXT", [b"not-a-uid"], "IMAP_INVALID_UIDNEXT"),
    ],
)
def test_invalid_folder_responses_stop_before_search(mock_mailbox, capsys, response, value, code):
    _, session, replies = mock_mailbox
    replies[response] = value
    assert main(["--check"]) == 1
    assert capsys.readouterr() == ("", f"{code}\n")
    session.uid.assert_not_called()
    session.logout.assert_called_once_with()


@pytest.mark.parametrize(
    ("reply", "code"),
    [
        (("NO", [b"server response"]), "IMAP_SEARCH_FAILED"),
        (("OK", [None]), "IMAP_INVALID_SEARCH_RESPONSE"),
        (("OK", [b"42"]), "IMAP_INVALID_SEARCH_RESPONSE"),
        (("OK", [b"not-a-uid"]), "IMAP_INVALID_SEARCH_RESPONSE"),
    ],
)
def test_search_denial_or_invalid_search_result_is_reported(mock_mailbox, capsys, reply, code):
    _, session, _ = mock_mailbox
    session.uid.return_value = reply
    assert main(["--check"]) == 1
    assert capsys.readouterr() == ("", f"{code}\n")
    session.logout.assert_called_once_with()


def test_connection_lost_during_search_closes_socket_without_sending_logout(mock_mailbox, capsys):
    _, session, _ = mock_mailbox
    session.uid.side_effect = imaplib.IMAP4.abort("private server text")
    assert main(["--check"]) == 1
    assert capsys.readouterr() == ("", "IMAP_CONNECTION_LOST\n")
    session.logout.assert_not_called()
    session.shutdown.assert_called_once_with()
