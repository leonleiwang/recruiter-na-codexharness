"""Extract supported attachment bytes and outcomes from a bounded MIME message."""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from pathlib import PurePosixPath
from typing import Iterator, Literal

import olefile

from .config import DEFAULT_MAX_ATTACHMENT_BYTES, DEFAULT_MAX_MESSAGE_BYTES


AttachmentStatus = Literal["accepted", "unsupported", "invalid", "too_large"]
FORMATS = {"pdf", "doc", "docx"}
DOCX_PARTS = {"[Content_Types].xml", "_rels/.rels", "word/document.xml"}
TRANSFER_ENCODINGS = {"7bit", "8bit", "binary", "base64", "quoted-printable"}
PDF_HEADER = re.compile(rb"%PDF-[12]\.[0-9](?:\r|\n)")


class MailParseError(ValueError):
    """A safe message-level failure code."""


@dataclass(frozen=True)
class Attachment:
    part_number: str
    original_filename: str | None = field(repr=False)
    content_type: str
    format: str | None
    status: AttachmentStatus
    reason: str
    size_bytes: int | None = None
    payload: bytes | None = field(default=None, repr=False)


@dataclass(frozen=True)
class ParsedMessage:
    message_id: str | None = field(repr=False)
    subject: str | None = field(repr=False)
    sender: str | None = field(repr=False)
    attachments: Iterator[Attachment] = field(repr=False)
    screen_reason: str | None = None


def _attachment_parts(
    message: EmailMessage, prefix: tuple[int, ...] = (),
) -> Iterator[tuple[str, EmailMessage, str | None]]:
    filename = message.get_filename()
    is_attached = message.get_content_disposition() == "attachment" or filename is not None
    if message.get_content_type() in {"message/rfc822", "message/global"} or is_attached:
        yield ".".join(map(str, prefix or (1,))), message, filename
    elif message.get_content_maintype() == "multipart":
        for index, part in enumerate(message.iter_parts(), 1):
            yield from _attachment_parts(part, (*prefix, index))


def _is_supported_structure(format_name: str, payload: bytes) -> bool:
    if format_name == "pdf":
        return PDF_HEADER.match(payload) is not None
    if format_name == "doc":
        if not payload.startswith(olefile.MAGIC):
            return False
        try:
            with olefile.OleFileIO(io.BytesIO(payload), raise_defects=olefile.DEFECT_INCORRECT) as container:
                return (
                    container.get_type("WordDocument") == olefile.STGTY_STREAM
                    and container.get_size("WordDocument") > 0
                )
        except (OSError, RecursionError):
            return False

    if not payload.startswith(b"PK\x03\x04"):
        return False
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            parts = [entry for entry in archive.infolist() if entry.filename in DOCX_PARTS]
            return (
                len(parts) == len(DOCX_PARTS)
                and {entry.filename for entry in parts} == DOCX_PARTS
                and all(entry.file_size > 0 and not entry.flag_bits & 1 for entry in parts)
            )
    except zipfile.BadZipFile:
        return False


def _parse_part(part_number: str, message: EmailMessage, filename: str | None, limit: int) -> Attachment:
    content_type = message.get_content_type()
    if message.get_content_maintype() in {"message", "multipart"}:
        return Attachment(part_number, filename, content_type, None, "unsupported", "embedded_message_or_container")
    # Interpret both path separators for suffix detection. The decoded name is never a storage path.
    format_name = PurePosixPath(filename.replace("\\", "/")).suffix.lower()[1:] if filename else ""
    encoding = (message.get("Content-Transfer-Encoding") or "7bit").strip().lower()
    payload = message.get_payload(decode=True) if encoding in TRANSFER_ENCODINGS else None
    if message.defects:
        payload = None
    size = len(payload) if payload is not None else None
    if not filename:
        return Attachment(part_number, filename, content_type, None, "invalid", "missing_filename", size)
    if format_name not in FORMATS:
        return Attachment(part_number, filename, content_type, None, "unsupported", "unsupported_extension", size)
    if payload is None:
        return Attachment(part_number, filename, content_type, format_name, "invalid", "invalid_transfer_encoding")
    if len(payload) > limit:
        return Attachment(part_number, filename, content_type, format_name, "too_large", "attachment_too_large", size)
    if not _is_supported_structure(format_name, payload):
        return Attachment(part_number, filename, content_type, format_name, "invalid", "invalid_file_structure", size)
    return Attachment(part_number, filename, content_type, format_name, "accepted", "ok", size, payload)


def _parse_parts(message: EmailMessage, max_bytes: int) -> Iterator[Attachment]:
    try:
        for part_number, part, filename in _attachment_parts(message):
            yield _parse_part(part_number, part, filename, max_bytes)
    except RecursionError:
        raise MailParseError("INVALID_MIME_NESTING") from None


def parse_message(
    raw: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
) -> ParsedMessage:
    if max_bytes < 1 or max_message_bytes < 1:
        raise ValueError("INVALID_ATTACHMENT_LIMIT")
    if len(raw) > max_message_bytes:
        raise MailParseError("MESSAGE_TOO_LARGE")
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        message_id, subject, sender = (message.get(name) for name in ("Message-ID", "Subject", "From"))
    except RecursionError:
        raise MailParseError("INVALID_MIME_NESTING") from None
    return ParsedMessage(message_id, subject, sender, _parse_parts(message, max_bytes))


def parse_attachments(
    raw: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_ATTACHMENT_BYTES,
    max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
) -> Iterator[Attachment]:
    yield from parse_message(raw, max_bytes=max_bytes, max_message_bytes=max_message_bytes).attachments
