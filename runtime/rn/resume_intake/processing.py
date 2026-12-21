"""P3 stage bindings. Trust verification and parser provider are explicit dependencies."""
import json
import re
from datetime import datetime, timezone
from io import BytesIO
from zipfile import ZipFile, BadZipFile

from .db.facts import canonical, contacts, prepare, ReviewRequired
from .db.store import one
from .queue import Lease, StageFailure, STAGES, run_workers, reparse_once
from .recognition.features import _mail_features, _hits
from .recognition.screening import mail_exclusion_reason
from .recognition import extract
from .storage import verified_bytes

RULE = "boss-intake/1"
SCHEMA = "resume-intake-extraction/1"
NEGATIVE = {"certificate_or_id", "portfolio", "report_or_contract", "form_or_template",
            "announcement_or_meeting"}


def local_text(row, raw, engines=()):
    from rn.resume_screening.ingest.document import load_bytes
    fmt = row["detected_file_type"]
    if fmt == "doc":
        raise StageFailure("AMBIGUOUS", "DOC_CONVERSION_REQUIRED")
    try:
        if fmt == "docx":
            with ZipFile(BytesIO(raw)) as container:
                if any(name.startswith("word/media/") for name in container.namelist()):
                    raise StageFailure("AMBIGUOUS", "DOCX_IMAGE_REVIEW")
        doc = load_bytes(raw, "resume."+fmt, ocr_engine=list(engines))
    except (ValueError, RuntimeError, BadZipFile):
        raise StageFailure("AMBIGUOUS", "DOCUMENT_INCOMPLETE") from None
    pages = doc.meta.get("pages", [])
    if not doc.text.strip() or (fmt == "pdf" and (
            len(pages) < doc.page_count or any(p.get("error") or not p.get("chars") for p in pages)
    )) or any("OCR 未识别到文本" in w or "读取失败" in w for w in doc.warnings):
        raise StageFailure("AMBIGUOUS", "DOCUMENT_INCOMPLETE")
    return {"text": doc.text, "complete": True, "engines": doc.engines}


def identity_from_text(text):
    result = {}
    for key, labels in {"name": "姓名", "phone": "手机号码|手机号|手机|联系电话|电话",
                        "email": "电子邮箱|邮箱|email"}.items():
        matches = set(re.findall(r"(?im)^\s*(?:" + labels + r")\s*[:：]\s*([^\r\n]+)", text))
        if len(matches) > 1:
            raise ReviewRequired("IDENTITY_AMBIGUOUS")
        result[key] = next(iter(matches), None)
    name, phone, email = contacts(result)
    return {"name": result["name"] if name else None, "phone": phone, "email": email}


def encode(value):
    return canonical(value).encode("utf-8")


class Pipeline:
    def __init__(self, store, *, verify_source, model, version, extractor=local_text):
        if getattr(model, "uses_network", None) is not False:
            raise ValueError("EXTERNAL_PROVIDER_NOT_AUTHORIZED")
        self.store, self.verify_source, self.model = store, verify_source, model
        self.version, self.extractor = version, extractor
        self.handlers = dict(zip(STAGES, (self.classify, self.text, self.structure,
                                         self.validate, self.persist)))

    def classify(self, row, raw):
        lease = Lease("file", row["id"], row["lease_token"])
        def read(cur):
            lease.guard(cur)
            mail = one(cur, "SELECT * FROM mail_receive_log WHERE id=%s", (row["mail_id"],))
            cur.execute("SELECT * FROM mail_attachments WHERE mail_id=%s", (row["mail_id"],))
            return mail, cur.fetchall()
        mail, peers = self.store._run(read)
        features = _mail_features(mail, ())
        reason = mail_exclusion_reason(features, frozenset({"boss"}))
        proof = None
        if not reason:
            eml = verified_bytes(self.store.artifacts.root, "eml", mail["eml_storage_key"], mail["eml_sha256"])
            proof = self.verify_source(mail, eml)
            if not isinstance(proof, dict) or not proof:
                reason = "SOURCE_AUTH_UNVERIFIED"
        def eligible(item):
            hits = set(_hits(item["original_filename"] or ""))
            return (item["detected_file_type"] in ("pdf", "doc", "docx")
                    and item["storage_status"] == "AVAILABLE"
                    and (item["original_filename"] or "").lower().endswith("." + item["detected_file_type"])
                    and "resume_term" in hits
                    and not NEGATIVE.intersection(hits))
        candidates = [x for x in peers if eligible(x)]
        hits = set(_hits(row["original_filename"] or ""))
        exclusion = bool(NEGATIVE.intersection(hits)) or features["source_channel"] not in ("boss", "unknown")
        if not reason:
            if not eligible(row):
                reason = "NON_RESUME" if exclusion else "ATTACHMENT_UNVERIFIED"
            elif len(candidates) != 1:
                reason = "NO_UNIQUE_PRIMARY"
        evidence = {"features": features, "authentication": proof, "candidate_count": len(candidates)}
        def record(cur):
            lease.guard(cur)
            cur.execute("UPDATE mail_receive_log SET source_channel=%s,rule_version=%s,source_evidence=%s WHERE id=%s",
                        (features["source_channel"], RULE, canonical(evidence), mail["id"]))
            lease.update(cur, "classification_version=%s,classification_reason=%s,classification_evidence=%s,"
                         "attachment_type=%s", (RULE, reason or "VERIFIED_RESUME", canonical(evidence),
                         "NON_RESUME" if exclusion else "UNKNOWN" if reason else "RESUME"))
        self.store._run(record)
        if reason:
            if reason == "NO_UNIQUE_PRIMARY":
                self.store.application(mail["id"], None, title=proof.get("title"), evidence=proof,
                                       external_id=proof.get("external_id"), lease=lease)
            if exclusion:
                return None
            raise StageFailure("AMBIGUOUS", "RULE_REVIEW")
        app = self.store.application(mail["id"], row["id"], title=proof.get("title"),
                                     evidence=proof, external_id=proof.get("external_id"), lease=lease)
        if not self.store._run(lease.guard)["application_id"]:
            self.store._run(lambda cur: lease.update(cur, "classification_reason=%s", ("DUPLICATE_SOURCE",)))
            return None
        return encode({"application_id": app, "rule": RULE})

    def read(self, row, stage):
        item = json.loads(row["checkpoint_meta"])[stage]
        return json.loads(verified_bytes(self.store.artifacts.root, "steps", item["key"], item["sha256"]))

    def text(self, row, raw):
        data = self.extractor(row, raw)
        if data.get("complete") is not True or not data.get("text", "").strip():
            raise StageFailure("AMBIGUOUS", "DOCUMENT_INCOMPLETE")
        identity_from_text(data["text"])
        return encode(data)

    def response(self, data):
        try:
            return extract.extract_mock(data["text"], model=self.model)
        except extract.ExtractionContractError:
            raise StageFailure("AMBIGUOUS", "STRUCTURE_INVALID") from None

    def structure(self, row, raw):
        return encode(self.response(self.read(row, "TEXT_EXTRACTION")))

    def facts(self, data, result):
        try:
            extract.validate_extraction(result, extract.prepare_text(data["text"]))
        except extract.ExtractionContractError:
            raise StageFailure("AMBIGUOUS", "STRUCTURE_INVALID") from None
        facts = dict(identity_from_text(data["text"]), raw_text=data["text"], complete=True, validated=True,
                     parser_engine="local+structured", parser_version=self.version, schema_version=SCHEMA,
                     evidence=result)
        for dst, src in {"education_objs":"education", "job_exp_objs":"work_experiences",
                         "proj_exp_objs":"projects"}.items():
            facts[dst] = [{("start" if k=="start_date" else "end" if k=="end_date" else k): v
                           for k,v in item.items() if k != "quote"} for item in result[src]]
        for dst, src in {"current_city":"current_city", "expected_city":"expected_city",
                         "work_company":"current_company", "work_position":"current_position",
                         "work_year_reported":"work_years_text", "expected_salary":"expected_salary_text"}.items():
            facts[dst] = result[src]["value"] if result[src] else None
        education = facts["education_objs"]
        ranks = {"博士":5,"硕士":4,"本科":3,"学士":3,"大专":2,"专科":2,"高中":1}
        if education:
            selected = max(education, key=lambda row: (ranks.get(row.get("degree"),0),
                                                        row.get("graduation_date") or row.get("end") or ""))
            facts.update(degree=selected.get("degree"),college=selected.get("school"),
                         major=selected.get("major"),grad_time=selected.get("graduation_date"))
        facts["skills_objs"] = [{"skill_name":item["value"]} for item in result["skills"]]
        facts["cert_objs"] = [{"cert_name":item["value"]} for item in result["certifications"]]

        prepare(facts, datetime.now(timezone.utc).replace(tzinfo=None))
        return facts

    def validate(self, row, raw):
        return encode(self.facts(self.read(row, "TEXT_EXTRACTION"), self.read(row, "STRUCTURED_EXTRACTION")))

    def persist(self, row, raw):
        return self.read(row, "VALIDATION")

    def reparse(self, ref, raw):
        row = self.store._run(lambda cur: one(cur, "SELECT * FROM mail_attachments WHERE id=%s", (ref.attachment_id,)))
        data = self.extractor(row, raw)
        if data.get("complete") is not True or not data.get("text", "").strip():
            raise StageFailure("AMBIGUOUS", "DOCUMENT_INCOMPLETE")
        return self.facts(data, self.response(data))

    def run(self, stop):
        run_workers(self.store, self.handlers, self.version, SCHEMA, stop, reparse=self.reparse)

def main(argv=None):
    """Independent process with an explicitly configured local adapter factory."""
    import argparse
    import importlib
    import os
    from pathlib import Path
    from .service import configured_store
    from .scheduler import stop_on_signals
    from .reconcile import export
    parser = argparse.ArgumentParser(description="Resume intake processing")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--adapter", help="trusted local module:factory returning Pipeline constructor arguments")
    group.add_argument("--reconcile", type=Path, help="new local JSON reconciliation file")
    args = parser.parse_args(argv)
    store = configured_store(os.environ)
    if args.reconcile:
        print(json.dumps(export(store, args.reconcile), ensure_ascii=False))
        return 0
    module, sep, name = args.adapter.partition(":")
    if not sep or not module or not name:
        parser.error("adapter must be module:factory")
    pipeline = Pipeline(store, **getattr(importlib.import_module(module), name)())
    with stop_on_signals() as stop:
        pipeline.run(stop)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
