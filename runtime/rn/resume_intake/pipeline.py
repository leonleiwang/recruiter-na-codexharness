"""One bounded historical or follow-up UID scan, with durable checkpoints."""

from __future__ import annotations

import calendar
import sqlite3
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Callable

from .collector import CollectionSummary, collect_pending, reuse_local_attachments
from .config import ConfigError, IntakeConfig, MailboxConfig
from .mail_client import ImapCheckError, ImapClient, connect
from .screened_fetch import fetch_screened_message
from .state import Checkpoint, IntakeState, ScanStateError


UID_WINDOW_SIZE = 500


@dataclass(frozen=True)
class ScanSummary:
    phase: str
    scanned_through: int
    queued: int
    disappeared: int
    invalidated: int = 0
    collection: CollectionSummary | None = None


def history_cutoff(started_at: datetime, local_timezone: tzinfo, months: int) -> datetime:
    """Subtract calendar months at the local wall-clock time and return UTC."""
    local = started_at.astimezone(local_timezone)
    year, month_index = divmod(local.year * 12 + local.month - 1 - months, 12)
    month = month_index + 1
    try:
        day = min(local.day, calendar.monthrange(year, month)[1])
        cutoff = local.replace(year=year, month=month, day=day, microsecond=0, fold=0)
        return cutoff.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ConfigError("INVALID_CONFIG RESUME_INTAKE_INITIAL_LOOKBACK_MONTHS") from None


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)

def uid_anomaly(
    client: ImapClient, state: IntakeState, checkpoint: Checkpoint,
    current_upper_uid: int, *, uidnext_known: bool,
) -> str | None:
    """Find UID remaps below the committed cursor without fetching message bodies."""
    if uidnext_known and current_upper_uid < max(checkpoint.history_upper_uid, checkpoint.scanned_through):
        return "UIDNEXT_REGRESSED"
    through = min(checkpoint.scanned_through, current_upper_uid)
    if through == 0:
        return None
    cutoff = state.recovery_cutoff(checkpoint.cutoff)
    known = state.scanned_dates(checkpoint.uidvalidity, through)
    visible = client.search_uids(1, through, since=cutoff.date() - timedelta(days=1))
    dates = client.fetch_received_dates(checkpoint.uidvalidity, visible)
    for uid, received_at in dates.items():
        if uid in known and known[uid] != received_at:
            return "UID_INTERNALDATE_CHANGED"
        if uid not in known and received_at >= cutoff:
            return "UID_APPEARED_BELOW_CURSOR"
    return None


def scan_once(
    config: IntakeConfig,
    *,
    initialize_history: bool = False,
    initialization_time: datetime | None = None,
    clock: Callable[[], datetime] = _utc_now,
    client_factory: Callable[[MailboxConfig], AbstractContextManager[ImapClient]] = connect,
    collect: bool = False,
    stop_requested: Callable[[], bool] = lambda: False,
) -> ScanSummary:
    if not config.enabled:
        raise ConfigError("RESUME_INTAKE_DISABLED")
    if config.state_db is None:
        raise ConfigError("MISSING_CONFIG RESUME_INTAKE_STATE_DB")
    if collect and config.storage_dir is None:
        raise ConfigError("MISSING_CONFIG RESUME_INTAKE_STORAGE_DIR")
    if not initialize_history and not config.state_db.is_file():
        raise ScanStateError("INTAKE_HISTORY_NOT_INITIALIZED")
    with closing(sqlite3.connect(config.state_db)) as database:
        state = IntakeState(database, config.mailbox)
        checkpoint = state.checkpoint()
        initializing = checkpoint is None
        if initializing:
            if not initialize_history:
                raise ScanStateError("INTAKE_HISTORY_NOT_INITIALIZED")
            started_at = (initialization_time or clock()).astimezone(timezone.utc)
            cutoff = history_cutoff(started_at, config.timezone, config.initial_lookback_months)

        with client_factory(config.mailbox) as client:
            snapshot = client.select_folder()
            current_upper_uid = (
                snapshot.uidnext - 1 if snapshot.uidnext is not None else client.highest_visible_uid(snapshot)
            )
            invalidated = 0
            if checkpoint is None:
                state.initialize(
                    initialized_at=started_at, cutoff=cutoff, uidvalidity=snapshot.uidvalidity,
                    history_upper_uid=current_upper_uid,
                )
                checkpoint = state.checkpoint()
                assert checkpoint is not None
            if checkpoint.uidvalidity != snapshot.uidvalidity:
                invalidated = state.rotate_epoch(
                    previous=checkpoint.uidvalidity, new=snapshot.uidvalidity, upper_uid=current_upper_uid,
                    changed_at=clock().astimezone(timezone.utc),
                )
                checkpoint = state.checkpoint()
                assert checkpoint is not None
                initializing = True
            recovery = state.recovery_active()
            if not initializing and not stop_requested():
                anomaly = uid_anomaly(client, state, checkpoint, current_upper_uid, uidnext_known=snapshot.uidnext is not None)
                if anomaly:
                    invalidated += state.start_recovery(checkpoint, current_upper_uid, anomaly, clock().astimezone(timezone.utc))
                    checkpoint = state.checkpoint()
                    assert checkpoint is not None
                    recovery = True

            historical = initializing or recovery or not checkpoint.history_complete
            upper_uid = checkpoint.history_upper_uid if historical else current_upper_uid
            # IMAP SINCE uses the server's INTERNALDATE calendar date, ignoring its offset.
            # Widen by a day, then apply the exact UTC boundary to the returned metadata.
            cutoff = state.recovery_cutoff(checkpoint.cutoff) if recovery else checkpoint.cutoff
            since = cutoff.date() - timedelta(days=1) if historical else None
            through_uid = checkpoint.scanned_through
            queued = disappeared = 0
            while through_uid < upper_uid and not stop_requested():
                end_uid = min(through_uid + UID_WINDOW_SIZE, upper_uid)
                uids = client.search_uids(through_uid + 1, end_uid, since=since)
                found = []
                recovered_dates = client.fetch_received_dates(checkpoint.uidvalidity, uids) if recovery else None
                for uid in uids:
                    if stop_requested():
                        break
                    received_at = recovered_dates.get(uid) if recovered_dates is not None else client.fetch_received_at(uid)
                    if received_at is None:
                        if recovered_dates is None and client.search_uids(uid, uid):
                            raise ImapCheckError("IMAP_MISSING_FETCH_METADATA")
                        disappeared += 1
                    elif not historical or received_at >= cutoff:
                        found.append((uid, received_at))
                if stop_requested():
                    break
                state.record_window(
                    uidvalidity=checkpoint.uidvalidity, previous_uid=through_uid,
                    through_uid=end_uid, found=found,
                )
                through_uid = end_uid
                queued += len(found)

            if recovery and through_uid >= upper_uid and not stop_requested():
                state.finish_recovery(clock().astimezone(timezone.utc))
            collection = None
            if collect and not stop_requested():
                collection = collect_pending(
                    config,
                    uidvalidity=snapshot.uidvalidity,
                    fetch_message=lambda epoch, uid: client.fetch_raw(epoch, uid, max_bytes=config.max_message_bytes),
                    fetch_parsed=lambda epoch, uid: fetch_screened_message(
                        client, config, epoch, uid,
                        reuse_attachments=lambda validity, number, message_id, subject, sender: reuse_local_attachments(
                            state, config, validity, number, message_id, subject, sender,
                        ),
                    ),
                    uid_exists=client.uid_exists,
                    clock=clock,
                    stop_requested=stop_requested,
                )
            return ScanSummary(
                "recovery" if recovery else "history" if historical else "follow_up",
                through_uid, queued, disappeared, invalidated, collection,
            )
