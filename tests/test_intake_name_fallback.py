"""Unit tests for metadata candidate name fallback and backfill script."""
from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

if "pymysql" not in sys.modules:
    stub = types.ModuleType("pymysql")
    stub.cursors = types.SimpleNamespace(DictCursor=object)
    sys.modules["pymysql"] = stub

from rn.resume_intake.processing import extract_name_from_metadata, identity_from_text


def test_extract_name_from_metadata_handles_boss_and_file_formats() -> None:
    assert extract_name_from_metadata(subject="【区域市场推广经理_杭州 15-25K】林小雨 9年") == "林小雨"
    assert extract_name_from_metadata(subject="Re: 【BOSS直聘】王明 | 5年 | 本科") == "王明"
    assert extract_name_from_metadata(filename="陈惠敏-HRSSC专员.pdf") == "陈惠敏"
    assert extract_name_from_metadata(filename="个人简历_吴晓林.docx") == "吴晓林"
    assert extract_name_from_metadata(filename="张三的个人简历.pdf") == "张三"
    assert extract_name_from_metadata(subject="产品经理-杭州.pdf") is None
    assert extract_name_from_metadata(subject="市场部招聘", filename="个人简历.pdf") is None
    assert extract_name_from_metadata(subject="未知", filename="匿名候选人.pdf") is None


def test_identity_from_text_accepts_h2_header_with_suffix() -> None:
    text = "## 张海磊 | 本科 | 杭州\n电话：13800138000\n"
    ident = identity_from_text(text)
    assert ident["name"] == "张海磊"
    assert ident["phone"] == "13800138000"


def test_backfill_missing_names_dry_run_and_apply(tmp_path: Path) -> None:
    spec = importlib.util.spec_from_file_location(
        "backfill_missing_names",
        Path(__file__).resolve().parents[1] / "scripts" / "backfill-missing-names.py",
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    class _FakeArtifacts:
        def __init__(self) -> None:
            self.data = {"oldsha": {"name": None, "raw_text": "PERSONAL RESUME"}}
            self.puts: list[dict] = []

        def read(self, sha: str) -> dict:
            return dict(self.data[sha])

        def put(self, facts: dict) -> str:
            self.puts.append(facts)
            new_sha = f"newsha-{len(self.puts)}"
            self.data[new_sha] = dict(facts)
            return new_sha

    class _FakeCursor:
        def __init__(self, rows: list[dict], queries: list[tuple[str, tuple]]) -> None:
            self._rows = rows
            self._queries = queries

        def execute(self, sql: str, params: tuple = ()) -> None:
            self._queries.append((sql, params))

        def fetchall(self) -> list[dict]:
            return list(self._rows)

    class _FakeStore:
        def __init__(self) -> None:
            self.artifacts = _FakeArtifacts()
            self.queries: list[tuple[str, tuple]] = []
            self.rows = [
                {
                    "resume_id": 75,
                    "candidate_id": 75,
                    "fact_sha256": "oldsha",
                    "candidate_name": None,
                    "original_filename": "林小雨-区域市场推广经理.pdf",
                    "subject": "【区域市场推广经理_杭州】林小雨 9年",
                },
                {
                    "resume_id": 88,
                    "candidate_id": 88,
                    "fact_sha256": "oldsha",
                    "candidate_name": None,
                    "original_filename": "个人简历.pdf",
                    "subject": "招聘投递",
                },
            ]

        def _run(self, fn):
            return fn(_FakeCursor(self.rows, self.queries))

    store = _FakeStore()
    dry = mod.backfill_missing_names(store, apply=False)
    assert dry["scanned"] == 2
    assert dry["matched_count"] == 1
    assert dry["unmatched_count"] == 1
    assert dry["matched"][0]["extracted_name"] == "林小雨"
    assert dry["matched"][0]["updated"] is False
    assert store.artifacts.puts == []

    applied = mod.backfill_missing_names(store, apply=True)
    assert applied["matched"][0]["updated"] is True
    assert applied["matched"][0]["new_fact_sha256"] == "newsha-1"
    assert store.artifacts.data["oldsha"]["name"] is None  # immutable original untouched
    assert store.artifacts.data["newsha-1"]["name"] == "林小雨"
    assert any("UPDATE candidate_resume" in sql for sql, _ in store.queries)
    assert any("UPDATE candidates" in sql for sql, _ in store.queries)
