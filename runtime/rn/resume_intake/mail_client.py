"""Read-only IMAP connection and permission check."""

from __future__ import annotations

import base64
import imaplib
import re
import ssl
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Iterator

from .config import MailboxConfig


IMAP_TIMEOUT_SECONDS = 30
MAX_UID = 2**32 - 1
IMAP_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
INTERNALDATE = re.compile(
    rb'\bINTERNALDATE "([ 0-9][0-9])-([A-Za-z]{3})-([0-9]{4}) '
    rb'([0-9]{2}):([0-9]{2}):([0-9]{2}) ([+-])([0-9]{2})([0-9]{2})"',
    re.IGNORECASE,
)
FETCH_UID = re.compile(rb"\bUID ([0-9]+)\b", re.IGNORECASE)
FETCH_SEQUENCE = re.compile(rb"^([0-9]{1,10}) \(")
FETCH_SIZE = re.compile(rb"\bRFC822\.SIZE ([0-9]{1,10})\b", re.IGNORECASE)
FETCH_BODY = re.compile(rb"\bBODY\[\]<0> \{[0-9]+\}$", re.IGNORECASE)
FETCH_FLAGS = re.compile(rb"\bFLAGS \(([^()]*)\)", re.IGNORECASE)
EXCLUDED_FOLDER_FLAGS = frozenset({r"\noselect", r"\sent", r"\drafts", r"\trash", r"\junk"})
EXCLUDED_FOLDER_NAMES = frozenset({
    "已发送", "草稿箱", "已删除", "垃圾邮件",
    "sent", "drafts", "trash", "junk", "spam",
    "sent messages", "deleted messages", "sent items", "deleted items",
})
_LIST_RESPONSE = re.compile(rb'^\(([^)]*)\)\s+(?:"(?:\\.|[^"\\])*"|NIL|\S+)\s+(?:"((?:\\.|[^"\\])*)"|(\S+))$')


class ImapCheckError(RuntimeError):
    """A safe status code for an IMAP failure."""


class ImapTransportError(ImapCheckError):
    """A connection failure that permits a bounded reconnect."""


class MessageTooLarge(ImapCheckError):
    """The message exceeds the configured limit before body download."""


class BoundedImapSSL(imaplib.IMAP4_SSL):
    literal_budget = 0

    def read(self, size: int) -> bytes:
        if size > self.literal_budget:
            raise self.abort("IMAP_LITERAL_LIMIT_EXCEEDED")
        self.literal_budget -= size
        return super().read(size)


@dataclass(frozen=True)
class FolderSnapshot:
    uidvalidity: int
    uidnext: int | None
    message_count: int | None = None


def _quoted(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def decode_mailbox_name(raw: str) -> str:
    """Decode IMAP modified UTF-7 mailbox names back to Unicode."""
    def _decode(match: re.Match[str]) -> str:
        body = match.group(1)
        if not body:
            return "&"
        b64 = body.replace(",", "/")
        b64 += "=" * (-len(b64) % 4)
        try:
            return base64.b64decode(b64).decode("utf-16-be")
        except (ValueError, UnicodeDecodeError):
            raise ImapCheckError("IMAP_INVALID_FOLDER_NAME") from None

    return re.sub(r"&([^-]*)-", _decode, raw)


def _mailbox_argument(folder: str) -> str:
    def encode(match: re.Match[str]) -> str:
        text = match[0]
        if text == "&":
            return "&-"
        encoded = base64.b64encode(text.encode("utf-16-be")).decode("ascii")
        return "&" + encoded.rstrip("=").replace("/", ",") + "-"

    return _quoted(re.sub(r"&|[^\x20-\x7e]+", encode, folder))


def _uid_value(raw: bytes, error_code: str) -> int:
    if not isinstance(raw, bytes) or len(raw) > 10 or not raw.isdigit():
        raise ImapCheckError(error_code)
    value = int(raw)
    if not 1 <= value <= MAX_UID:
        raise ImapCheckError(error_code)
    return value


def _received_at(response: bytes, expected_uid: int) -> datetime:
    uid = FETCH_UID.search(response)
    stamp = INTERNALDATE.search(response)
    error = "IMAP_INVALID_FETCH_METADATA"
    if uid is None or _uid_value(uid[1], error) != expected_uid or stamp is None:
        raise ImapCheckError(error)
    day, month, year, hour, minute, second, sign, zone_hour, zone_minute = stamp.groups()
    try:
        if int(zone_minute) >= 60:
            raise ValueError
        offset = timedelta(hours=int(zone_hour), minutes=int(zone_minute))
        zone = timezone(-offset if sign == b"-" else offset)
        month_index = IMAP_MONTHS.index(month.decode("ascii").capitalize()) + 1
        return datetime(
            int(year), month_index, int(day), int(hour), int(minute), int(second), tzinfo=zone,
        ).astimezone(timezone.utc)
    except (ValueError, OverflowError):
        raise ImapCheckError(error) from None


class ImapClient:
    def __init__(self, session: BoundedImapSSL, folder: str):
        self._session = session
        self._folder = folder
        self._uidvalidity = None

    def list_folders(self) -> list[str]:
        """List receiving/archive folders, excluding Sent/Drafts/Trash/Spam."""
        try:
            status, data = self._session.list()
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise ImapCheckError("IMAP_LIST_FAILED") from None
        if status != "OK":
            raise ImapCheckError("IMAP_LIST_FAILED")
        found: list[str] = []
        seen: set[str] = set()
        for line in data or ():
            if not isinstance(line, bytes):
                continue
            match = _LIST_RESPONSE.match(line.strip())
            if match is None:
                continue
            flags = {flag.decode("ascii", errors="ignore").lower() for flag in match.group(1).split()}
            if flags & EXCLUDED_FOLDER_FLAGS:
                continue
            raw_name = match.group(2) if match.group(2) is not None else match.group(3)
            unescaped = raw_name.replace(b'\\"', b'"').replace(b"\\\\", b"\\").decode("ascii", errors="ignore")
            decoded = decode_mailbox_name(unescaped).strip()
            if not decoded:
                continue
            key = "inbox" if decoded.upper() == "INBOX" else decoded.casefold()
            if key in EXCLUDED_FOLDER_NAMES or key in seen:
                continue
            seen.add(key)
            found.append("INBOX" if key == "inbox" else decoded)
        return sorted(found, key=lambda name: (0 if name == "INBOX" else 1, name))

    def select_folder(self) -> FolderSnapshot:
        try:
            status, exists = self._session.select(_mailbox_argument(self._folder), readonly=True)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise ImapCheckError("IMAP_FOLDER_UNAVAILABLE") from None
        if status != "OK":
            raise ImapCheckError("IMAP_FOLDER_UNAVAILABLE")
        _, read_write = self._session.response("READ-WRITE")
        if any(value is not None for value in read_write):
            raise ImapCheckError("IMAP_FOLDER_NOT_READ_ONLY")
        uidvalidity = self._response_uid("UIDVALIDITY")
        _, next_values = self._session.response("UIDNEXT")
        uidnext = None if next_values == [None] else _uid_value(
            next_values[-1] if next_values else b"", "IMAP_INVALID_UIDNEXT",
        )
        message_count = None
        if uidnext is None:
            raw_count = exists[-1] if exists else None
            if not isinstance(raw_count, bytes) or len(raw_count) > 10 or not raw_count.isdigit():
                raise ImapCheckError("IMAP_INVALID_EXISTS")
            message_count = int(raw_count)
            if message_count > MAX_UID:
                raise ImapCheckError("IMAP_INVALID_EXISTS")
        snapshot = FolderSnapshot(uidvalidity, uidnext, message_count)
        self._uidvalidity = snapshot.uidvalidity
        return snapshot

    def _response_uid(self, name: str) -> int:
        _, values = self._session.response(name)
        if not values:
            raise ImapCheckError(f"IMAP_INVALID_{name}")
        return _uid_value(values[-1], f"IMAP_INVALID_{name}")

    def search_uids(self, start: int, end: int, *, since: date | None = None) -> list[int]:
        if not 1 <= start <= end <= MAX_UID:
            raise ValueError("INVALID_UID_RANGE")
        criteria = ["UID", f"{start}:{end}"]
        if since is not None:
            criteria.extend(("SINCE", f"{since.day}-{IMAP_MONTHS[since.month - 1]}-{since.year:04d}"))
        try:
            status, data = self._session.uid("SEARCH", None, *criteria)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise ImapCheckError("IMAP_SEARCH_FAILED") from None
        if status != "OK":
            raise ImapCheckError("IMAP_SEARCH_FAILED")
        if len(data) != 1 or not isinstance(data[0], bytes):
            raise ImapCheckError("IMAP_INVALID_SEARCH_RESPONSE")
        uids = [_uid_value(raw, "IMAP_INVALID_SEARCH_RESPONSE") for raw in data[0].split()]
        if any(not start <= uid <= end for uid in uids):
            raise ImapCheckError("IMAP_INVALID_SEARCH_RESPONSE")
        return sorted(set(uids))

    def highest_visible_uid(self, snapshot: FolderSnapshot) -> int:
        """Read only the UID of the last message in the EXAMINE snapshot."""
        self._require_epoch(snapshot.uidvalidity)
        count = snapshot.message_count
        if count is None:
            raise ImapCheckError("IMAP_INVALID_EXISTS")
        if count == 0:
            return 0

        try:
            status, data = self._session.fetch(str(count), "(UID)")
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise ImapCheckError("IMAP_HIGHEST_UID_FETCH_FAILED") from None
        if status != "OK":
            raise ImapCheckError("IMAP_HIGHEST_UID_FETCH_FAILED")
        self._require_epoch(snapshot.uidvalidity)
        error = "IMAP_INVALID_HIGHEST_UID_RESPONSE"
        matches = []
        for line in data:
            if not isinstance(line, bytes):
                continue
            sequence = FETCH_SEQUENCE.match(line)
            uid = FETCH_UID.search(line)
            if sequence and int(sequence[1]) == count and uid:
                matches.append(_uid_value(uid[1], error))
        if len(matches) != 1:
            raise ImapCheckError(error)
        return matches[0]

    def fetch_received_at(self, uid: int) -> datetime | None:
        try:
            status, data = self._session.uid("FETCH", str(uid), "(UID INTERNALDATE)")
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise ImapCheckError("IMAP_FETCH_METADATA_FAILED") from None
        if status != "OK":
            raise ImapCheckError("IMAP_FETCH_METADATA_FAILED")
        if data == [None]:
            return None
        if len(data) != 1 or not isinstance(data[0], bytes):
            raise ImapCheckError("IMAP_INVALID_FETCH_METADATA")
        return _received_at(data[0], uid)

    def fetch_headers_batch(self, uidvalidity: int, uids: list[int]) -> dict[int, bytes]:
        """Batch-fetch FROM/SUBJECT headers without touching \\Seen flags."""
        headers: dict[int, bytes] = {}
        for offset in range(0, len(uids), 50):
            batch = uids[offset:offset + 50]
            self._require_epoch(uidvalidity)
            self._session.literal_budget = len(batch) * 16384
            try:
                status, data = self._session.uid(
                    "FETCH", ",".join(map(str, batch)), "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])",
                )
            except (OSError, imaplib.IMAP4.abort):
                raise ImapTransportError("IMAP_CONNECTION_LOST") from None
            except imaplib.IMAP4.error:
                raise ImapCheckError("IMAP_FETCH_HEADER_FAILED") from None
            finally:
                self._session.literal_budget = 0
            self._require_epoch(uidvalidity)
            if status != "OK":
                raise ImapCheckError("IMAP_FETCH_HEADER_FAILED")
            for item in data or ():
                if not isinstance(item, tuple) or len(item) < 2:
                    continue
                meta, payload = item[0], item[1]
                match = FETCH_UID.search(meta) if isinstance(meta, bytes) else None
                if match is None or not isinstance(payload, bytes):
                    continue
                uid = _uid_value(match[1], "IMAP_INVALID_FETCH_HEADER")
                if uid in batch:
                    headers[uid] = payload
        return headers

    def fetch_received_dates(self, uidvalidity: int, uids: list[int]) -> dict[int, datetime]:
        """Audit existing UID mappings using only batched INTERNALDATE metadata."""
        received: dict[int, datetime] = {}
        for offset in range(0, len(uids), 100):
            batch = uids[offset:offset + 100]
            self._require_epoch(uidvalidity)
            try:
                status, data = self._session.uid("FETCH", ",".join(map(str, batch)), "(UID INTERNALDATE)")
            except (OSError, imaplib.IMAP4.abort):
                raise ImapTransportError("IMAP_CONNECTION_LOST") from None
            except imaplib.IMAP4.error:
                raise ImapCheckError("IMAP_FETCH_METADATA_FAILED") from None
            self._require_epoch(uidvalidity)
            if status != "OK":
                raise ImapCheckError("IMAP_FETCH_METADATA_FAILED")
            for line in data:
                if line is None:
                    continue
                match = FETCH_UID.search(line) if isinstance(line, bytes) else None
                if match is None:
                    raise ImapCheckError("IMAP_INVALID_FETCH_METADATA")
                uid = _uid_value(match[1], "IMAP_INVALID_FETCH_METADATA")
                if uid not in batch or uid in received:
                    raise ImapCheckError("IMAP_INVALID_FETCH_METADATA")
                received[uid] = _received_at(line, uid)
            for uid in batch:
                if uid not in received and self.search_uids(uid, uid):
                    raise ImapCheckError("IMAP_MISSING_FETCH_METADATA")
        return received

    def _require_epoch(self, uidvalidity: int) -> None:
        _, updates = self._session.response("UIDVALIDITY")
        if updates != [None]:
            try:
                announced = _uid_value(updates[-1] if updates else b"", "IMAP_INVALID_UIDVALIDITY")
            except ImapCheckError:
                raise ImapTransportError("IMAP_INVALID_UIDVALIDITY") from None
            if announced != self._uidvalidity:
                raise ImapTransportError("IMAP_UIDVALIDITY_CHANGED")
        if self._uidvalidity != uidvalidity:
            raise ImapTransportError("IMAP_UIDVALIDITY_CHANGED")

    def uid_exists(self, uidvalidity: int, uid: int) -> bool:
        self._require_epoch(uidvalidity)
        try:
            exists = bool(self.search_uids(uid, uid))
        except (OSError, imaplib.IMAP4.abort):
            raise ImapTransportError("IMAP_CONNECTION_LOST") from None
        self._require_epoch(uidvalidity)
        return exists

    def _fetch(self, uid: int, items: str) -> list:
        try:
            status, data = self._session.uid("FETCH", str(uid), items)
        except (OSError, imaplib.IMAP4.abort):
            raise ImapTransportError("IMAP_CONNECTION_LOST") from None
        except imaplib.IMAP4.error:
            raise ImapCheckError("IMAP_FETCH_MESSAGE_FAILED") from None
        if status != "OK":
            raise ImapCheckError("IMAP_FETCH_MESSAGE_FAILED")
        return data

    def fetch_seen(self, uidvalidity: int, uid: int) -> bool | None:
        self._require_epoch(uidvalidity)
        data = self._fetch(uid, "(UID FLAGS)")
        self._require_epoch(uidvalidity)
        if data == [None]:
            return None
        matches = []
        for line in data:
            if not isinstance(line, bytes):
                continue
            returned_uid = FETCH_UID.search(line)
            flags = FETCH_FLAGS.search(line)
            if returned_uid is not None and flags and _uid_value(returned_uid[1], "IMAP_INVALID_MESSAGE_FLAGS") == uid:
                matches.append(flags[1])
        if len(matches) != 1:
            raise ImapCheckError("IMAP_INVALID_MESSAGE_FLAGS")
        return b"\\SEEN" in matches[0].upper().split()

    def fetch_section(self, uidvalidity: int, uid: int, section: str, *, max_bytes: int) -> bytes | None:
        """Fetch only the requested MIME section without setting Seen."""
        if not re.fullmatch(r"HEADER|[1-9][0-9]*(?:\.[1-9][0-9]*)*(?:\.MIME)?", section):
            raise ValueError("IMAP_INVALID_SECTION")
        self._require_epoch(uidvalidity)
        self._session.literal_budget = max_bytes
        try:
            data = self._fetch(uid, f"(UID BODY.PEEK[{section}])")
        finally:
            self._session.literal_budget = 0
        self._require_epoch(uidvalidity)
        if data == [None]:
            return None
        error = "IMAP_INVALID_MESSAGE_SECTION"
        if len(data) != 2 or not isinstance(data[0], tuple) or not isinstance(data[1], bytes):
            raise ImapCheckError(error)
        head, body = data[0]
        if not isinstance(head, bytes) or not isinstance(body, bytes) or len(body) > max_bytes:
            raise ImapCheckError(error)
        marker = rb"\bBODY\[" + re.escape(section.encode("ascii")) + rb"\] \{([0-9]+)\}$"
        literal = re.search(marker, head, re.I)
        returned_uid = FETCH_UID.search(head + b" " + data[1])
        if not literal or int(literal[1]) != len(body) or returned_uid is None or _uid_value(returned_uid[1], error) != uid:
            raise ImapCheckError(error)
        return body

    def fetch_bodystructure(self, uidvalidity: int, uid: int) -> bytes | None:
        self._require_epoch(uidvalidity)
        data = self._fetch(uid, "(UID BODYSTRUCTURE)")
        self._require_epoch(uidvalidity)
        if data == [None]:
            return None
        error = "IMAP_INVALID_BODYSTRUCTURE"
        if len(data) != 1 or not isinstance(data[0], bytes):
            raise ImapCheckError(error)
        returned_uid = FETCH_UID.search(data[0])
        marker = re.search(rb"\bBODYSTRUCTURE\s+(\(.*)", data[0], re.I)
        if returned_uid is None or _uid_value(returned_uid[1], error) != uid or not marker:
            raise ImapCheckError(error)
        return marker[1]

    def fetch_size(self, uidvalidity: int, uid: int) -> int | None:
        self._require_epoch(uidvalidity)
        metadata = self._fetch(uid, "(UID RFC822.SIZE)")
        self._require_epoch(uidvalidity)
        if metadata == [None]:
            return None
        error = "IMAP_INVALID_MESSAGE_SIZE"
        sizes = [line for line in metadata if isinstance(line, bytes) and FETCH_SIZE.search(line)]
        if len(sizes) != 1:
            raise ImapCheckError(error)
        size = FETCH_SIZE.search(sizes[0])
        returned_uid = FETCH_UID.search(sizes[0])
        if returned_uid is None or _uid_value(returned_uid[1], error) != uid:
            raise ImapCheckError(error)
        assert size is not None
        length = int(size[1])
        if length == 0:
            raise ImapCheckError(error)
        return length

    def fetch_raw(self, uidvalidity: int, uid: int, *, max_bytes: int) -> bytes | None:
        length = self.fetch_size(uidvalidity, uid)
        if length is None:
            return None
        if length > max_bytes:
            raise MessageTooLarge("MESSAGE_TOO_LARGE")

        self._session.literal_budget = length
        try:
            data = self._fetch(uid, f"(UID BODY.PEEK[]<0.{length}>)")
        finally:
            self._session.literal_budget = 0
        self._require_epoch(uidvalidity)
        if data == [None]:
            return None
        error = "IMAP_INVALID_MESSAGE_BODY"
        literals = [index for index, entry in enumerate(data) if isinstance(entry, tuple)]
        if len(literals) != 1:
            raise ImapCheckError(error)
        index = literals[0]
        head, body = data[index]
        trailer = data[index + 1] if index + 1 < len(data) else None
        if (not isinstance(head, bytes) or not FETCH_BODY.search(head)
                or not isinstance(body, bytes) or len(body) != length
                or not isinstance(trailer, bytes) or not trailer.endswith(b")")):
            raise ImapCheckError(error)
        returned_uid = FETCH_UID.search(head + b" " + trailer)
        if returned_uid is None or _uid_value(returned_uid[1], error) != uid:
            raise ImapCheckError(error)
        return body


@contextmanager
def connect(mailbox: MailboxConfig) -> Iterator[ImapClient]:
    try:
        session = BoundedImapSSL(
            mailbox.host, mailbox.port,
            ssl_context=ssl.create_default_context(),
            timeout=IMAP_TIMEOUT_SECONDS,
        )
    except ssl.SSLCertVerificationError:
        raise ImapCheckError("IMAP_CERTIFICATE_INVALID") from None
    except ssl.SSLError:
        raise ImapCheckError("IMAP_TLS_FAILED") from None
    except (OSError, imaplib.IMAP4.abort):
        raise ImapTransportError("IMAP_CONNECTION_FAILED") from None
    except imaplib.IMAP4.error:
        raise ImapCheckError("IMAP_CONNECTION_FAILED") from None

    broken = False
    try:
        try:
            status, _ = session.login(_quoted(mailbox.username), mailbox.password)
        except imaplib.IMAP4.abort:
            raise
        except imaplib.IMAP4.error:
            raise ImapCheckError("IMAP_AUTH_FAILED") from None
        if status != "OK":
            raise ImapCheckError("IMAP_AUTH_FAILED")
        yield ImapClient(session, mailbox.folder)
    except ImapTransportError:
        broken = True
        raise
    except (OSError, imaplib.IMAP4.abort):
        broken = True
        raise ImapTransportError("IMAP_CONNECTION_LOST") from None
    finally:
        try:
            if broken:
                session.shutdown()
            else:
                session.logout()
        except (OSError, imaplib.IMAP4.error):
            try:
                session.shutdown()
            except OSError:
                pass


def discover_folders(mailbox: MailboxConfig, *, client_factory=connect) -> tuple[str, ...]:
    if mailbox.folders == ("*",):
        with client_factory(mailbox) as client:
            folders = tuple(client.list_folders())
        if not folders:
            raise ImapCheckError("IMAP_NO_RECEIVING_FOLDERS")
        return folders
    return mailbox.folders or (mailbox.folder,)


def check_connection(mailbox: MailboxConfig) -> None:
    with connect(mailbox) as client:
        snapshot = client.select_folder()
        if snapshot.uidnext is None:
            probe_uid = max(1, client.highest_visible_uid(snapshot))
        else:
            probe_uid = max(1, snapshot.uidnext - 1)
        client.search_uids(probe_uid, probe_uid)
