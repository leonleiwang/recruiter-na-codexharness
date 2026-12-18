"""Run an explicit single-UID check in a new, isolated directory."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from .collector import CollectionSummary, collect_pending
from .config import ConfigError, IntakeConfig
from .mail_client import MAX_UID, ImapCheckError, connect
from .scheduler import mailbox_lock, mailbox_lock_directory
from .state import IntakeState


def collect_sample(config: IntakeConfig, uid: int, directory: Path) -> CollectionSummary:
    if not 1 <= uid <= MAX_UID:
        raise ConfigError("INTAKE_INVALID_SAMPLE_UID")
    if directory.is_symlink():
        raise ConfigError("INTAKE_SAMPLE_DIR_MUST_BE_NEW")
    sample_root = directory.resolve()
    for location in (config.state_db, config.storage_dir):
        if location is not None:
            worker_path = location.resolve()
            if sample_root.is_relative_to(worker_path) or worker_path.is_relative_to(sample_root):
                raise ConfigError("INTAKE_SAMPLE_DIR_OVERLAPS_WORKER")

    with mailbox_lock(config.mailbox, mailbox_lock_directory(config)):
        try:
            sample_root.mkdir(mode=0o700)
        except FileExistsError:
            raise ConfigError("INTAKE_SAMPLE_DIR_MUST_BE_NEW") from None
        state_db = sample_root / "state.sqlite3"
        isolated = replace(config, enabled=True, state_db=state_db, storage_dir=sample_root / "attachments")

        with connect(config.mailbox) as client:
            snapshot = client.select_folder()
            seen_before = client.fetch_seen(snapshot.uidvalidity, uid)
            if seen_before is None:
                raise ImapCheckError("INTAKE_SAMPLE_UID_UNAVAILABLE")
            received = client.fetch_received_at(uid)
            if received is None:
                raise ImapCheckError("INTAKE_SAMPLE_UID_UNAVAILABLE")

            with closing(sqlite3.connect(state_db)) as database:
                state = IntakeState(database, config.mailbox)
                state.initialize(
                    initialized_at=datetime.now(timezone.utc), cutoff=received,
                    uidvalidity=snapshot.uidvalidity, history_upper_uid=uid,
                )
                state.record_window(
                    uidvalidity=snapshot.uidvalidity, previous_uid=0, through_uid=uid, found=[(uid, received)],
                )

            summary = collect_pending(
                isolated,
                uidvalidity=snapshot.uidvalidity,
                fetch_message=lambda epoch, selected_uid: client.fetch_raw(
                    epoch, selected_uid, max_bytes=config.max_message_bytes,
                ),
                uid_exists=client.uid_exists,
            )
            seen_after = client.fetch_seen(snapshot.uidvalidity, uid)
            if seen_after is None:
                raise ImapCheckError("INTAKE_SAMPLE_FLAGS_UNAVAILABLE")
            if seen_before != seen_after:
                raise ImapCheckError("INTAKE_SAMPLE_SEEN_CHANGED")
            return summary
