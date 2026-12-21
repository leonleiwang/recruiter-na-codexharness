from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
import re

import pytest

from rn.resume_intake.db import states
from rn.resume_intake.db.facts import content_hash, contacts, prepare, work_years
from rn.resume_intake.db.snapshot import window


def test_sql_vocabulary_matches_python():
    sql = (Path(__file__).resolve().parents[1]/"data/schema/intake/001_up.sql").read_text(encoding="utf8")
    choices = re.findall(r"CHECK \(\w+ IN \(('[^)]*)\)", sql)
    enums = [obj for obj in vars(states).values() if isinstance(obj, type) and issubclass(obj, Enum) and obj != Enum]
    assert set(choices) == {",".join(f"'{e.value}'" for e in group) for group in enums}


def test_years():
    as_of = date(2024, 9, 1)
    jobs = [{"nature": "全职", "start": "2023-01", "end": "2023-12"},
            {"nature": "full_time", "start": {"value": "2023-02-28"}, "ongoing": True},
            {"nature": "实习", "start": "2020-01"}, {"nature": "兼职"}]
    assert work_years(jobs, as_of)[0] == "1.75"
    assert work_years([], as_of)[0] == "0.00"
    assert work_years(None, as_of)[0] is None
    for extra in ({"nature": "全职", "start": "2023-01"}, {"nature": "全职", "start": "2023", "end": "2024"},
                  {"nature": "全职", "start": "2024-02", "end": "2023-01"}, {"position": "Test"}):
        years, basis = work_years(jobs+[extra], as_of)
        assert years is None and basis["confirmed_months"] == 21 and basis["uncertain_rows"] == [4]


def test_content_hash():
    assert content_hash("A  B\r\nC") == content_hash("A B\nC")
    assert content_hash("A 2024") != content_hash("A 2023")
    for bad in ("", "  ", "[REDACTED]"):
        with pytest.raises(ValueError):
            content_hash(bad)
    assert contacts(dict(name="[NAME]", phone="***", email="[EMAIL]")) == (None, None, None)


@pytest.mark.parametrize(("field", "key"), [("education_objs", "school"), ("job_exp_objs", "company"),
                                          ("proj_exp_objs", "name")])
def test_minimum_quality(field, key):
    example = dict(complete=True, validated=True, parser_engine="mock", parser_version="1", schema_version="1",
                   raw_text="Test", work_year_reported="5年")
    with pytest.raises(ValueError):
        prepare({**example, field: [{key: "未知"}]}, datetime(2024, 1, 1))
    facts = prepare({**example, field: [{key: "Test"}]}, datetime(2024, 1, 1))
    assert facts["quality_status"] == "VALID" and facts["work_year"] is None
    assert facts["work_year_reported"] == "5年" and facts["name"] is None


def test_shanghai_month_clamp():
    instant = datetime(2024, 8, 31, 16, 30, tzinfo=timezone.utc)
    assert window(instant, 6)[0] == datetime(2024, 2, 29, 16, 30)
    with pytest.raises(ValueError):
        window(datetime(2024, 9, 1), 6)
    with pytest.raises(ValueError):
        window(instant, 0)
