"""Deterministic multi-tier recommendation renderer for Recruiter-Na Agent."""
from __future__ import annotations

import re
from typing import Any

from rn.hiring_workflow_v5 import _hard_condition_line, _interview_items, _numbered_items


def display_candidate_name(item: dict[str, Any]) -> str:
    """Return human-friendly candidate name without leaking raw internal IDs."""
    raw_name = str(item.get("name") or "").strip()
    if raw_name and not raw_name.startswith("INTAKE-"):
        return raw_name
    cid = str(item.get("candidate_id") or "").strip()
    match = re.search(r"(\d+)$", cid)
    if match:
        return f"匿名候选人（#{match.group(1)}）"
    return "匿名候选人"


def render_screening_overview(position_title: str, summary: dict[str, Any]) -> str:
    evaluated = int(summary.get("evaluated_count") or 0)
    ready = int(summary.get("ready_count") or 0)
    needs_verify = int(summary.get("needs_verification_count") or 0)
    rejected = int(summary.get("reject_count") or 0)
    failed = int(summary.get("technical_failure_count") or 0)
    title = str(position_title or "当前岗位").strip()
    parts = [
        f"✅ 直接推荐 **{ready}** 人",
        f"⚠️ 待核实推荐 **{needs_verify}** 人",
        f"❌ 硬门槛未通过 **{rejected}** 人",
    ]
    if failed > 0:
        parts.append(f"⏳ 技术待重试 **{failed}** 人")
    return "\n".join([
        f"### 📊 {title}｜本轮筛选总览",
        f"- 共评估 **{evaluated}** 人：" + "｜".join(parts),
    ])


def render_candidate_batch(
    request: dict[str, Any],
    batch: list[dict[str, Any]],
    *,
    download_links: dict[str, str] | None = None,
    include_overview: bool = False,
    retry_notice: str = "",
) -> str:
    req_payload = request.get("request") or {}
    position_title = str(request.get("position_title") or "当前岗位").strip()
    pending = req_payload.get("pending_evaluations") or []
    summary = req_payload.get("screening_summary") or {}

    blocks: list[str] = []
    if retry_notice:
        blocks.append(retry_notice.strip())
    if include_overview and summary:
        blocks.append(render_screening_overview(position_title, summary))

    notice = (
        f"另有 {len(pending)} 位候选人因技术问题尚未完成评估，当前评估尚未结束。"
        "可回复「重试未完成的候选人」，或请 HR 人工核实。"
        if pending
        else ""
    )

    if not batch and pending:
        blocks.append(notice)
        return "\n\n".join(blocks)
    if not batch:
        blocks.append(
            "当前简历库中与这个招聘需求相关、且尚未推荐过的候选人已经全部推荐完了。"
            "该需求已进入 **等待 HR 寻源** 状态；后续有新简历进入后可以继续推荐。"
        )
        return "\n\n".join(blocks)

    lines = [f"### 👥 {position_title}｜本批推荐 {len(batch)} 人", ""]
    for idx, item in enumerate(batch, 1):
        lines.extend(["---", ""] if idx == 1 else ["", "────────────", ""])
        readiness = "⚠️ 通过（需确认）" if item.get("readiness") == "needs_verification" else "✅ 可直接推荐"
        lines.append(f"**{idx}. {display_candidate_name(item)}**｜{readiness}")
        cand_summary = item.get("summary") or {}
        bits = [
            str(x)
            for x in [
                cand_summary.get("current_position"),
                cand_summary.get("degree"),
                (
                    f"{cand_summary.get('total_work_years')}年经验"
                    if cand_summary.get("total_work_years") not in (None, "", 0)
                    else ""
                ),
                cand_summary.get("location"),
            ]
            if x
        ]
        if bits:
            lines.append("｜".join(bits))
        tag_total = int(item.get("applicable_tag_count") or 0)
        tag_summary = (
            f"简历阶段符合标签：{int(item.get('matched_tag_count') or 0)}/{tag_total}"
            if tag_total
            else "已按本次岗位标签完成筛选"
        )
        if not tag_total and item.get("tag_match_source") == "resume_screening_jd_rules":
            tag_summary = "本次JD未解析出可匹配的能力/经验标签"
        if tag_total:
            names = item.get("matched_tag_names")
            detail = "历史记录未保存标签明细" if names is None else ("、".join(names) or "暂无已确认命中标签")
            tag_summary += f"（{detail}）"
        lines.append(f"**通过理由：** {tag_summary}")
        hard_line = _hard_condition_line(item.get("hard_check_summary"))
        if hard_line:
            lines.append(hard_line)
        reasons = item.get("recommendation_reasons") or []
        if reasons:
            lines.append("推荐依据：" + "；".join(str(x) for x in reasons[:3]))
        verification = _numbered_items(item.get("needs_verification"), 4)
        if verification:
            lines.append("**待核实：**\n" + "\n".join(verification))
        interview = _interview_items(item.get("interview_focus"), 4)
        if interview:
            lines.append("**面试重点：**\n" + "\n".join(interview))
        link = (download_links or {}).get(str(item.get("candidate_id") or ""))
        lines.extend(["", f"[下载个人简历]({link})" if link else "个人简历暂不可下载，请联系 HR"])

    lines.append(
        "\n---\n\n"
        "不合适可回复「换一批」；想了解细节可直接追问（如“第1和第2个有什么区别”）；"
        "看中某人可回复「选第1个/第2个/第3个」或直接说名字。"
    )
    if notice:
        lines.append("\n" + notice)

    blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
