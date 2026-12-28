"""Canonical, local facts at the boundary after structured extraction."""
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
import hashlib
import json
import re
import unicodedata
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
ARRAYS = ("education_objs", "job_exp_objs", "proj_exp_objs", "skills_objs", "cert_objs",
          "lang_objs", "training_objs", "social_exp_objs", "expect_job_objs")
JSON_FIELDS = (*ARRAYS, "address_raw", "address_norm", "work_year_basis", "raw_json")
SCALARS = ("name", "phone", "email", "gender", "degree", "college", "major", "grad_time",
           "work_company", "work_position", "work_start_time", "expected_salary", "expected_city",
           "current_city", "work_year_reported", "parser_engine", "parser_model", "parser_version",
           "schema_version", "raw_text")
MISSING = {"未知", "未命名", "未填写", "未提供", "不详", "n/a", "unknown", "null", "redacted", "***"}


class ReviewRequired(ValueError):
    """Business ambiguity. Do not retry as a transient failure."""


def canonical(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":"))


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def utc(instant):
    if instant.tzinfo is None:
        raise ValueError("timezone required")
    return instant.astimezone(timezone.utc).replace(tzinfo=None)


def norm(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def present(value):
    return (isinstance(value, str) and bool(value.strip()) and norm(value) not in MISSING
            and not re.fullmatch(r"<[^<>]+>|[*xX_]+", value.strip())
            and norm(value.strip().strip("[]【】")) not in MISSING | {"name", "phone", "mail", "email", "id", "addr", "contact", "姓名", "电话", "邮箱", "脱敏"})


def contacts(row):
    phone = re.sub(r"[\s()-]", "", norm(row.get("phone") or ""))
    if re.fullmatch(r"(?:\+86|0086)1\d{10}", phone):
        phone = phone[-11:]
    email = norm(row.get("email") or "")
    name = row.get("name")
    return (norm(name) if present(name) and not re.fullmatch(r"[\[【].*[\]】]", name.strip()) else None,
            phone if re.fullmatch(r"\+?[0-9]{7,15}", phone) else None,
            email if re.fullmatch(r"[^\s@*<>\[\]]+@[^\s@*<>\[\]]+\.[^\s@*<>\[\]]+", email) else None)


def content_hash(text):
    # Preserve numbers, line boundaries and punctuation. Never hash masked model input.
    normalized = "\n".join(" ".join(line.split()) for line in unicodedata.normalize("NFC", text).splitlines()
                           if line.strip())
    if not present(normalized) or re.search(r"[<\[【](?:NAME|PHONE|MAIL|EMAIL|ID|ADDR|CONTACT|WECHAT|AGE|GENDER|BIRTH|ETHNICITY)[>\]】]", normalized, re.I):
        raise ReviewRequired("INVALID_TEXT")
    return digest(normalized)


def month_number(value):
    if isinstance(value, dict):
        if value.get("precision") not in ("day", "month", None):
            return None
        value = value.get("value")
    if not isinstance(value, str):
        return None
    m = re.fullmatch(
        r"\s*(\d{4})\s*[-./]\s*(\d{1,2})(?:\s*[-./]\s*(\d{1,2}))?\s*",
        value,
    ) or re.fullmatch(
        r"\s*(\d{4})\s*年\s*(\d{1,2})\s*月(?:\s*(\d{1,2})\s*日?)?\s*",
        value,
    )
    if not m:
        return None
    year, month = int(m.group(1)), int(m.group(2))
    day = int(m.group(3)) if m.group(3) else 1
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    return d.year * 12 + d.month


def work_years(jobs, as_of):
    limit = as_of.year * 12 + as_of.month
    months, uncertain = set(), []
    for i, job in enumerate(jobs or []):
        if job.get("nature") in ("实习", "兼职", "intern", "part_time"):
            continue
        start = month_number(job.get("start"))
        end = limit if job.get("ongoing") is True else month_number(job.get("end"))
        if (job.get("nature") not in ("全职", "full_time") or not start or not end
                or not start <= end <= limit or (job.get("ongoing") is True and job.get("end"))):
            uncertain.append(i)
        else:
            months.update(range(start, end + 1))
    years = None
    if jobs is not None and not uncertain:
        years = str((Decimal(len(months)) / 12).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    return years, {"method": "inclusive-full-time-months/1", "confirmed_months": len(months),
                   "uncertain_rows": uncertain, "history_known": jobs is not None}


def prepare(data, observed):
    """Accept only verified original-text facts. Parsing and quote grounding belong to P3."""
    text = data["raw_text"]
    content_hash(text)
    if data.get("complete") is not True or data.get("validated") is not True:
        raise ReviewRequired("TEXT_ONLY_OR_INVALID")
    for field in ("parser_engine", "parser_version", "schema_version"):
        if not present(data.get(field)):
            raise ValueError(field)
    for field in SCALARS:
        if data.get(field) is not None and not isinstance(data[field], str):
            raise ValueError(field)
    for field in ("address_raw", "address_norm"):
        if data.get(field) is not None and not isinstance(data[field], dict):
            raise ValueError(field)
    for field in ARRAYS:
        rows = data.get(field)
        if rows is not None and (not isinstance(rows, list) or not all(isinstance(x, dict) for x in rows)):
            raise ValueError(field)
    required = {"education_objs": ("school", "major", "degree"),
                "job_exp_objs": ("company", "position", "description"),
                "proj_exp_objs": ("name", "role", "description")}
    if not any(present(row.get(key)) for group, keys in required.items()
               for row in data.get(group) or [] for key in keys):
        raise ReviewRequired("NO_SUBSTANTIVE_EXPERIENCE")
    facts = {k: data.get(k) for k in (*SCALARS, *ARRAYS, "address_raw", "address_norm")}
    name, phone, email = contacts(data)
    facts.update(phone=phone, email=email, name=data["name"].strip() if name else None)
    as_of = observed.replace(tzinfo=timezone.utc).astimezone(SHANGHAI).date()
    years, basis = work_years(facts["job_exp_objs"], as_of)
    facts.update(work_year=years, work_year_basis=basis, work_year_as_of=as_of.isoformat(),
                 raw_json={"evidence": data.get("evidence"), "original_contacts":
                           {key: data.get(key) for key in ("phone", "email")}}, quality_status="VALID")
    return facts
