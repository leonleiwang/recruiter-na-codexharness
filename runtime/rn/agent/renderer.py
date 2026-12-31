"""Deterministic multi-tier recommendation renderer for Recruiter-Na Agent."""
from __future__ import annotations

import re
from typing import Any

from rn.hiring_workflow_v5 import _hard_condition_line
from rn.resume_screening.decision.label_condenser import fallback_short_label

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


_QUOTE_BULLET_PREFIX_RE = re.compile(r"^[\-\*•·●▪▸►]+\s*")
_QUOTE_LABEL_PREFIX_RE = re.compile(
    r"^(?:引文|简历|工作内容|工作职责|主要职责|岗位职责|职责|工作|项目内容|项目职责)[：:]\s*"
)


def _clip_quote(text: str, max_len: int = 15) -> str:
    cleaned = clean_display_text(text)
    for _ in range(2):
        cleaned = _QUOTE_BULLET_PREFIX_RE.sub("", cleaned).strip()
        cleaned = _QUOTE_LABEL_PREFIX_RE.sub("", cleaned).strip()
    if len(cleaned) <= max_len:
        return cleaned
    return cleaned[: max(1, max_len - 1)].rstrip("，；。、,;.：: ") + "…"


def _extract_reason_quote_map(reasons: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in (reasons or []):
        cleaned = clean_display_text(raw)
        if not cleaned:
            continue
        for sep in ("：", ":"):
            if sep in cleaned:
                k, v = cleaned.split(sep, 1)
                key = k.strip()
                val = v.strip()
                if key and val and key not in out:
                    out[key] = val
                break
    return out


def _build_inline_pass_reason(
    item: dict[str, Any],
    short_labels: dict[str, str],
    *,
    max_items: int = 4,
) -> str:
    tag_total = int(item.get("applicable_tag_count") or 0)
    matched_count = int(item.get("matched_tag_count") or 0)
    raw_statuses = item.get("tag_statuses")
    reason_quote_map = _extract_reason_quote_map(item.get("recommendation_reasons"))

    if not tag_total:
        if item.get("tag_match_source") == "resume_screening_jd_rules":
            return "**通过理由：** 本次JD未解析出可匹配的能力/经验标签"
        return "**通过理由：** 已按本次岗位标准完成筛选"

    pairs: list[tuple[str, str]] = []
    if isinstance(raw_statuses, list) and raw_statuses:
        for entry in raw_statuses:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("status") or "unknown").strip() != "matched":
                continue
            raw_name = clean_display_text(entry.get("name") or "")
            if not raw_name:
                continue
            quote = clean_display_text(entry.get("evidence") or "") or reason_quote_map.get(raw_name, "")
            pairs.append((raw_name, quote))
    else:
        names = item.get("matched_tag_names")
        if names is None:
            return f"**通过理由（命中 {matched_count}/{tag_total}）：** 历史记录未保存标签明细"
        for n in names:
            raw_name = clean_display_text(n)
            if raw_name:
                pairs.append((raw_name, reason_quote_map.get(raw_name, "")))

    if not pairs:
        return f"**通过理由（命中 {matched_count}/{tag_total}）：** 暂无已确认命中标签"

    display_total = max(matched_count, len(pairs))
    ordered_pairs = sorted(pairs, key=lambda pair: 0 if pair[1] else 1)
    selected = ordered_pairs[:max_items]
    segments: list[str] = []
    for raw_name, quote in selected:
        short_name = short_labels.get(raw_name) or fallback_short_label(raw_name, max_len=10)
        short_quote = _clip_quote(quote, max_len=15) if quote else ""
        segments.append(f"{short_name}（{short_quote}）" if short_quote else short_name)

    body = "；".join(segments)
    if display_total > len(selected):
        body += f" 等共 {display_total} 项"
    return f"**通过理由（命中 {display_total}/{tag_total}）：** {body}。"


def render_screening_overview(
    position_title: str,
    summary: dict[str, Any],
    *,
    hard_filter_names: list[str] | None = None,
) -> str:
    evaluated = int(summary.get("evaluated_count") or 0)
    rejected = int(summary.get("reject_count") or 0)
    failed = int(summary.get("technical_failure_count") or 0)
    title = clean_display_text(position_title or "当前岗位")
    tier_counts = summary.get("tier_counts")
    if summary.get("tier_mode") and isinstance(tier_counts, dict):
        if "hard_filter_names" in summary and isinstance(summary.get("hard_filter_names"), list):
            resolved_hard = [clean_display_text(x) for x in summary["hard_filter_names"] if clean_display_text(x)]
            hard_known = True
        elif hard_filter_names is not None:
            resolved_hard = [clean_display_text(x) for x in hard_filter_names if clean_display_text(x)]
            hard_known = True
        else:
            resolved_hard = []
            hard_known = False

        if resolved_hard:
            basis_line = f"先过硬门槛（{'、'.join(resolved_hard)}），再按核心要求匹配度分档："
        elif hard_known:
            basis_line = "本岗无硬门槛，按岗位核心要求匹配度分档："
        else:
            basis_line = "按岗位硬门槛与核心要求匹配度分档："

        has_hard = bool(resolved_hard) or not hard_known
        tier_lines: list[str] = []
        t1 = int(tier_counts.get("T1") or 0)
        if t1 > 0:
            desc = "硬门槛全过，核心要求命中最高" if has_hard else "核心要求命中最高，匹配度突出"
            tier_lines.append(f"· 🏆 **优先推荐 {t1} 人**：{desc}")
        t2 = int(tier_counts.get("T2") or 0)
        if t2 > 0:
            desc = "硬门槛全过，无硬伤，可备选" if has_hard else "无硬伤，核心要求部分命中，可备选"
            tier_lines.append(f"· 👍 **达标备选 {t2} 人**：{desc}")
        t3 = int(tier_counts.get("T3") or 0)
        if t3 > 0:
            desc = "核心能力强，但有 1 项差距或待核实" if has_hard else "核心能力强，但有 1 项要求有差距"
            tier_lines.append(f"· 💡 **特例潜力 {t3} 人**：{desc}")
        low = int(tier_counts.get("LOW") or 0)
        if low > 0:
            tier_lines.append(f"· 📎 **低匹配 {low} 人**：命中较少或多项不符（完整名单见多维表）")
        rej_count = int(tier_counts.get("REJECTED", rejected) or 0)
        if rej_count > 0:
            tier_lines.append(f"· ❌ **未通过 {rej_count} 人**：明确不满足硬门槛")
        if failed > 0:
            tier_lines.append(f"· ⏳ **待重试 {failed} 人**：技术评估未完成，可回复重试")

        return "\n".join([
            f"### 📊 {title}｜筛选总览（共 {evaluated} 人）",
            basis_line,
            *tier_lines,
        ])
    ready = int(summary.get("ready_count") or 0)
    needs_verify = int(summary.get("needs_verification_count") or 0)
    parts = [
        f"✅ 直接推荐 **{ready}** 人",
        f"⚠️ 待核实推荐 **{needs_verify}** 人",
        f"❌ 硬门槛未通过 **{rejected}** 人",
    ]
    if failed > 0:
        parts.append(f"⏳ 待重试 **{failed}** 人")
    return "\n".join([
        f"### 📊 {title}｜本轮筛选总览",
        f"共评估 **{evaluated}** 人：" + "｜".join(parts),
    ])


def _tier_map_block(summary: dict[str, Any], current_tier: str, *, include_map: bool = True) -> str:
    tier_counts = summary.get("tier_counts")
    if not isinstance(tier_counts, dict):
        return ""
    lines: list[str] = []
    if include_map:
        segments: list[str] = []
        for key, label in (
            ("T1", "优先推荐"),
            ("T2", "达标备选"),
            ("T3", "特例潜力"),
            ("LOW", "低匹配"),
            ("REJECTED", "未通过"),
        ):
            count = int(tier_counts.get(key) or 0)
            if count > 0:
                segments.append(f"{label} {count} 人")
        if segments:
            lines.append("**📊 全局梯队地图**：" + "｜".join(segments))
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
    out.append(f"  [查看个人简历]({link})" if link else "  个人简历暂不可查看，请联系 HR")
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
    short_labels_raw = summary.get("short_labels")
    short_labels: dict[str, str] = (
        {str(k): str(v) for k, v in short_labels_raw.items() if str(k).strip() and str(v).strip()}
        if isinstance(short_labels_raw, dict)
        else {}
    )
    active_tier_view = tier_view
    if active_tier_view is None and summary.get("tier_mode"):
        stored_view = req_payload.get("last_tier_view")
        if isinstance(stored_view, dict) and stored_view.get("tier_mode"):
            active_tier_view = stored_view

    blocks: list[str] = []
    if retry_notice:
        blocks.append(clean_display_text(retry_notice))
    if include_overview and summary:
        fallback_hard: list[str] | None = None
        if "hard_filter_names" not in summary and batch:
            for cand in batch:
                h_items = ((cand.get("hard_check_summary") or {}).get("items")) if isinstance(cand, dict) else None
                if isinstance(h_items, list) and h_items:
                    extracted: list[str] = []
                    for entry in h_items:
                        if not isinstance(entry, dict):
                            continue
                        raw_nm = clean_display_text(entry.get("name") or entry.get("label") or "")
                        if raw_nm:
                            extracted.append(short_labels.get(raw_nm) or fallback_short_label(raw_nm, max_len=10))
                    if extracted:
                        fallback_hard = extracted
                        break
        blocks.append(render_screening_overview(position_title, summary, hard_filter_names=fallback_hard))

    notice = (
        f"另有 {len(pending)} 位候选人因技术问题尚未完成评估，当前评估尚未结束。"
        "可回复「重试未完成的候选人」，或请 HR 人工核实。"
        if pending
        else ""
    )

    tier_labels = {"T1": "优先推荐", "T2": "达标备选", "T3": "特例潜力"}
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
        page_suffix = f"，第 {page}/{total_pages} 页" if total_pages > 1 else ""
        header = f"### {tier_emojis.get(cur_tier, '👥')} {position_title}｜{tier_labels.get(cur_tier, cur_tier)}（共 {tier_total} 人{page_suffix}）"
        lines = [header, ""]
    else:
        lines = [f"### 👥 {position_title}｜本批推荐 {len(batch)} 人", ""]

    for idx, item in enumerate(batch, 1):
        lines.extend(["---", ""] if idx == 1 else ["", "---", ""])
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
        hard_line = _hard_condition_line(item.get("hard_check_summary"))
        if hard_line:
            lines.append(clean_display_text(hard_line))
        if active_tier_view:
            item_tier = str(item.get("final_tier") or active_tier_view.get("tier") or "").upper()
            hl = clean_display_text(item.get("tier_highlight") or "")
            if item_tier == "T3" and hl:
                lines.append(f"**待关注：** {hl}")
        lines.append(_build_inline_pass_reason(item, short_labels, max_items=4))
        link = (download_links or {}).get(str(item.get("candidate_id") or ""))
        lines.append(f"[查看个人简历]({link})" if link else "个人简历暂不可查看，请联系 HR")

    if active_tier_view:
        cur_tier = str(active_tier_view.get("tier") or "T1").upper()
        map_block = _tier_map_block(summary, cur_tier, include_map=not include_overview)
        if map_block:
            lines.extend(["", "---", "", map_block])
        hints = [
            "回复「选第1个」拿简历、「看第1个详情」看完整分析与面试重点、「换一批」或「看达标备选/特例潜力」切梯队。"
        ]
    else:
        hints = [
            "回复「选第1个」拿简历、「看第1个详情」看完整分析与面试重点、「换一批」看下一批。"
        ]
    if int(summary.get("reject_count") or 0) > 0:
        hints.append("查淘汰原因回复「未通过的人为什么没过」。")
    if isinstance(req_payload.get("temp_policy_snapshot"), dict):
        hints.append("保存标准回复「保存这套标准供审核」。")
    lines.extend(["", "---", "", " ".join(hints)])
    if notice:
        lines.append("\n" + notice)

    blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
