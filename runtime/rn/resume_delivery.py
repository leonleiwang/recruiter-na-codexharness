"""Prepare an authorized selected candidate's original resume for delivery."""
from __future__ import annotations

import hashlib
import json
import re
import os
import stat
from pathlib import Path
from typing import Any, Iterable

import pymysql


class ResumeDeliveryError(RuntimeError):
    """A safe, stable reason an original resume cannot be delivered."""


def is_current_selection(request, delivery):
    if not request or request["status"] in {"CANCELLED", "DELETED"}:
        return False
    payload = request["request"]
    cid = delivery.get("candidate_id")
    return bool(
        cid and request["request_id"] == delivery.get("request_id")
        and request.get("selected_candidate_id") == cid
        and cid in request.get("recommended_candidate_ids", [])
        and payload.get("screening_revision", 0) == delivery.get("screening_revision")
        and (payload.get("intake_snapshot") or {}).get("key") == delivery.get("snapshot_key")
    )


def capture_legacy_proof(row):
    """Bind original bytes at screening time for an explicitly legacy task."""
    source_ref = str(row.get("_mysql_uid") or "")
    configured = [Path(x).resolve() for x in os.environ.get("RECRUITER_RESUME_SOURCE_ROOTS","").split(os.pathsep) if x]
    raw_path = row.get("_mysql_source_file_path")
    if not source_ref.isdigit() or row.get("source") != "mysql_candidate_resume" or not raw_path or not configured:
        return {}
    try:
        source = Path(raw_path).resolve(strict=True)
        limit = int(os.environ.get("RECRUITER_RESUME_MAX_BYTES",str(20*1024*1024)))
        if not any(source.is_relative_to(root) for root in configured) or not source.is_file() or source.stat().st_size>limit:
            return {}
        return {"source_namespace":"legacy/mysql","source_file_sha256":hashlib.sha256(source.read_bytes()).hexdigest()}
    except (OSError,ValueError):
        return {}


def read_resume_file(source: str | Path, max_bytes: int) -> tuple[bytes, str]:
    try:
        fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
        with os.fdopen(fd, "rb") as original:
            info = os.fstat(original.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ResumeDeliveryError("RESUME_SOURCE_NOT_REGULAR_FILE")
            if info.st_size > max_bytes:
                raise ResumeDeliveryError("RESUME_SOURCE_TOO_LARGE")
            content = original.read(max_bytes + 1)
        if len(content) > max_bytes:
            raise ResumeDeliveryError("RESUME_SOURCE_TOO_LARGE")
        return content, hashlib.sha256(content).hexdigest()
    except OSError:
        raise ResumeDeliveryError("RESUME_SOURCE_NOT_REGULAR_FILE") from None


class SelectedResumeDeliveryService:
    def __init__(self, resume_repo: Any, *, allowed_roots: Iterable[str | Path] | None = None,
                 max_bytes: int | None = None, intake_source=None, strict_legacy=False, legacy_manifest=None):
        configured = list(allowed_roots or [x for x in os.environ.get("RECRUITER_RESUME_SOURCE_ROOTS", "").split(os.pathsep) if x])
        self.resume_repo = resume_repo
        self.intake_source = intake_source
        self.strict_legacy = strict_legacy or intake_source is not None
        self.legacy_manifest = legacy_manifest or os.environ.get("RECRUITER_LEGACY_DELIVERY_MANIFEST")
        self.allowed_roots = [Path(root).resolve() for root in configured]
        self.max_bytes = int(max_bytes or os.environ.get("RECRUITER_RESUME_MAX_BYTES", str(20 * 1024 * 1024)))

    def prepare(self, request: dict[str, Any]) -> dict[str, str]:
        return self.prepare_recommended(request, str(request.get("selected_candidate_id") or ""))

    def prepare_recommended(self, request: dict[str, Any], candidate_id: str) -> dict[str, str]:
        # 未配置根目录时不得凭猜测投递任何文件；原因要能被运维直接看懂。
        if not self.allowed_roots:
            raise ResumeDeliveryError("RESUME_SOURCE_ROOTS_NOT_CONFIGURED")
        shown = {str(x) for x in request.get("recommended_candidate_ids") or []}
        target = next((x for x in request.get("ranking") or [] if str(x.get("candidate_id") or "") == candidate_id), None)
        source_ref = str((target or {}).get("source_resume_ref") or "")
        if not candidate_id or candidate_id not in shown or not source_ref:
            raise ResumeDeliveryError("RESUME_DELIVERY_NOT_AUTHORIZED")
        if source_ref.startswith("intake-ref/"):
            if self.intake_source is None:
                raise ResumeDeliveryError("INTAKE_SOURCE_NOT_CONFIGURED")
            try:
                row = self.intake_source.delivery(request,source_ref,candidate_id)
            except (ValueError, RuntimeError, OSError, pymysql.MySQLError) as exc:
                raise ResumeDeliveryError("INTAKE_REFERENCE_UNVERIFIED") from exc
        else:
            proof = target or {}
            if self.strict_legacy and self.legacy_manifest:
                try:
                    entries = json.loads(Path(self.legacy_manifest).read_text(encoding="utf8"))
                    if not isinstance(entries,list) or any(not isinstance(e,dict) for e in entries):
                        raise ValueError("invalid manifest")
                    matches = [e for e in entries if e.get("owner_staff_id")==request.get("owner_staff_id")
                               and e.get("request_id")==request.get("request_id")
                               and e.get("candidate_id")==candidate_id and e.get("source_resume_ref")==source_ref]
                    if len(matches)==1:
                        proof=matches[0]
                except (ValueError,TypeError,OSError):
                    raise ResumeDeliveryError("LEGACY_MANIFEST_INVALID") from None
            if self.strict_legacy and (not source_ref.isdigit() or proof.get("source_namespace") != "legacy/mysql"
                    or not re.fullmatch("[0-9a-f]{64}", proof.get("source_file_sha256") or "")):
                raise ResumeDeliveryError("LEGACY_SOURCE_UNVERIFIED")
            try:
                row = self.resume_repo.get_candidate(source_ref)
            except (ValueError, RuntimeError, OSError, pymysql.MySQLError):
                raise ResumeDeliveryError("LEGACY_SOURCE_UNAVAILABLE") from None
            if self.strict_legacy:
                if not row or str(row.get("_mysql_uid") or "") != source_ref or str(row.get("candidate_id") or row.get("resume_id") or "") != candidate_id:
                    raise ResumeDeliveryError("LEGACY_REFERENCE_MISMATCH")
                row = {**row,"expected_sha256":proof["source_file_sha256"]}
        if not row:
            raise ResumeDeliveryError("RESUME_SOURCE_NOT_FOUND")
        if row.get("resume_id") and str(row["resume_id"]) != candidate_id:
            raise ResumeDeliveryError("RESUME_SOURCE_IDENTITY_MISMATCH")
        raw_path = str(row.get("_mysql_source_file_path") or "")
        if not raw_path:
            raise ResumeDeliveryError("RESUME_SOURCE_PATH_MISSING")
        source = Path(raw_path).resolve()
        if not any(source.is_relative_to(root) for root in self.allowed_roots):
            raise ResumeDeliveryError("RESUME_SOURCE_OUTSIDE_ALLOWED_ROOT")
        filename = Path(str(row.get("_mysql_file_name") or source.name).replace("\\","/")).name
        if not filename:
            raise ResumeDeliveryError("RESUME_SOURCE_FILENAME_MISSING")
        _, digest = read_resume_file(source, self.max_bytes)
        if row.get("expected_sha256") and digest != row["expected_sha256"]:
            raise ResumeDeliveryError("RESUME_SOURCE_HASH_MISMATCH")
        return {"candidate_id": candidate_id, "filename": filename, "file_path": str(source), "fingerprint_sha256": digest}
