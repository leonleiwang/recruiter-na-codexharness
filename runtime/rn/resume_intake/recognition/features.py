"""Build local review rows and minimal inputs for a later recognition stage."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from email.utils import parseaddr
from pathlib import Path
from typing import Any


SCHEMA_VERSION = "resume-intake-features/2"
FORMATS = {"pdf", "doc", "docx"}
JYSD_SENDER_DOMAIN = "mail.server.jysd.cn"
PLATFORM_DOMAINS = {
    "boss": ("zhipin.com", "bosszhipin.com"),
    "51job": ("51job.com",),
    "zhaopin": ("zhaopin.com",),
    "liepin": ("liepin.com",),
    "campus_jobs": ("yingjiesheng.com",),
    "campus_jysd": (JYSD_SENDER_DOMAIN,),
    "moka": ("mokahr.com",),
}
PUBLIC_DOMAINS = {"qq.com", "foxmail.com", "163.com", "126.com", "gmail.com", "outlook.com", "hotmail.com"}
PLATFORM_MARKERS = {
    "boss": re.compile(r"boss\s*直聘", re.I),
    "51job": re.compile(r"前程无忧|\b51job\b", re.I),
    "zhaopin": re.compile(r"智联招聘"),
    "liepin": re.compile(r"猎聘"),
    "campus_jobs": re.compile(r"应届生求职网"),
    "moka": re.compile(r"\bmoka\b", re.I),
}
BOSS_BRACKETED = re.compile(r"[【\[(]\s*boss\s*直聘\s*[】\])]", re.I)
RULES = {
    "resume_term": r"简历|履历|(?<![a-z0-9])(?:cv|r[eé]sum[eé])(?![a-z0-9])",
    "application_term": r"应聘|求职|投递|候选人|申请职位|职位申请|人才推荐|job application",
    "campus_term": r"应届生|应届毕业|校园招聘|校招",
    "recruitment_term": r"招聘|面试|招募|招聘需求|录用|职位说明",
    "report_or_contract": r"报告|合同|协议|报价|发票|账单|报销|采购|月报|周报",
    "form_or_template": r"报名表|登记表|申请表|信息表|模板|问卷|面试评价",
    "certificate_or_id": r"证书|身份证|成绩单|学籍|学位证|毕业证|学历认证",
    "portfolio": r"作品集|portfolio",
    "announcement_or_meeting": r"通知|公告|会议|培训",
    "contact_pattern": r"(?<![0-9])1[3-9][0-9]{9}(?![0-9])|[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}",
}
RULE_PATTERNS = {name: re.compile(pattern, re.I) for name, pattern in RULES.items()}


class FeatureInputError(ValueError):
    """A controlled failure without identifiers from the delivery data."""


@dataclass(frozen=True)
class ReviewRow:
    uidvalidity: int
    uid: int
    part_number: str
    original_filename: str
    local_path: Path
    features: dict[str, Any]
    sha256: str | None = None


def _normalize(value: str | None) -> str:
    return unicodedata.normalize("NFKC", value or "").strip()


def _hits(text: str) -> list[str]:
    return [name for name, pattern in RULE_PATTERNS.items() if pattern.search(text)]


def _matches_domain(domain: str, suffix: str) -> bool:
    return bool(domain) and (domain == suffix or domain.endswith("." + suffix))


def _mail_features(row: sqlite3.Row, internal_domains: tuple[str, ...]) -> dict[str, Any]:
    subject = _normalize(row["subject"])
    sender_address = parseaddr(row["sender"] or "")[1]
    domain = sender_address.rpartition("@")[2].lower().rstrip(".")
    domain_platform = "campus_jysd" if domain == JYSD_SENDER_DOMAIN else next(
        (key for key, domains in PLATFORM_DOMAINS.items()
         if key != "campus_jysd" and any(_matches_domain(domain, suffix) for suffix in domains)),
        None,
    )
    markers = [key for key, pattern in PLATFORM_MARKERS.items() if pattern.search(subject)]
    if domain_platform:
        source = domain_platform
        evidence = "sender_domain"
        sender_type = "platform_domain"
    else:
        if any(_matches_domain(domain, suffix) for suffix in internal_domains):
            sender_type = "internal_domain"
        elif any(_matches_domain(domain, suffix) for suffix in PUBLIC_DOMAINS):
            sender_type = "public_mail_domain"
        else:
            sender_type = "other_domain" if domain else "missing"
        source = markers[0] if len(markers) == 1 else "unknown"
        evidence = "subject_marker" if source != "unknown" else "unknown"
    subject_hits = _hits(subject)
    templates = []
    if BOSS_BRACKETED.search(subject) and "application_term" in subject_hits:
        templates.append("boss_bracketed_application")
    if domain_platform == "campus_jysd" and "application_term" in subject_hits:
        templates.append("campus_jysd_application")
    return {
        "source_channel": source,
        "source_evidence": evidence,
        "sender_domain": domain,
        "sender_type": sender_type,
        "subject_status": "present" if subject else "missing",
        "subject_hits": subject_hits,
        "subject_platform_markers": markers,
        "template_hits": templates,
        "body_status": "missing",
        "body_features": None,
    }


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(262144), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _index_review_files(directory: Path) -> dict[tuple[str, str], list[Path]]:
    if not directory.is_dir():
        raise FeatureInputError("FEATURE_REVIEW_DIRECTORY_MISSING")
    root = directory.resolve()
    files: dict[tuple[str, str], list[Path]] = defaultdict(list)
    for path in sorted(root.rglob("*")):
        fmt = path.suffix.lower()[1:]
        if fmt in FORMATS and path.is_file() and path.resolve() == path:
            files[(_file_hash(path), fmt)].append(path)
    return files


def _source_rows(state_db: Path) -> list[sqlite3.Row]:
    uri = state_db.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        return db.execute("""
            SELECT a.mailbox_id, a.folder, a.uidvalidity, a.uid, a.part_number,
                   a.original_filename, a.format, a.size_bytes, a.status, a.sha256,
                   m.subject, m.sender
            FROM attachment a
            JOIN mail_message m USING (mailbox_id, folder, uidvalidity, uid)
            WHERE EXISTS (
                SELECT 1 FROM attachment stored
                WHERE (stored.mailbox_id, stored.folder, stored.uidvalidity, stored.uid)
                    = (a.mailbox_id, a.folder, a.uidvalidity, a.uid)
                AND stored.status = 'stored'
            )
            ORDER BY a.mailbox_id, a.folder, a.uidvalidity, a.uid, a.part_number
        """).fetchall()


def build_features(
    state_db: Path, review_directory: Path, *, internal_domains: tuple[str, ...] = (),
) -> list[ReviewRow]:
    """Read captured metadata and verify that every review link points to the saved content."""
    domains = tuple(domain.strip().lower().rstrip(".") for domain in internal_domains)
    files = _index_review_files(review_directory)
    groups: dict[tuple, list[sqlite3.Row]] = defaultdict(list)
    for item in _source_rows(state_db):
        key = tuple(item[column] for column in ("mailbox_id", "folder", "uidvalidity", "uid"))
        groups[key].append(item)

    results = []
    for mail_key, items in groups.items():
        mail = _mail_features(items[0], domains)
        name_hits = [_hits(_normalize(item["original_filename"])) for item in items]
        for index, item in enumerate(items):
            if item["status"] != "stored":
                continue
            filename = item["original_filename"]
            fmt = item["format"]
            candidates = files.get((item["sha256"], fmt), [])
            if not filename or not candidates:
                raise FeatureInputError("FEATURE_ATTACHMENT_LINK_UNVERIFIED")
            local_path = next((path for path in candidates if path.name == filename), candidates[0])
            if local_path.stat().st_size != item["size_bytes"]:
                raise FeatureInputError("FEATURE_ATTACHMENT_SIZE_MISMATCH")
            peers = items[:index] + items[index + 1:]
            peer_hits = sorted({hit for hits in name_hits[:index] + name_hits[index + 1:] for hit in hits})
            identity = json.dumps([*mail_key, item["part_number"]], ensure_ascii=False)
            features = {
                "schema_version": SCHEMA_VERSION,
                "attachment_id": hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24],
                "mail": mail,
                "attachment": {
                    "format": fmt,
                    "size_bytes": item["size_bytes"],
                    "filename_hits": name_hits[index],
                },
                "same_message": {
                    "other_attachments": len(peers),
                    "status_counts": dict(Counter(peer["status"] for peer in peers)),
                    "other_filename_hits": peer_hits,
                },
            }
            results.append(ReviewRow(
                item["uidvalidity"], item["uid"], item["part_number"], filename,
                local_path, features, item["sha256"],
            ))
    if not results:
        raise FeatureInputError("FEATURE_NO_STORED_ATTACHMENTS")
    return results
