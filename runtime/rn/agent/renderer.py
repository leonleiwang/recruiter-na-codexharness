"""Deterministic multi-tier recommendation renderer for Recruiter-Na Agent."""
from __future__ import annotations

import re
from typing import Any

from rn.hiring_workflow_v5 import _hard_condition_line

_LATEX_TEXT_RE = re.compile(r"\\(?:mathrm|text|textbf|textit|mathbf|operatorname)\{([^{}]*)\}")
_WHITESPACE_RE = re.compile(r"\s+")


def clean_display_text(value: Any) -> str:
    """Strip OCR/MinerU LaTeX artifacts and collapse excessive whitespace."""
    text = str(value or "")
    if not text:
        return ""
    prev = None
    while prev != text:
        prev = text
        text = _LATEX_TEXT_RE.sub(r"\1", text)
    text = text.replace(r"\%", "%").replace(r"\times", "×").replace(r"\leq", "≤").replace(r"\geq", "≥")
    text = text.replace("$", "")
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text


def _clip(text: str, max_len: int) -> str:
    cleaned = clean_display_text(text)
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip("，；。、,;. ") + "…"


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


def _format_tag_status_line(entry: dict[str, Any]) -> str:
    name = clean_display_text(entry.get("name") or "")
    status = str(entry.get("status") or "unknown").strip()
    if not name:
        return ""
    if status == "matched":
        return f"· {name} ✅"
    if status == "partial":
        return f"· {name} ⚠️（部分匹配）"
    if status == "not_satisfied":
        return f"· {name} ❌"
    return f"· {name} ❓（简历未提及）"


def _is_legacy_doc_check_note(row: Any) -> bool:
    if isinstance(row, dict):
        reason = str(row.get("reason") or row.get("evidence") or row.get("detail") or "")
    else:
        reason = str(row or "")
    return "需查验相关证明材料" in reason


def _verification_priority(row: Any) -> int:
    if isinstance(row, dict):
        reason = str(row.get("reason") or row.get("evidence") or row.get("detail") or "")
    else:
        reason = str(row or "")
    if "本次招聘补充要求" in reason:
        return 0
    if "禁止情形无法从简历确认" in reason:
        return 2
    return 1


def _merge_interview_focus(
    verification_rows: Any,
    interview_rows: Any,
    limit: int = 3,
) -> list[str]:
    out: list[str] = []
    covered_labels: set[str] = set()
    numerals = "①②③④⑤"
    ordered_verification = sorted(
        (row for row in (verification_rows or []) if not _is_legacy_doc_check_note(row)),
        key=_verification_priority,
    )
    for row in ordered_verification:
        if len(out) >= limit:
            break
        if isinstance(row, dict):
            item = clean_display_text(row.get("item") or row.get("criterion") or "")
            reason = clean_display_text(row.get("reason") or row.get("evidence") or row.get("detail") or "")
            if item and item.casefold() in covered_labels:
                continue
            raw = f"{item}（{reason}）" if item and reason else (item or reason)
            if item:
                covered_labels.add(item.casefold())
        else:
            raw = clean_display_text(row)
            if raw and raw.casefold() in covered_labels:
                continue
            if raw:
                covered_labels.add(raw.casefold())
        clipped = _clip(raw, 55)
        if clipped:
            marker = numerals[len(out)] if len(out) < len(numerals) else f"{len(out) + 1}."
            out.append(f"{marker} {clipped}")
    for row in (interview_rows or []):
        if len(out) >= limit:
            break
        if isinstance(row, dict):
            label = clean_display_text(row.get("item") or row.get("criterion") or "")
            direction = clean_display_text(row.get("question_direction") or "围绕实际经历核实")
        else:
            label = clean_display_text(row)
            direction = "围绕实际经历核实"
        if not label or label.casefold() in covered_labels:
            continue
        short_dir = _clip(direction, 40)
        marker = numerals[len(out)] if len(out) < len(numerals) else f"{len(out) + 1}."
        out.append(f"{marker} {label}（{short_dir}）")
        covered_labels.add(label.casefold())
    return out


def render_screening_overview(position_title: str, summary: dict[str, Any]) -> str:
    evaluated = int(summary.get("evaluated_count") or 0)
    rejected = int(summary.get("reject_count") or 0)
    failed = int(summary.get("technical_failure_count") or 0)
    title = clean_display_text(position_title or "当前岗位")
    tier_counts = summary.get("tier_counts")
    if summary.get("tier_mode") and isinstance(tier_counts, dict):
        low_count = int(tier_counts.get("LOW") or 0)
        parts = [
            f"🏆 优先推荐 **{int(tier_counts.get('T1') or 0)}** 人",
            f"👍 达标备选 **{int(tier_counts.get('T2') or 0)}** 人",
            f"💡 特例潜力 **{int(tier_counts.get('T3') or 0)}** 人",
        ]
        if low_count > 0:
            parts.append(f"📎 低匹配 **{low_count}** 人")
        parts.append(f"❌ 硬门槛未通过 **{int(tier_counts.get('REJECTED', rejected) or 0)}** 人")
        if failed > 0:
            parts.append(f"⏳ 技术待重试 **{failed}** 人")
        return "\n".join([
            f"### 📊 {title}｜本轮筛选总览",
            f"- 共评估 **{evaluated}** 人：" + "｜".join(parts),
            "- 说明：按岗位匹配度分梯队呈现（同梯队不再强排名次）；单项有差距但核心能力突出的候选人单列在「特例潜力」。",
        ])
    ready = int(summary.get("ready_count") or 0)
    needs_verify = int(summary.get("needs_verification_count") or 0)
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


def _tier_map_block(summary: dict[str, Any], current_tier: str) -> str:
    tier_counts = summary.get("tier_counts")
    if not isinstance(tier_counts, dict):
        return ""
    low_count = int(tier_counts.get("LOW") or 0)
    low_segment = f"低匹配 {low_count} 人｜" if low_count > 0 else ""
    lines = [
        f"**📊 全局梯队地图**：优先推荐 {int(tier_counts.get('T1') or 0)} 人｜"
        f"达标备选 {int(tier_counts.get('T2') or 0)} 人｜"
        f"特例潜力 {int(tier_counts.get('T3') or 0)} 人｜"
        f"{low_segment}"
        f"未通过 {int(tier_counts.get('REJECTED') or 0)} 人"
    ]
    highlights = summary.get("t3_highlights") or []
    if highlights and current_tier != "T3":
        entries = []
        for h in highlights[:5]:
            if not isinstance(h, dict):
                continue
            nm = clean_display_text(h.get("name") or "")
            hl = clean_display_text(h.get("highlight") or "")
            if nm:
                entries.append(f"{nm}（{hl}）" if hl else nm)
        if entries:
            lines.append("**💡 特例潜力直达**：" + "；".join(entries))
    return "\n".join(lines)


def _compact_candidate_lines(
    numeral: str,
    item: dict[str, Any],
    download_links: dict[str, str] | None,
) -> list[str]:
    cand_summary = item.get("summary") or {}
    bg_bits = [
        clean_display_text(x)
        for x in [
            cand_summary.get("current_position"),
            cand_summary.get("degree"),
            (
                f"{cand_summary.get('total_work_years')}年经验"
                if cand_summary.get("total_work_years") not in (None, "", 0)
                else ""
            ),
        ]
        if x
    ]
    tag_total = int(item.get("applicable_tag_count") or 0)
    tag_part = f"标签 {int(item.get('matched_tag_count') or 0)}/{tag_total}" if tag_total else ""
    role_tag = clean_display_text(item.get("tier_role_tag") or "")
    name_label = f"{numeral} **{display_candidate_name(item)}**" + (f"【{role_tag}】" if role_tag else "")
    header_parts = [p for p in [name_label, tag_part, "·".join(bg_bits)] if p]
    out = ["｜".join(header_parts)]

    hl = clean_display_text(item.get("tier_highlight") or "")
    detail_bits: list[str] = []
    if hl:
        detail_bits.append(f"说明：{hl}")
    else:
        matched_names = [clean_display_text(n) for n in (item.get("matched_tag_names") or [])[:2] if clean_display_text(n)]
        if matched_names:
            detail_bits.append("亮点：" + "、".join(matched_names))
    interview = _merge_interview_focus(item.get("needs_verification"), item.get("interview_focus"), limit=1)
    if interview:
        short_iv = interview[0].lstrip("①②③④⑤ ").strip()
        detail_bits.append(f"待核实：{_clip(short_iv, 36)}")
    if detail_bits:
        out.append("  " + "｜".join(detail_bits))

    link = (download_links or {}).get(str(item.get("candidate_id") or ""))
    out.append(f"  [下载个人简历]({link})" if link else "  个人简历暂不可下载，请联系 HR")
    return out


def render_candidate_batch(
    request: dict[str, Any],
    batch: list[dict[str, Any]],
    *,
    download_links: dict[str, str] | None = None,
    include_overview: bool = False,
    retry_notice: str = "",
    tier_view: dict[str, Any] | None = None,
) -> str:
    req_payload = request.get("request") or {}
    position_title = clean_display_text(request.get("position_title") or "当前岗位")
    pending = req_payload.get("pending_evaluations") or []
    summary = req_payload.get("screening_summary") or {}
    active_tier_view = tier_view
    if active_tier_view is None and summary.get("tier_mode"):
        stored_view = req_payload.get("last_tier_view")
        if isinstance(stored_view, dict) and stored_view.get("tier_mode"):
            active_tier_view = stored_view

    blocks: list[str] = []
    if retry_notice:
        blocks.append(clean_display_text(retry_notice))
    if include_overview and summary:
        blocks.append(render_screening_overview(position_title, summary))
    if include_overview and batch:
        first_statuses = next(
            (
                item.get("tag_statuses")
                for item in batch
                if isinstance(item.get("tag_statuses"), list) and item.get("tag_statuses")
            ),
            None,
        )
        if first_statuses:
            all_tag_names = [
                clean_display_text(entry.get("name") or "")
                for entry in first_statuses
                if isinstance(entry, dict) and clean_display_text(entry.get("name") or "")
            ]
            if all_tag_names:
                blocks.append(
                    f"**📋 本岗位评估标签（共 {len(all_tag_names)} 项）：**\n"
                    + "\n".join(f"· {n}" for n in all_tag_names)
                )

    notice = (
        f"另有 {len(pending)} 位候选人因技术问题尚未完成评估，当前评估尚未结束。"
        "可回复「重试未完成的候选人」，或请 HR 人工核实。"
        if pending
        else ""
    )

    tier_labels = {"T1": "第一梯队（优先推荐）", "T2": "第二梯队（达标备选）", "T3": "特例潜力"}
    tier_emojis = {"T1": "🏆", "T2": "👍", "T3": "💡"}
    numerals = "①②③④⑤⑥⑦⑧⑨⑩"

    if not batch and pending:
        blocks.append(notice)
        return "\n\n".join(blocks)
    if not batch:
        if active_tier_view and active_tier_view.get("empty_tier"):
            cur_tier = str(active_tier_view.get("tier") or "").upper()
            empty_lines = [
                f"当前岗位「{position_title}」本轮暂无「{tier_labels.get(cur_tier, cur_tier)}」候选人。"
            ]
            map_block = _tier_map_block(summary, cur_tier)
            if map_block:
                empty_lines.append(map_block)
            empty_lines.append("可回复「看优先推荐」「看达标备选」「看特例潜力」或「换一批」查看其他梯队。")
            blocks.append("\n\n".join(empty_lines))
            return "\n\n".join(blocks)
        blocks.append(
            "当前简历库中与这个招聘需求相关、且尚未推荐过的候选人已经全部推荐完了。"
            "该需求已进入 **等待 HR 寻源** 状态；后续有新简历进入后可以继续推荐。"
        )
        return "\n\n".join(blocks)

    if active_tier_view:
        cur_tier = str(active_tier_view.get("tier") or "T1").upper()
        tier_total = int(active_tier_view.get("tier_total") or len(batch))
        page = int(active_tier_view.get("page") or 1)
        total_pages = int(active_tier_view.get("total_pages") or 1)
        display_mode = str(active_tier_view.get("display_mode") or ("compact" if len(batch) > 4 else "full"))
        page_suffix = f"（第 {page}/{total_pages} 页，本页 {len(batch)} 人）" if total_pages > 1 else ""
        header = f"### {tier_emojis.get(cur_tier, '👥')} {position_title}｜{tier_labels.get(cur_tier, cur_tier)}·共 {tier_total} 人{page_suffix}"
        if display_mode == "compact":
            lines = [header, ""]
            for idx, item in enumerate(batch, 1):
                mark = numerals[idx - 1] if idx <= len(numerals) else f"{idx}."
                lines.extend(_compact_candidate_lines(mark, item, download_links))
                if idx < len(batch):
                    lines.append("")
            map_block = _tier_map_block(summary, cur_tier)
            if map_block:
                lines.extend(["", "---", "", map_block])
            hints = [
                "回复「选第1个」或姓名获取简历；回复「看第1个详情」可展开完整评估；"
                "回复「换一批」「看达标备选」「看特例潜力」切换查看。"
            ]
            if int(summary.get("reject_count") or 0) > 0:
                hints.append("如需复核未通过原因，可回复「未通过的人为什么没过」。")
            if isinstance(req_payload.get("temp_policy_snapshot"), dict):
                hints.append("对这套临时标准满意可回复「保存这套标准供审核」。")
            lines.append("\n" + " ".join(hints))
            if notice:
                lines.append("\n" + notice)
            blocks.append("\n".join(lines))
            return "\n\n".join(blocks)
        lines = [header, ""]
    else:
        lines = [f"### 👥 {position_title}｜本批推荐 {len(batch)} 人", ""]

    for idx, item in enumerate(batch, 1):
        lines.extend(["---", ""] if idx == 1 else ["", "────────────", ""])
        if active_tier_view:
            mark = numerals[idx - 1] if idx <= len(numerals) else f"{idx}."
            item_tier = str(item.get("final_tier") or active_tier_view.get("tier") or "")
            badge_map = {"T1": "🏆 优先推荐", "T2": "👍 达标备选", "T3": "💡 特例潜力", "LOW": "📎 低匹配"}
            badge = badge_map.get(item_tier, "⚠️ 待核实推荐" if item.get("readiness") == "needs_verification" else "✅ 直接推荐")
            lines.append(f"**{mark} {display_candidate_name(item)}**｜{badge}")
        else:
            badge = "⚠️ 待核实推荐" if item.get("readiness") == "needs_verification" else "✅ 直接推荐"
            lines.append(f"**{idx}. {display_candidate_name(item)}**｜{badge}")
        cand_summary = item.get("summary") or {}
        bits = [
            clean_display_text(x)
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
        raw_statuses = item.get("tag_statuses")
        if tag_total:
            if isinstance(raw_statuses, list) and raw_statuses:
                status_lines = [
                    _format_tag_status_line(entry)
                    for entry in raw_statuses
                    if isinstance(entry, dict) and str(entry.get("status") or "unknown").strip() == "matched"
                ]
                status_lines = [line for line in status_lines if line]
                if status_lines:
                    tag_block = (
                        f"**通过理由：** 简历阶段符合标签 {int(item.get('matched_tag_count') or 0)}/{tag_total}\n"
                        + "\n".join(status_lines)
                    )
                else:
                    tag_block = f"**通过理由：** 简历阶段符合标签：{int(item.get('matched_tag_count') or 0)}/{tag_total}（暂无已确认命中标签）"
            else:
                names = item.get("matched_tag_names")
                if names is None:
                    tag_block = f"**通过理由：** 简历阶段符合标签：{int(item.get('matched_tag_count') or 0)}/{tag_total}（历史记录未保存标签明细）"
                else:
                    cleaned_names = [clean_display_text(n) for n in names if clean_display_text(n)]
                    if not cleaned_names:
                        tag_block = f"**通过理由：** 简历阶段符合标签：{int(item.get('matched_tag_count') or 0)}/{tag_total}（暂无已确认命中标签）"
                    else:
                        tag_lines = [f"· {n}" for n in cleaned_names]
                        tag_block = (
                            f"**通过理由：** 简历阶段符合标签 {int(item.get('matched_tag_count') or 0)}/{tag_total}\n"
                            + "\n".join(tag_lines)
                        )
        elif item.get("tag_match_source") == "resume_screening_jd_rules":
            tag_block = "**通过理由：** 本次JD未解析出可匹配的能力/经验标签"
        else:
            tag_block = "**通过理由：** 已按本次岗位标签完成筛选"
        lines.append(tag_block)
        hard_line = _hard_condition_line(item.get("hard_check_summary"))
        if hard_line:
            lines.append(clean_display_text(hard_line))
        reasons = [_clip(x, 60) for x in (item.get("recommendation_reasons") or [])[:3] if clean_display_text(x)]
        if reasons:
            numerals = "①②③④⑤"
            reason_lines = [
                f"{numerals[i] if i < len(numerals) else f'{i + 1}.'} {reason}"
                for i, reason in enumerate(reasons)
            ]
            lines.append("**推荐依据：**\n" + "\n".join(reason_lines))
        interview = _merge_interview_focus(
            item.get("needs_verification"),
            item.get("interview_focus"),
            limit=3,
        )
        if interview:
            lines.append("**面试重点：**\n" + "\n".join(interview))
        link = (download_links or {}).get(str(item.get("candidate_id") or ""))
        lines.extend(["", f"[下载个人简历]({link})" if link else "个人简历暂不可下载，请联系 HR"])

    if active_tier_view:
        cur_tier = str(active_tier_view.get("tier") or "T1").upper()
        map_block = _tier_map_block(summary, cur_tier)
        if map_block:
            lines.append("\n---\n\n" + map_block)
        hints = [
            "回复「选第1个」或姓名获取简历；想看对比或细节可直接追问；"
            "回复「换一批」「看达标备选」「看特例潜力」切换查看。"
        ]
    else:
        hints = [
            "不合适可回复「换一批」；想了解细节可直接追问（如“第1和第2个有什么区别”）；"
            "看中某人可回复「选第1个/第2个/第3个」或直接说名字。"
        ]
    if int(summary.get("reject_count") or 0) > 0:
        hints.append("如需复核未通过原因，可回复「未通过的人为什么没过」。")
    if isinstance(req_payload.get("temp_policy_snapshot"), dict):
        hints.append("对这套临时标准满意可回复「保存这套标准供审核」。")
    lines.append("\n---\n\n" + " ".join(hints))
    if notice:
        lines.append("\n" + notice)

    blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
