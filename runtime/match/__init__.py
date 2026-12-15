"""Vendored Match Policy Evidence core for Recruiter-Na v0.3."""

from __future__ import annotations

from match.policy_evidence import (
    LocalJsonPolicyStore,
    PolicyEvidenceError,
    PolicyStore,
    RunConfig,
    build_batch_report,
    build_review_report,
    build_review_template as build_policy_review_template,
    freeze_policy,
    load_policy_snapshot,
    prepare_policy_draft,
    prepare_source_bundle,
    redact_file,
    redact_text,
    review_document,
    review_documents,
)

__all__ = [
    "LocalJsonPolicyStore",
    "PolicyEvidenceError",
    "PolicyStore",
    "RunConfig",
    "build_batch_report",
    "build_policy_review_template",
    "build_review_report",
    "freeze_policy",
    "load_policy_snapshot",
    "prepare_policy_draft",
    "prepare_source_bundle",
    "redact_file",
    "redact_text",
    "review_document",
    "review_documents",
]
