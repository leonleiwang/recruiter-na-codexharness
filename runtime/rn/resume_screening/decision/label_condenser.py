"""Condense verbose Policy criterion names into short <=10-char display labels.

Only sends criterion labels (never candidate PII) to the lightweight model,
caches results in memory, and falls back deterministically to rule trimming.
"""
from __future__ import annotations

import os
import re
import sys
import threading
from typing import Any, Iterable

_WHITESPACE_RE = re.compile(r"\s+")
_PAREN_PRIORITY_RE = re.compile(r"[（(](?:优先项|优先|加分项|加分|甚佳)[)）]\s*$")
_TRAILING_PUNCT = "，；。、,;.：:（）() "

_REDUNDANT_PREFIXES: tuple[str, ...] = (
    "严格按照实验要求完成",
    "按实验要求完成",
    "在专人带教下协助完成",
    "在专人带教下",
    "熟练使用",
    "具备良好的",
    "具备基础的",
    "具备",
    "负责梳理和优化",
    "负责解答",
    "负责",
    "统筹",
    "熟悉",
    "掌握",
    "能够适应",
    "能够",
    "做好",
    "协助完成",
    "协助",
    "配合",
    "依托",
    "了解各类",
    "了解",
    "最好有",
    "具有",
    "持有",
    "拥有",
    "较强的",
    "良好的",
    "有",
)

_SPLIT_MARKERS: tuple[str, ...] = ("、", "，", "并", "以", "确保", "保障", "支撑")

_CONDENSE_TASK = (
    "请将以下每条招聘评估判据凝练为 6～8 个中文字的完整业务短语，用于钉钉聊天卡片展示：\n"
    "1. 保留核心业务对象与动作，去掉“负责/统筹/具备/熟练使用/确保/以提升/相关工作”等冗余前缀与长定语。\n"
    "2. 每条 short 必须是一个完整通顺的短语，严禁超过 10 个字符，不能带标点或省略号结尾，不得编造原文没有的概念。\n"
    "3. 示例：\n"
    "   - 统筹感染学科领域诊断产品的全生命周期规划与迭代管理 → 产品全周期管理\n"
    "   - 调研感染学科临床需求并设计临床场景产品落地方案 → 临床需求调研落地\n"
    "   - 对接临床专家、检验科室及业务团队推动产品需求落地 → 专家对接与落地\n"
    "   - 分析感染诊断赛道竞品动态并优化产品竞争优势 → 竞品分析与优化\n"
    "4. original 字段必须与输入逐字一致，不要漏掉任何一条。\n"
    "严格按 JSON Schema 返回。"
)

_CONDENSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["items"],
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["original", "short"],
                "properties": {
                    "original": {"type": "string"},
                    "short": {"type": "string"},
                },
            },
        }
    },
}

_CACHE_LOCK = threading.Lock()
_LABEL_CACHE: dict[tuple[str, ...], dict[str, str]] = {}


def _clean(text: Any) -> str:
    return _WHITESPACE_RE.sub(" ", str(text or "")).strip()


def fallback_short_label(raw_name: str, max_len: int = 10) -> str:
    """Deterministically condense a criterion name to <= max_len chars."""
    cleaned = _clean(raw_name)
    if not cleaned:
        return ""
    limit = max(4, int(max_len))
    if len(cleaned) <= limit:
        return cleaned

    text = _PAREN_PRIORITY_RE.sub("", cleaned).strip()
    if len(text) <= limit and len(text) >= 4:
        return text

    for prefix in _REDUNDANT_PREFIXES:
        if text.startswith(prefix):
            stripped = text[len(prefix):].strip(" ，；。、,;.：:")
            if len(stripped) >= 4:
                text = stripped
                break

    if len(text) <= limit:
        return text.rstrip(_TRAILING_PUNCT)

    for marker in _SPLIT_MARKERS:
        idx = text.find(marker)
        if 5 <= idx <= limit:
            candidate = text[:idx].rstrip(_TRAILING_PUNCT)
            if 4 <= len(candidate) <= limit:
                return candidate

    return text[: max(1, limit - 1)].rstrip(_TRAILING_PUNCT) + "…"


def condense_criterion_labels(
    names: Iterable[str],
    *,
    model: Any | None = None,
    max_len: int = 10,
    timeout_seconds: float = 12.0,
) -> dict[str, str]:
    """Return {original_name: short_label} using one cached LLM call or fallback rules."""
    unique_names: list[str] = []
    seen: set[str] = set()
    for raw in names:
        cleaned = _clean(raw)
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            unique_names.append(cleaned)
    if not unique_names:
        return {}

    limit = max(4, int(max_len))
    hard_limit = max(limit + 2, 12)
    cache_key = ("v2", str(limit), *sorted(unique_names))
    with _CACHE_LOCK:
        cached = _LABEL_CACHE.get(cache_key)
        if cached is not None:
            return dict(cached)

    if all(len(n) <= limit for n in unique_names):
        result = {n: n for n in unique_names}
        with _CACHE_LOCK:
            _LABEL_CACHE[cache_key] = dict(result)
        return result

    llm_enabled = os.environ.get("RECRUITER_SHORT_LABEL_LLM", "1").strip() != "0"
    if model is not None and llm_enabled:
        try:
            response = model.generate(
                _CONDENSE_TASK,
                {"criteria": unique_names},
                _CONDENSE_SCHEMA,
                timeout_seconds=timeout_seconds,
            )
            items = response.get("items") if isinstance(response, dict) else None
            mapped: dict[str, str] = {}
            if isinstance(items, list):
                for entry in items:
                    if not isinstance(entry, dict):
                        continue
                    orig = _clean(entry.get("original"))
                    short = _clean(entry.get("short")).rstrip(_TRAILING_PUNCT + "…")
                    if orig not in seen or not short:
                        continue
                    if len(short) <= hard_limit:
                        mapped[orig] = short
                    else:
                        mapped[orig] = fallback_short_label(short, max_len=limit)
            result = {
                orig: mapped.get(orig) or fallback_short_label(orig, max_len=limit)
                for orig in unique_names
            }
            with _CACHE_LOCK:
                _LABEL_CACHE[cache_key] = dict(result)
            return result
        except Exception as exc:
            print(
                f"[short-label] llm_fallback err={type(exc).__name__}:{exc}",
                file=sys.stderr,
                flush=True,
            )

    return {orig: fallback_short_label(orig, max_len=limit) for orig in unique_names}
