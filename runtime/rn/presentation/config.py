"""Validate the operator's presentation settings before processing a turn."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

import yaml

DEFAULT_PATH = Path(__file__).with_name("default.yaml")
CANDIDATE_SECTIONS = {"qualification", "verification", "tags", "reasons", "interview"}


def _keys(value: Any, expected: set[str], location: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() != expected:
        raise ValueError(f"Invalid presentation configuration keys for {location}")
    return value


def _label(value: Any, location: str, max_chars: int = 180) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > max_chars or "\n" in value or "\r" in value:
        raise ValueError(f"Invalid presentation text for {location}")


def _budget(value: Any, location: str, minimum: int, maximum: int) -> None:
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(f"Invalid presentation budget for {location}")


def load_config(path: str | Path = DEFAULT_PATH) -> dict[str, Any]:
    config = _keys(
        yaml.safe_load(Path(path).read_text(encoding="utf-8")),
        {"version", "candidate_recommendation", "requirement_collection", "jd_confirmation", "recruitment_progress"},
        "root",
    )
    if not isinstance(config["version"], str) or not re.fullmatch(r"[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}", config["version"]):
        raise ValueError("Invalid presentation version")
    candidate = _keys(
        config["candidate_recommendation"], {"sections", "max_reasons", "max_interview_items", "labels"}, "candidate_recommendation",
    )
    sections = candidate["sections"]
    if (not isinstance(sections, list) or len(sections) != len(CANDIDATE_SECTIONS)
            or not all(isinstance(section, str) for section in sections) or set(sections) != CANDIDATE_SECTIONS):
        raise ValueError("Candidate sections must contain every supported section exactly once")
    _budget(candidate["max_reasons"], "max_reasons", 1, 6)
    _budget(candidate["max_interview_items"], "max_interview_items", 1, 8)
    labels = _keys(
        candidate["labels"], {"qualifications", "verification", "tags", "reasons", "interview", "resume_download"}, "candidate labels",
    )
    for key, label in labels.items():
        _label(label, key, 24)
        if re.search(r"[\\`*_\[\]<>|~]", label):
            raise ValueError(f"Invalid Markdown syntax in presentation label {key}")
    intake = _keys(config["requirement_collection"], {"missing_heading", "next_step"}, "requirement_collection")
    jd = _keys(config["jd_confirmation"], {"heading", "max_responsibilities", "tags_per_line", "next_step"}, "jd_confirmation")
    progress = _keys(config["recruitment_progress"], {"heading", "next_step"}, "recruitment_progress")
    _budget(jd["max_responsibilities"], "max_responsibilities", 1, 8)
    _budget(jd["tags_per_line"], "tags_per_line", 1, 8)
    for key, value in (*intake.items(), *progress.items(), ("heading", jd["heading"]), ("next_step", jd["next_step"])):
        _label(value, key)
    return config


CONFIG = load_config(os.environ.get("RECRUITER_PRESENTATION_CONFIG") or DEFAULT_PATH)
