"""Explicit configuration for the intake schema. Never fall back to the legacy database."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
import os
from pathlib import Path
import signal
from threading import Event
from typing import Iterator

import pymysql

from .config import ConfigError, _required
from .db.store import IntakeStore
from .mail_client import MAX_UID, ImapCheckError, connect, discover_folders
from .message import archive, probe
from .mysql_worker import MailboxRunner, SyncError, serve


@dataclass(frozen=True)
class CollectionSummary:
    complete: int
    skipped: int
    retry: int
    source_missing: int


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


def configured_store(env):
    values = {k: _required(env, "RN_INTAKE_"+k) for k in
              ("HOST", "PORT", "USER", "PASSWORD", "DATABASE", "NAMESPACE")}
    root = Path(_required(env, "RESUME_INTAKE_STORAGE_DIR")).absolute()
    if root.resolve() != root:
        raise ConfigError("INVALID_STORAGE_ROOT")
    try:
        port = int(values["PORT"])
        if not 1 <= port <= 65535:
            raise ValueError
        def factory():
            return pymysql.connect(host=values["HOST"], port=port, user=values["USER"], password=values["PASSWORD"],
                                   charset="utf8mb4", autocommit=True, connect_timeout=5, read_timeout=15, write_timeout=15)
        return IntakeStore(factory, values["DATABASE"], values["NAMESPACE"], root)
    except ValueError as exc:
        raise ConfigError("INVALID_INTAKE_DATABASE_CONFIG") from exc


def run_worker(config, *, once, initialize_history, stop):
    if not config.enabled:
        raise ConfigError("RESUME_INTAKE_DISABLED")
    store = configured_store(os.environ)
    folders = discover_folders(config.mailbox)
    runners = [
        MailboxRunner(store, replace(config, mailbox=replace(config.mailbox, folder=folder, folders=(folder,))))
        for folder in folders
    ]
    return serve(runners, once, initialize_history, stop)


def collect_sample(config, uid, directory):
    if not 1 <= uid <= MAX_UID or directory.is_symlink() or directory.exists():
        raise ConfigError("INVALID_SAMPLE_TARGET")
    root = directory.absolute()
    if root != root.resolve() or not config.storage_dir:
        raise ConfigError("INVALID_SAMPLE_ROOT")
    storage = config.storage_dir.resolve()
    if root.is_relative_to(storage) or storage.is_relative_to(root):
        raise ConfigError("INTAKE_SAMPLE_DIR_OVERLAPS_WORKER")
    store = configured_store(os.environ)
    runner = MailboxRunner(store, config)
    with runner._startup():
        store._run(runner._state)
        root.mkdir(mode=0o700)
        with connect(config.mailbox) as client:
            epoch = client.select_folder().uidvalidity
            before = client.fetch_seen(epoch, uid)
            if before is None:
                raise ImapCheckError("INTAKE_SAMPLE_UID_UNAVAILABLE")
            found = probe(client, epoch, uid)
            if found:
                raw = client.fetch_raw(epoch, uid, max_bytes=config.max_message_bytes)
                if raw is None:
                    raise ImapCheckError("INTAKE_SAMPLE_UID_UNAVAILABLE")
                archive(raw, replace(config, storage_dir=root))
            if before != client.fetch_seen(epoch, uid):
                raise ImapCheckError("INTAKE_SAMPLE_SEEN_CHANGED")
    return CollectionSummary(int(bool(found)), int(not found), 0, 0)
