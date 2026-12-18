"""Deterministic attachment screening before resume parsing."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .features import FORMATS, PLATFORM_DOMAINS, FeatureInputError, ReviewRow


SCREEN_VERSION = "resume-intake-channel-screen/2"
DEFAULT_ALLOWED_CHANNELS = frozenset({"boss", "campus_jysd"})


class BatchInputError(ValueError):
    """A local batch contract error."""


@dataclass(frozen=True)
class ScreeningResult:
    attachment: ReviewRow
    decision: Literal["pass", "exclude"]
    reason: str

    def as_record(self, allowed_channels: frozenset[str]) -> dict[str, Any]:
        data = self.attachment.features
        return {
            "schema_version": SCREEN_VERSION,
            "attachment_id": data["attachment_id"],
            "source_channel": data["mail"]["source_channel"],
            "allowed_channels": sorted(allowed_channels),
            "decision": self.decision,
            "reason": self.reason,
        }


def mail_exclusion_reason(mail: dict[str, Any], allowed_channels: frozenset[str] = DEFAULT_ALLOWED_CHANNELS) -> str | None:
    channel = mail["source_channel"]
    if channel == "unknown":
        return "source_channel_unknown"
    if channel not in allowed_channels:
        return "channel_not_allowed"
    if mail["source_evidence"] != "sender_domain":
        return "sender_domain_unverified"
    if channel == "boss":
        template_matches = "boss_bracketed_application" in mail["template_hits"]
    elif channel == "campus_jysd":
        template_matches = "campus_jysd_application" in mail["template_hits"]
    else:
        template_matches = channel in mail["subject_platform_markers"] and "application_term" in mail["subject_hits"]
    if not template_matches:
        return "application_template_unverified"
    return None


def attachment_metadata_exclusion_reason(channel: str, format_name: str | None, filename_hits: list[str]) -> str | None:
    if channel == "campus_jysd" and "application_term" not in filename_hits:
        return "application_filename_unverified"
    if format_name not in FORMATS or (channel == "campus_jysd" and format_name != "pdf"):
        return "attachment_not_supported"
    return None


def _exclusion_reason(row: ReviewRow, allowed_channels: frozenset[str]) -> str | None:
    mail = row.features["mail"]
    attachment = row.features["attachment"]
    reason = mail_exclusion_reason(mail, allowed_channels) or attachment_metadata_exclusion_reason(
        mail["source_channel"], attachment["format"], attachment.get("filename_hits", []),
    )
    if reason:
        return reason
    size = attachment["size_bytes"]
    if type(size) is not int or size < 1:
        return "attachment_not_supported"
    return None


def screen_attachments(
    rows: list[ReviewRow], *, allowed_channels: frozenset[str] = DEFAULT_ALLOWED_CHANNELS,
) -> list[ScreeningResult]:
    if not allowed_channels or allowed_channels.difference(PLATFORM_DOMAINS):
        raise FeatureInputError("SCREEN_INVALID_CHANNEL_ALLOWLIST")
    results = []
    for row in rows:
        reason = _exclusion_reason(row, allowed_channels)
        if reason is None:
            results.append(ScreeningResult(row, "pass", "channel_template_attachment_match"))
        else:
            results.append(ScreeningResult(row, "exclude", reason))
    return results


def approved_rows(rows: list[ReviewRow], manifest: Path, *, expected_count: int) -> list[ReviewRow]:
    try:
        observed: dict[str, Any] = {}
        for line in manifest.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            key = entry["attachment_id"]
            if not isinstance(key, str) or key in observed:
                raise ValueError
            observed[key] = entry
    except (ValueError, KeyError, TypeError):
        raise BatchInputError("PARSER_SCREEN_MANIFEST_INVALID") from None
    # P1.5-04A's original reviewed 26-file manifest used the BOSS-only policy.
    legacy_boss = bool(observed) and all(
        entry.get("schema_version") == "resume-intake-channel-screen/1"
        and entry.get("allowed_channels") == ["boss"]
        for entry in observed.values()
    )
    allowed_channels = frozenset({"boss"}) if legacy_boss else DEFAULT_ALLOWED_CHANNELS
    screened = screen_attachments(rows, allowed_channels=allowed_channels)
    expected = {}
    for result in screened:
        record = result.as_record(allowed_channels)
        if legacy_boss:
            record["schema_version"] = "resume-intake-channel-screen/1"
        expected[record["attachment_id"]] = record
    if observed != expected:
        raise BatchInputError("PARSER_SCREEN_MANIFEST_MISMATCH")
    allowed = [result.attachment for result in screened if result.decision == "pass"]
    if len(allowed) != expected_count:
        raise BatchInputError("PARSER_APPROVED_COUNT_MISMATCH")
    return allowed
