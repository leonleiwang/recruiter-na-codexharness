"""Persist one pass over pending message sources."""

from __future__ import annotations

import sqlite3
import hashlib
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable

from .config import ConfigError, IntakeConfig
from .mail_client import ImapCheckError, ImapTransportError, MessageTooLarge
from .mail_parser import Attachment, MailParseError, ParsedMessage, parse_message
from .state import IntakeState, ScanStateError
from .storage import BlobStorageError, store_attachment


PENDING_BATCH_SIZE = 500


@dataclass(frozen=True)
class CollectionSummary:
    complete: int
    skipped: int
    retry: int
    source_missing: int


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def reuse_local_attachments(state: IntakeState, config: IntakeConfig, uidvalidity: int, uid: int,
                            message_id: str | None, subject: str | None, sender: str | None) -> list[Attachment] | None:
    records = state.reusable_message_attachments(uidvalidity, uid, message_id, subject, sender)
    if records is None:
        return None
    assert config.storage_dir is not None
    root = config.storage_dir.resolve()
    attachments = []
    for record in records:
        payload = None
        status = record["status"]
        if status == "stored":
            path = (root / record["relative_path"]).resolve()
            if not path.is_relative_to(root) or not path.is_file():
                raise BlobStorageError("ATTACHMENT_BLOB_CONTENT_MISMATCH")
            payload = path.read_bytes()
            if len(payload) != record["size_bytes"] or hashlib.sha256(payload).hexdigest() != record["sha256"]:
                raise BlobStorageError("ATTACHMENT_BLOB_CONTENT_MISMATCH")
            status = "accepted"
        attachments.append(Attachment(
            record["part_number"], record["original_filename"], record["content_type"], record["format"],
            status, record["reason"], record["size_bytes"], payload,
        ))
    return attachments


def collect_pending(
    config: IntakeConfig,
    *,
    uidvalidity: int,
    fetch_message: Callable[[int, int], bytes | None],
    uid_exists: Callable[[int, int], bool],
    fetch_parsed: Callable[[int, int], ParsedMessage | None] | None = None,
    clock: Callable[[], datetime] = _utc_now,
    stop_requested: Callable[[], bool] = lambda: False,
) -> CollectionSummary:
    """Consume the supplied epoch's messages. Source callbacks take (UIDVALIDITY, UID)."""
    if not config.enabled:
        raise ConfigError("RESUME_INTAKE_DISABLED")
    if config.state_db is None:
        raise ConfigError("MISSING_CONFIG RESUME_INTAKE_STATE_DB")
    if config.storage_dir is None:
        raise ConfigError("MISSING_CONFIG RESUME_INTAKE_STORAGE_DIR")
    if not config.state_db.is_file():
        raise ScanStateError("INTAKE_HISTORY_NOT_INITIALIZED")

    counts = dict(complete=0, skipped=0, retry=0, source_missing=0)
    with closing(sqlite3.connect(config.state_db)) as database:
        state = IntakeState(database, config.mailbox)
        checkpoint = state.checkpoint()
        if checkpoint is None:
            raise ScanStateError("INTAKE_HISTORY_NOT_INITIALIZED")
        if checkpoint.uidvalidity != uidvalidity:
            raise ScanStateError("INTAKE_UIDVALIDITY_CHANGED")

        after = 0
        while not stop_requested():
            uids = state.pending_uids(uidvalidity, after=after, limit=PENDING_BATCH_SIZE)
            if not uids:
                break
            for uid in uids:
                if stop_requested():
                    return CollectionSummary(**counts)
                state.require_epoch(uidvalidity)
                at = clock().astimezone(timezone.utc)
                outcome = _collect_message(state, config, uidvalidity, uid, fetch_message, uid_exists, at, fetch_parsed=fetch_parsed)
                if outcome is not None:
                    counts[outcome] += 1
            after = uids[-1]
    return CollectionSummary(**counts)


def _collect_message(
    state: IntakeState,
    config: IntakeConfig,
    uidvalidity: int,
    uid: int,
    fetch_message: Callable[[int, int], bytes | None],
    uid_exists: Callable[[int, int], bool],
    at: datetime,
    *,
    fetch_parsed: Callable[[int, int], ParsedMessage | None] | None = None,
) -> str | None:
    try:
        if fetch_parsed is not None:
            message = fetch_parsed(uidvalidity, uid)
        else:
            raw = fetch_message(uidvalidity, uid)
            message = parse_message(raw, max_bytes=config.max_attachment_bytes, max_message_bytes=config.max_message_bytes) if raw is not None else None
        if message is None:
            if uid_exists(uidvalidity, uid):
                raise ImapCheckError("IMAP_MISSING_MESSAGE_DATA")
            return "source_missing" if state.record_attempt(
                uidvalidity, uid, "source_missing", "IMAP_UID_NOT_FOUND", at,
            ) else None
        attachments = list(message.attachments)
    except MessageTooLarge:
        return "skipped" if state.record_attempt(uidvalidity, uid, "skipped", "MESSAGE_TOO_LARGE", at) else None
    except MailParseError as exc:
        return "skipped" if state.record_attempt(uidvalidity, uid, "skipped", str(exc), at) else None
    except BlobStorageError:
        return "retry" if state.record_attempt(uidvalidity, uid, "retry", "ATTACHMENT_STORAGE_FAILED", at) else None
    except ImapTransportError:
        raise
    except (OSError, ImapCheckError):
        return "retry" if state.record_attempt(uidvalidity, uid, "retry", "MESSAGE_SOURCE_FAILED", at) else None

    state.require_epoch(uidvalidity)
    assert config.storage_dir is not None
    try:
        results = [
            (attachment, store_attachment(config.storage_dir, attachment.payload) if attachment.payload is not None else None)
            for attachment in attachments
        ]
    except (OSError, BlobStorageError):
        return "retry" if state.record_attempt(uidvalidity, uid, "retry", "ATTACHMENT_STORAGE_FAILED", at) else None

    has_blob = any(blob is not None for _, blob in results)
    status = "complete" if has_blob else "skipped"
    recorded = state.record_result(
        uidvalidity, uid, status=status, error=None if has_blob else message.screen_reason or "NO_STORABLE_ATTACHMENTS",
        at=at, message=message, attachments=results,
    )
    return status if recorded else None
