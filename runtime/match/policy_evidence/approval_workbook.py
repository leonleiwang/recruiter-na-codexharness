"""将已校验的 Policy 草稿转成业务人员可填写的 Excel 审批表。"""

from collections.abc import Mapping
from typing import Any

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.worksheet.hyperlink import Hyperlink

from .alternatives import OR_REVIEW_KINDS, classify_alternatives
from .contracts import FULL_POLICY_DRAFT_SCHEMA_VERSION, validate_policy_draft
from .source import contains_sensitive_text

_KEEP = "沿用预填"
_FOCUS = "重点核对"
_ACTIONS = (_KEEP, _FOCUS, "通过", "修改", "排除")
_ISSUE_GUIDANCE = {
    "missing_or_group": "核对是否满足其一。拆成多条时补建组合，单条已完整覆盖时写明。",
    "uncovered_clause": "确认原文是否属于岗位要求。补充判据，或说明为何排除。",
    "sensitive_content_filtered": "本地回查已过滤的内容，写明处理意见。",
    "ambiguity": "按本岗实际口径补充结论，需要调整时同步修改对应判据。",
}
_LEVEL = {"must": "必需", "preferred": "偏好", "unknown": "待定"}
_MODE = {
    "hard_gate": "硬门槛", "resume_evidence": "简历核验", "interview_verify": "面试核实",
    "preference": "加分项", "unresolved": "待定",
}
_DIMENSION = {"capability": "能力", "experience": "经验", "qualification": "资格", "other": "其他", "trait": "特质"}
_OPERATOR = {"and": "均需满足", "or": "满足其一", "unresolved": "待定"}
_SOURCE = {"jd": "JD", "profile": "岗位画像", "human_amendment": "人工补充"}
_KIND = {
    "work_claim": "工作经历", "project_claim": "项目经历", "knowledge_claim": "知识自述",
    "learning": "学习经历", "intent": "意向", "other": "其他",
}
_RELATION = {
    "direct": "直接支撑", "partial": "部分支撑", "related": "仅相关", "contradictory": "反证",
    "irrelevant": "无关", "uncertain": "待核实",
}
_HEADER = PatternFill("solid", fgColor="FF24465D")
_EDIT = PatternFill("solid", fgColor="FFFFEDAD")
_ALT = PatternFill("solid", fgColor="FFF0F5F8")


def _text(cell, value):
    cell.value = value
    if isinstance(value, str):
        cell.data_type = "s"  # 所有来源及模型文字均按文本保存。


def _page(book, title, hint, widths, *, freeze="A4"):
    sheet = book.create_sheet(title)
    sheet.sheet_view.showGridLines = False
    sheet.sheet_view.zoomScale = 100 if len(widths) == 2 else 90
    sheet.freeze_panes = freeze
    for col, width in enumerate(widths, 1):
        sheet.column_dimensions[get_column_letter(col)].width = width
    for row, value in ((1, title), (2, hint)):
        sheet.merge_cells(start_row=row, start_column=1, end_row=row, end_column=len(widths))
        cell = sheet.cell(row, 1)
        _text(cell, value)
        cell.font = Font(name="Microsoft YaHei", bold=row == 1, size=18 if row == 1 else 10, color="24465D")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
        sheet.row_dimensions[row].height = 30
    return sheet


def _link(cell, label, sheet, row=1):
    _text(cell, label)
    cell.hyperlink = Hyperlink(ref=cell.coordinate, location=f"'{sheet.title}'!A{row}", display=label)
    cell.font = Font(name="Microsoft YaHei", bold=True, color="13638A", underline="single")


def _section(sheet, title, headers, rows, *, editable=(), original=(), dropdowns=None, filter_rows=False, start=None):
    start = start or max(4, sheet.max_row + 2)
    sheet.merge_cells(start_row=start, start_column=1, end_row=start, end_column=len(headers))
    section = sheet.cell(start, 1, title)
    section.fill = _ALT
    section.font = Font(name="Microsoft YaHei", size=12, bold=True, color="24465D")
    section.alignment = Alignment(vertical="center")
    sheet.row_dimensions[start].height = 26
    for col, header in enumerate(headers, 1):
        cell = sheet.cell(start + 1, col, header)
        cell.fill = _HEADER
        cell.font = Font(name="Microsoft YaHei", bold=True, color="FFFFFF")
        cell.alignment = Alignment(vertical="center", wrap_text=True)
    sheet.row_dimensions[start + 1].height = 25
    for row_number, row in enumerate(rows, start + 2):
        lines = 1
        for col, value in enumerate(row, 1):
            cell = sheet.cell(row_number, col)
            _text(cell, value)
            cell.font = Font(name="Microsoft YaHei", size=10, color="243A48")
            cell.alignment = Alignment(vertical="top", wrap_text=True)
            if col in editable:
                cell.fill = _EDIT
                if value in (_FOCUS, "待人工处理"):
                    cell.font = Font(name="Microsoft YaHei", size=10, bold=True, color="9C3C12")
            elif row_number % 2 == 0:
                cell.fill = _ALT
            if col in original and value:
                cell.comment = Comment(f"模型草稿原值\n{value}", "Policy 草稿", width=360, height=140)
            width = max(int(sheet.column_dimensions[get_column_letter(col)].width) // 2, 5)
            lines = max(lines, sum(max(1, (len(part) + width - 1) // width) for part in str(value or "").split("\n")))
        sheet.row_dimensions[row_number].height = max(28, min(175, 16 * lines + 8))
    if not rows:
        _text(sheet.cell(start + 2, 1), "本次草稿无此项")
    else:
        end = start + 1 + len(rows)
        if filter_rows:
            sheet.auto_filter.ref = f"A{start + 1}:{get_column_letter(len(headers))}{end}"
        for col, choices in (dropdowns or {}).items():
            rule = DataValidation(type="list", formula1='"' + ",".join(choices) + '"', allow_blank=True,
                                  showErrorMessage=True, errorTitle="请选择下拉选项", error="请从下拉菜单选择。")
            sheet.add_data_validation(rule)
            letter = get_column_letter(col)
            rule.add(f"{letter}{start + 2}:{letter}{end}")
    return start


def _quote(ref):
    quote = ref["quote"]
    return "〔含个人信息，已隐藏〕" if contains_sensitive_text(quote) else quote


def _issue_text(message):
    for section, label in (("responsibility", "岗位职责"), ("requirement", "任职要求"), ("unspecified", "未标章节")):
        message = message.replace(f"（section={section}）", f"（{label}）")
    return message


def _overlaps(ref, citation):
    return (
        ref["source_id"] == citation["source_id"]
        and ref["start"] < citation["end"] and citation["start"] < ref["end"]
    )


def _related_criterion(issue, criteria):
    refs = issue["source_refs"]
    if not refs or issue["kind"] in (*OR_REVIEW_KINDS, "uncovered_clause", "sensitive_content_filtered"):
        return None
    ref_keys = {(ref["source_id"], ref["start"], ref["end"]) for ref in refs}
    exact = [
        row["criterion_id"] for row in criteria
        if ref_keys.issubset((ref["source_id"], ref["start"], ref["end"]) for ref in row["source_refs"])
    ]
    if exact:
        return exact[0] if len(exact) == 1 else None
    candidates = [
        row["criterion_id"]
        for row in criteria
        if all(
            any(_overlaps(ref, citation) for citation in row["source_refs"])
            for ref in refs
        )
    ]
    return candidates[0] if len(candidates) == 1 else None


def build_policy_review_workbook(draft: Mapping[str, Any]) -> Workbook:
    draft = validate_policy_draft(draft)
    book = Workbook()
    book.remove(book.active)
    full = draft["schema_version"] == FULL_POLICY_DRAFT_SCHEMA_VERSION
    criteria, groups, issues = (draft[key] for key in ("proposed_criteria", "proposed_groups", "issues"))
    names = {row["criterion_id"]: row["name"] for row in criteria}
    labels = {key: f"C{idx:02d}" for idx, key in enumerate(names, 1)}
    group_labels = {row["group_id"]: f"G{idx:02d}" for idx, row in enumerate(groups, 1)}
    issue_labels = {row["issue_id"]: f"I{idx:02d}" for idx, row in enumerate(issues, 1)}
    sources_by_id = {row["source_id"]: row for row in draft["sources"]}
    indexed = {*draft.get("proposed_hard_filter_ids", ()), *draft.get("proposed_red_line_ids", ())}
    refs = []
    criterion_issues = {}
    combination_issues = []
    other_issues = []
    for issue in issues:
        criterion_id = _related_criterion(issue, criteria)
        if criterion_id is not None:
            criterion_issues.setdefault(criterion_id, []).append(issue)
        elif issue["kind"] in OR_REVIEW_KINDS:
            combination_issues.append(issue)
        else:
            other_issues.append(issue)

    def source_text(key, source_refs):
        lines = []
        for ref in source_refs:
            source = sources_by_id[ref["source_id"]]
            kind = _SOURCE[source["kind"]]
            line = source["content"].count("\n", 0, ref["start"]) + 1
            quote = _quote(ref)
            refs.append((key, kind, quote, ref["start"], ref["end"], ref["source_id"]))
            lines.append(f"【{kind} 第 {line} 行】{quote}")
        return "\n".join(lines)

    def issue_row(issue, guidance):
        key = issue_labels[issue["issue_id"]]
        source_refs = issue["source_refs"]
        return (key, _issue_text(issue["message"]), "待人工处理", None, source_text(key, source_refs),
                guidance, "\n".join(_quote(ref) for ref in source_refs))

    def issue_section(sheet, title, rows, *, actions=(), show_related=False):
        choices = ("待人工处理", *actions, "排除来源要求")
        headers = ("编号", "待确认事项", "处理动作", "人工处理说明", "原文依据", "建议核对方式", "调整后原文依据")
        if show_related:
            headers = (*headers[:2], "关联判据（引自同段）", *headers[2:])
        action_column = 4 if show_related else 3
        last_column = len(headers)
        return _section(sheet, title, headers, rows, editable=(action_column, action_column + 1, last_column),
                        original=(last_column,), dropdowns={action_column: choices})

    guide = _page(book, "审批导览", "先确认岗位口径，再逐条审判据，完成待办后回本页签署。", (27, 68, 23, 34, 30, 32, 30, 28))
    context = _page(book, "岗位与门槛", "先核对门槛和组合。单条判据可以表达「满足其一」，跨判据时才填写新增组合。",
                    (22, 29, 27, 24, 31, 35, 49, 34, 30))
    review = _page(book, "判据与证据", "逐条核对重要程度、核验方式和证据标准。点判据右侧的待办编号可跳到处理位置。",
                   (13, 27, 16, 15, 17, 43, 54, 35, 22), freeze="C4")

    _section(guide, "从这里开始", ("项目", "说明"), [
        ("岗位", draft["role_name"]), ("部门", draft["department"]),
        ("起草方式", "离线固定草稿输入" if draft["build_provenance"]["provider"] == "offline" else "模型起草"),
        ("审核范围", f"{len(criteria)} 条判据、{len(groups)} 个组合、{len(issues)} 项待办"),
        ("审核顺序", "点击下方步骤，或按页签从左往右审阅。"),
        ("1. 岗位与门槛", "确认岗位背景、硬条件、红线和组合关系。重点核对学历、年限等可能直接影响筛选的要求。"),
        ("2. 判据与证据", "逐条确认重要程度、核验方式和证据标准；沿判据右侧链接处理相关问题。"),
        ("3. 回首页签署", "处理首页例外，按需补充遗漏判据，确认各处口径已落实后填写审核人和日期。"),
        ("怎样填写", "黄色格可修改。认可的常规条目可沿用预填。修改或排除时写理由，有变化的原文依据请粘贴逐字引文。"),
        ("怎样对照", "原文引用就近显示。把鼠标停在单元格备注标记处可查看模型原建议。"),
        ("待办分布", f"判据 {sum(map(len, criterion_issues.values()))} 项，组合 {len(combination_issues)} 项，首页例外 {len(other_issues)} 项。"),
        ("尚未选择处理动作", None),
        ("保存审批", "保存填写后的 Excel。系统导入与冻结将在后续阶段接入。"),
    ], start=4)
    for row, sheet in enumerate((context, review), 11):
        _link(guide.cell(row, 1), guide.cell(row, 1).value, sheet)
        _link(sheet["A3"], "返回导览", guide)
    _link(context["C3"], "下一步 · 审判据", review)

    if full:
        backgrounds = []
        for key, label in (("description", "岗位描述"), ("business_challenge", "业务挑战")):
            item = draft[f"proposed_{key}"] or {}
            sources = item.get("source_refs", ())
            backgrounds.append((label, item.get("text"), _KEEP, None, source_text(key, sources),
                                "\n".join(_quote(ref) for ref in sources)))
        _section(context, "岗位背景", ("项目", "拟确认内容", "审批动作", "审批理由", "原文依据", "调整后引文"),
                 backgrounds, editable=(2, 3, 4, 6), original=(2, 6), dropdowns={3: _ACTIONS})
        indexes = []
        for key, label in (("hard_filter", "硬条件"), ("red_line", "红线")):
            cids = draft[f"proposed_{key}_ids"]
            indexes.append((label, "\n".join(f"{labels[cid]}｜{names[cid]}" for cid in cids) or "无",
                            _FOCUS if cids else _KEEP, "\n".join(labels[cid] for cid in cids), None))
        _section(context, "硬条件与红线", ("项目", "模型建议", "审批动作", "最终判据编号", "调整理由"),
                 indexes, editable=(3, 4, 5), original=(4,), dropdowns={3: _ACTIONS[:-1]})
    _section(context, "组合关系", ("编号", "拟确认关系", "审批动作", "最终成员编号", "组合说明",
                                  "模型建议成员", "原文依据", "调整后引文", "调整理由"), [
        (group_labels[row["group_id"]], _OPERATOR[row["operator"]],
         _FOCUS if row["operator"] in ("or", "unresolved") else _KEEP,
         "\n".join(labels[cid] for cid in row["criterion_ids"]), row["rationale"],
         "\n".join(f"{labels[cid]}｜{names[cid]}" for cid in row["criterion_ids"]),
         source_text(group_labels[row["group_id"]], row["source_refs"]),
         "\n".join(_quote(ref) for ref in row["source_refs"]), None)
        for row in groups
    ], editable=(2, 3, 4, 5, 8, 9), original=(2, 4, 5, 8),
        dropdowns={2: ("均需满足", "满足其一"), 3: _ACTIONS})
    added_combinations = _section(context, "新增组合关系", (
        "新增编号", "关联待办编号", "组合关系", "成员判据编号", "组合说明", "新增理由", "对应 JD 原文",
    ), [(f"N{i:02d}", None, None, None, None, None, None)
        for i in range(1, max(4, len(combination_issues)) + 1)],
        editable=range(2, 8), dropdowns={3: ("均需满足", "满足其一")})
    combination_rows = []
    for issue in combination_issues:
        classified = (
            classify_alternatives(issue["source_refs"][0], criteria, groups)
            if issue["kind"] != "missing_or_group" and issue["source_refs"] else None
        )
        related = [
            f"{labels[row['criterion_id']]}｜{row['name']}"
            for row in criteria
            if any(_overlaps(ref, citation) for ref in issue["source_refs"] for citation in row["source_refs"])
        ]
        prefill = None
        if classified:
            kind, _, members, choices = classified
            related = [f"{labels[cid]}｜{names[cid]}" for cid in members]
            member_labels = "、".join(labels[cid] for cid in members)
            if kind == "single_criterion_or":
                message = "已预填单条判据的「满足其一」口径，待 HR 确认。"
                prefill = f"{member_labels}：{'、'.join(choices)}，满足其一。"
                guidance = "认可后选择「按单条判据处理」。原文及替代项已填入判据和证据标准。"
            else:
                group = next(row for row in groups if row["operator"] == "or" and row["criterion_ids"] == members)
                message = "模型已提出跨判据 OR 组合，待 HR 确认成员。"
                prefill = f"{group_labels[group['group_id']]}：{member_labels} 满足其一。"
                guidance = "核对实际互为替代的成员。认可后选择「按组合处理」，沿用上方已有组合。"
        elif len(related) == 1:
            message = "原文含「或」，目前关联 1 条判据。请核对判据内部的二选一口径。"
            guidance = (
                "若这一条涵盖了所有选项，请选「按单条判据处理」，写明判据编号和哪些情形满足其一。"
                "顺带核对定义和证据标准是否都承认这些选项。无需填写新增组合。"
            )
        elif related:
            message = f"原文含「或」，同段关联 {len(related)} 条判据。请核对哪些选项真正互为替代。"
            guidance = (
                "若「或」仅发生在其中一条判据内，请选「按单条判据处理」，写明编号和范围。"
                "若选项分属两条或更多判据，在上方建立组合并选「按组合处理」，本行注明组合编号。"
            )
        else:
            message = "原文含「或」，目前没有关联判据。请确认是否需要补充评估要求。"
            guidance = "如需评估，先补充判据。可在单条中写明替代选项，或对多条替代判据建立组合。"
        data = issue_row(issue, guidance)
        combination_rows.append((data[0], message, "\n".join(related) or "这段原文没有关联判据",
                                 data[2], prefill, *data[4:]))
    combinations_start = issue_section(context, "组合待办", combination_rows,
                                       actions=("按单条判据处理", "按组合处理"), show_related=True)
    for row_number, issue in enumerate(combination_issues, combinations_start + 2):
        context.cell(row_number, 2).comment = Comment(issue["message"], "原始草稿待办", width=380, height=110)
    if combination_issues:
        _link(context["F3"], "跳到组合待办", context, combinations_start)
    if not full:
        _section(context, "草稿范围", ("版本说明", "范围"), [
            ("基础版草稿", "本草稿版本包含判据、组合与待办。岗位背景、硬条件及红线属于完整版本字段。"),
        ])

    criteria_start = _section(review, "逐条判据",
             ("编号", "拟确认名称", "审批动作", "重要程度", "核验方式", "拟确认要求", "原文依据", "审批理由", "相关待办"), [
        (labels[row["criterion_id"]], row["name"],
         _FOCUS if row["criterion_id"] in indexed or row["criterion_id"] in criterion_issues or row["level"] == "unknown"
         or row["decision_mode"] in ("hard_gate", "unresolved") else _KEEP,
         _LEVEL[row["level"]], _MODE[row["decision_mode"]], row["definition"],
         source_text(labels[row["criterion_id"]], row["source_refs"]), None, None)
        for row in criteria
    ], editable=(2, 3, 4, 5, 6, 8), original=(2, 4, 5, 6), filter_rows=True,
        dropdowns={3: _ACTIONS, 4: ("必需", "偏好"), 5: tuple(_MODE.values())[:-1]})
    linked_rows = []
    offsets = {}
    for row in criteria:
        cid = row["criterion_id"]
        linked = criterion_issues.get(cid, ())
        if linked:
            offsets[cid] = len(linked_rows)
        for issue in linked:
            guidance = (
                f"{labels[cid]}｜{row['name']}。若已在判据写明处理结果，选择「按判据处理」；"
                "如仍需说明业务口径，在本行填写结论并同步修改判据。"
            )
            linked_rows.append(issue_row(issue, guidance))
    linked_start = issue_section(review, "判据待办", linked_rows, actions=("已解决", "按判据处理"))
    for row_number, row in enumerate(criteria, criteria_start + 2):
        cid = row["criterion_id"]
        if cid in offsets:
            issues_for_row = criterion_issues[cid]
            issue_row_number = linked_start + 2 + offsets[cid]
            item_ids = "、".join(issue_labels[issue["issue_id"]] for issue in issues_for_row)
            _link(review.cell(row_number, 9), item_ids, review, issue_row_number)
            for index, issue in enumerate(issues_for_row, issue_row_number):
                _link(review.cell(index, 1), issue_labels[issue["issue_id"]], review, row_number)
    evidence_start = _section(review, "证据标准",
             ("编号", "必须事实", "直接支撑", "部分支撑", "反证", "接受材料", "仅相关", "示例"), [
        (labels[row["criterion_id"]], "\n".join(std["required_facts"]), std["direct_rule"], std["partial_rule"],
         std["contradiction_rule"], "、".join(_KIND[kind] for kind in std["allowed_evidence_kinds"]),
         std["related_rule"], "\n".join(f'{_RELATION[ex["relation"]]}｜{ex["text"]}｜{ex["rationale"]}' for ex in std["examples"]))
        for row in criteria for std in (row["evidence_standard"],)
    ], editable=range(2, 9), original=range(2, 9))
    details_start = _section(review, "判据细节",
             ("编号", "类别", "核心动作", "作用对象", "组合编号", "限定条件", "调整后原文依据"), [
        (labels[row["criterion_id"]], _DIMENSION[row["dimension"]], row["action"], row["object"],
         group_labels.get(row["group_id"]), "\n".join(row["qualifiers"]),
         "\n".join(_quote(ref) for ref in row["source_refs"]))
        for row in criteria
    ], editable=(2, 3, 4, 6, 7), original=(2, 3, 4, 6, 7), dropdowns={2: tuple(_DIMENSION.values())})
    _link(review["F3"], "跳到逐条判据", review, criteria_start)
    _link(review["G3"], "跳到证据标准", review, evidence_start)
    _link(review["H3"], "跳到判据细节", review, details_start)

    def exception_guidance(issue):
        if issue["kind"] == "uncovered_clause" and len(issue["source_refs"]) == 1:
            ref = issue["source_refs"][0]
            source = sources_by_id[ref["source_id"]]
            if (
                source["kind"] == "jd" and not source["content"][:ref["start"]].strip()
                and ref["quote"].strip() == (draft["role_name"] or "").strip()
            ):
                return "这段原文与岗位标题一致，建议人工确认是否排除；标题无需补成判据。"
        return _ISSUE_GUIDANCE.get(issue["kind"], "核对原文后填写处理意见。")

    other_start = issue_section(guide, "无法归属的待办", [
        issue_row(issue, exception_guidance(issue)) for issue in other_issues
    ], actions=("已解决",))
    if other_issues:
        _link(guide["C3"], "查看首页例外", guide, other_start)
    added = _section(guide, "补充遗漏的判据", ("名称", "定义", "重要程度", "核验方式", "类别",
                     "新增理由", "原文依据", "证据标准"),
                     [(None,) * 8 for _ in range(6)], editable=range(1, 9),
                     dropdowns={3: ("必需", "偏好"), 4: tuple(_MODE.values())[:-1], 5: tuple(_DIMENSION.values())})
    signature = _section(guide, "审核人签署", ("项目", "填写"), [
        ("审核人", None), ("审核日期", None), ("整表人工确认", "待人工确认"),
    ], editable=(2,))
    confirm = DataValidation(type="list", formula1='"待人工确认,人工已确认"', showErrorMessage=True)
    guide.add_data_validation(confirm)
    confirm.add(f"B{signature + 4}")
    _link(guide["A13"], guide["A13"].value, guide, signature)
    _link(guide["F3"], "补充判据", guide, added)
    _link(guide["H3"], "跳到签署", guide, signature)
    _link(context["H3"], "新增组合关系", context, added_combinations)
    _link(review["C3"], "回首页核对与签署", guide)

    counts = []
    for sheet, start, size, column in (
        (context, combinations_start, len(combination_issues), "D"),
        (review, linked_start, len(linked_rows), "C"),
        (guide, other_start, len(other_issues), "C"),
    ):
        if size:
            start_row = start + 2
            cells = f"'{sheet.title}'!{column}{start_row}:{column}{start_row + size - 1}"
            counts.extend((f'COUNTIF({cells},"待人工处理")', f"COUNTBLANK({cells})"))
    guide["B17"] = "=" + "+".join(counts) if counts else 0

    trace = book.create_sheet("_原文索引")
    trace.append(("条目编号", "来源", "引文", "起始位置", "结束位置", "来源编号"))
    for row, ref in enumerate(refs, 2):
        for col, value in enumerate(ref, 1):
            _text(trace.cell(row, col), value)
    trace.sheet_state = "veryHidden"
    meta = book.create_sheet("_草稿绑定")
    binding = {
        "workbook_version": "match-policy-approval-xlsx/1.6",
        **{key: draft[key] for key in ("schema_version", "draft_id", "draft_sha256", "policy_id", "role_id", "profile_id", "base_version")},
        **{label: key for mapping in (labels, group_labels, issue_labels) for key, label in mapping.items()},
        **{f"关联:{issue_labels[issue['issue_id']]}": labels[cid]
           for cid, linked in criterion_issues.items() for issue in linked},
    }
    for idx, (key, value) in enumerate(binding.items(), 1):
        _text(meta.cell(idx, 1), key)
        _text(meta.cell(idx, 2), value)
    meta.sheet_state = "veryHidden"
    return book
