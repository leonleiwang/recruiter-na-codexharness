"""Select MIME attachments using the reviewed recognition rules before fetching bytes."""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Callable, Iterable
from email import policy
from email.parser import BytesHeaderParser, BytesParser
from pathlib import PurePosixPath

from .config import IntakeConfig
from .mail_client import ImapCheckError, ImapClient, MessageTooLarge
from .mail_parser import Attachment, ParsedMessage, _parse_part
from .recognition.features import FORMATS, _hits, _mail_features, _normalize
from .recognition.screening import attachment_metadata_exclusion_reason, mail_exclusion_reason


MAX_HEADER_BYTES = 64 * 1024
_TOKEN = re.compile(rb'\s*(\(|\)|"(?:\\.|[^"\\])*"|[^()\s]+)')


def bodystructure_tree(raw: bytes) -> list:
    """Read the first IMAP BODYSTRUCTURE expression, keeping its multipart tree."""
    stack: list[list] = []
    for match in _TOKEN.finditer(raw):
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


def mail_features_from_headers(raw: bytes) -> dict:
    headers = parse_headers(raw)
    return _mail_features({"sender": headers.get("From"), "subject": headers.get("Subject")}, ())


def screened_reused_message(
    message_id: str | None, subject: str | None, sender: str | None,
    attachments: Iterable[Attachment],
) -> ParsedMessage:
    """Re-evaluate cached immutable UID metadata and locally verified payloads."""
    features = _mail_features({"sender": sender, "subject": subject}, ())
    reason = mail_exclusion_reason(features)
    if reason:
        return ParsedMessage(message_id, subject, sender, iter(()), reason)
    selected = []
    for attachment in attachments:
        exclusion = attachment_metadata_exclusion_reason(
            features["source_channel"], attachment.format, _hits(_normalize(attachment.original_filename)),
        )
        if attachment.payload is not None and exclusion:
            attachment = replace(attachment, status="unsupported", reason=exclusion, payload=None)
        selected.append(attachment)
    return ParsedMessage(message_id, subject, sender, iter(selected))


def fetch_screened_message(
    client: ImapClient, config: IntakeConfig, epoch: int, uid: int, *,
    reuse_attachments: Callable[[int, int, str | None, str | None, str | None], Iterable[Attachment] | None] | None = None,
) -> ParsedMessage | None:
    raw_headers = client.fetch_section(epoch, uid, "HEADER", max_bytes=MAX_HEADER_BYTES)
    if raw_headers is None:
        return None
    headers = parse_headers(raw_headers)
    features = mail_features_from_headers(raw_headers)
    reason = mail_exclusion_reason(features)
    message_id, subject, sender = (headers.get(name) for name in ("Message-ID", "Subject", "From"))
    if reason:
        return ParsedMessage(message_id, subject, sender, iter(()), reason)
    if reuse_attachments is not None:
        existing = reuse_attachments(epoch, uid, message_id, subject, sender)
        if existing is not None:
            return screened_reused_message(message_id, subject, sender, existing)
    size = client.fetch_size(epoch, uid)
    if size is None:
        return None
    if size > config.max_message_bytes:
        raise MessageTooLarge("MESSAGE_TOO_LARGE")
    structure = client.fetch_bodystructure(epoch, uid)
    if structure is None:
        return None
    tree = bodystructure_tree(structure)

    def required_section(section: str, maximum: int) -> bytes:
        data = client.fetch_section(epoch, uid, section, max_bytes=maximum)
        if data is None:
            raise ImapCheckError("IMAP_MISSING_MESSAGE_SECTION")
        return data

    def parts(node: list, prefix: tuple[int, ...] = ()):
        number = ".".join(map(str, prefix or (1,)))
        mime_header = required_section(number + ".MIME", MAX_HEADER_BYTES) if prefix else raw_headers
        header = parse_headers(mime_header)
        filename = header.get_filename()
        content_type = header.get_content_type()
        attached = header.get_content_disposition() == "attachment" or filename is not None
        if content_type in {"message/rfc822", "message/global"} or (attached and header.get_content_maintype() == "multipart"):
            yield Attachment(number, filename, content_type, None, "unsupported", "embedded_message_or_container")
            return
        if attached:
            fmt = PurePosixPath(filename.replace("\\", "/")).suffix.lower()[1:] if filename else None
            if not filename:
                yield Attachment(number, None, content_type, None, "invalid", "missing_filename")
                return
            exclusion = attachment_metadata_exclusion_reason(features["source_channel"], fmt, _hits(_normalize(filename)))
            if exclusion:
                yield Attachment(number, filename, content_type, fmt if fmt in FORMATS else None, "unsupported", exclusion)
                return
            encoded = required_section(number, config.max_message_bytes)
            message = BytesParser(policy=policy.default).parsebytes(mime_header.rstrip(b"\r\n") + b"\r\n\r\n" + encoded)
            yield _parse_part(number, message, filename, config.max_attachment_bytes)
            return
        if header.get_content_maintype() == "multipart":
            # Multipart children precede the subtype and extension fields.
            children = []
            for child in node:
                if not isinstance(child, list):
                    break
                children.append(child)
            if not children:
                raise ImapCheckError("IMAP_INVALID_BODYSTRUCTURE")
            for index, child in enumerate(children, 1):
                yield from parts(child, (*prefix, index))

    return ParsedMessage(message_id, subject, sender, parts(tree))
