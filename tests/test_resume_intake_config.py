from pathlib import Path

import pytest

from rn.resume_intake.config import ConfigError, load_config


@pytest.fixture
def mail_env():
    return {
        "MAILBOX_IMAP_HOST": "imap.example.invalid",
        "MAILBOX_USERNAME": "test@example.invalid",
        "MAILBOX_PASSWORD": " test-only value ",
    }


def test_config_defaults_and_credentials_stay_out_of_repr(mail_env):
    config = load_config(mail_env)

    assert config.enabled is False
    assert config.mailbox.folder == "INBOX"
    assert config.mailbox.mailbox_id == "hr"
    assert config.mailbox.port == 993
    assert config.timezone.key == "Asia/Shanghai"
    assert config.initial_lookback_months == 1
    assert config.poll_interval_seconds == 3600
    assert config.max_attachment_bytes == 10 * 1024**2
    assert config.max_message_bytes == 32 * 1024**2
    assert config.storage_dir is None
    assert config.state_db is None
    assert config.mailbox.password == mail_env["MAILBOX_PASSWORD"]
    assert mail_env["MAILBOX_PASSWORD"] not in repr(config)
    assert mail_env["MAILBOX_USERNAME"] not in repr(config)


def test_config_accepts_explicit_overrides(mail_env, tmp_path):
    env = {
        **mail_env,
        "MAILBOX_ID": "hr-2",
        "MAILBOX_IMAP_PORT": "1993",
        "MAILBOX_FOLDER": "HR/应聘 简历",
        "RESUME_INTAKE_ENABLED": "true",
        "RESUME_INTAKE_TIMEZONE": "UTC",
        "RESUME_INTAKE_INITIAL_LOOKBACK_MONTHS": "2",
        "RESUME_INTAKE_POLL_INTERVAL_SECONDS": "1200",
        "RESUME_INTAKE_STORAGE_DIR": str(tmp_path / "attachments"),
        "RESUME_INTAKE_STATE_DB": str(tmp_path / "state.sqlite3"),
        "RESUME_INTAKE_MAX_ATTACHMENT_BYTES": "100",
        "RESUME_INTAKE_MAX_MESSAGE_BYTES": "200",
    }
    config = load_config(env)

    assert config.mailbox.mailbox_id == "hr-2"
    assert config.mailbox.port == 1993
    assert config.mailbox.folder == "HR/应聘 简历"
    assert config.enabled is True
    assert config.timezone.key == "UTC"
    assert config.initial_lookback_months == 2
    assert config.poll_interval_seconds == 1200
    assert config.storage_dir == Path(env["RESUME_INTAKE_STORAGE_DIR"])
    assert config.state_db == Path(env["RESUME_INTAKE_STATE_DB"])
    assert config.max_attachment_bytes == 100
    assert config.max_message_bytes == 200
    assert not config.storage_dir.exists()
    assert not config.state_db.exists()


@pytest.mark.parametrize("name", ["MAILBOX_IMAP_HOST", "MAILBOX_USERNAME", "MAILBOX_PASSWORD"])
def test_config_rejects_missing_credentials(mail_env, name):
    del mail_env[name]
    with pytest.raises(ConfigError, match=f"^MISSING_CONFIG {name}$"):
        load_config(mail_env)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MAILBOX_IMAP_HOST", "https://example.invalid"),
        ("MAILBOX_IMAP_PORT", "65536"),
        ("MAILBOX_IMAP_PORT", "0"),
        ("MAILBOX_IMAP_PORT", "invalid"),
        ("MAILBOX_FOLDER", ""),
        ("MAILBOX_FOLDER", "INBOX\r\nUID FETCH 1 BODY[]"),
        ("MAILBOX_ID", "private@example.invalid"),
        ("RESUME_INTAKE_ENABLED", "maybe"),
        ("RESUME_INTAKE_TIMEZONE", "Invalid/Zone"),
        ("RESUME_INTAKE_INITIAL_LOOKBACK_MONTHS", "-1"),
        ("RESUME_INTAKE_POLL_INTERVAL_SECONDS", "0"),
        ("RESUME_INTAKE_MAX_ATTACHMENT_BYTES", "40000000"),
        ("RESUME_INTAKE_MAX_MESSAGE_BYTES", "0"),
        ("RESUME_INTAKE_STATE_DB", "name\0with-null"),
    ],
)
def test_config_reports_invalid_setting_by_name(mail_env, name, value):
    with pytest.raises(ConfigError, match=f"^INVALID_CONFIG {name}$"):
        load_config({**mail_env, name: value})


def test_config_rejects_identical_state_and_storage_paths(mail_env, tmp_path):
    with pytest.raises(ConfigError, match="^INVALID_CONFIG RESUME_INTAKE_STATE_DB$"):
        load_config({
            **mail_env,
            "RESUME_INTAKE_STORAGE_DIR": str(tmp_path),
            "RESUME_INTAKE_STATE_DB": str(tmp_path),
        })
