"""Durable scan boundaries and pending message identities."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from .config import MailboxConfig, mailbox_identity

if TYPE_CHECKING:
    from .mail_parser import Attachment, ParsedMessage
    from .storage import StoredBlob


# Each statement runs inside the same transaction, including upgrades of P1-02 databases.
RESULT_SCHEMA = (
    "ALTER TABLE mail_message ADD COLUMN message_id TEXT",
    "ALTER TABLE mail_message ADD COLUMN subject TEXT",
    "ALTER TABLE mail_message ADD COLUMN sender TEXT",
    "ALTER TABLE mail_message ADD COLUMN processed_at_utc TEXT",
    "ALTER TABLE mail_message ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE mail_message ADD COLUMN error_code TEXT",
    """
    CREATE TABLE blob (
        sha256 TEXT PRIMARY KEY NOT NULL,
        size_bytes INTEGER NOT NULL,
        relative_path TEXT NOT NULL,
        stored_at_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE attachment (
        mailbox_id TEXT NOT NULL,
        folder TEXT NOT NULL,
        uidvalidity INTEGER NOT NULL,
        uid INTEGER NOT NULL,
        part_number TEXT NOT NULL,
        original_filename TEXT,
        content_type TEXT NOT NULL,
        format TEXT,
        size_bytes INTEGER,
        status TEXT NOT NULL,
        reason TEXT NOT NULL,
        sha256 TEXT REFERENCES blob (sha256),
        collected_at_utc TEXT NOT NULL,
        PRIMARY KEY (mailbox_id, folder, uidvalidity, uid, part_number),
        FOREIGN KEY (mailbox_id, folder, uidvalidity, uid)
            REFERENCES mail_message (mailbox_id, folder, uidvalidity, uid)
    )
    """,
)

RECOVERY_SCHEMA = (
    """CREATE TABLE uid_recovery (
        id INTEGER PRIMARY KEY,
        mailbox_id TEXT NOT NULL, folder TEXT NOT NULL, uidvalidity INTEGER NOT NULL,
        previous_upper_uid INTEGER NOT NULL, previous_scanned_through INTEGER NOT NULL,
        new_upper_uid INTEGER NOT NULL, reason TEXT NOT NULL, started_at_utc TEXT NOT NULL,
        finished_at_utc TEXT, outcome TEXT
    )""",
    """CREATE UNIQUE INDEX uid_recovery_active
       ON uid_recovery(mailbox_id, folder) WHERE finished_at_utc IS NULL""",
    """CREATE TABLE recovered_mail AS
       SELECT CAST(0 AS INTEGER) AS recovery_id, mail_message.* FROM mail_message WHERE 0""",
    """CREATE TABLE recovered_attachment AS
       SELECT CAST(0 AS INTEGER) AS recovery_id, attachment.* FROM attachment WHERE 0""",
    """CREATE INDEX recovered_mail_identity
       ON recovered_mail(mailbox_id, folder, message_id, received_at_utc)""",
    """CREATE UNIQUE INDEX recovered_attachment_key
       ON recovered_attachment(recovery_id, mailbox_id, folder, uidvalidity, uid, part_number)""",
)

class ScanStateError(RuntimeError):
    """A safe status code for a scan state conflict."""


@dataclass(frozen=True)
class Checkpoint:
    uidvalidity: int
    cutoff: datetime
    history_upper_uid: int
    scanned_through: int

    @property
    def history_complete(self) -> bool:
        return self.scanned_through >= self.history_upper_uid


class IntakeState:
    def __init__(self, connection: sqlite3.Connection, mailbox: MailboxConfig):
        self._db = connection
        folder = "INBOX" if mailbox.folder.upper() == "INBOX" else mailbox.folder
        self._key = (mailbox.mailbox_id, folder)
        self._identity = mailbox_identity(mailbox)
        self._db.execute("PRAGMA foreign_keys = ON")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS mailbox_folder (
                mailbox_id TEXT NOT NULL,
                folder TEXT NOT NULL,
                identity_sha256 TEXT NOT NULL,
                initialized_at_utc TEXT NOT NULL,
                cutoff_utc TEXT NOT NULL,
                uidvalidity INTEGER NOT NULL,
                PRIMARY KEY (mailbox_id, folder)
            );
            CREATE TABLE IF NOT EXISTS mailbox_epoch (
                mailbox_id TEXT NOT NULL,
                folder TEXT NOT NULL,
                uidvalidity INTEGER NOT NULL,
                history_upper_uid INTEGER NOT NULL,
                scanned_through INTEGER NOT NULL,
                PRIMARY KEY (mailbox_id, folder, uidvalidity),
                FOREIGN KEY (mailbox_id, folder) REFERENCES mailbox_folder (mailbox_id, folder)
            );
            CREATE TABLE IF NOT EXISTS mail_message (
                mailbox_id TEXT NOT NULL,
                folder TEXT NOT NULL,
                uidvalidity INTEGER NOT NULL,
                uid INTEGER NOT NULL,
                received_at_utc TEXT NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (mailbox_id, folder, uidvalidity, uid),
                FOREIGN KEY (mailbox_id, folder, uidvalidity)
                    REFERENCES mailbox_epoch (mailbox_id, folder, uidvalidity)
            );
        """)
        self._upgrade_results()

    def _upgrade_results(self) -> None:
        if self._db.execute("PRAGMA user_version").fetchone()[0] == 2:
            return
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            version = self._db.execute("PRAGMA user_version").fetchone()[0]
            if version == 2:
                return
            if version not in (0, 1):
                raise ScanStateError("INTAKE_STATE_SCHEMA_UNSUPPORTED")
            if version == 0:
                for statement in RESULT_SCHEMA:
                    self._db.execute(statement)
            for statement in RECOVERY_SCHEMA:
                self._db.execute(statement)
            self._db.execute("PRAGMA user_version = 2")

    def scanned_dates(self, uidvalidity: int, through_uid: int) -> dict[int, datetime]:
        rows = self._db.execute("""
            SELECT uid, received_at_utc FROM mail_message
            WHERE mailbox_id=? AND folder=? AND uidvalidity=? AND uid<=?
        """, (*self._key, uidvalidity, through_uid))
        return {uid: datetime.fromisoformat(received) for uid, received in rows}

    def recovery_active(self) -> bool:
        return self._db.execute("""
            SELECT 1 FROM uid_recovery WHERE mailbox_id=? AND folder=? AND finished_at_utc IS NULL
        """, self._key).fetchone() is not None

    def recovery_cutoff(self, cutoff: datetime) -> datetime:
        row = self._db.execute("""
            SELECT min(m.received_at_utc) FROM recovered_mail m
            JOIN uid_recovery r ON r.id=m.recovery_id
            WHERE r.mailbox_id=? AND r.folder=? AND r.finished_at_utc IS NULL
            AND m.status IN ('pending','retry')
        """, self._key).fetchone()
        return min(cutoff, datetime.fromisoformat(row[0])) if row and row[0] else cutoff

    def _finish_recovery(self, at: datetime, outcome: str) -> None:
        self._db.execute("""
            UPDATE uid_recovery SET finished_at_utc=?, outcome=?
            WHERE mailbox_id=? AND folder=? AND finished_at_utc IS NULL
        """, (at.isoformat(), outcome, *self._key))

    def finish_recovery(self, at: datetime) -> None:
        with self._db:
            self._finish_recovery(at, "scanned")

    def start_recovery(self, checkpoint: Checkpoint, upper_uid: int, reason: str, at: datetime) -> int:
        """Atomically archive the prior UID mapping and start a fresh bounded scan."""
        with self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if self.checkpoint() != checkpoint:
                raise ScanStateError("INTAKE_CHECKPOINT_CHANGED")
            self._finish_recovery(at, "superseded")
            record = self._db.execute("""
                INSERT INTO uid_recovery(mailbox_id,folder,uidvalidity,previous_upper_uid,
                    previous_scanned_through,new_upper_uid,reason,started_at_utc)
                VALUES (?,?,?,?,?,?,?,?)
            """, (*self._key, checkpoint.uidvalidity, checkpoint.history_upper_uid,
                  checkpoint.scanned_through, upper_uid, reason, at.isoformat()))
            recovery_id = record.lastrowid
            key = (*self._key, checkpoint.uidvalidity)
            self._db.execute("""
                INSERT INTO recovered_mail SELECT ?,m.* FROM mail_message m
                WHERE mailbox_id=? AND folder=? AND uidvalidity=?
            """, (recovery_id, *key))
            self._db.execute("""
                INSERT INTO recovered_attachment SELECT ?,a.* FROM attachment a
                WHERE mailbox_id=? AND folder=? AND uidvalidity=?
            """, (recovery_id, *key))
            invalidated = self._db.execute("""
                SELECT count(*) FROM mail_message WHERE mailbox_id=? AND folder=? AND uidvalidity=?
                AND status IN ('pending','retry')
            """, key).fetchone()[0]
            self._db.execute("DELETE FROM attachment WHERE mailbox_id=? AND folder=? AND uidvalidity=?", key)
            self._db.execute("DELETE FROM mail_message WHERE mailbox_id=? AND folder=? AND uidvalidity=?", key)
            self._db.execute("""
                UPDATE mailbox_epoch SET history_upper_uid=?, scanned_through=0
                WHERE mailbox_id=? AND folder=? AND uidvalidity=?
            """, (upper_uid, *key))
            return invalidated

    def checkpoint(self) -> Checkpoint | None:
        row = self._db.execute("""
            SELECT f.identity_sha256, f.cutoff_utc, f.uidvalidity,
                   e.history_upper_uid, e.scanned_through
            FROM mailbox_folder AS f
            JOIN mailbox_epoch AS e USING (mailbox_id, folder, uidvalidity)
            WHERE f.mailbox_id = ? AND f.folder = ?
        """, self._key).fetchone()
        if row is None:
            return None
        identity, cutoff, uidvalidity, history_upper_uid, scanned_through = row
        if identity != self._identity:
            raise ScanStateError("INTAKE_MAILBOX_IDENTITY_CHANGED")
        return Checkpoint(uidvalidity, datetime.fromisoformat(cutoff), history_upper_uid, scanned_through)

    def initialize(
        self, *, initialized_at: datetime, cutoff: datetime, uidvalidity: int, history_upper_uid: int,
    ) -> None:
        with self._db:
            inserted = self._db.execute("""
                INSERT INTO mailbox_folder
                (mailbox_id, folder, identity_sha256, initialized_at_utc, cutoff_utc, uidvalidity)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (mailbox_id, folder) DO NOTHING
            """, (*self._key, self._identity, initialized_at.isoformat(), cutoff.isoformat(), uidvalidity))
            if inserted.rowcount:
                self._db.execute("""
                    INSERT INTO mailbox_epoch (mailbox_id, folder, uidvalidity, history_upper_uid, scanned_through)
                    VALUES (?, ?, ?, ?, 0)
                """, (*self._key, uidvalidity, history_upper_uid))

    def record_window(
        self, *, uidvalidity: int, previous_uid: int, through_uid: int, found: list[tuple[int, datetime]],
    ) -> None:
        with self._db:
            updated = self._db.execute("""
                UPDATE mailbox_epoch SET scanned_through = ?
                WHERE mailbox_id = ? AND folder = ? AND uidvalidity = ? AND scanned_through = ?
                AND EXISTS (
                    SELECT 1 FROM mailbox_folder AS f
                    WHERE (f.mailbox_id, f.folder, f.uidvalidity) =
                          (mailbox_epoch.mailbox_id, mailbox_epoch.folder, mailbox_epoch.uidvalidity)
                )
            """, (through_uid, *self._key, uidvalidity, previous_uid))
            if updated.rowcount != 1:
                raise ScanStateError("INTAKE_CHECKPOINT_CHANGED")
            self._db.executemany("""
                INSERT INTO mail_message (mailbox_id, folder, uidvalidity, uid, received_at_utc, status)
                VALUES (?, ?, ?, ?, ?, 'pending')
            """, (
                (*self._key, uidvalidity, uid, received_at.isoformat())
                for uid, received_at in found
            ))

    def rotate_epoch(self, *, previous: int, new: int, upper_uid: int, changed_at: datetime) -> int:
        with self._db:
            self._finish_recovery(changed_at, "superseded")
            updated = self._db.execute("""
                UPDATE mailbox_folder SET uidvalidity = ?
                WHERE mailbox_id = ? AND folder = ? AND uidvalidity = ?
            """, (new, *self._key, previous))
            if updated.rowcount != 1:
                raise ScanStateError("INTAKE_CHECKPOINT_CHANGED")
            prior_epoch = self._db.execute("""
                SELECT 1 FROM mailbox_epoch WHERE mailbox_id = ? AND folder = ? AND uidvalidity = ?
            """, (*self._key, new)).fetchone()
            if prior_epoch is not None:
                raise ScanStateError("INTAKE_UIDVALIDITY_REUSED")
            self._db.execute("""
                INSERT INTO mailbox_epoch (mailbox_id, folder, uidvalidity, history_upper_uid, scanned_through)
                VALUES (?, ?, ?, ?, 0)
            """, (*self._key, new, upper_uid))
            invalidated = self._db.execute("""
                UPDATE mail_message SET status = 'source_missing', error_code = 'UIDVALIDITY_CHANGED', processed_at_utc = ?
                WHERE mailbox_id = ? AND folder = ? AND uidvalidity = ? AND status IN ('pending', 'retry')
            """, (changed_at.isoformat(), *self._key, previous))
            return invalidated.rowcount

    def pending_uids(self, uidvalidity: int, *, after: int, limit: int) -> list[int]:
        rows = self._db.execute("""
            SELECT uid FROM mail_message
            JOIN mailbox_folder USING (mailbox_id, folder, uidvalidity)
            WHERE mailbox_id = ? AND folder = ? AND uidvalidity = ?
              AND uid > ? AND status IN ('pending', 'retry')
            ORDER BY uid LIMIT ?
        """, (*self._key, uidvalidity, after, limit))
        return [uid for (uid,) in rows]

    def require_epoch(self, uidvalidity: int) -> None:
        active = self._db.execute("""
            SELECT 1 FROM mailbox_folder WHERE mailbox_id = ? AND folder = ? AND uidvalidity = ?
        """, (*self._key, uidvalidity)).fetchone()
        if active is None:
            raise ScanStateError("INTAKE_UIDVALIDITY_CHANGED")

    def reusable_message_attachments(self, uidvalidity: int, uid: int, message_id: str | None,
                                     subject: str | None, sender: str | None) -> list[sqlite3.Row] | None:
        """Match a previously collected message whose server UID changed."""
        if not message_id:
            return None
        candidates = self._db.execute("""
            SELECT previous.uidvalidity, previous.uid
            FROM mail_message current JOIN mail_message previous
              ON previous.mailbox_id=current.mailbox_id AND previous.folder=current.folder
             AND previous.received_at_utc=current.received_at_utc
            WHERE current.mailbox_id=? AND current.folder=? AND current.uidvalidity=? AND current.uid=?
              AND previous.message_id=? AND previous.subject IS ? AND previous.sender IS ?
              AND previous.status='complete'
              AND (previous.uidvalidity<>current.uidvalidity OR previous.uid<>current.uid)
        """, (*self._key, uidvalidity, uid, message_id, subject, sender)).fetchall()
        recovered = self._db.execute("""
            SELECT previous.recovery_id, previous.uidvalidity, previous.uid
            FROM mail_message current JOIN recovered_mail previous
              ON previous.mailbox_id=current.mailbox_id AND previous.folder=current.folder
             AND previous.received_at_utc=current.received_at_utc
            WHERE current.mailbox_id=? AND current.folder=? AND current.uidvalidity=? AND current.uid=?
              AND previous.message_id=? AND previous.subject IS ? AND previous.sender IS ?
              AND previous.status='complete'
        """, (*self._key, uidvalidity, uid, message_id, subject, sender)).fetchall()
        cursor = self._db.cursor()
        cursor.row_factory = sqlite3.Row
        matches = []
        for candidate in candidates:
            matches.append(cursor.execute("""
                SELECT a.*, b.relative_path FROM attachment a LEFT JOIN blob b USING (sha256)
                WHERE a.mailbox_id=? AND a.folder=? AND a.uidvalidity=? AND a.uid=?
                ORDER BY a.part_number
            """, (*self._key, *candidate)).fetchall())
        for recovery_id, previous_epoch, previous_uid in recovered:
            matches.append(cursor.execute("""
                SELECT a.*, b.relative_path FROM recovered_attachment a LEFT JOIN blob b USING (sha256)
                WHERE a.recovery_id=? AND a.mailbox_id=? AND a.folder=? AND a.uidvalidity=? AND a.uid=?
                ORDER BY a.part_number
            """, (recovery_id, *self._key, previous_epoch, previous_uid)).fetchall())
        if not matches or not any(row["status"] == "stored" for row in matches[0]):
            return None
        columns = ("part_number", "original_filename", "content_type", "format", "size_bytes",
                   "status", "reason", "sha256", "relative_path")
        signature = lambda rows: [tuple(row[column] for column in columns) for row in rows]
        if any(signature(rows) != signature(matches[0]) for rows in matches[1:]):
            return None
        return matches[0]

    def _record_attempt(
        self, uidvalidity: int, uid: int, status: str, error: str | None, at: datetime,
        message: ParsedMessage | None = None,
    ) -> bool:
        headers = (message.message_id, message.subject, message.sender) if message else (None, None, None)
        updated = self._db.execute("""
            UPDATE mail_message SET status = ?, error_code = ?, processed_at_utc = ?, attempt_count = attempt_count + 1,
                                    message_id = ?, subject = ?, sender = ?
            WHERE mailbox_id = ? AND folder = ? AND uidvalidity = ? AND uid = ? AND status IN ('pending', 'retry')
            AND EXISTS (
                SELECT 1 FROM mailbox_folder AS f
                WHERE (f.mailbox_id, f.folder, f.uidvalidity) =
                      (mail_message.mailbox_id, mail_message.folder, mail_message.uidvalidity)
            )
        """, (status, error, at.isoformat(), *headers, *self._key, uidvalidity, uid))
        return updated.rowcount == 1

    def record_attempt(self, uidvalidity: int, uid: int, status: str, error: str, at: datetime) -> bool:
        with self._db:
            return self._record_attempt(uidvalidity, uid, status, error, at)

    def record_result(
        self, uidvalidity: int, uid: int, *, status: str, error: str | None, at: datetime,
        message: ParsedMessage, attachments: list[tuple[Attachment, StoredBlob | None]],
    ) -> bool:
        with self._db:
            if not self._record_attempt(uidvalidity, uid, status, error, at, message):
                return False
            stamp = at.isoformat()
            for attachment, blob in attachments:
                if blob is not None:
                    self._db.execute("""
                        INSERT INTO blob (sha256, size_bytes, relative_path, stored_at_utc)
                        VALUES (?, ?, ?, ?)
                        ON CONFLICT (sha256) DO NOTHING
                    """, (blob.sha256, blob.size_bytes, blob.relative_path.as_posix(), stamp))
                self._db.execute("""
                    INSERT INTO attachment (mailbox_id, folder, uidvalidity, uid, part_number, original_filename,
                                            content_type, format, size_bytes, status, reason, sha256, collected_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (*self._key, uidvalidity, uid, attachment.part_number, attachment.original_filename,
                      attachment.content_type, attachment.format, attachment.size_bytes,
                      "stored" if blob is not None else attachment.status, attachment.reason,
                      blob.sha256 if blob is not None else None, stamp))
            return True
