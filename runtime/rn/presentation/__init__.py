"""Compose hiring-manager replies from public facts and render them as Markdown."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import re
from typing import Any, Literal
from urllib.parse import urlsplit

from rn.presentation.config import CONFIG


ReplyKind = Literal[
    "candidate_recommendation", "jd_confirmation", "requirement_collection", "recruitment_progress", "candidate_selection",
]

_MARKDOWN = re.compile(r"([\\`*_\[\]<>|~])")
_RISK_LABELS = {"education": "学历", "certification": "检验资格证", "location": "工作地点"}
_PASS_STATUSES = {"matched", "valid", "match"}
_FAIL_STATUSES = {"not_matched", "expired", "none", "refused"}
_STATUS_LABELS = {
    "DRAFT": "需求待补充", "JD_READY": "JD待确认", "SCREENING": "正在筛选",
    "CANDIDATES_READY": "候选人已就绪", "REVIEWING_CANDIDATES": "候选人评审中",
    "EVALUATION_PENDING": "候选人评估待重试",
    "WAITING_HR_SOURCING": "等待HR寻源", "NEW_CANDIDATES_AVAILABLE": "有新候选人可筛",
    "SELECTED": "已选中候选人", "PAUSED": "已暂停", "CANCELLED": "已取消", "CLOSED": "已关闭",
}


@dataclass(frozen=True)
class RenderedReply:
    kind: ReplyKind
    message: str
    editable_lines: tuple[tuple[int, str], ...] = ()

    def as_payload(self) -> dict[str, Any]:
        return {
            "message": self.message,
            "plain_text": _plain_text(self.message),
            "presentation": {"kind": self.kind, "version": CONFIG["version"]},
        }


@dataclass(frozen=True)
class CandidateCard:
    name: str
    verification_needed: bool
    summary: tuple[str, ...]
    qualification: tuple[str, ...]
    verification: tuple[str, ...]
    tags: str
    reasons: tuple[str, ...]
    interview: tuple[str, ...]
    download_url: str | None


@dataclass(frozen=True)
class ProgressRow:
    request_id: str
    title: str
    status: str
    shown: int
    total: int
    pending: int = 0
    has_new_resumes: bool = False


def _text(value: Any) -> str:
    return _MARKDOWN.sub(r"\\\1", " ".join(str(value or "").split()))


def _plain_text(markdown: str) -> str:
    """Render the Markdown subset emitted by this module for the text webhook."""
    text = re.sub(r"(?m)^#{1,3} |^---$|^────────────$", "", markdown)
    text = re.sub(r"(?<!\\)\[([^\[\]\n]+)\]\((https://[^)\s]+)\)", r"\1（\2）", text)
    text = re.sub(r"\\([\\`*_\[\]<>|~])|\*\*|`", lambda match: match.group(1) or "", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def _safe_download(url: str | None) -> str | None:
    if not url or re.search(r"[\x00-\x20\x7f()<>\\]", url):
        return None
    try:
        parsed = urlsplit(url)
    except ValueError:
        return None
    return url if parsed.scheme == "https" and parsed.hostname and parsed.username is None else None


def status_label(status: str) -> str:
    return _STATUS_LABELS.get(status, "状态待确认")


def _qualifications(hard_summary: Mapping[str, Any]) -> tuple[str, ...]:
    bits = []
    details = hard_summary.get("details") or {}
    for key, label in _RISK_LABELS.items():
        status = (details.get(key) or {}).get("status")
        if key == "certification" and status == "eligible_to_apply":
            bits.append("检验资格证：具备报考资格（待核实、未持证）")
        elif key == "certification" and status == "pending_exam":
            bits.append("检验资格证：已报名待考（未持证）")
        elif key == "location" and status == "willing":
            bits.append("工作地点✅（愿意到岗）")
        elif status in _PASS_STATUSES:
            bits.append(f"{label}✅")
        elif status in _FAIL_STATUSES:
            bits.append(f"{label}❌")
        elif status == "unknown":
            bits.append(f"{label}待核实")
    return tuple(bits)


def _verification(rows: Sequence[Any]) -> tuple[str, ...]:
    entries = []
    for row in rows:
        if isinstance(row, Mapping):
            item = _text(row.get("item") or row.get("criterion"))
            reason = _text(row.get("reason") or row.get("evidence") or row.get("detail"))
            text = f"{item}（{reason}）" if item and reason else item or reason
        else:
            text = _text(row)
        if text:
            entries.append(text)
    return tuple(entries)


def _interview(rows: Sequence[Any]) -> tuple[str, ...]:
    entries = []
    for row in rows:
        if isinstance(row, Mapping):
            label = _text(row.get("item") or row.get("criterion"))
            direction = _text(row.get("question_direction")) or "围绕实际经历提问"
        else:
            label, direction = _text(row), "围绕实际经历提问"
        if label:
            entries.append(f"{direction}（{label}）")
    return tuple(entries)


def _tags(item: Mapping[str, Any]) -> str:
    total = int(item.get("applicable_tag_count") or 0)
    if not total:
        if item.get("tag_match_source") == "resume_screening_jd_rules":
            return "本次JD未解析出可匹配的能力/经验标签"
        return "已按本次岗位标签完成筛选"
    names = item.get("matched_tag_names")
    detail = "历史记录未保存标签明细" if names is None else ("、".join(map(_text, names)) or "暂无已确认命中标签")
    return f"简历阶段符合标签：{int(item.get('matched_tag_count') or 0)}/{total}（{detail}）"


def _candidate_card(item: Mapping[str, Any], link: str | None) -> CandidateCard:
    summary = item.get("summary") or {}
    years = summary.get("total_work_years")
    facts = (
        summary.get("current_position"), summary.get("degree"),
        f"{years}年经验" if years not in (None, "", 0) else "", summary.get("location"),
    )
    return CandidateCard(
        name=_text(item.get("name")) or "候选人",
        verification_needed=item.get("readiness") == "needs_verification",
        summary=tuple(text for fact in facts if (text := _text(fact))),
        qualification=_qualifications(item.get("hard_check_summary") or {}),
        verification=_verification(item.get("needs_verification") or []),
        tags=_tags(item),
        reasons=tuple(text for row in (item.get("recommendation_reasons") or []) if (text := _text(row))),
        interview=_interview(item.get("interview_focus") or []),
        download_url=_safe_download(link),
    )


def _numbered(items: Sequence[str]) -> str:
    return "\n".join(f"{chr(0x245F + i) if i <= 20 else str(i) + '.'} {text}" for i, text in enumerate(items, 1))


def candidate_actions(count: int) -> str:
    if not count:
        return "可回复 **「换一批」** 查看下一批候选人。"
    options = "/".join(f"第{i}个" for i in range(1, count + 1))
    return f"不合适可回复 **「换一批」**；看中某人可回复 **「选{options}」** 或直接说名字。"


def render_candidate_batch(title: str, batch: Sequence[Mapping[str, Any]], *,
                           pending_count: int = 0, download_links: Mapping[str, str] | None = None) -> RenderedReply:
    notice = (
        f"另有 {pending_count} 位候选人因技术问题尚未完成评估，当前评估尚未结束。"
        "可回复「重试未完成的候选人」，或请 HR 人工核实。"
    ) if pending_count else ""
    if not batch:
        return RenderedReply("candidate_recommendation", notice or (
            "当前符合本次需求且尚未推荐过的候选人已经全部推荐完。"
            "该需求已进入 **等待 HR 寻源**，有新简历后可以继续推荐。"
        ))

    config = CONFIG["candidate_recommendation"]
    labels = config["labels"]
    links = download_links or {}
    lines = [f"### 👥 {_text(title) or '当前岗位'}｜{config['batch_heading']} {len(batch)} 人", ""]
    editable = [(0, "candidate_recommendation.batch_heading")]
    blank_lines = [""] * config["blank_lines_between_sections"]
    for index, item in enumerate(batch, 1):
        card = _candidate_card(item, links.get(str(item.get("candidate_id") or "")))
        lines.extend(["---", ""] if index == 1 else ["", "────────────", ""])
        status = "⚠️ 通过（需确认）" if card.verification_needed else "✅ 可直接推荐"
        lines.append(f"**{index}. {card.name}**｜{status}")
        if card.summary:
            lines.append("｜".join(card.summary))
        sections = {
            "qualification": f"**{labels['qualifications']}：** " + "、".join(card.qualification) if card.qualification else "",
            "verification": f"**{labels['verification']}：**\n" + _numbered(card.verification) if card.verification else "",
            "tags": f"**{labels['tags']}：** {card.tags}",
            "reasons": f"{labels['reasons']}：" + "；".join(card.reasons[:config["max_reasons"]]) if card.reasons else "",
            "interview": f"**{labels['interview']}：**\n" + _numbered(card.interview[:config["max_interview_items"]]) if card.interview else "",
        }
        visible = [key for key in config["sections"] if sections[key]]
        for position, key in enumerate(visible):
            if position:
                lines.extend(blank_lines)
            editable.append((len(lines), f"candidate_recommendation.section.{key}"))
            lines.extend(sections[key].split("\n"))
        lines.append("")
        if card.download_url:
            editable.append((len(lines), "candidate_recommendation.labels.resume_download"))
            lines.append(f"[{labels['resume_download']}]({card.download_url})")
        else:
            lines.append("个人简历暂不可下载，请联系 HR")
    lines.extend(["", "---", "", candidate_actions(len(batch))])
    if notice:
        lines.extend(["", notice])
    return RenderedReply("candidate_recommendation", "\n".join(lines), tuple(editable))


def render_intake(title: str, match_status: str, missing_labels: Sequence[str], *,
                  question: str = "") -> RenderedReply:
    config = CONFIG["requirement_collection"]
    if match_status == "AMBIGUOUS":
        prompt = _text(question) or "请补充一个能区分岗位方向的关键信息。"
        return RenderedReply("requirement_collection", f"我想先确认一个关键信息。\n\n{prompt}")
    if match_status == "MATCHED":
        opening = f"**{_text(title) or '当前岗位'}** 已匹配标准岗位，通用能力和经验不用重复填写。"
    elif match_status == "UNAVAILABLE":
        opening = "暂时无法匹配标准岗位，这次按新岗位完整采集信息。"
    else:
        opening = "这次按新岗位采集招聘需求。"
    lines = [opening, f"{config['missing_heading']}：", *(f"- {_text(label)}" for label in missing_labels),
             "", config["next_step"]]
    return RenderedReply("requirement_collection", "\n".join(lines), (
        (1, "requirement_collection.missing_heading"), (len(lines) - 1, "requirement_collection.next_step"),
    ))


def render_progress(rows: Sequence[ProgressRow]) -> RenderedReply:
    if not rows:
        return RenderedReply("recruitment_progress", "你目前还没有发起过招聘需求。直接告诉我想招什么岗位即可开始。")
    config = CONFIG["recruitment_progress"]
    lines = [f"### 📌 {config['heading']}"]
    for i, row in enumerate(rows, 1):
        details = [f"**{i}. {_text(row.title) or '未命名岗位'}**", status_label(row.status),
                   f"已推荐 {row.shown}/{row.total or '-'} 人", _text(row.request_id)]
        if row.pending:
            details.append(f"{row.pending} 人评估未完成，可重试或请 HR 核实")
        if row.has_new_resumes:
            details.append("已有新简历进入，可继续推荐")
        lines.append("｜".join(details))
    lines.extend(["", config["next_step"]])
    return RenderedReply("recruitment_progress", "\n".join(lines), (
        (0, "recruitment_progress.heading"), (len(lines) - 1, "recruitment_progress.next_step"),
    ))


def render_selection(name: str, *, changed: bool = False, resume_unavailable: bool = False) -> RenderedReply:
    prefix = "已将已选候选人改为" if changed else "已记录你选择"
    text = f"{prefix} **{_text(name) or '该候选人'}**。后续面试/录用仍由 HR 与业务流程确认。"
    if resume_unavailable:
        text += " 简历原件暂未准备完成，HR 将协助补发。"
    return RenderedReply("candidate_selection", text)


def render_jd_confirmation(jd: Mapping[str, Any]) -> RenderedReply:
    config = CONFIG["jd_confirmation"]
    editable = [(0, "jd_confirmation.heading")]
    title, location, salary = _text(jd.get("title")), _text(jd.get("location")), _text(jd.get("salary_range"))
    lines = [
        f"### 📄 {config['heading']}",
        f"**{title or '招聘岗位'}**｜{location or '地点待定'}｜HC {_text(jd.get('headcount')) or '-'}｜{salary or '薪资待定'}",
    ]
    if jd.get("profile_inherited"):
        lines.append("- 已使用公司标准岗位画像补全通用能力与经验要求。")
    if jd.get("responsibilities"):
        editable.append((sum(line.count("\n") + 2 for line in lines), "jd_confirmation.max_responsibilities"))
        lines.append("- 核心职责：" + "；".join(map(_text, jd["responsibilities"][:config["max_responsibilities"]])))
    elif jd.get("profile_context"):
        context = str(jd["profile_context"]).strip()
        lines.append("- 岗位定位（来自标准画像）：" + _text(context[:80] + ("…" if len(context) > 80 else "")))
    reference = (jd.get("related_template") or {}).get("reference") or {}
    if not jd.get("responsibilities") and reference.get("responsibilities"):
        lines.append("- 岗位职责：需求未提供，已按同岗位 JD 模板给出参考措辞，需确认。")
    tags = list(map(_text, jd.get("screening_tag_names") or []))
    if tags:
        editable.append((sum(line.count("\n") + 2 for line in lines), "jd_confirmation.tags_per_line"))
        width = config["tags_per_line"]
        rows = ["- " + "、".join(tags[i:i + width]) for i in range(0, len(tags), width)]
        lines.append(f"**本次全部匹配标签（{len(tags)}项）**\n" + "\n".join(rows))
        lines.append("以上仅统计简历阶段可核验的能力/经验，不包含只能面试确认的项目。")
    elif "screening_tag_names" in jd:
        lines.append("本次JD未解析出可匹配的简历阶段能力/经验标签；面试确认项另列。")
    elif jd.get("key_experience_skills"):
        lines.append("- 关键能力/经验：" + "、".join(map(_text, jd["key_experience_skills"])))
    interview_tags = list(map(_text, jd.get("interview_tag_names") or []))
    if interview_tags:
        lines.append(f"**面试确认项（{len(interview_tags)}项）**\n- " + "、".join(interview_tags))
    hard = [_text(x.get("name")) for x in jd.get("hard_requirements") or [] if x.get("gate_type") == "HARD_GATE"]
    if hard:
        lines.append("- 额外硬要求：" + "；".join(hard))
    lines.extend(["这里显示 JD 摘要。完整 JD 包含岗位职责和任职要求。", config["next_step"]])
    message = "\n\n".join(lines)
    editable.append((message.count("\n"), "jd_confirmation.next_step"))
    return RenderedReply("jd_confirmation", message, tuple(editable))
