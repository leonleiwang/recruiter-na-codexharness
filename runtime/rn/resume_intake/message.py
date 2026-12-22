"""Channel-independent MIME discovery and preservation. No parsing service calls."""
from email import policy
from email.parser import BytesHeaderParser, BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
import re

from .db.facts import canonical, utc
from .mail_client import ImapCheckError, MessageTooLarge
from .mail_parser import FORMATS, TRANSFER_ENCODINGS, MailParseError, _is_supported_structure
from .recognition.features import _mail_features
from .recognition.screening import mail_exclusion_reason
from .storage import store_attachment


DEFAULT_ALLOWED_CHANNELS = frozenset({"boss"})
MAX_HEADER_BYTES = 64 * 1024
_BODY_TOKEN = re.compile(rb'\s*(\(|\)|"(?:\\.|[^"\\])*"|[^()\s]+)')


def bodystructure_tree(raw: bytes) -> list:
    """Read the first IMAP BODYSTRUCTURE expression, keeping its multipart tree."""
    stack: list[list] = []
    for match in _BODY_TOKEN.finditer(raw):
        token = match[1]
        if token == b"(":
            if len(stack) >= 40:
                break
            stack.append([])
        elif token == b")":
            if not stack:
                break
            node = stack.pop()
            if not stack:
                if node:
                    return node
                break
            stack[-1].append(node)
        elif stack:
            stack[-1].append(token)
        else:
            break
    raise ImapCheckError("IMAP_INVALID_BODYSTRUCTURE")


def parse_headers(raw: bytes):
    return BytesHeaderParser(policy=policy.default).parsebytes(raw)


def attached(part):
    if part.get_content_disposition() == "attachment" or part.get_content_maintype() == "message":
        return True
    if part.get_content_maintype() == "image" and part.get("Content-ID"):
        return False
    return part.get_filename() is not None


def channel_excluded_from_headers(hdr_raw: bytes, allowed_channels=DEFAULT_ALLOWED_CHANNELS) -> bool:
    if not allowed_channels:
        return False
    hdr = parse_headers(hdr_raw)
    sender_obj = hdr.get("From")
    addresses = getattr(sender_obj, "addresses", ()) if sender_obj else ()
    sender = addresses[0].addr_spec if addresses else str(sender_obj or "")
    features = _mail_features({"sender": sender, "subject": str(hdr.get("Subject", ""))}, ())
    return bool(mail_exclusion_reason(features, frozenset(allowed_channels)))


def probe(client, epoch, uid, *, allowed_channels=DEFAULT_ALLOWED_CHANNELS):
    root_part = None
    if allowed_channels:
        hdr_raw = client.fetch_section(epoch, uid, "HEADER", max_bytes=MAX_HEADER_BYTES)
        if hdr_raw is None:
            return None
        if channel_excluded_from_headers(hdr_raw, allowed_channels):
            return "CHANNEL_EXCLUDED"
        root_part = parse_headers(hdr_raw)
    structure = client.fetch_bodystructure(epoch, uid)
    if structure is None:
        return None

    def walk(node, prefix):
        if not prefix and root_part is not None:
            part = root_part
        else:
            section = prefix+".MIME" if prefix else "HEADER"
            raw = client.fetch_section(epoch, uid, section, max_bytes=MAX_HEADER_BYTES)
            if raw is None:
                raise ImapCheckError("IMAP_MISSING_SECTION")
            part = parse_headers(raw)
        if attached(part):
            return True
        if part.get_content_maintype() == "multipart":
            if not node or not isinstance(node[0], list):
                raise ImapCheckError("IMAP_INVALID_BODYSTRUCTURE")
            for index, child in enumerate(node, 1):
                if not isinstance(child, list):
                    break
                if walk(child, f"{prefix}.{index}" if prefix else str(index)):
                    return True
        return False

    return walk(bodystructure_tree(structure), "")


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.lines = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "head"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("script", "style", "head"):
            self.hidden = max(0, self.hidden-1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.lines.append(data.strip())


def _parts(part, prefix=""):
    if attached(part):
        yield prefix or "1", part
    elif part.is_multipart():
        for index, child in enumerate(part.iter_parts(), 1):
            yield from _parts(child, f"{prefix}.{index}" if prefix else str(index))


def _file(part, number, config):
    name = part.get_filename()
    row = dict(mime_part_number=number, original_filename=name, mime_type=part.get_content_type(),
               process_status="REVIEW_REQUIRED", attachment_type="UNKNOWN")
    if part.get_content_maintype() in ("message", "multipart"):
        return dict(row, classification_reason="EMBEDDED_CONTAINER")
    if part.get("Content-Transfer-Encoding", "7bit").strip().lower() not in TRANSFER_ENCODINGS:
        return dict(row, classification_reason="UNSUPPORTED_ENCODING")
    data = part.get_payload(decode=True)
    if not data or part.defects:
        return dict(row, classification_reason="INVALID_PAYLOAD")
    row["file_size"] = len(data)
    if len(data) > config.max_attachment_bytes:
        return dict(row, classification_reason="ATTACHMENT_OVERSIZE")
    detected = next((fmt for fmt in sorted(FORMATS) if _is_supported_structure(fmt, data)), None)
    blob = store_attachment(config.storage_dir, data)
    row.update(file_sha256=blob.sha256, storage_key=blob.relative_path.as_posix(),
               storage_status="AVAILABLE", detected_file_type=detected)
    if detected and name and name.lower().endswith("."+detected):
        row.update(process_status="COLLECTED", attachment_type="UNCLASSIFIED")
    else:
        row["classification_reason"] = "UNSUPPORTED_OR_MISMATCH"
    return row


def archive(raw, config):
    if len(raw) > config.max_message_bytes:
        raise MessageTooLarge("MESSAGE_TOO_LARGE")
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        parts = list(_parts(message))
        if not parts:
            raise MailParseError("NO_ATTACHMENT")
        body = message.get_body(preferencelist=("plain", "html"))
        text = None
        status = "MISSING"
        if body:
            try:
                text = body.get_content()
                status = "PLAIN"
                if body.get_content_type() == "text/html":
                    parser = PlainText()
                    parser.feed(text)
                    parser.close()
                    text = "\n".join(parser.lines)
                    status = "HTML_TO_TEXT"
            except (LookupError, UnicodeError, ValueError):
                text, status = None, "DECODE_ERROR"
        try:
            stamp = utc(parsedate_to_datetime(str(message["Date"]))) if message["Date"] else None
        except (TypeError, ValueError, OverflowError):
            stamp = None
        sender = message.get("From")
        address = sender.addresses[0] if sender and getattr(sender, "addresses", ()) else None
        metadata = dict(message_id=str(message.get("Message-ID", "")) or None,
                        subject=str(message.get("Subject", "")) or None, mail_date=stamp,
                        sender=address.addr_spec if address else None, sender_name=address.display_name if address else None,
                        body_text=text, body_status=status, attachment_count=len(parts))
        eml = store_attachment(config.storage_dir, raw, group="eml")
        metadata.update(eml_storage_key=eml.relative_path.as_posix(), eml_sha256=eml.sha256,
                        eml_storage_status="AVAILABLE")
        features = _mail_features(metadata, ())
        metadata.update(source_channel=features["source_channel"], rule_version="boss-intake/1",
                        source_evidence=canonical({"features": features, "authentication": None}))
        files = [_file(part, number, config) for number, part in parts]
        for row in files:
            if row["process_status"] == "REVIEW_REQUIRED":
                row["classification_version"] = "boss-intake/1"
                row["classification_evidence"] = canonical({"preflight": row["classification_reason"]})
        return metadata, files
    except (RecursionError, UnicodeError, IndexError) as exc:
        raise MailParseError("INVALID_MIME") from exc
