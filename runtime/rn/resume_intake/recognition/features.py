"""Channel and filename feature rules used by intake screening and classification."""

from __future__ import annotations

import re
import unicodedata
from email.utils import parseaddr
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


def _normalize(value: str | None) -> str:
    return unicodedata.normalize("NFKC", value or "").strip()


def _hits(text: str) -> list[str]:
    return [name for name, pattern in RULE_PATTERNS.items() if pattern.search(text)]


def _matches_domain(domain: str, suffix: str) -> bool:
    return bool(domain) and (domain == suffix or domain.endswith("." + suffix))


def _mail_features(row: dict[str, Any], internal_domains: tuple[str, ...]) -> dict[str, Any]:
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
