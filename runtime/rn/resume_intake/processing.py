"""P3 stage bindings. Trust verification and parser provider are explicit dependencies."""
import json
import os
import re
from datetime import datetime, timezone

from .db.facts import canonical, contacts, month_number, prepare, ReviewRequired
from match.llm.providers import ProviderUnavailable, ProviderHTTPError, ProviderInvalidOutput
from .db.store import one
from .mineru_api import extract_date_ranges, normalize_mineru_markdown
from .queue import Lease, StageFailure, STAGES, run_workers, reparse_once
from .recognition.features import _mail_features, _hits
from .recognition.screening import mail_exclusion_reason
from .recognition import extract
from .storage import verified_bytes

RULE = "boss-intake/1"
SCHEMA = "resume-intake-extraction/1"
NEGATIVE = {"certificate_or_id", "portfolio", "report_or_contract", "form_or_template",
            "announcement_or_meeting"}


_PRESENT_WORDS = {"至今", "今", "目前", "现在", "present", "now", "current"}
_PHONE_FALLBACK_RE = re.compile(r"(?<!\d)(?:\+?86[\s-]?)?(1[3-9]\d[\s-]?\d{4}[\s-]?\d{4})(?!\d)")
_EMAIL_FALLBACK_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_GENERIC_TITLES = {"个人简历", "简历", "求职简历", "应聘简历", "基本信息", "个人信息", "自我评价", "教育背景", "教育经历", "工作经历", "项目经历"}
_NON_NAME_KEYWORDS = (
    "简历", "岗位", "经理", "主管", "专员", "总监", "工程师", "技术员", "实习", "招聘", "应聘",
    "直聘", "附件", "本科", "硕士", "博士", "经验", "公司", "中心", "部门", "市场", "运营",
    "研发", "产品", "销售", "医疗", "生物", "检验", "杭州", "北京", "上海", "深圳", "广州",
    "南京", "苏州", "无锡", "常州", "宁波", "温州", "嘉兴", "绍兴", "成都", "重庆", "武汉",
    "西安", "长沙", "郑州", "合肥", "济南", "青岛", "厦门", "福州", "天津", "大连", "沈阳",
    "哈尔滨", "长春", "昆明", "贵阳", "南宁", "海口", "太原", "石家庄", "南昌", "兰州",
    "乌鲁木齐", "浙江", "江苏", "广东", "山东", "四川", "湖北", "湖南", "河南", "河北",
    "福建", "安徽", "江西", "辽宁", "吉林", "黑龙江", "陕西", "山西", "云南", "贵州",
    "广西", "海南", "甘肃", "新疆", "西藏", "青海", "宁夏", "内蒙古", "香港", "澳门",
    "台湾", "全国", "华东", "华西", "华南", "华北",
    "未知", "匿名", "未命名", "助理", "顾问", "老师", "医生", "护士", "专场", "推荐",
    "求职", "通知", "投递", "候选人", "人员", "工作", "学历", "专业",
)
_FILE_EXT_RE = re.compile(r"\.(?:pdf|docx?|png|jpe?g|txt|md)$", re.I)
_MAIL_PREFIX_RE = re.compile(r"^(?:(?:re|fwd|回复|转发)\s*[:：]\s*|(?:【\s*boss直聘\s*】|\[\s*boss直聘\s*\]|boss直聘)\s*)+", re.I)
_TRAILING_RESUME_RE = re.compile(r"(?:的个人简历|个人简历|的简历|简历)$")
_CJK_NAME_RE = re.compile(r"^([\u4e00-\u9fff]{2,4})$")


def _clean_name_candidate(token: str) -> str | None:
    text = str(token or "").strip().strip("（）()[]【】<>《》-—_·• ")
    text = _TRAILING_RESUME_RE.sub("", text).strip()
    if not _CJK_NAME_RE.match(text):
        return None
    if text in _GENERIC_TITLES:
        return None
    if any(kw in text for kw in _NON_NAME_KEYWORDS):
        return None
    return text


def _extract_name_from_label(raw: str | None) -> str | None:
    text = str(raw or "").strip()
    if not text:
        return None
    text = _FILE_EXT_RE.sub("", text).strip()
    text = _MAIL_PREFIX_RE.sub("", text).strip()
    # BOSS 直聘常见格式：【岗位_城市 15-25K】张三 9年
    m_bracket = re.search(r"[】\]]\s*([^\s|｜/_—\-·•]+)", text)
    if m_bracket:
        found = _clean_name_candidate(m_bracket.group(1))
        if found:
            return found
    # 常见分隔符格式：张三-市场经理 / 张三 | 9年 | ... / 个人简历-张三
    for part in re.split(r"[|｜/_—\-]+", text):
        part = part.strip()
        if not part:
            continue
        first_token = part.split()[0] if part.split() else ""
        for cand in (part, first_token):
            found = _clean_name_candidate(cand)
            if found:
                return found
    return None


def extract_name_from_metadata(subject: str | None = None, filename: str | None = None) -> str | None:
    """Best-effort candidate name fallback from mail subject or attachment filename."""
    return _extract_name_from_label(subject) or _extract_name_from_label(filename)


def identity_from_text(text, subject=None, filename=None):
    result = {}
    for key, labels in {"name": "姓名", "phone": "手机号码|手机号|手机|联系电话|电话",
                        "email": "电子邮箱|邮箱|email"}.items():
        matches = set(re.findall(r"(?im)^\s*(?:" + labels + r")\s*[:：]\s*([^\r\n]+)", text))
        if len(matches) > 1:
            raise ReviewRequired("IDENTITY_AMBIGUOUS")
        result[key] = next(iter(matches), None)
    if not result.get("phone"):
        phones = {re.sub(r"[\s-]", "", m) for m in _PHONE_FALLBACK_RE.findall(text)}
        if len(phones) == 1:
            result["phone"] = next(iter(phones))
    if not result.get("email"):
        emails = {m.lower() for m in _EMAIL_FALLBACK_RE.findall(text)}
        if len(emails) == 1:
            result["email"] = next(iter(emails))
    if not result.get("name"):
        if subject:
            subj_name = re.split(r"[|｜]", subject, maxsplit=1)[0].strip()
            if 2 <= len(subj_name) <= 10 and subj_name in text:
                result["name"] = subj_name
        if not result.get("name"):
            m = re.search(r"(?m)^#{1,3}\s+([\u4e00-\u9fff]{2,4})(?:\s*[|｜/·]\s*.*)?$", text)
            if m and m.group(1) not in _GENERIC_TITLES and not any(kw in m.group(1) for kw in _NON_NAME_KEYWORDS):
                result["name"] = m.group(1)
    name, phone, email = contacts(result)
    return {"name": result["name"] if name else None, "phone": phone, "email": email}


def _normalize_date_for_compare(value):
    if not isinstance(value, str):
        return value
    m = re.fullmatch(r"\s*(19[5-9]\d|20\d{2})\s*[-./年]\s*(0?[1-9]|1[0-2])(?:\s*[-./月]\s*(0?[1-9]|[12]\d|3[01])(?:\s*日)?)?\s*月?\s*", value)
    if not m:
        return value.strip()
    year, month, day = m.group(1), int(m.group(2)), m.group(3)
    return f"{year}-{month:02d}-{int(day):02d}" if day else f"{year}-{month:02d}"


def check_date_completeness(text, result):
    """Validate structured experience date completeness and ordering."""
    groups = ("work_experiences", "education", "projects")
    covered_ranges = set()
    for group in groups:
        for item in result.get(group) or []:
            quote = item.get("quote") or ""
            quote_ranges = extract_date_ranges(quote)
            covered_ranges.update(quote_ranges)
            start_raw = item.get("start_date")
            end_raw = item.get("end_date")
            has_start = isinstance(start_raw, str) and bool(start_raw.strip())
            has_end = isinstance(end_raw, str) and bool(end_raw.strip())
            all_present = bool(quote_ranges) and all(end_tok == "PRESENT" for _, end_tok in quote_ranges)
            if quote_ranges and (not has_start or (not has_end and not all_present)):
                raise StageFailure("AMBIGUOUS", "DATE_EXTRACTION_INCOMPLETE")
            if has_start and has_end:
                start_m = month_number(_normalize_date_for_compare(start_raw))
                end_m = month_number(_normalize_date_for_compare(end_raw))
                if start_m is not None and end_m is not None and start_m > end_m:
                    raise StageFailure("AMBIGUOUS", "DATE_RANGE_INVALID")
    text_ranges = extract_date_ranges(text)
    if text_ranges - covered_ranges:
        for item in result.get("work_experiences") or []:
            start_raw = item.get("start_date")
            end_raw = item.get("end_date")
            has_start = isinstance(start_raw, str) and bool(start_raw.strip())
            has_end = isinstance(end_raw, str) and bool(end_raw.strip())
            if not has_start and not has_end:
                raise StageFailure("AMBIGUOUS", "WORK_DATE_MISSING")


def _degree_rank(value):
    if not isinstance(value, str) or not value.strip():
        return 0
    s = value.strip().casefold()
    if "博士后" in s or "postdoc" in s:
        return 6
    if "博士" in s or "phd" in s or "ph.d" in s or "doctor" in s:
        return 5
    if "硕士" in s or "master" in s:
        return 4
    if "本科" in s or "学士" in s or "bachelor" in s:
        return 3
    if "大专" in s or "专科" in s or "associate" in s:
        return 2
    if "高中" in s or "中专" in s:
        return 1
    return 0


def summarize_education(education):
    """Select the highest substantive education row and backfill missing fields from peer rows."""
    if not education:
        return {"degree": None, "college": None, "major": None, "grad_time": None}
    ordered = sorted(
        education,
        key=lambda row: (
            _degree_rank(row.get("degree")),
            bool(row.get("school")),
            bool(row.get("major")),
            row.get("graduation_date") or row.get("end") or "",
        ),
        reverse=True,
    )
    primary = ordered[0]
    summary = {
        "degree": primary.get("degree") if _degree_rank(primary.get("degree")) > 0 else None,
        "college": primary.get("school"),
        "major": primary.get("major"),
        "grad_time": primary.get("graduation_date"),
    }
    mapping = (("degree", "degree"), ("college", "school"), ("major", "major"), ("grad_time", "graduation_date"))
    fragments = [row for row in ordered[1:] if _degree_rank(row.get("degree")) == 0]
    for dst, src in mapping:
        if not summary[dst]:
            for pool in (fragments, ordered[1:]):
                found = next(
                    (
                        row.get(src)
                        for row in pool
                        if row.get(src) and (dst != "degree" or _degree_rank(row.get(src)) > 0)
                    ),
                    None,
                )
                if found:
                    summary[dst] = found
                    break
    return summary


def encode(value):
    return canonical(value).encode("utf-8")


class Pipeline:
    def __init__(self, store, *, verify_source, model, version, extractor, authorized_for_network=False):
        if getattr(model, "uses_network", None) is not False and not (getattr(model, "uses_network", None) is True and authorized_for_network is True):
            raise ValueError("EXTERNAL_PROVIDER_NOT_AUTHORIZED")
        self.store, self.verify_source, self.model = store, verify_source, model
        self.version, self.extractor = version, extractor
        self.authorized_for_network = authorized_for_network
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
            name = item["original_filename"] or ""
            hits = set(_hits(name))
            boss_named = bool(
                proof
                and "boss_bracketed_application" in (features.get("template_hits") or ())
                and re.match(r"^\s*【[^】]+】", name)
            )
            return (item["detected_file_type"] in ("pdf", "doc", "docx")
                    and item["storage_status"] == "AVAILABLE"
                    and name.lower().endswith("." + item["detected_file_type"])
                    and ("resume_term" in hits or boss_named)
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
        if getattr(self.extractor,"uses_network",False):
            lease = Lease("file",row["id"],row["lease_token"])
            self.store._run(lambda cur: lease.update(cur,"failure_kind='REMOTE_UNKNOWN',last_error_code='DISPATCH_STARTED'"))
        if getattr(self.extractor,"uses_network",False) and getattr(self.extractor,"records_batch",False):
            def record_batch(batch):
                self.store._run(lambda cur: lease.update(cur,
                    "checkpoint_meta=JSON_SET(COALESCE(checkpoint_meta,JSON_OBJECT()),'$.mineru_batch_id',%s)", (batch,)))
            data = self.extractor(row,raw,record_batch=record_batch)
        else:
            data = self.extractor(row, raw)
        if data.get("complete") is not True or not data.get("text", "").strip():
            raise StageFailure("AMBIGUOUS", "DOCUMENT_INCOMPLETE")
        identity_from_text(data["text"])
        return encode(data)

    def response(self, data):
        try:
            source_text = normalize_mineru_markdown(data["text"])
            raw_timeout = (os.environ.get("RN_INTAKE_STRUCTURED_TIMEOUT_SECONDS") or "").strip()
            try:
                timeout_seconds = max(1, int(raw_timeout)) if raw_timeout else 70
            except ValueError:
                timeout_seconds = 70
            return extract.extract_structured(
                source_text,
                model=self.model,
                authorized_for_network=self.authorized_for_network,
                timeout_seconds=timeout_seconds,
                max_retries=2,
            )
        except (extract.ExtractionContractError, ProviderInvalidOutput):
            raise StageFailure("AMBIGUOUS", "STRUCTURE_INVALID") from None
        except ProviderHTTPError as exc:
            if exc.status_code == 429:
                raise StageFailure("TRANSIENT","MODEL_RATE_LIMITED") from None
            if exc.status_code in (401,403,404):
                raise StageFailure("DEPENDENCY","MODEL_CONFIGURATION_REJECTED") from None
            if 400 <= exc.status_code < 500:
                raise StageFailure("PERMANENT","MODEL_REQUEST_REJECTED") from None
            raise StageFailure("REMOTE_UNKNOWN","MODEL_DISPATCH_UNCONFIRMED") from None
        except (ProviderUnavailable, TimeoutError, OSError):
            raise StageFailure("REMOTE_UNKNOWN","MODEL_DISPATCH_UNCONFIRMED") from None

    def structure(self, row, raw):
        return encode(self.response(self.read(row, "TEXT_EXTRACTION")))

    def facts(self, data, result, *, subject=None, filename=None):
        clean_text = normalize_mineru_markdown(data["text"])
        try:
            extract.validate_extraction(result, clean_text)
        except extract.ExtractionContractError:
            raise StageFailure("AMBIGUOUS", "STRUCTURE_INVALID") from None
        merged_id = dict(identity_from_text(clean_text, subject=subject, filename=filename))
        llm_raw = {k: (result[k]["value"] if result.get(k) else None) for k in extract.IDENTITY_SCALARS}
        lname, lphone, lemail = contacts(llm_raw)
        if lname:
            merged_id["name"] = llm_raw["name"].strip()
        if not merged_id.get("name"):
            meta_name = extract_name_from_metadata(subject=subject, filename=filename)
            if meta_name and contacts({"name": meta_name})[0]:
                merged_id["name"] = meta_name
        if lphone:
            merged_id["phone"] = lphone
        if lemail:
            merged_id["email"] = lemail
        facts = dict(merged_id, raw_text=clean_text, complete=True, validated=True,
                     parser_engine="mineru+structured", parser_version=self.version, schema_version=SCHEMA,
                     evidence=result)
        for dst, src in {"education_objs":"education", "job_exp_objs":"work_experiences",
                         "proj_exp_objs":"projects"}.items():
            entries = []
            for item in result[src]:
                mapped = {("start" if k=="start_date" else "end" if k=="end_date" else k): v
                          for k,v in item.items() if k != "quote"}
                if dst == "job_exp_objs":
                    end_val = (mapped.get("end") or "").strip().casefold() if isinstance(mapped.get("end"), str) else ""
                    qr = extract_date_ranges(item.get("quote") or "")
                    if end_val in _PRESENT_WORDS or (not end_val and any(t == "PRESENT" for _, t in qr)):
                        mapped["end"] = None
                        mapped["ongoing"] = True
                entries.append(mapped)
            facts[dst] = entries
        for dst, src in {"current_city":"current_city", "expected_city":"expected_city",
                         "work_company":"current_company", "work_position":"current_position",
                         "work_year_reported":"work_years_text", "expected_salary":"expected_salary_text"}.items():
            facts[dst] = result[src]["value"] if result[src] else None
        education = facts["education_objs"]
        if education:
            facts.update(summarize_education(education))
        facts["skills_objs"] = [{"skill_name":item["value"]} for item in result["skills"]]
        facts["cert_objs"] = [{"cert_name":item["value"]} for item in result["certifications"]]
        check_date_completeness(data["text"], result)

        prepare(facts, datetime.now(timezone.utc).replace(tzinfo=None))
        return facts

    def validate(self, row, raw):
        mail = self.store._run(lambda cur: one(cur, "SELECT subject FROM mail_receive_log WHERE id=%s", (row["mail_id"],)))
        subject = mail["subject"] if mail else None
        return encode(self.facts(
            self.read(row, "TEXT_EXTRACTION"),
            self.read(row, "STRUCTURED_EXTRACTION"),
            subject=subject,
            filename=row.get("original_filename"),
        ))

    def persist(self, row, raw):
        return self.read(row, "VALIDATION")

    def reparse(self, ref, raw):
        row = self.store._run(lambda cur: one(cur, "SELECT * FROM mail_attachments WHERE id=%s", (ref.attachment_id,)))
        if self.authorized_for_network or getattr(self.extractor,"uses_network",False):
            mail = self.store._run(lambda cur: one(cur,"SELECT * FROM mail_receive_log WHERE id=%s",(row["mail_id"],)))
            eml = verified_bytes(self.store.artifacts.root,"eml",mail["eml_storage_key"],mail["eml_sha256"])
            if mail_exclusion_reason(_mail_features(mail,()),frozenset({"boss"})) or not self.verify_source(mail,eml):
                raise StageFailure("AMBIGUOUS","SOURCE_AUTH_UNVERIFIED")
        if getattr(self.extractor,"records_batch",False):
            lease = Lease("reparse",row["id"],row["lease_token"])
            def record_batch(batch):
                self.store._run(lambda cur: lease.update(cur,
                    "checkpoint_meta=JSON_SET(COALESCE(checkpoint_meta,JSON_OBJECT()),'$.reparse.mineru_batch_id',%s)", (batch,)))
            data = self.extractor(row,raw,record_batch=record_batch)
        else:
            data = self.extractor(row, raw)
        if data.get("complete") is not True or not data.get("text", "").strip():
            raise StageFailure("AMBIGUOUS", "DOCUMENT_INCOMPLETE")
        mail = self.store._run(lambda cur: one(cur, "SELECT subject FROM mail_receive_log WHERE id=%s", (row["mail_id"],)))
        subject = mail["subject"] if mail else None
        return self.facts(data, self.response(data), subject=subject, filename=row.get("original_filename"))

    def run(self, stop):
        run_workers(self.store, self.handlers, self.version, SCHEMA, stop, reparse=self.reparse)

def main(argv=None):
    """Independent process with an explicitly configured local adapter factory."""
    import argparse
    import importlib
    import os
    from pathlib import Path
    from .service import configured_store, stop_on_signals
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
