"""Deterministic channel screening before resume parsing."""

from __future__ import annotations

from typing import Any


SCREEN_VERSION = "resume-intake-channel-screen/2"
DEFAULT_ALLOWED_CHANNELS = frozenset({"boss"})


def mail_exclusion_reason(
    mail: dict[str, Any],
    allowed_channels: frozenset[str] = DEFAULT_ALLOWED_CHANNELS,
) -> str | None:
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
