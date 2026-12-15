"""Deterministic Markdown and Excel views of the same reviewed inputs."""

from dataclasses import dataclass
from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile

from openpyxl import Workbook
from openpyxl.utils import get_column_letter

from .approval_workbook import _page, _quote, _section, _text
from .contracts import PolicyEvidenceError, canonical_json, sha256_json
from .policy_v2_issues import issue_bucket, issue_counts
from .policy_v2_review import build_v2_review_template

_PURPOSE = {"developer_experiment": "开发实验复核", "business_approval": "正式业务审批"}
_CHANNELS = {"resume": "简历核验", "interview": "面试核实", "document": "材料查验"}
_LEVELS = {None: "待定", "must": "必需", "preferred": "优先"}
_LOGIC = {"and": "均需满足（AND）", "or": "满足其一（OR）"}
_ISSUE_LABELS = {"business": "业务待确认", "system": "系统欠项", "guidance": "复核提示"}


@dataclass(frozen=True)
class Section:
    sheet: str
    title: str
    columns: tuple[str, ...]
    rows: list[tuple]


def _show(value):
    if value is None:
        return "—"
    if isinstance(value, (dict, list)):
        return canonical_json(value)
    return str(value)


def _refs(values):
    return "\n".join(f"{ref['source_id']} [{ref['start']}, {ref['end']}) {_quote(ref)}" for ref in values)


def _source_manifest(sources):
    return [f"{source['source_id']} · {source['kind']} · {source['content_sha256']}" for source in sources]


def build_review_view(draft, jd_ir, validation, *, review_kind):
    template = build_v2_review_template(draft, jd_ir, validation, review_kind=review_kind)
    binding = {key: template[key] for key in (
        "policy_id", "draft_id", "draft_sha256", "jd_ir_ref", "evidence_guidelines_ref", "validation_sha256", "review_kind",
    )}
    issues = draft["issues"]
    counts = issue_counts(issues)
    criteria = draft["proposed_criteria"]
    hard, red = set(draft["proposed_hard_filter_ids"]), set(draft["proposed_red_line_ids"])
    bases = {row["criterion_id"]: row for row in draft["build_provenance"]["criterion_basis"]}
    group_basis = {row["ir_group_id"]: row for row in draft["build_provenance"]["group_basis"]}
    mapping = {}
    for row in bases.values():
        for rid in row["requirement_ids"]:
            mapping.setdefault(rid, []).append(row["criterion_id"])
    description = draft["proposed_description"]
    overview = [
        ("岗位", draft["role_name"]), ("画像", draft["profile_id"]), ("部门", draft["department"]),
        ("本次用途", _PURPOSE[review_kind]), ("状态", "待复核，草稿"),
        ("草稿 Schema", draft["schema_version"]), ("基准版本", draft["base_version"]),
        ("Policy ID", draft["policy_id"]), ("草稿 ID", draft["draft_id"]), ("草稿 SHA-256", draft["draft_sha256"]),
        ("JD IR ID", jd_ir["ir_id"]), ("JD IR SHA-256", jd_ir["ir_sha256"]),
        ("校验报告 SHA-256", binding["validation_sha256"]),
        ("证据规范", draft["evidence_guidelines_ref"]["version"]),
        ("规范 SHA-256", draft["evidence_guidelines_ref"]["sha256"]),
        ("逻辑请求数", validation.get("logical_requests")), ("来源", "\n".join(_source_manifest(draft["sources"]))),
        ("岗位描述", description["text"] if description else None),
        ("描述原文", _refs(description["source_refs"]) if description else None),
        ("问题统计", " / ".join(f"{_ISSUE_LABELS[key]} {count} 项" for key, count in counts.items())),
    ]
    sections = [
        Section("岗位概览", "岗位信息与版本", ("项目", "内容"), overview),
        Section("岗位概览", "业务挑战", ("挑战", "IR 单元", "原文"), [
            (row["text"], "、".join(row["requirement_ids"]), _refs(row["source_refs"]))
            for row in draft["proposed_business_challenge"]
        ]),
        Section("岗位概览", "待复核事项", ("问题 ID", "级别", "类型", "说明", "关联 ID", "原文"), [
            (row["issue_id"], _ISSUE_LABELS[issue_bucket(row)], row["kind"], row["message"],
             "、".join(row["related_ids"]), _refs(row["source_refs"])) for row in issues
        ]),
        Section("核心判据", "核心判据和索引", ("判据 ID", "名称", "完整定义", "分类", "重要程度", "硬门槛", "红线",
                                            "核验渠道", "IR 单元", "组合", "原文", "复核状态", "证据标准关联"), [
            (row["criterion_id"], row["name"], row["definition"], row["dimension"], _LEVELS[row["level"]],
             "是" if row["criterion_id"] in hard else "否", "是" if row["criterion_id"] in red else "否",
             "、".join(_CHANNELS[method] for method in row["verification_methods"]) or "待定",
             "、".join(bases[row["criterion_id"]]["requirement_ids"]), row["group_id"], _refs(row["source_refs"]),
             "待复核", row["criterion_id"]) for row in criteria
        ]),
        Section("核心判据", "原文逻辑组合", ("组合 ID", "逻辑", "判据 ID", "原文", "组合说明"), [
            (row["group_id"], _LOGIC[row["operator"]], "、".join(row["criterion_ids"]), _refs(row["source_refs"]),
             row["rationale"]) for row in draft["proposed_groups"]
        ]),
        Section("核心判据", "待确认的排除提案", ("排除 ID", "理由", "IR 单元", "原文"), [
            (record["exclusion_id"], row["reason"], "、".join(row["requirement_ids"]), _refs(row["source_refs"]))
            for row, record in zip(draft["proposed_exclusions"], template["exclusion_decisions"])
        ]),
        Section("证据标准", "三项证据标准与原文", ("判据 ID", "名称", "必要事实", "部分支撑", "反证条件", "原文"), [
            (row["criterion_id"], row["name"], "\n".join(standard.get("required_facts", [])) or "待补充",
             standard.get("partial_rule", "待补充"), standard.get("contradiction_rule", "待补充"),
             _refs(row["source_refs"])) for row in criteria for standard in [row["evidence_standard"] or {}]
        ]),
        Section("JD 拆解对照", "JD IR 语义单元与判据", (
            "IR 单元", "类型", "原文", "主体", "谓词", "对象", "限定", "条件", "原文程度", "方向",
            "保留信息", "IR 组合", "对应判据 ID", "问题 ID",
        ), [
            (row["requirement_id"], row["clause_type"], _refs(row["source_refs"]), row["subject"], row["predicate"],
             row["object"], row["qualifiers"], row["conditions"], row["explicit_level"], row["polarity"],
             row["residual_information"], "、".join(row["logic_refs"]), "、".join(mapping.get(row["requirement_id"], [])),
             "、".join(row["issue_ids"])) for row in jd_ir["requirements"]
        ]),
        Section("JD 拆解对照", "JD IR 逻辑和去向", ("IR 组合", "逻辑", "IR 成员", "限定", "条件", "原文", "Policy 去向"), [
            (row["group_id"], _LOGIC[row["operator"]], "、".join(row["member_ids"]), row["qualifiers"],
             row["conditions"], _refs(row["source_refs"]), group_basis.get(row["group_id"]))
            for row in jd_ir["logic_groups"]
        ]),
        Section("JD 拆解对照", "原文条款覆盖", ("条款 ID", "去向", "目标 ID", "说明", "原文"), [
            (row["clause_id"], row["disposition"], "、".join(row["target_ids"]), row["reason"], _refs([row["source_ref"]]))
            for row in jd_ir["coverage"]
        ] + [
            (row["clause_id"], row["disposition"], row["issue_id"], row["reason"], "已隔离的敏感原文")
            for row in jd_ir["isolated_coverage"]
        ]),
        Section("岗位概览", "复核与冻结", ("动作", "说明"), [
            ("批准", "使用 ReviewDecision JSON 逐项确认，或明确集中确认全部提案。"),
            ("阻塞问题", "为每个问题记录处理结果和具体理由；未解决的阻塞问题不能冻结。"),
            ("修订或补录", "在 JSON 的 changes 中填写修改，用 policy review-revise 生成新草稿并重新确认。"),
            ("冻结", "按材料标注的用途冻结；正式业务审批须填写授权记录。"),
        ]),
    ]
    refs = [ref for rows in (criteria, draft["proposed_groups"], draft["proposed_exclusions"],
                             draft["proposed_business_challenge"], issues, jd_ir["requirements"], jd_ir["logic_groups"])
            for row in rows for ref in row["source_refs"]]
    refs.extend(row["source_ref"] for row in jd_ir["coverage"])
    if description:
        refs.extend(description["source_refs"])
    source_refs = list({(ref["source_id"], ref["start"], ref["end"]): ref for ref in refs}.values())
    return binding, sections, source_refs


_HINT = "两份材料由同一份草稿、JD IR 和校验报告生成。请用 ReviewDecision JSON 确认；Excel 仅供查看。"


def _md(value):
    text = escape(_show(value), quote=False).replace("|", "&#124;")
    return "".join(f"&#{ord(char)};" if char in "\\`*_[]!~" else char for char in text).replace("\n", "<br>")


def render_review_markdown(view) -> str:
    _, sections, _ = view
    lines = ["# Policy 2.0 复核材料", "", _HINT]
    for section in sections:
        lines.extend(("", f"## {section.title}", "", "| " + " | ".join(section.columns) + " |",
                      "| " + " | ".join("---" for _ in section.columns) + " |"))
        lines.extend("| " + " | ".join(_md(value) for value in row) + " |" for row in section.rows)
    return "\n".join(lines) + "\n"


def build_review_excel(view) -> Workbook:
    binding, sections, source_refs = view
    book = Workbook()
    book.remove(book.active)
    sheets = {}
    for section in sections:
        widths = tuple(58 if col in ("原文", "完整定义", "限定", "必要事实", "部分支撑", "反证条件") else 24
                       for col in section.columns)
        if section.sheet not in sheets:
            sheets[section.sheet] = _page(book, section.sheet, _HINT, widths, freeze="B6")
        sheet = sheets[section.sheet]
        for col, width in enumerate(widths, 1):
            name = get_column_letter(col)
            sheet.column_dimensions[name].width = max(sheet.column_dimensions[name].width, width)
        # Excel cannot exceed 409 points per row. Long texts continue in rows
        # below the same record, instead of being truncated by the cell limit.
        rows = []
        for entry in section.rows:
            texts = [_show(value) for value in entry]
            line_widths = [max(8, int(width * 0.48)) for width in widths]
            slices = [[piece[offset:offset + limit] for piece in text.splitlines(keepends=True)
                       for offset in range(0, len(piece), limit)] for text, limit in zip(texts, line_widths)]
            count = max(1, max((len(chunks) + 19) // 20 for chunks in slices))
            rows.extend(tuple("".join(chunks[index * 20:(index + 1) * 20]) for chunks in slices)
                        for index in range(count))
        start = _section(sheet, section.title, section.columns, rows, filter_rows=section.title == "核心判据和索引")
        for index, row in enumerate(rows, start + 2):
            lines = max(sum(max(1, (len(piece) + max(8, int(width * 0.55)) - 1) // max(8, int(width * 0.55)))
                            for piece in value.split("\n")) for value, width in zip(row, widths))
            sheet.row_dimensions[index].height = min(409, max(28, lines * 15 + 8))
    bind = book.create_sheet("_binding")
    for index, (key, value) in enumerate(binding.items(), 1):
        _text(bind.cell(index, 1), key)
        _text(bind.cell(index, 2), _show(value))
    bind.sheet_state = "hidden"
    source_index = book.create_sheet("_source_index")
    source_index.append(["source_id", "source_hash", "start", "end", "quote"])
    for index, ref in enumerate(source_refs, 2):
        for col, value in enumerate((ref["source_id"], ref["source_hash"], ref["start"], ref["end"], _quote(ref)), 1):
            _text(source_index.cell(index, col), value)
    for index, section in enumerate(sections, 1):
        _text(source_index.cell(index, 7), section.title)
        _text(source_index.cell(index, 8), sha256_json(section.rows))
    source_index.sheet_state = "hidden"
    return book


def export_v2_review(draft, jd_ir, validation, *, review_kind, output_dir) -> dict:
    view = build_review_view(draft, jd_ir, validation, review_kind=review_kind)
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    markdown, workbook = directory / "review.md", directory / "review.xlsx"
    if markdown.exists() or workbook.exists():
        raise PolicyEvidenceError("VERSION_CONFLICT", "复核材料已存在，请选择新的输出目录")
    book = build_review_excel(view)
    created = []
    try:
        with NamedTemporaryFile(dir=directory, suffix=".xlsx") as data:
            book.save(data)
            data.seek(0)
            with workbook.open("xb") as out:
                created.append(workbook)
                out.write(data.read())
        with markdown.open("x", encoding="utf-8", newline="\n") as handle:
            created.append(markdown)
            handle.write(render_review_markdown(view))
    except BaseException:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    finally:
        book.close()
    return {"markdown": str(markdown), "excel": str(workbook), "binding": view[0]}
