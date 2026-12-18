"""Run a mailbox worker with a process lock and an interruptible schedule."""

from __future__ import annotations

import math
import signal
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Callable, Iterator

from .config import ConfigError, IntakeConfig, MailboxConfig, mailbox_identity
from .mail_client import ImapCheckError, ImapTransportError
from .pipeline import ScanSummary, scan_once
from .state import ScanStateError


RECONNECT_DELAYS = (5, 15)


def mailbox_lock_directory(config: IntakeConfig) -> Path:
    return config.lock_dir or Path.home() / ".recruiter-na" / "intake-locks"


@contextmanager
def mailbox_lock(mailbox: MailboxConfig, directory: Path) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{mailbox_identity(mailbox)}.sqlite3"
    with closing(sqlite3.connect(path, timeout=0, isolation_level=None)) as database:
        try:
            database.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if (getattr(exc, "sqlite_errorcode", None) == getattr(sqlite3, "SQLITE_BUSY", 5)
                    or str(exc) == "database is locked"):
                raise ScanStateError("INTAKE_MAILBOX_LOCKED") from None
            raise
        # Closing the connection releases the write lock, also on termination of this process.
        yield


@contextmanager
def stop_on_signals() -> Iterator[Event]:
    stop = Event()

    def request_stop(signum, frame):
        stop.set()

    signals = (signal.SIGINT, signal.SIGTERM)
    previous = {signum: signal.signal(signum, request_stop) for signum in signals}
    try:
        yield stop
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def _run_round(config: IntakeConfig, initialize_history: bool, stop: Event) -> ScanSummary | None:
    assert config.storage_dir is not None
    try:
        config.storage_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        print("INTAKE_STORAGE_DIR_UNAVAILABLE", file=sys.stderr, flush=True)
        return None
    initialization_time = datetime.now(timezone.utc) if initialize_history else None
    for delay in (*RECONNECT_DELAYS, None):
        if stop.is_set():
            return None
        try:
            return scan_once(
                config, initialize_history=initialize_history, initialization_time=initialization_time,
                collect=True, stop_requested=stop.is_set,
            )
        except ImapTransportError as exc:
            print(exc, file=sys.stderr, flush=True)
            if delay is None or stop.wait(delay):
                return None
        except ImapCheckError as exc:
            print(exc, file=sys.stderr, flush=True)
            return None
        except sqlite3.Error:
            print("INTAKE_STATE_DB_FAILED", file=sys.stderr, flush=True)
            return None
    return None


def _report(summary: ScanSummary) -> bool:
    collection = summary.collection
    assert collection is not None
    print(
        f"IMAP_SCAN_OK phase={summary.phase} scanned_through={summary.scanned_through}"
        f" queued={summary.queued} disappeared={summary.disappeared} invalidated={summary.invalidated}"
        f" complete={collection.complete} skipped={collection.skipped} retry={collection.retry}"
        f" source_missing={collection.source_missing}",
        flush=True,
    )
    return collection.retry == 0


def run_worker(
    config: IntakeConfig,
    *,
    once: bool,
    initialize_history: bool,
    stop: Event,
    monotonic_time: Callable[[], float] = monotonic,
) -> int:
    if initialize_history and not once:
        raise ConfigError("INTAKE_INITIALIZATION_REQUIRES_ONCE")
    if not config.enabled:
        raise ConfigError("RESUME_INTAKE_DISABLED")
    if config.storage_dir is None:
        raise ConfigError("MISSING_CONFIG RESUME_INTAKE_STORAGE_DIR")
    if config.state_db is None:
        raise ConfigError("MISSING_CONFIG RESUME_INTAKE_STATE_DB")
    if not initialize_history and not config.state_db.is_file():
        raise ScanStateError("INTAKE_HISTORY_NOT_INITIALIZED")

    interval = config.poll_interval_seconds
    with mailbox_lock(config.mailbox, mailbox_lock_directory(config)):
        next_start = monotonic_time()
        while not stop.is_set():
            summary = _run_round(config, initialize_history, stop)
            if stop.is_set():
                break
            success = summary is not None and _report(summary)
            if once:
                return int(not success)
            next_start += interval
            now = monotonic_time()
            if next_start < now:
                next_start += math.ceil((now - next_start) / interval) * interval
            stop.wait(max(0, next_start - now))
    return 0
