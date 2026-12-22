"""Environment settings for the independent mail intake process."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


DEFAULT_MAX_ATTACHMENT_BYTES = 10 * 1024**2
DEFAULT_MAX_MESSAGE_BYTES = 32 * 1024**2


class ConfigError(ValueError):
    """An invalid environment setting, reported by name only."""


@dataclass(frozen=True)
class MailboxConfig:
    mailbox_id: str
    host: str
    port: int
    username: str = field(repr=False)
    password: str = field(repr=False)
    folder: str
    folders: tuple[str, ...] = ()


@dataclass(frozen=True)
class IntakeConfig:
    mailbox: MailboxConfig
    enabled: bool
    timezone: ZoneInfo
    initial_lookback_months: int
    poll_interval_seconds: int
    storage_dir: Path | None
    state_db: Path | None
    max_attachment_bytes: int
    max_message_bytes: int
    lock_dir: Path | None = None


def mailbox_identity(mailbox: MailboxConfig) -> str:
    identity = json.dumps([mailbox.host.casefold(), mailbox.port, mailbox.username])
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _setting(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name, default)
    if any(char in value for char in ("\r", "\n", "\0")):
        raise ConfigError(f"INVALID_CONFIG {name}")
    return value


def _required(env: Mapping[str, str], name: str) -> str:
    value = _setting(env, name)
    if not value.strip():
        raise ConfigError(f"MISSING_CONFIG {name}")
    return value


def _positive_int(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        value = int(_setting(env, name, str(default)))
    except ValueError:
        raise ConfigError(f"INVALID_CONFIG {name}") from None
    if value < 1:
        raise ConfigError(f"INVALID_CONFIG {name}")
    return value


def load_config(env: Mapping[str, str]) -> IntakeConfig:
    host = _required(env, "MAILBOX_IMAP_HOST").strip()
    if any(char.isspace() or char in "/\\" for char in host):
        raise ConfigError("INVALID_CONFIG MAILBOX_IMAP_HOST")
    port = _positive_int(env, "MAILBOX_IMAP_PORT", 993)
    if port > 65535:
        raise ConfigError("INVALID_CONFIG MAILBOX_IMAP_PORT")

    username = _required(env, "MAILBOX_USERNAME")
    password = _required(env, "MAILBOX_PASSWORD")
    for name, credential in (("MAILBOX_USERNAME", username), ("MAILBOX_PASSWORD", password)):
        if not credential.isascii():
            raise ConfigError(f"INVALID_CONFIG {name}")
    folder = _setting(env, "MAILBOX_FOLDER", "INBOX")
    if not folder.strip() or not folder.isprintable():
        raise ConfigError("INVALID_CONFIG MAILBOX_FOLDER")
    folders_raw = _setting(env, "MAILBOX_FOLDERS").strip()
    if not folders_raw:
        folders = (folder,)
    elif folders_raw.upper() == "ALL" or folders_raw == "*":
        folders = ("*",)
    else:
        items = list(dict.fromkeys(part.strip() for part in folders_raw.split(",") if part.strip()))
        if not items or any(not item.isprintable() for item in items):
            raise ConfigError("INVALID_CONFIG MAILBOX_FOLDERS")
        folders = tuple(items)
        folder = items[0]
    mailbox_id = _setting(env, "MAILBOX_ID", "hr")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", mailbox_id):
        raise ConfigError("INVALID_CONFIG MAILBOX_ID")

    enabled = _setting(env, "RESUME_INTAKE_ENABLED", "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise ConfigError("INVALID_CONFIG RESUME_INTAKE_ENABLED")
    try:
        timezone = ZoneInfo(_setting(env, "RESUME_INTAKE_TIMEZONE", "Asia/Shanghai").strip())
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("INVALID_CONFIG RESUME_INTAKE_TIMEZONE") from None
    storage_dir = _setting(env, "RESUME_INTAKE_STORAGE_DIR").strip()
    state_db = _setting(env, "RESUME_INTAKE_STATE_DB").strip()
    lock_dir = _setting(env, "RESUME_INTAKE_LOCK_DIR").strip()
    if storage_dir and state_db and Path(storage_dir).absolute() == Path(state_db).absolute():
        raise ConfigError("INVALID_CONFIG RESUME_INTAKE_STATE_DB")
    max_attachment_bytes = _positive_int(env, "RESUME_INTAKE_MAX_ATTACHMENT_BYTES", DEFAULT_MAX_ATTACHMENT_BYTES)
    max_message_bytes = _positive_int(env, "RESUME_INTAKE_MAX_MESSAGE_BYTES", DEFAULT_MAX_MESSAGE_BYTES)
    if max_attachment_bytes > max_message_bytes:
        raise ConfigError("INVALID_CONFIG RESUME_INTAKE_MAX_ATTACHMENT_BYTES")

    return IntakeConfig(
        mailbox=MailboxConfig(mailbox_id, host, port, username, password, folder, folders),
        enabled=enabled == "true",
        timezone=timezone,
        initial_lookback_months=_positive_int(env, "RESUME_INTAKE_INITIAL_LOOKBACK_MONTHS", 1),
        poll_interval_seconds=_positive_int(env, "RESUME_INTAKE_POLL_INTERVAL_SECONDS", 3600),
        storage_dir=Path(storage_dir) if storage_dir else None,
        state_db=Path(state_db) if state_db else None,
        max_attachment_bytes=max_attachment_bytes,
        max_message_bytes=max_message_bytes,
        lock_dir=Path(lock_dir) if lock_dir else None,
    )
