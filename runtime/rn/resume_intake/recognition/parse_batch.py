"""Parse the approved screening manifest and keep a durable local request ledger."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic, sleep
from typing import Any, Callable, Mapping

import requests
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Font, PatternFill

from .__main__ import _staged_directory
from .features import FeatureInputError, ReviewRow, build_features
from .parser_api import (
    MAX_REQUEST_BYTES,
    RETRYABLE,
    ParseAttempt,
    ParserConfig,
    ParserConfigurationError,
    ResumeParserClient,
    cache_key,
    request_body,
    result_body,
)
from .screening import BatchInputError, approved_rows


MAX_ATTEMPTS = 3
FIELDS = (
    ("name", "姓名"), ("phone", "电话"), ("email", "邮箱"), ("education_objs", "教育经历"),
    ("job_exp_objs", "工作或实习经历"), ("proj_exp_objs", "项目经历"),
    ("skills_objs", "技能列表"), ("raw_text", "原文文本"),
)
CONFIG_FIELDS = {"RN_RESUME_PARSER_URL", "RN_RESUME_PARSER_APPCODE", "RN_RESUME_PARSER_UNIT_PRICE_CNY"}


@dataclass(frozen=True)
class PreparedAttachment:
    row: ReviewRow
    key: str
    body: bytes = field(repr=False)


def prepare(rows: list[ReviewRow], config: ParserConfig) -> list[PreparedAttachment]:
    prepared = []
    for row in rows:
        fmt = row.features["attachment"]["format"]
        content = row.local_path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        if digest != row.sha256:
            raise BatchInputError("PARSER_SOURCE_HASH_MISMATCH")
        prepared.append(PreparedAttachment(row, cache_key(config, digest, fmt), request_body(content, digest, fmt)))
    return prepared


class Ledger:
    def __init__(self, db: sqlite3.Connection):
        self.db = db
        db.row_factory = sqlite3.Row
        db.execute("""
            CREATE TABLE IF NOT EXISTS parser_attempt (
                cache_key TEXT NOT NULL,
                number INTEGER NOT NULL,
                status TEXT NOT NULL,
                http_status INTEGER,
                provider_code INTEGER,
                elapsed_ms INTEGER,
                response BLOB,
                retry_wait INTEGER,
                PRIMARY KEY (cache_key, number)
            )
        """)

    def attempts(self, key: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM parser_attempt WHERE cache_key = ? ORDER BY number", (key,),
        ).fetchall()

    def reserve(self, key: str) -> int | None:
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            history = self.attempts(key)
            if history:
                last = history[-1]
                if (last["number"] >= MAX_ATTEMPTS or last["status"] not in RETRYABLE
                        or (last["retry_wait"] or 0) > 30):
                    return None
            number = len(history) + 1
            self.db.execute(
                "INSERT INTO parser_attempt (cache_key, number, status) VALUES (?, ?, 'started')", (key, number),
            )
            return number

    def finish(self, key: str, number: int, attempt: ParseAttempt, elapsed_ms: int) -> None:
        with self.db:
            self.db.execute("""
                UPDATE parser_attempt SET status=?, http_status=?, provider_code=?, elapsed_ms=?, response=?, retry_wait=?
                WHERE cache_key=? AND number=? AND status='started'
            """, (attempt.status, attempt.http_status, attempt.provider_code, elapsed_ms,
                  attempt.raw, attempt.wait_seconds, key, number))


def _field_presence(result: object) -> dict[str, bool]:
    present = {}
    for name, _ in FIELDS:
        value = result.get(name) if isinstance(result, dict) else None
        if isinstance(value, str):
            value = value.strip()
        present[name] = isinstance(value, (str, list)) and bool(value)
    return present


def run_batch(
    prepared: list[PreparedAttachment], *, ledger_path: Path,
    send: Callable[[bytes], ParseAttempt], wait: Callable[[float], None] = sleep,
) -> tuple[list[dict[str, Any]], int]:
    if not prepared:
        raise BatchInputError("PARSER_EMPTY_BATCH")
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    output, dispatched = [], 0
    halt_reason = None
    with closing(sqlite3.connect(ledger_path)) as db:
        ledger = Ledger(db)
        for item in prepared:
            new_calls = 0
            status = None
            if len(item.body) > MAX_REQUEST_BYTES:
                status = "request_too_large"
            while status is None and halt_reason is None and (number := ledger.reserve(item.key)) is not None:
                started = monotonic()
                attempt = send(item.body)
                ledger.finish(item.key, number, attempt, round((monotonic() - started) * 1000))
                dispatched += 1
                new_calls += 1
                if attempt.http_status in {301, 302, 303, 307, 308, 401, 403, 404}:
                    halt_reason = "service_configuration_error"
                if attempt.status in RETRYABLE and number < MAX_ATTEMPTS and (attempt.wait_seconds or 0) <= 30:
                    wait(attempt.wait_seconds if attempt.wait_seconds is not None else number)
            attempts = ledger.attempts(item.key)
            last = attempts[-1] if attempts else None
            if status is None:
                status = last["status"] if last else halt_reason or "not_started"
            if status == "started":
                status = "in_flight_or_interrupted"
            parsed = result_body(last["response"])["result"] if status == "success" else None
            output.append({
                "attachment": item.row, "status": status, "new_calls": new_calls,
                "reused": status == "success" and new_calls == 0,
                "attempts": attempts, "fields": _field_presence(parsed),
            })
    return output, dispatched


def export_batch(
    directory: Path, rows: list[dict[str, Any]], dispatched: int, config: ParserConfig, elapsed_ms: int,
    *, mock: bool = False,
) -> dict[str, Any]:
    statuses = Counter(row["status"] for row in rows)
    success = statuses["success"]
    fields = {name: sum(row["fields"][name] for row in rows if row["status"] == "success") for name, _ in FIELDS}
    estimate = str(config.unit_price_cny * dispatched) if not mock and config.unit_price_cny is not None else None
    summary = {
        "mode": "mock" if mock else "live",
        "attachments": len(rows), "success": success, "success_rate": round(success / len(rows), 4),
        "outcomes": dict(statuses), "present_among_successes": fields,
        "requests_this_run": dispatched, "reused": sum(row["reused"] for row in rows),
        "elapsed_ms": elapsed_ms, "estimated_cny_if_all_requests_billed": estimate,
        "actual_billed_cny": "0" if mock else None,
    }
    with _staged_directory(directory) as staged:
        raw_dir = staged / "raw"
        raw_dir.mkdir()
        workbook = Workbook()
        try:
            overview = workbook.active
            overview.title = "汇总"
            overview.append(["项目", "结果"])
            for key, label in (
                ("attachments", "附件"), ("success", "响应结构有效"),
                ("requests_this_run", "本次请求尝试"), ("reused", "复用结果"), ("elapsed_ms", "本批耗时（毫秒）"),
            ):
                overview.append([label, summary[key]])
            overview.append(["解析成功率", summary["success_rate"]])
            overview["B7"].number_format = "0.00%"
            overview.append(["费用估算（元，按本次全部请求计费）", "不适用" if mock else estimate or "暂无参考单价"])
            overview.append(["实际费用", "0（Mock）" if mock else "待云市场账单确认"])
            overview.append(["运行类型", "Mock 合成数据" if mock else "正式 API 调用"])
            for status, count in statuses.items():
                overview.append([status, count])
            for name, title in FIELDS:
                overview.append([title + "有值（有效响应）", f"{fields[name]}/{success}"])
            overview.column_dimensions["A"].width = 45
            overview.column_dimensions["B"].width = 30
            detail = workbook.create_sheet("解析记录")
            detail.append([
                "原附件名", "打开原附件", "原始响应", "状态", "HTTP", "接口状态码", "本次请求", "累计尝试",
                "累计请求耗时（毫秒）", "复用", *[title for _, title in FIELDS], "附件 ID",
            ])
            events = workbook.create_sheet("请求明细")
            events.append(["缓存键", "尝试", "状态", "HTTP", "接口状态码", "耗时（毫秒）", "原始响应"])
            written_raw = set()
            written_events = set()
            for row in rows:
                attachment = row["attachment"]
                attempts = row["attempts"]
                latest_raw = None
                for attempt in attempts:
                    raw_path = None
                    if attempt["response"] is not None:
                        name = f"{attempt['cache_key']}-{attempt['number']}.json"
                        if name not in written_raw:
                            (raw_dir / name).write_bytes(attempt["response"])
                            written_raw.add(name)
                        latest_raw = name
                        raw_path = (directory.resolve() / "raw" / name).as_uri()
                    event_key = (attempt["cache_key"], attempt["number"])
                    if event_key not in written_events:
                        events.append([
                            *event_key, attempt["status"], attempt["http_status"], attempt["provider_code"],
                            attempt["elapsed_ms"], "打开原始响应" if raw_path else "缺失",
                        ])
                        if raw_path:
                            cell = events.cell(events.max_row, 7)
                            cell.hyperlink = raw_path
                            cell.style = "Hyperlink"
                        written_events.add(event_key)
                last = attempts[-1] if attempts else {}
                name = ILLEGAL_CHARACTERS_RE.sub(lambda match: f"\\u{ord(match[0]):04x}", attachment.original_filename)
                detail.append([
                    name, "打开原附件", "打开原始响应" if latest_raw else "缺失", row["status"],
                    last["http_status"] if attempts else None, last["provider_code"] if attempts else None,
                    row["new_calls"], len(attempts), sum(a["elapsed_ms"] or 0 for a in attempts), "是" if row["reused"] else "否",
                    *["有值" if row["fields"][key] else "缺失" for key, _ in FIELDS],
                    attachment.features["attachment_id"],
                ])
                cells = detail[detail.max_row]
                cells[0].data_type = "s"
                cells[1].hyperlink = attachment.local_path.as_uri()
                cells[1].style = "Hyperlink"
                if latest_raw:
                    cells[2].hyperlink = (directory.resolve() / "raw" / latest_raw).as_uri()
                    cells[2].style = "Hyperlink"
            for cell in detail[1]:
                detail.column_dimensions[cell.column_letter].width = 20
            detail.column_dimensions["A"].width = 52
            detail.freeze_panes = "D2"
            detail.auto_filter.ref = detail.dimensions
            events.freeze_panes = "B2"
            events.auto_filter.ref = events.dimensions
            for cell in events[1]:
                events.column_dimensions[cell.column_letter].width = 22
            events.column_dimensions["A"].width = 72
            for sheet in (overview, detail, events):
                for cell in sheet[1]:
                    cell.font = Font(name="Microsoft YaHei", bold=True, color="FFFFFF")
                    cell.fill = PatternFill("solid", fgColor="25415A")
            workbook.save(staged / "简历解析核对.xlsx")
        finally:
            workbook.close()
        (staged / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def read_config(path: Path, env: Mapping[str, str]) -> ParserConfig:
    values = {key: env[key] for key in CONFIG_FIELDS if key in env}
    if path.is_file():
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            key, sep, value = line.partition("=")
            key = key.strip()
            if not sep or key not in CONFIG_FIELDS:
                raise ParserConfigurationError("PARSER_CONFIG_FILE_INVALID")
            if key not in env:
                values[key] = value
    return ParserConfig.from_env(values)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="仅解析获准的 BOSS 直聘附件清单")
    for name in ("state-db", "review-files", "manifest", "ledger", "output-dir"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--config", type=Path, default=Path(".env.resume-parser"))
    parser.add_argument("--confirm-company-authorization", action="store_true")
    args = parser.parse_args(argv)
    try:
        if not args.confirm_company_authorization:
            raise BatchInputError("PARSER_COMPANY_AUTHORIZATION_REQUIRED")
        config = read_config(args.config, os.environ)
        if args.output_dir.exists() or args.output_dir.is_symlink():
            raise BatchInputError("PARSER_OUTPUT_DIRECTORY_EXISTS")
        if args.ledger.resolve() == args.state_db.resolve():
            raise BatchInputError("PARSER_LEDGER_MUST_BE_SEPARATE")
        rows = build_features(args.state_db, args.review_files)
        prepared = prepare(approved_rows(rows, args.manifest, expected_count=26), config)
        started = monotonic()
        with requests.Session() as session:
            session.trust_env = False
            client = ResumeParserClient(config, session)
            results, dispatched = run_batch(prepared, ledger_path=args.ledger, send=client.send)
        summary = export_batch(args.output_dir, results, dispatched, config, round((monotonic() - started) * 1000))
    except (BatchInputError, FeatureInputError, ParserConfigurationError) as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("PARSER_LOCAL_IO_FAILED", file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return int(summary["success"] != summary["attachments"])


if __name__ == "__main__":
    raise SystemExit(main())
