"""Export attachment features from an existing capture database without network access."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Font, PatternFill

from .features import PLATFORM_DOMAINS, FeatureInputError, ReviewRow, build_features
from .screening import DEFAULT_ALLOWED_CHANNELS, ScreeningResult, screen_attachments


LABELS = {
    "boss": "BOSS直聘",
    "51job": "前程无忧",
    "zhaopin": "智联招聘",
    "liepin": "猎聘",
    "campus_jobs": "应届生求职网",
    "campus_jysd": "校招投递（JYSD）",
    "moka": "Moka",
    "unknown": "未知",
    "missing": "缺失",
    "sender_domain": "发件域名",
    "subject_marker": "主题标记",
    "platform_domain": "平台域",
    "internal_domain": "企业域",
    "public_mail_domain": "公共邮箱域",
    "other_domain": "其他域",
    "boss_bracketed_application": "BOSS直聘括号标记＋应聘类用语",
    "campus_jysd_application": "JYSD发件域＋应聘类用语",
    "resume_term": "简历或履历",
    "application_term": "应聘或投递",
    "campus_term": "校招或应届",
    "recruitment_term": "招聘或面试",
    "report_or_contract": "报告或合同",
    "form_or_template": "表单或模板",
    "certificate_or_id": "证书或身份材料",
    "portfolio": "作品集",
    "announcement_or_meeting": "通知或会议",
    "contact_pattern": "疑似联系方式",
    "stored": "已保存",
    "unsupported": "格式不支持",
    "invalid": "无效",
    "too_large": "超限",
}
HEADERS = (
    ("原文件名", 49), ("打开附件", 13), ("格式", 9), ("来源渠道", 17), ("发件人类型", 15),
    ("邮件主题信号", 31), ("附件名称信号", 28), ("平台模板", 33), ("正文状态", 12),
    ("同封其他附件数", 16), ("其他附件状态", 25), ("其他附件名称信号", 28),
    ("渠道依据", 15), ("邮件 UID", 13), ("UIDVALIDITY", 14), ("MIME 部件", 13),
    ("大小（字节）", 14), ("本地完整路径", 63), ("附件 ID", 27),
    ("发件邮箱域名", 33),
)
SCREEN_REASONS = {
    "channel_template_attachment_match": "发件域、投递模板和附件格式符合规则",
    "source_channel_unknown": "来源渠道无法确认",
    "channel_not_allowed": "来源渠道不在白名单",
    "sender_domain_unverified": "缺少受支持的发件域证据",
    "application_template_unverified": "缺少投递邮件模板信号",
    "application_filename_unverified": "校招附件名称缺少应聘或投递信号",
    "attachment_not_supported": "附件格式或大小不符合规则",
}


def _labels(values: list[str]) -> str:
    return "、".join(LABELS[value] for value in values) or "—"


def _fill_review_sheet(sheet, rows: list[ReviewRow], reasons: dict[str, str] | None = None) -> None:
    headers = HEADERS if reasons is None else HEADERS[:2] + (("筛选依据", 38),) + HEADERS[2:]
    sheet.append([heading for heading, _ in headers])
    sheet.freeze_panes = "C2"
    sheet.sheet_view.showGridLines = False
    sheet.row_dimensions[1].height = 23
    body_font = Font(name="Microsoft YaHei", size=10, color="223244")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    link_font = Font(name="Microsoft YaHei", size=10, color="175998", underline="single")
    for cell, (_, width) in zip(sheet[1], headers):
        cell.font = header_font
        cell.fill = PatternFill("solid", fgColor="25415A")
        sheet.column_dimensions[cell.column_letter].width = width
    for row in rows:
        data = row.features
        mail, attachment, peers = data["mail"], data["attachment"], data["same_message"]
        peer_status = "、".join(f"{LABELS[key]} {count}" for key, count in sorted(peers["status_counts"].items()))
        values = [
            row.original_filename, "打开附件", attachment["format"].upper(),
            LABELS[mail["source_channel"]], LABELS[mail["sender_type"]],
            _labels(mail["subject_hits"]), _labels(attachment["filename_hits"]), _labels(mail["template_hits"]),
            LABELS[mail["body_status"]], peers["other_attachments"], peer_status or "—",
            _labels(peers["other_filename_hits"]), LABELS[mail["source_evidence"]],
            row.uid, row.uidvalidity, row.part_number, attachment["size_bytes"],
            str(row.local_path), data["attachment_id"], mail.get("sender_domain", ""),
        ]
        if reasons is not None:
            values.insert(2, SCREEN_REASONS[reasons[data["attachment_id"]]])
        sheet.append([
            ILLEGAL_CHARACTERS_RE.sub(lambda match: f"\\u{ord(match[0]):04x}", value)
            if isinstance(value, str) else value
            for value in values
        ])
        cells = sheet[sheet.max_row]
        for cell in cells:
            if isinstance(cell.value, str):
                cell.data_type = "s"
            cell.font = body_font
            cell.alignment = Alignment(vertical="center")
        cells[1].hyperlink = str(row.local_path)
        cells[1].font = link_font
        cells[-4].number_format = "#,##0"
    sheet.auto_filter.ref = sheet.dimensions


@contextmanager
def _staged_directory(output_dir: Path) -> Iterator[Path]:
    if output_dir.exists() or output_dir.is_symlink():
        raise FeatureInputError("FEATURE_OUTPUT_DIRECTORY_EXISTS")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".feature-export-", dir=output_dir.parent) as temp:
        staged = Path(temp) / "result"
        staged.mkdir()
        yield staged
        staged.rename(output_dir)


def export_features(output_dir: Path, rows: list[ReviewRow]) -> None:
    with _staged_directory(output_dir) as staged:
        with (staged / "features.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
            for row in rows:
                stream.write(json.dumps(row.features, ensure_ascii=False) + "\n")
        workbook = Workbook()
        try:
            sheet = workbook.active
            sheet.title = "附件特征"
            _fill_review_sheet(sheet, rows)
            workbook.save(staged / "附件特征核对.xlsx")
        finally:
            workbook.close()


def export_screening(output_dir: Path, results: list[ScreeningResult], allowed_channels: frozenset[str]) -> None:
    with _staged_directory(output_dir) as staged:
        with (staged / "screening.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
            for result in results:
                stream.write(json.dumps(result.as_record(allowed_channels), ensure_ascii=False) + "\n")
        workbook = Workbook()
        try:
            passed = workbook.active
            passed.title = "通过"
            excluded = workbook.create_sheet("排除")
            for sheet, decision in ((passed, "pass"), (excluded, "exclude")):
                selected = [result for result in results if result.decision == decision]
                reasons = {result.attachment.features["attachment_id"]: result.reason for result in selected}
                _fill_review_sheet(sheet, [result.attachment for result in selected], reasons)
                with (staged / f"{sheet.title}清单.jsonl").open("w", encoding="utf-8", newline="\n") as stream:
                    for result in selected:
                        stream.write(json.dumps({
                            **result.as_record(allowed_channels),
                            "original_filename": result.attachment.original_filename,
                            "local_path": str(result.attachment.local_path),
                        }, ensure_ascii=False) + "\n")
            workbook.save(staged / "附件渠道筛选核对.xlsx")
        finally:
            workbook.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从已采集邮件提取本地附件特征")
    parser.add_argument("--state-db", required=True, type=Path, help="邮件采集 SQLite，按只读方式打开")
    parser.add_argument("--review-files", required=True, type=Path, help="以原文件名保存的本地附件目录")
    parser.add_argument("--output-dir", required=True, type=Path, help="尚未存在的输出目录")
    parser.add_argument("--internal-domain", action="append", default=[], help="可重复指定的企业邮箱域")
    parser.add_argument("--screen", action="store_true", help="按渠道规则筛选，输出通过和排除清单")
    parser.add_argument(
        "--allow-channel", action="append", choices=tuple(PLATFORM_DOMAINS),
        help="可重复指定白名单渠道，默认 boss 和 campus_jysd",
    )
    args = parser.parse_args(argv)
    if args.allow_channel and not args.screen:
        parser.error("--allow-channel requires --screen")

    try:
        rows = build_features(args.state_db, args.review_files, internal_domains=tuple(args.internal_domain))
        if args.screen:
            allowed_channels = frozenset(args.allow_channel) if args.allow_channel else DEFAULT_ALLOWED_CHANNELS
            results = screen_attachments(rows, allowed_channels=allowed_channels)
            export_screening(args.output_dir, results, allowed_channels)
        else:
            export_features(args.output_dir, rows)
    except FeatureInputError as exc:
        print(exc, file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error):
        print("FEATURE_LOCAL_IO_FAILED", file=sys.stderr)
        return 1

    if args.screen:
        counts = Counter(result.decision for result in results)
        summary = {
            "attachments": len(results),
            "allowed_channels": sorted(allowed_channels),
            "passed": counts["pass"],
            "excluded": counts["exclude"],
            "reasons": dict(Counter(result.reason for result in results)),
        }
    else:
        summary = {
            "attachments": len(rows),
            "body_missing": sum(row.features["mail"]["body_status"] == "missing" for row in rows),
            "channels": dict(Counter(row.features["mail"]["source_channel"] for row in rows)),
            "template_hits": dict(Counter(hit for row in rows for hit in row.features["mail"]["template_hits"])),
        }
    print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
