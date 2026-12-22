"""MySQL-only mailbox discovery, discovery filtering, download and restart."""
import calendar
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import imaplib
import json
import secrets
import sys
from threading import Event

import pymysql

from .config import ConfigError, mailbox_identity
from .db.facts import canonical, digest, utc
from .db.store import insert, one
from .mail_client import ImapCheckError, ImapTransportError, MessageTooLarge, connect
from .mail_parser import MailParseError
from .message import DEFAULT_ALLOWED_CHANNELS, archive, channel_excluded_from_headers, probe
from .queue import CLEAR, LEASE, Lease, LostLease, claim, fail, heartbeat
from .storage import BlobStorageError

UID_WINDOW_SIZE = 500


def history_cutoff(started_at, local_timezone, months):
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


class SyncError(RuntimeError):
    pass


def folder_key(mailbox):
    return (mailbox.mailbox_id, "INBOX" if mailbox.folder.upper() == "INBOX" else mailbox.folder)


def _upper(client, snapshot):
    return snapshot.uidnext-1 if snapshot.uidnext is not None else client.highest_visible_uid(snapshot)


class MailboxRunner:
    def __init__(self, store, config, *, client_factory=connect, worker="mailbox", allowed_channels=DEFAULT_ALLOWED_CHANNELS):
        self.store = store
        self.config = config
        self.factory = client_factory
        self.worker = worker
        self.allowed_channels = frozenset(allowed_channels) if allowed_channels is not None else frozenset()
        self.key = folder_key(config.mailbox)
        self.identity = mailbox_identity(config.mailbox)

    @contextmanager
    def _startup(self):
        # Serialize first EXAMINE before a UIDVALIDITY exists. No open transaction during IMAP.
        lock = digest(canonical([self.store.database, self.identity, self.key[1]]))
        with self.store.connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK(%s,0)", (lock,))
            if cur.fetchone()[0] != 1:
                raise SyncError("FOLDER_BUSY")
            try:
                yield
            finally:
                if conn.open:
                    cur.execute("SELECT RELEASE_LOCK(%s)", (lock,))

    def _state(self, cur):
        row = one(cur, "SELECT *,lease_expires_at>UTC_TIMESTAMP(6) AS live,"
                  "next_poll_at<=UTC_TIMESTAMP(6) AS due FROM mailbox_sync_state "
                  "WHERE mailbox_id=%s AND folder=%s FOR UPDATE", self.key)
        if not row:
            if one(cur, "SELECT id FROM mailbox_sync_state WHERE identity_sha256=%s AND folder=%s",
                   (self.identity, self.key[1])):
                raise SyncError("ACCOUNT_ALIAS_CONFLICT")
            return None
        if row["identity_sha256"] != self.identity:
            raise SyncError("ACCOUNT_CHANGED")
        if row["sync_status"] in ("QUARANTINED", "PAUSED"):
            raise SyncError(row["sync_status"])
        if row["sync_status"] == "RUNNING" and row["live"]:
            raise SyncError("FOLDER_BUSY")
        return row

    def _pending(self, cur, epoch):
        for table, state, active in (("mailbox_uid_scan", "scan_status", "PROBING"),
                                      ("mail_receive_log", "fetch_status", "FETCHING")):
            if one(cur, f"SELECT id FROM {table} WHERE mailbox_id=%s AND folder=%s AND uid_validity=%s AND "
                   f"(({state} IN ('PENDING','FAILED') AND next_retry_at<=UTC_TIMESTAMP(6)) OR "
                   f"({state}=%s AND lease_expires_at<=UTC_TIMESTAMP(6))) LIMIT 1", (*self.key, epoch, active)):
                return True
        return False

    def _acquire(self, cur, epoch, upper, started, init):
        state = self._state(cur)
        if not state:
            if not init:
                raise SyncError("INTAKE_HISTORY_NOT_INITIALIZED")
            cutoff = history_cutoff(started, self.config.timezone, self.config.initial_lookback_months)
            insert(cur, "mailbox_sync_state", dict(mailbox_id=self.key[0], folder=self.key[1],
                   identity_sha256=self.identity, uid_validity=epoch, history_upper_uid=upper,
                   initial_sync_since=utc(cutoff), initial_sync_started_at=utc(started)))
            state = self._state(cur)
        if state["uid_validity"] != epoch:
            old = state["uid_validity"]
            if one(cur, "SELECT id FROM mailbox_uid_scan WHERE mailbox_id=%s AND folder=%s AND uid_validity=%s LIMIT 1",
                   (*self.key, epoch)):
                cur.execute(f"UPDATE mailbox_sync_state SET sync_status='QUARANTINED',{CLEAR},"
                            "quarantine_reason='EPOCH_REUSED',quarantined_at=UTC_TIMESTAMP(6) WHERE id=%s", (state["id"],))
                return None
            cur.execute(f"UPDATE mailbox_uid_scan SET scan_status='SOURCE_MISSING',{CLEAR},next_retry_at=NULL,"
                        "last_error_code='UIDVALIDITY_CHANGED' WHERE mailbox_id=%s AND folder=%s AND uid_validity=%s "
                        "AND scan_status IN ('PENDING','PROBING','FAILED')", (*self.key, old))
            cur.execute(f"UPDATE mail_receive_log SET fetch_status='FAILED',{CLEAR},failure_kind='PERMANENT',"
                        "next_retry_at=NULL,last_error_code='UIDVALIDITY_CHANGED' WHERE mailbox_id=%s AND folder=%s "
                        "AND uid_validity=%s AND fetch_status<>'FETCHED'", (*self.key, old))
            cur.execute("UPDATE mailbox_sync_state SET recovery_history=JSON_ARRAY_APPEND("
                        "COALESCE(recovery_history,JSON_ARRAY()),'$',JSON_OBJECT('old_epoch',uid_validity,"
                        "'through',last_discovered_uid,'upper',history_upper_uid,'at',UTC_TIMESTAMP(6))),"
                        "uid_validity=%s,history_upper_uid=%s,last_discovered_uid=0,initial_sync_completed=0 "
                        "WHERE id=%s", (epoch, upper, state["id"]))
        lease = Lease("folder", state["id"], secrets.token_hex(32))
        cur.execute("UPDATE mailbox_sync_state SET worker_id=%s, lease_token=%s, sync_status='RUNNING',"
                    f"lease_expires_at=UTC_TIMESTAMP(6)+INTERVAL {LEASE} SECOND,"
                    "processing_started_at=UTC_TIMESTAMP(6),last_sync_started_at=UTC_TIMESTAMP(6) WHERE id=%s",
                    (self.worker, lease.token, lease.id))
        return lease

    def _quarantine(self, code):
        self.store._run(lambda cur: self.lease.update(cur,
            f"sync_status='QUARANTINED',quarantined_at=UTC_TIMESTAMP(6),quarantine_reason=%s,{CLEAR}", (code,)))
        raise SyncError("QUARANTINED_"+code)

    def _audit(self, client, state, upper, known_next):
        cursor = state["last_discovered_uid"]
        if known_next and upper < max(cursor, state["history_upper_uid"]):
            self._quarantine("UIDNEXT_REGRESSED")
        if not cursor:
            return
        cutoff = state["initial_sync_since"]
        uids = client.search_uids(1, cursor, since=cutoff.date()-timedelta(days=1))
        dates = client.fetch_received_dates(self.epoch, uids)
        def prior(cur):
            self.lease.guard(cur)
            cur.execute("SELECT mail_uid,internal_date,scan_status,recovery_batch FROM mailbox_uid_scan WHERE mailbox_id=%s AND folder=%s "
                        "AND uid_validity=%s AND mail_uid<=%s", (*self.scope, cursor))
            return {r["mail_uid"]: r for r in cur.fetchall()}
        known = self.store._run(prior)
        for uid, stamp in dates.items():
            if uid in known:
                old = known[uid]
                approved = old["recovery_batch"] and old["internal_date"] is None and old["scan_status"] == "PENDING"
                if not approved and utc(stamp) != old["internal_date"]:
                    self._quarantine("UID_INTERNALDATE_CHANGED")
            if uid not in known and utc(stamp) >= cutoff:
                self._quarantine("UID_APPEARED_BELOW_CURSOR")

    def _window(self, cur, previous, through, rows, historical):
        state = self.lease.guard(cur)
        if state["last_discovered_uid"] != previous or state["uid_validity"] != self.epoch:
            raise LostLease("cursor")
        if rows:
            cur.executemany("INSERT INTO mailbox_uid_scan(mailbox_id,folder,uid_validity,mail_uid,internal_date,"
                            "scan_status) VALUES (%s,%s,%s,%s,%s,%s)", rows)
        self.lease.update(cur, "last_discovered_uid=%s,initial_sync_completed=%s",
                          (through, not historical or through == state["history_upper_uid"]))

    def _scan(self, client, upper, known_next, stop, check):
        state = self.store._run(self.lease.guard)
        self._audit(client, state, upper, known_next)
        historical = not state["initial_sync_completed"]
        if historical:
            upper = state["history_upper_uid"]
        cutoff = state["initial_sync_since"]
        since = cutoff.date()-timedelta(days=1) if historical else None
        cursor = state["last_discovered_uid"]
        if historical and upper == cursor:
            self.store._run(lambda cur: self._window(cur, cursor, cursor, [], True))
        while cursor < upper and not stop.is_set():
            check()
            end = min(cursor+UID_WINDOW_SIZE, upper)
            uids = client.search_uids(cursor+1, end, since=since)
            dates = client.fetch_received_dates(self.epoch, uids)
            in_window = [
                uid for uid in uids
                if (stamp := utc(dates[uid]) if uid in dates else None) is not None
                and (not historical or stamp >= cutoff)
            ]
            headers = (
                client.fetch_headers_batch(self.epoch, in_window)
                if in_window and self.allowed_channels and hasattr(client, "fetch_headers_batch")
                else {}
            )
            rows = []
            for uid in uids:
                stamp = utc(dates[uid]) if uid in dates else None
                if stamp is None or not historical or stamp >= cutoff:
                    if stamp is None:
                        status = "SOURCE_MISSING"
                    elif uid in headers and channel_excluded_from_headers(headers[uid], self.allowed_channels):
                        status = "CHANNEL_EXCLUDED"
                    else:
                        status = "PENDING"
                    rows.append((*self.scope, uid, stamp, status))
            check()
            self.store._run(lambda cur: self._window(cur, cursor, end, rows, historical))
            cursor = end
        return cursor

    def _handoff(self, cur, task, outcome):
        self.lease.guard(cur)
        row = task.guard(cur)
        mail_id = None
        if outcome == "HANDED_OFF":
            mail_id = insert(cur, "mail_receive_log", dict(mailbox_id=self.key[0], folder=self.key[1],
                             uid_validity=self.epoch, mail_uid=row["mail_uid"], server_received_at=row["internal_date"],
                             receive_time=one(cur, "SELECT UTC_TIMESTAMP(6) AS t")["t"]))
        task.update(cur, f"scan_status=%s,mail_id=%s,next_retry_at=NULL,{CLEAR},failure_kind=NULL,last_error_code=NULL",
                    (outcome, mail_id))
        self.lease.guard(cur)

    def _publish(self, cur, task, metadata, files):
        self.lease.guard(cur)
        task.guard(cur)
        for file in files:
            insert(cur, "mail_attachments", dict(file, mail_id=task.id))
        assignments = ",".join(field+"=%s" for field in metadata)
        task.update(cur, f"{assignments},fetch_status='FETCHED',fetched_at=UTC_TIMESTAMP(6),{CLEAR},"
                    "next_retry_at=NULL,failure_kind=NULL,last_error_code=NULL", tuple(metadata.values()))
        self.lease.guard(cur)

    def _process(self, client, task, check):
        row = self.store._run(task.guard)
        uid = row["mail_uid"]
        try:
            with heartbeat(self.store, task) as live:
                expected = row["internal_date" if task.kind == "scan" else "server_received_at"]
                actual = client.fetch_received_dates(self.epoch, [uid]).get(uid)
                if actual and expected is None and row.get("recovery_batch"):
                    expected = utc(actual)
                    def attach_time(cur):
                        self.lease.guard(cur)
                        task.update(cur, "internal_date=%s", (expected,))
                    self.store._run(attach_time)
                if actual and utc(actual) != expected:
                    self._quarantine("UID_INTERNALDATE_CHANGED")
                if task.kind == "scan":
                    result = probe(client, self.epoch, uid, allowed_channels=self.allowed_channels) if actual else None
                else:
                    result = client.fetch_raw(self.epoch, uid, max_bytes=self.config.max_message_bytes) if actual else None
                    if result is not None:
                        live()
                        check()
                        self.store._run(task.guard)
                        try:
                            result = archive(result, self.config)
                        except OSError:
                            fail(self.store, task, "DEPENDENCY", "STORAGE_UNAVAILABLE", folder=self.lease)
                            raise SyncError("STORAGE_UNAVAILABLE") from None
                if result is None and client.uid_exists(self.epoch, uid):
                    raise ImapCheckError("IMAP_MISSING_UID_DATA")
                live()
                check()
            if task.kind == "scan":
                outcome = (
                    "SOURCE_MISSING" if result is None
                    else "CHANNEL_EXCLUDED" if result == "CHANNEL_EXCLUDED"
                    else "HANDED_OFF" if result
                    else "NO_ATTACHMENT"
                )
                self.store._run(lambda cur: self._handoff(cur, task, outcome))
            elif result is None:
                fail(self.store, task, "PERMANENT", "SOURCE_MISSING", folder=self.lease)
                return False
            else:
                self.store._run(lambda cur: self._publish(cur, task, *result))
            return True
        except MessageTooLarge:
            fail(self.store, task, "PERMANENT", "MESSAGE_TOO_LARGE", folder=self.lease)
        except MailParseError:
            fail(self.store, task, "PERMANENT", "MALFORMED_MESSAGE", folder=self.lease)
        except BlobStorageError:
            fail(self.store, task, "PERMANENT", "STORAGE_INTEGRITY", folder=self.lease)
        except pymysql.DataError as exc:
            if exc.args[0] != 1406:
                raise
            fail(self.store, task, "PERMANENT", "METADATA_TOO_LONG", folder=self.lease)
        except (OSError, imaplib.IMAP4.abort, ImapTransportError) as exc:
            if task.kind == "scan" and "IMAP_LITERAL_LIMIT_EXCEEDED" in str(exc):
                self.store._run(lambda cur: self._handoff(cur, task, "OVERSIZE"))
                raise
            fail(self.store, task, "TRANSIENT", "TRANSFER_FAILED", folder=self.lease)
            raise
        except ImapCheckError:
            fail(self.store, task, "TRANSIENT", "IMAP_READ_FAILED", folder=self.lease)
        return False

    def run(self, *, initialize=False, force=True, stop=None):
        from contextlib import ExitStack
        if not self.config.enabled:
            raise ConfigError("RESUME_INTAKE_DISABLED")
        stop = stop or Event()
        with ExitStack() as stack:
            with self._startup():
                state = self.store._run(self._state)
                if state is None and not initialize:
                    raise SyncError("INTAKE_HISTORY_NOT_INITIALIZED")
                due = (force or not state or state["due"] or not state["initial_sync_completed"]
                       or state["sync_status"] == "RUNNING")
                if not due and state["last_error_code"] == "STORAGE_UNAVAILABLE":
                    return {"idle": True}
                if not due and not self.store._run(lambda cur: self._pending(cur, state["uid_validity"])):
                    return {"idle": True}
                started = datetime.now(timezone.utc)
                client = stack.enter_context(self.factory(self.config.mailbox))
                snapshot = client.select_folder()
                upper = _upper(client, snapshot)
                self.epoch = snapshot.uidvalidity
                self.scope = (*self.key, self.epoch)
                self.lease = self.store._run(lambda cur: self._acquire(cur, self.epoch, upper, started, initialize))
                if not self.lease:
                    raise SyncError("QUARANTINED_EPOCH_REUSED")
            count = failed = 0
            try:
                with heartbeat(self.store, self.lease) as check:
                    poll = due or state["uid_validity"] != self.epoch
                    cursor = (self._scan(client, upper, snapshot.uidnext is not None, stop, check)
                              if poll else state["last_discovered_uid"])
                    for kind in ("scan", "mail"):
                        while not stop.is_set():
                            check()
                            task = claim(self.store, kind, self.worker, folder=self.lease, scope=self.scope)
                            if not task:
                                break
                            success = self._process(client, task, check)
                            count += int(success and kind == "mail")
                            failed += int(not success)
                    check()
            except SyncError as exc:
                if str(exc) == "STORAGE_UNAVAILABLE":
                    self.store._run(lambda cur: self.lease.update(cur,
                        f"sync_status='IDLE',{CLEAR},last_sync_finished_at=UTC_TIMESTAMP(6),"
                        "last_error_code='STORAGE_UNAVAILABLE',next_poll_at=UTC_TIMESTAMP(6)+INTERVAL 60 SECOND"))
                raise
            except (ImapCheckError, OSError, imaplib.IMAP4.abort):
                self.store._run(lambda cur: self.lease.update(cur,
                    f"sync_status='IDLE',{CLEAR},last_sync_finished_at=UTC_TIMESTAMP(6),"
                    "last_error_code='IMAP_INTERRUPTED',next_poll_at=UTC_TIMESTAMP(6)+INTERVAL 30 SECOND"))
                raise
            interval = self.config.poll_interval_seconds if not stop.is_set() else 0
            self.store._run(lambda cur: self.lease.update(cur,
                f"sync_status='IDLE',{CLEAR},last_success_at=UTC_TIMESTAMP(6),last_sync_finished_at=UTC_TIMESTAMP(6),"
                "last_error_code=NULL,next_poll_at=IF(%s,TIMESTAMPADD(SECOND,%s,UTC_TIMESTAMP(6)),next_poll_at)",
                (poll, interval)))
            return {"through": cursor, "downloaded": count, "failed": failed}


def serve(runner, once, initialize, stop):
    runners = list(runner) if isinstance(runner, (list, tuple)) else [runner]
    while not stop.is_set():
        failed = 0
        for item in runners:
            if stop.is_set():
                break
            try:
                result = item.run(initialize=initialize, force=once, stop=stop)
                if not result.get("idle"):
                    print(json.dumps({"folder": item.key[1], **result}, ensure_ascii=False), flush=True)
                failed += int(bool(result.get("failed")))
            except (SyncError, LostLease, pymysql.MySQLError, ImapCheckError, imaplib.IMAP4.abort, OSError) as exc:
                reason = str(exc) if isinstance(exc, (SyncError, ImapCheckError)) else type(exc).__name__
                print("INTAKE_PAUSED", item.key[1], reason, file=sys.stderr, flush=True)
                failed += 1
        if once:
            return int(bool(failed))
        stop.wait(30)
    return 0
