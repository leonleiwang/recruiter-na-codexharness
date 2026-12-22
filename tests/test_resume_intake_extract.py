import json
from copy import deepcopy
from unittest.mock import Mock

import pytest

from match.llm.bailian import BailianStructuredModel
from match.llm.providers import FixedStructuredModel
from rn.resume_intake.recognition.extract import (
    PROMPT,
    ExtractionContractError,
    extract_structured,
    extraction_schema,
)


SYNTHETIC_TEXT = """姓名：测试某甲
邮箱：mock-candidate@example.test
教育经历
样例大学 | 计算机科学
工作经历
甲样例公司 | 测试开发 | 2021年
求职意向：质量工程师
期望城市：杭州
当前城市：未提供
技能：Python
"""

GOOD_OUTPUT = {
    "name": {"value": "测试某甲", "quote": "姓名：测试某甲"},
    "phone": None,
    "email": {"value": "mock-candidate@example.test", "quote": "邮箱：mock-candidate@example.test"},
    "current_city": None,
    "expected_city": {"value": "杭州", "quote": "期望城市：杭州"},
    "current_company": None,
    "current_position": None,
    "target_position": {"value": "质量工程师", "quote": "求职意向：质量工程师"},
    "work_years_text": None,
    "expected_salary_text": None,
    "education": [{
        "quote": "样例大学 | 计算机科学", "school": "样例大学", "major": "计算机科学",
        "degree": None, "start_date": None, "end_date": None, "graduation_date": None,
    }],
    "work_experiences": [{
        "quote": "甲样例公司 | 测试开发 | 2021年", "company": "甲样例公司", "position": "测试开发",
        "start_date": "2021年", "end_date": None, "department": None, "industry": None,
        "nature": None, "description": None,
    }],
    "projects": [],
    "certifications": [],
    "skills": [{"value": "Python", "quote": "技能：Python"}],
    "industry_tags": [],
}


def rejection_cases():
    cases = []
    for name, field, value, quote, error in (
        ("编造公司", "current_company", "不存在的公司", "甲样例公司 | 测试开发 | 2021年",
         "EXTRACTION_VALUE_NOT_IN_QUOTE"),
        ("编造工龄", "work_years_text", "0", "工作年限：0", "EXTRACTION_QUOTE_NOT_IN_SOURCE"),
        ("占位词充当城市", "current_city", "未提供", "当前城市：未提供",
         "EXTRACTION_VALUE_IS_MISSING"),
    ):
        cases.append((name, {**GOOD_OUTPUT, field: {"value": value, "quote": quote}}, error))
    missing_key = dict(GOOD_OUTPUT)
    del missing_key["expected_salary_text"]
    invented_date = deepcopy(GOOD_OUTPUT)
    invented_date["work_experiences"][0]["end_date"] = "至今"
    empty_entry = deepcopy(GOOD_OUTPUT)
    empty_entry["education"][0].update(school=None, major=None)
    return cases + [
        ("省略应返回 null 的键", missing_key, "EXTRACTION_KEYS_INVALID"),
        ("额外输出未知字段", {**GOOD_OUTPUT, "id_card": "123"}, "EXTRACTION_KEYS_INVALID"),
        ("擅自补齐工作结束日期", invented_date, "EXTRACTION_VALUE_NOT_IN_QUOTE"),
        ("返回全空经历", empty_entry, "EXTRACTION_EMPTY_ENTRY"),
        ("缺失列表误用 null", {**GOOD_OUTPUT, "certifications": None}, "EXTRACTION_ARRAY_INVALID"),
    ]


def test_extract_structured_preserves_identity_and_missing_fields():
    model = FixedStructuredModel(GOOD_OUTPUT)
    model.generate = Mock(wraps=model.generate)
    assert extract_structured(SYNTHETIC_TEXT, model=model) == GOOD_OUTPUT
    prompt, model_input, schema = model.generate.call_args.args
    assert prompt == PROMPT
    assert schema == extraction_schema()
    assert set(model_input) == {"resume_text"}
    assert "测试某甲" in model_input["resume_text"]
    assert "mock-candidate@example.test" in model_input["resume_text"]


@pytest.mark.parametrize("name,response,error", rejection_cases())
def test_extract_structured_rejects_invalid_response(name, response, error):
    with pytest.raises(ExtractionContractError, match=error):
        extract_structured(SYNTHETIC_TEXT, model=FixedStructuredModel(response))


def test_extract_structured_reuses_bailian_adapter_with_fake_transport():
    class MockBailian(BailianStructuredModel):
        uses_network = False

    transport = Mock(return_value={"choices": [{
        "finish_reason": "stop", "message": {"content": json.dumps(GOOD_OUTPUT)},
    }]})
    model = MockBailian(transport, "mock-bailian")

    assert extract_structured(SYNTHETIC_TEXT, model=model) == GOOD_OUTPUT
    transport.assert_called_once()
    endpoint, body, timeout = transport.call_args.args
    assert endpoint == "chat/completions"
    assert timeout == 45
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["schema"] == extraction_schema()


def test_extract_structured_refuses_live_provider_without_flag():
    transport = Mock()
    with pytest.raises(ExtractionContractError, match="EXTRACTION_LIVE_NOT_AUTHORIZED"):
        extract_structured(SYNTHETIC_TEXT, model=BailianStructuredModel(transport, "disabled"))
    transport.assert_not_called()


def test_extract_structured_retries_with_validation_feedback():
    bad = {**GOOD_OUTPUT, "current_company": {"value": "不存在的公司", "quote": "甲样例公司 | 测试开发 | 2021年"}}
    calls = []

    class _RetryingModel:
        uses_network = False

        def generate(self, prompt, payload, schema, timeout_seconds=45):
            calls.append(prompt)
            return bad if len(calls) == 1 else GOOD_OUTPUT

    assert extract_structured(SYNTHETIC_TEXT, model=_RetryingModel(), max_retries=2) == GOOD_OUTPUT
    assert len(calls) == 2
    assert calls[0] == PROMPT
    assert "EXTRACTION_VALUE_NOT_IN_QUOTE current_company" in calls[1]


def test_mineru_text_runs_concurrently_without_serial_lock():
    import hashlib
    import threading
    from rn.resume_intake.mineru_api import MinerUText

    barrier = threading.Barrier(2, timeout=3)

    class _ConcurrentClient:
        def parse(self, raw, fmt, digest, *, expected_pages=None, record_batch=lambda _: None):
            barrier.wait()
            return {"text": "ok", "complete": True, "engines": ["fake"], "pages": 1, "batch_id": "b"}

    extractor = MinerUText(_ConcurrentClient())
    raw = b"fake-doc"
    row = {"detected_file_type": "doc", "file_sha256": hashlib.sha256(raw).hexdigest()}
    errors = []

    def run():
        try:
            extractor(row, raw)
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=run)
    t2 = threading.Thread(target=run)
    t1.start(); t2.start()
    t1.join(timeout=5); t2.join(timeout=5)
    assert not errors


def test_channel_excluded_from_headers_batch_filter():
    from email.message import EmailMessage
    from rn.resume_intake.message import channel_excluded_from_headers

    non_boss = b"From: hr@example.com\r\nSubject: invoice\r\n\r\n"
    msg = EmailMessage()
    msg["From"] = "cv@service.bosszhipin.com"
    msg["Subject"] = "测试甲 | 应聘 测试岗位【BOSS直聘】"
    assert channel_excluded_from_headers(non_boss, frozenset({"boss"})) is True
    assert channel_excluded_from_headers(msg.as_bytes(), frozenset({"boss"})) is False
