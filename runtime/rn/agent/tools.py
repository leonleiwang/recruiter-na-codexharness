"""Owner-scoped deterministic business tools for the Recruiter-Na Agent."""
from __future__ import annotations

from collections import Counter
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from match.policy_evidence.redactor import redact_text
from rn.agent.renderer import display_candidate_name, render_candidate_batch
from rn.agent.temp_policy import (
    adjust_temp_policy_snapshot,
    contains_sensitive_criteria,
    pending_temp_policy,
    build_temp_policy_from_jd as _build_temp_policy,
    export_temp_policy,
    sanitize_policy_summary,
)
from rn.policy_lifecycle import (
    STATUS_TO_NOTABLE,
    PolicyLifecycleService,
    build_policy_human_view,
    is_policy_admin_allowed,
    parse_alias_list,
)
from rn.hiring_requests import HiringRequestRepository, RequestCancelled, ScreeningSnapshotChanged
from rn.hiring_workflow_v5 import ACTIVE_INPUT_STATUSES, STATUS_LABELS, _latest_batch
from rn.notable_sync.record_links import NotableResumeLinkResolver
from rn.notable_sync.screening_sync import ScreeningNotableWriter
from rn.progress import emit_progress
from rn.resume_delivery import ResumeDeliveryError
from rn.resume_intake.recruitment import PositionRequired
from rn.resume_screening.decision.policy_registry import PolicyRegistry, PolicyRoute, _normalize_title
from rn.resume_screening.decision.screening_v5 import UnsupportedScreeningPolicy


def _diagnose(event: str, **fields: Any) -> None:
    detail = " ".join(f"{key}={value}" for key, value in fields.items() if value not in (None, ""))
    print(f"[agent] {event}{' ' + detail if detail else ''}", file=sys.stderr, flush=True)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
    except Exception:
        return None
    return None


def _parse_ordinal_ref(ref: str) -> int | None:
    text = str(ref or "").strip()
    if text in {"1", "2", "3", "4", "5", "6", "7", "8"}:
        return int(text) - 1
    circled = "①②③④⑤⑥⑦⑧"
    if len(text) == 1 and text in circled:
        return circled.index(text)
    match = re.fullmatch(r"第\s*([1-8一二三四五六七八])\s*(?:个|位|名|人)?", text)
    if match:
        token = match.group(1)
        mapping = {
            "1": 0, "2": 1, "3": 2, "4": 3, "5": 4, "6": 5, "7": 6, "8": 7,
            "一": 0, "二": 1, "三": 2, "四": 3, "五": 4, "六": 5, "七": 6, "八": 7,
        }
        return mapping.get(token)
    return None


def _is_hr_allowed(owner: str) -> bool:
    """Optional allowlist for Scenario B pool browsing and temp Policy tools."""
    raw = (os.environ.get("RECRUITER_HR_ROLE_OWNERS") or "").strip()
    if not raw:
        return True
    allowed = {x.strip().casefold() for x in raw.split(",") if x.strip()}
    norm_owner = str(owner or "").strip().casefold()
    bare_owner = norm_owner.removeprefix("dingtalk:")
    return norm_owner in allowed or bare_owner in allowed


def _experience_bucket(years: Any) -> str:
    if years in (None, ""):
        return "未知"
    try:
        val = float(years)
    except (TypeError, ValueError):
        return "未知"
    if val < 1:
        return "1年以内/应届"
    if val < 3:
        return "1-3年"
    if val < 5:
        return "3-5年"
    if val < 10:
        return "5-10年"
    return "10年以上"


def _sanitize_policy_summary(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Return hiring-manager-safe plain-language summary of a frozen Policy."""
    return sanitize_policy_summary(snapshot)


def _match_route_by_titles(registry: PolicyRegistry, titles: list[str]) -> PolicyRoute | None:
    normalized = {_normalize_title(t) for t in titles if _normalize_title(t)}
    if not normalized:
        return None
    for route in registry.routes():
        if normalized.intersection(route.titles):
            return route
    return None


def _build_screening_summary(result: dict[str, Any]) -> dict[str, Any]:
    recommendations = result.get("recommendations") or []
    ready_count = sum(1 for r in recommendations if r.get("readiness") != "needs_verification")
    needs_verification_count = sum(1 for r in recommendations if r.get("readiness") == "needs_verification")
    summary: dict[str, Any] = {
        "evaluated_count": int(result.get("evaluated_count") or (len(recommendations) + int(result.get("reject_count") or 0))),
        "pass_count": int(result.get("pass_count") or len(recommendations)),
        "ready_count": ready_count,
        "needs_verification_count": needs_verification_count,
        "reject_count": int(result.get("reject_count") or 0),
        "technical_failure_count": int(result.get("technical_failure_count") or 0),
    }
    if result.get("tier_mode"):
        summary["tier_mode"] = result["tier_mode"]
        summary["tier_counts"] = result.get("tier_counts") or {}
        summary["t3_highlights"] = result.get("t3_highlights") or []
        summary["tier_meta"] = result.get("tier_meta") or {}
    if isinstance(result.get("short_labels"), dict) and result["short_labels"]:
        summary["short_labels"] = dict(result["short_labels"])
    if "hard_filter_names" in result and isinstance(result.get("hard_filter_names"), list):
        summary["hard_filter_names"] = [str(x) for x in result["hard_filter_names"] if str(x).strip()]
    return summary


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_supported_positions",
            "description": "查询当前已配置冻结筛选标准（Policy）、支持自动评估的岗位清单及有效简历人数，同时列出库中存在简历但尚未配置 Policy 的岗位。",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "resolve_position_and_policy",
            "description": "根据用户提到的岗位名称或粘贴的 JD 文本，匹配库中活跃岗位、有效简历人数以及已冻结的 Policy 摘要。用于判断岗位是否可直接开始筛选、是否多命中需确认、或是否暂未配置 Policy。",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "用户提到的岗位名称或简称，如 HRSSC、学科运营、二代测序主管"},
                    "jd_text": {"type": "string", "description": "用户粘贴的完整 JD 文本（如有）"},
                },
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_or_update_request",
            "description": "创建或更新当前用户的招聘需求工单（绑定岗位、筛选时间范围、本次额外关注要求等）。创建后状态为 JD_READY，不会修改冻结 Policy 本体。",
            "parameters": {
                "type": "object",
                "properties": {
                    "position_title": {"type": "string", "description": "岗位名称"},
                    "position_id": {"type": "integer", "description": "已匹配的活跃岗位 ID（如有）"},
                    "extra_requirements": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "用户顺带提出的额外要求/关注项（如“有社保公积金实操经验”），将作为面试重点/关注项记录",
                    },
                    "resume_window_months": {
                        "description": "筛选简历的时间范围，正整数月数（默认 6）或字符串 'all'",
                        "oneOf": [{"type": "integer", "minimum": 1}, {"type": "string", "enum": ["all"]}],
                    },
                    "jd_text": {"type": "string", "description": "用户提供的 JD 文本（如有）"},
                    "request_id": {"type": "string", "description": "要更新的已有需求编号（可选）"},
                },
                "required": ["position_title"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "start_screening",
            "description": "启动指定（或当前聚焦）招聘需求的正式简历筛选，返回本轮多级筛选总览及首批最多 3 位推荐候选人卡片。只有用户明确确认或明确要求“直接筛”时调用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦的活跃需求"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_next_candidates",
            "description": "按梯队获取下一组尚未推荐过的候选人（换一批 / 继续推荐；旧快照回退为最多 3 人）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦需求"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_tier_candidates",
            "description": "按指定梯队查看候选人（T1=第一梯队/优先推荐，T2=第二梯队/达标备选，T3=特例潜力）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "tier": {"type": "string", "enum": ["T1", "T2", "T3"], "description": "目标梯队"},
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦需求"},
                },
                "required": ["tier"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_batch",
            "description": "重新展示当前这一批已推荐的候选人卡片及最新下载链接。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦需求"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_candidate_evidence",
            "description": "只读查询已推荐候选人的评估证据和简历事实，用于回答追问或对比（如“第1个和第2个有什么区别”“他有没有做过社保”）。不会重跑筛选，只能查询已展示过的候选人。",
            "parameters": {
                "type": "object",
                "properties": {
                    "candidate_refs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "候选人序号（如 '1'、'2'、'第1个'）或姓名列表",
                    },
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦需求"},
                },
                "required": ["candidate_refs"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "select_candidate",
            "description": "选中某位已推荐的候选人，将需求置为 SELECTED 并准备原件简历文件投递。",
            "parameters": {
                "type": "object",
                "properties": {
                    "candidate_ref": {"type": "string", "description": "候选人序号（如 '1'、'第2个'）或姓名"},
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦需求"},
                },
                "required": ["candidate_ref"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "redeliver_resume",
            "description": "重新准备并补发已选中候选人的原件简历文件。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "已选状态的需求编号，不传则使用最近一个 SELECTED 需求"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_my_requests",
            "description": "查询当前用户本人发起的招聘需求列表及进展。",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "pause_or_resume_request",
            "description": "暂停或恢复当前用户本人的某个招聘需求。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["pause", "resume"]},
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦需求"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_my_request",
            "description": "随时取消或删除当前用户本人的招聘工单/需求（仅移除本人需求入口，绝不删除简历库数据）。支持按需求编号、岗位名称或当前聚焦需求执行；action='cancel' 保留记录并标记为已取消，action='delete' 彻底从列表中隐藏。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "要取消/删除的需求编号（如 REQ-20261223-XXXX）"},
                    "position_title": {"type": "string", "description": "要取消/删除的岗位名称（当用户只说“取消 HRSSC 工单”未给编号时填写）"},
                    "delete_current": {"type": "boolean", "description": "当用户明确说取消/删除当前工单或当前需求（如“取消工单”“不要这个了”“删除当前需求”）时设为 true"},
                    "action": {
                        "type": "string",
                        "enum": ["delete", "cancel"],
                        "description": "cancel=取消工单（状态置为 CANCELLED，保留历史）；delete=删除工单（从列表隐藏，默认 delete）",
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "retry_pending_evaluations",
            "description": "重试当前需求中因技术问题尚未完成评估的候选人。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "需求编号，不传则使用当前聚焦需求"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "browse_position_resumes",
            "description": "场景 B：在无需 Policy 的情况下，只读浏览指定岗位的简历池整体分布（总人数、学历/年限/常见岗位与技能）以及分页后的脱敏代表简历摘要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "position_title": {"type": "string", "description": "岗位名称或简称"},
                    "position_id": {"type": "integer", "description": "已匹配的活跃岗位 ID（如有）"},
                    "offset": {"type": "integer", "minimum": 0, "description": "分页起始位置，默认 0"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 5, "description": "每批返回代表简历数，默认 4"},
                    "resume_window_months": {
                        "description": "查看的时间范围（正整数月数或 'all'），默认 6",
                        "oneOf": [{"type": "integer", "minimum": 1}, {"type": "string", "enum": ["all"]}],
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "build_temp_policy_from_jd",
            "description": "场景 B：根据 HR 提供的 JD 文本在线编译工单级临时 Policy 2.0，仅绑定当前工单，绝不修改正式冻结 Policy 库。返回人话版筛选标准摘要供 HR 确认或微调。",
            "parameters": {
                "type": "object",
                "properties": {
                    "jd_text": {"type": "string", "description": "完整或整理后的岗位 JD 文本"},
                    "position_title": {"type": "string", "description": "岗位名称"},
                    "position_id": {"type": "integer", "description": "已匹配的活跃岗位 ID（如有）"},
                    "request_id": {"type": "string", "description": "已有需求编号（可选）"},
                },
                "required": ["jd_text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "adjust_temp_policy",
            "description": "场景 B：对当前工单的临时 Policy 2.0 做确定性微调（设为硬门槛/重点评估/加分项、移除或新增判据）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "operations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "op": {"type": "string", "enum": ["set_hard", "set_focus", "set_bonus", "remove", "add"]},
                                "criterion": {"type": "string", "description": "判据名称或 ID"},
                                "level": {"type": "string", "enum": ["hard", "must", "bonus"], "description": "仅 op='add' 时使用"},
                                "definition": {"type": "string", "description": "仅 op='add' 时可选说明"},
                            },
                            "required": ["op", "criterion"],
                            "additionalProperties": False,
                        },
                    },
                    "request_id": {"type": "string", "description": "需求编号（可选）"},
                },
                "required": ["operations"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_temp_policy_for_review",
            "description": "将当前工单验证满意的临时 Policy 2.0 导出到待审核目录，供 HR 后续走正式冻结流程（不直接改正式库）。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "需求编号（可选）"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_rejected_candidates",
            "description": "淘汰复核通道：查询本工单中被硬门槛淘汰的候选人及触发原因，帮助 HR 检查是否标准过严或误杀。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "需求编号（可选）"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "register_policy_from_jd",
            "description": "正式岗位 Policy 闭环：根据上传的 JD 文件提取文本或带注册意图的 JD 文本，编译并注册正式 Policy 2.0，自动同步到钉钉多维表「岗位Policy表」供 HR 轻审批/抽检。若同名或高相似岗位已存在，会先返回 CONFLICT_CONFIRM_REQUIRED 请用户确认是升级(upgrade)还是新建(create_new)。无阻塞问题时自动生效（自动生效-待抽检）；有阻塞问题时暂不生效并标红提醒。",
            "parameters": {
                "type": "object",
                "properties": {
                    "jd_text": {"type": "string", "description": "完整 JD 文本"},
                    "position_title": {"type": "string", "description": "岗位名称"},
                    "mode": {"type": "string", "enum": ["auto", "upgrade", "create_new"], "description": "auto=先检查同名/相似冲突；upgrade=升级已有 Policy 到新版本；create_new=强制新建独立 Policy"},
                    "target_policy_id": {"type": "string", "description": "mode='upgrade' 时指定的已有 Policy ID（可选）"},
                    "aliases": {"type": "array", "items": {"type": "string"}, "description": "可选匹配别名列表"},
                    "default_location": {"type": "string", "description": "可选默认城市"},
                    "force_publish": {"type": "boolean", "description": "仅当 HR 明确确认放行阻塞项并强制发布时设为 true"},
                },
                "required": ["jd_text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "adjust_registered_policy",
            "description": "对已注册的正式 Policy（或其待审阻塞草稿）进行判据微调（设为硬门槛/重点评估/加分项、移除或新增判据），自动生成新版本并同步到多维表「岗位Policy表」。",
            "parameters": {
                "type": "object",
                "properties": {
                    "policy_id": {"type": "string", "description": "Policy ID（可选，若提供岗位名称也可自动匹配）"},
                    "position_title": {"type": "string", "description": "岗位名称（可选）"},
                    "operations": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "op": {"type": "string", "enum": ["set_hard", "set_focus", "set_bonus", "remove", "add"]},
                                "criterion": {"type": "string", "description": "判据名称或 ID"},
                                "level": {"type": "string", "enum": ["hard", "must", "bonus"], "description": "仅 op='add' 时使用"},
                                "definition": {"type": "string", "description": "仅 op='add' 时可选说明"},
                            },
                            "required": ["op", "criterion"],
                            "additionalProperties": False,
                        },
                    },
                    "reason": {"type": "string", "description": "微调原因说明"},
                    "resolve_blocking": {"type": "boolean", "description": "若同时确认放行剩余阻塞项则设为 true"},
                },
                "required": ["operations"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "promote_temp_policy_to_formal",
            "description": "将当前工单验证满意的临时 Policy 一键转正发布为正式 Policy 2.0，并同步到钉钉多维表「岗位Policy表」。",
            "parameters": {
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "description": "需求编号（可选）"},
                    "position_title": {"type": "string", "description": "岗位名称（可选）"},
                    "mode": {"type": "string", "enum": ["auto", "upgrade", "create_new"]},
                    "target_policy_id": {"type": "string"},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "default_location": {"type": "string"},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "manage_registered_policy",
            "description": "管理正式 Policy 状态与多维表同步：查看列表(list)、查看详情(get)、停用下线(disable)、重新启用(enable)、确认放行待审阻塞草稿(approve)、更新别名/默认城市/备注(update_meta)、立即与多维表双向同步(sync_notable)。",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "get", "disable", "enable", "approve", "update_meta", "sync_notable"]},
                    "policy_id": {"type": "string"},
                    "position_title": {"type": "string"},
                    "aliases": {"type": "array", "items": {"type": "string"}},
                    "default_location": {"type": "string"},
                    "hr_note": {"type": "string"},
                    "resolution_reason": {"type": "string"},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
        },
    },
]


class RecruiterToolKit:
    """Deterministic business tool execution layer enforced with owner isolation."""

    def __init__(
        self,
        *,
        request_repo: HiringRequestRepository,
        policy_registry: PolicyRegistry,
        screening_service: Any,
        intake_source: Any | None = None,
        delivery_service: Any | None = None,
        download_service: Any | None = None,
        profile_repo: Any | None = None,
        policy_builder_model: Any | None = None,
        policy_lifecycle: PolicyLifecycleService | None = None,
        notable_links: NotableResumeLinkResolver | None = None,
        screening_notable_writer: ScreeningNotableWriter | None = None,
    ) -> None:
        self.requests = request_repo
        self.policy_registry = policy_registry
        self.screening = screening_service
        self.intake_source = intake_source
        self.delivery = delivery_service
        self.downloads = download_service
        self.profiles = profile_repo
        self.policy_builder_model = policy_builder_model
        self.policy_lifecycle = policy_lifecycle or PolicyLifecycleService(registry=self.policy_registry)
        self.notable_links = notable_links if notable_links is not None else NotableResumeLinkResolver.from_env()
        self.screening_notable_writer = (
            screening_notable_writer
            if screening_notable_writer is not None
            else ScreeningNotableWriter.from_env()
        )

    def _sync_screening_to_notable(self, request: dict[str, Any], result: dict[str, Any]) -> None:
        writer = self.screening_notable_writer
        if writer is None or not getattr(writer, "enabled", False):
            return
        try:
            report = writer.write_screening_result(request, result, notable_links=self.notable_links)
            print(
                f"[notable-screening-sync] ok request={request.get('request_id')} "
                f"sheet={report.get('sheet_name')} written={report.get('written')} "
                f"deleted={report.get('deleted', 0)}",
                file=sys.stderr,
                flush=True,
            )
        except Exception as exc:
            _diagnose("notable_screening_write_failed", request=request.get("request_id"), error=f"{type(exc).__name__}:{exc}")

    def _active_positions(self) -> list[dict[str, Any]]:
        if self.intake_source is None or not hasattr(self.intake_source, "store"):
            return []
        try:
            return list(self.intake_source.store.active_positions() or [])
        except Exception as exc:
            _diagnose("active_positions_failed", error=f"{type(exc).__name__}: {exc}")
            return []

    def _download_links(self, request: dict[str, Any], batch: list[dict[str, Any]]) -> dict[str, str]:
        links: dict[str, str] = {}
        from rn.resume_downloads import DownloadDenied
        for candidate in batch:
            cid = str(candidate.get("candidate_id") or "")
            if not cid:
                continue
            if self.notable_links is not None and self.notable_links.enabled:
                notable_url = self.notable_links.url_for(candidate)
                if notable_url:
                    links[cid] = notable_url
                    continue
            if self.downloads is None:
                continue
            try:
                links[cid] = self.downloads.url_for(request, cid)
            except (DownloadDenied, OSError, RuntimeError, ValueError):
                _diagnose("resume_download_unavailable")
        return links

    def _focused_active(self, owner: str) -> dict[str, Any] | None:
        return (
            self.requests.focused_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES)
            or self.requests.latest_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES)
        )

    def _resolve_target_request(self, owner: str, request_id: str = "", *, allow_selected: bool = False) -> dict[str, Any] | None:
        rid = str(request_id or "").strip().upper()
        if rid:
            target = self.requests.get_for_owner(owner, rid)
        else:
            target = self.requests.focused_for_owner(owner) if allow_selected else None
            target = target or self._focused_active(owner)
        return target

    def _match_position_entries(self, query: str, active: list[dict[str, Any]]) -> list[dict[str, Any]]:
        norm_q = _normalize_title(query)
        if not norm_q or not active:
            return []
        exact: list[dict[str, Any]] = []
        for p in active:
            names = [str(p.get("position_name") or "")]
            raw_aliases = p.get("aliases")
            if isinstance(raw_aliases, str):
                try:
                    parsed = json.loads(raw_aliases)
                    if isinstance(parsed, list):
                        names.extend(str(a) for a in parsed)
                except Exception:
                    pass
            elif isinstance(raw_aliases, list):
                names.extend(str(a) for a in raw_aliases)
            if any(_normalize_title(n) == norm_q for n in names if n):
                exact.append(p)
        if exact:
            return exact
        # Check store.position exact/alias resolution
        if self.intake_source is not None and hasattr(self.intake_source, "store"):
            try:
                pid = self.intake_source.store.position(query, create=False)
                hit = [p for p in active if int(p["id"]) == int(pid)]
                if hit:
                    return hit
            except Exception:
                pass
        return []

    def _supported_positions_payload(self, active: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        active = active if active is not None else self._active_positions()
        routes = self.policy_registry.routes()
        matched_pos_ids: set[int] = set()
        supported: list[dict[str, Any]] = []
        for route in routes:
            count = 0
            matched_names: list[str] = []
            for p in active:
                p_norm = _normalize_title(p.get("position_name"))
                aliases: list[str] = []
                raw_aliases = p.get("aliases")
                if isinstance(raw_aliases, str):
                    try:
                        parsed = json.loads(raw_aliases)
                        if isinstance(parsed, list):
                            aliases = [_normalize_title(a) for a in parsed]
                    except Exception:
                        pass
                elif isinstance(raw_aliases, list):
                    aliases = [_normalize_title(a) for a in raw_aliases]
                if p_norm in route.titles or any(a in route.titles for a in aliases):
                    matched_pos_ids.add(int(p["id"]))
                    count += int(p.get("app_count") or 0)
                    matched_names.append(str(p.get("position_name") or ""))
            primary_name = matched_names[0] if matched_names else (route.titles[0] if route.titles else route.policy_id)
            supported.append({
                "position_name": primary_name,
                "aliases": list(route.titles[:4]),
                "candidate_count": count if active else None,
                "default_location": route.default_location or "",
            })
        without_policy = [
            {
                "position_name": str(p.get("position_name") or ""),
                "candidate_count": int(p.get("app_count") or 0),
            }
            for p in active
            if int(p["id"]) not in matched_pos_ids and int(p.get("app_count") or 0) > 0
        ]
        return {
            "supported_positions": supported,
            "positions_without_policy": without_policy,
        }

    def _resolve_shown_candidate(self, request: dict[str, Any], ref: str) -> dict[str, Any] | None:
        ranking = request.get("ranking") or []
        shown_ids = [str(x) for x in (request.get("recommended_candidate_ids") or [])]
        shown_set = set(shown_ids)
        shown = [x for x in ranking if str(x.get("candidate_id") or "") in shown_set]
        if not shown:
            return None
        idx = _parse_ordinal_ref(ref)
        if idx is not None:
            latest = _latest_batch(request, shown)
            if 0 <= idx < len(latest):
                return latest[idx]
            return None
        token = str(ref or "").strip()
        if not token:
            return None

        def unique(matches):
            return matches[0] if len(matches) == 1 else None

        ids = [x for x in shown if str(x.get("candidate_id") or "") == token]
        if ids:
            return unique(ids)
        if token.startswith("#") and token[1:].isdigit():
            return unique([x for x in shown if str(x.get("candidate_id") or "").endswith(f"-{token[1:]}")])
        exact = [x for x in shown if token in (str(x.get("name") or "").strip(), display_candidate_name(x))]
        if exact:
            return unique(exact)
        return unique([x for x in shown if token in str(x.get("name") or "") or token in display_candidate_name(x)])

    def _store_evaluations(
        self,
        owner: str,
        request: dict[str, Any],
        result: dict[str, Any],
        *,
        append: bool = False,
    ) -> dict[str, Any]:
        old = {x["candidate_id"]: x for x in ((request.get("request") or {}).get("pending_evaluations") or [])}
        attempted = set(result.get("attempted_candidate_ids") or [])
        pending = [x for cid, x in old.items() if cid not in attempted] if append else []
        for failed in result.get("failures") or []:
            cid = failed["candidate_id"]
            pending.append({
                "candidate_id": cid,
                "source_resume_ref": failed["source_resume_ref"],
                "attempts": int(old.get(cid, {}).get("attempts", 0)) + 1,
            })
        kwargs: dict[str, Any] = {
            "resume_count": int(result.get("resume_count") or 0),
            "trace_dir": str(result.get("trace_dir") or ""),
            "pending_evaluations": pending,
            "append": append,
            "expected_revision": request["request"].get("screening_revision", 0),
            "preserve_shown": request["status"] == "WAITING_HR_SOURCING" or bool(request.get("_refresh_intake_snapshot")),
        }
        if "intake_binding" in result:
            kwargs["intake_binding"] = result["intake_binding"]
        return self.requests.set_recommendations_for_owner(
            owner, request["request_id"], result.get("recommendations") or [], **kwargs
        )

    def _prepare_delivery(self, selected: dict[str, Any], side_effects: dict[str, Any]) -> bool:
        if self.delivery is None:
            return False
        try:
            side_effects["resume_delivery"] = {
                **self.delivery.prepare(selected),
                "request_id": selected["request_id"],
                "candidate_id": selected["selected_candidate_id"],
                "screening_revision": selected["request"].get("screening_revision", 0),
                "snapshot_key": (selected["request"].get("intake_snapshot") or {}).get("key"),
            }
            return True
        except ResumeDeliveryError as exc:
            _diagnose(
                "resume_delivery_failed",
                request=selected.get("request_id"),
                candidate=selected.get("selected_candidate_id"),
                reason=str(exc) or type(exc).__name__,
            )
            return False

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        owner: str,
        conversation_id: str,
        side_effects: dict[str, Any],
    ) -> dict[str, Any]:
        handlers = {
            "list_supported_positions": self._list_supported_positions,
            "resolve_position_and_policy": self._resolve_position_and_policy,
            "create_or_update_request": self._create_or_update_request,
            "start_screening": self._start_screening,
            "get_next_candidates": self._get_next_candidates,
            "get_tier_candidates": self._get_tier_candidates,
            "get_current_batch": self._get_current_batch,
            "get_candidate_evidence": self._get_candidate_evidence,
            "select_candidate": self._select_candidate,
            "redeliver_resume": self._redeliver_resume,
            "list_my_requests": self._list_my_requests,
            "pause_or_resume_request": self._pause_or_resume_request,
            "delete_my_request": self._delete_my_request,
            "retry_pending_evaluations": self._retry_pending_evaluations,
            "browse_position_resumes": self._browse_position_resumes,
            "build_temp_policy_from_jd": self._build_temp_policy_from_jd,
            "adjust_temp_policy": self._adjust_temp_policy,
            "export_temp_policy_for_review": self._export_temp_policy_for_review,
            "list_rejected_candidates": self._list_rejected_candidates,
            "register_policy_from_jd": self._register_policy_from_jd,
            "adjust_registered_policy": self._adjust_registered_policy,
            "promote_temp_policy_to_formal": self._promote_temp_policy_to_formal,
            "manage_registered_policy": self._manage_registered_policy,
        }
        handler = handlers.get(name)
        if handler is None:
            return {"error": f"UNKNOWN_TOOL:{name}"}
        try:
            # Cancelled requests remain in history and can still be deleted.
            rid = str((arguments or {}).get("request_id") or "").strip().upper()
            if rid and name != "delete_my_request":
                target = self.requests.get_for_owner(owner, rid)
                if target and target["status"] == "CANCELLED":
                    raise RequestCancelled("REQUEST_CANCELLED")
            previous_id = side_effects.get("request_id")
            previous_batch = side_effects.get("candidates")
            if name in {"select_candidate", "redeliver_resume"}:
                side_effects.pop("resume_delivery", None)
            result = handler(owner=owner, conversation_id=conversation_id, side_effects=side_effects, **(arguments or {}))
            affected = side_effects.get("request_id")
            if affected and (affected != previous_id or side_effects.get("state") in {"CANCELLED", "DELETED"}
                             or name in {"create_or_update_request", "build_temp_policy_from_jd", "adjust_temp_policy"}):
                if name not in {"select_candidate", "redeliver_resume"}:
                    side_effects.pop("resume_delivery", None)
                if previous_batch is side_effects.get("candidates"):
                    for key in ("candidates", "canonical_markdown", "decision_summary", "trace_dir"):
                        side_effects.pop(key, None)
            return result
        except ScreeningSnapshotChanged as exc:
            return {"error": str(exc), "message": "岗位或筛选要求已更新，请按最新需求重新筛选。"}
        except TypeError as exc:
            return {"error": f"INVALID_TOOL_ARGUMENTS:{exc}"}
        except RequestCancelled:
            return {"error": "REQUEST_CANCELLED", "message": "该招聘需求已取消，不能继续操作。"}
        except PermissionError:
            return {"error": "REQUEST_NOT_FOUND_OR_NOT_OWNED"}
        except Exception as exc:
            _diagnose("tool_error", tool=name, error=f"{type(exc).__name__}: {exc}")
            return {"error": f"TOOL_EXECUTION_FAILED:{type(exc).__name__}"}

    def _list_supported_positions(self, **_: Any) -> dict[str, Any]:
        return self._supported_positions_payload()

    def _resolve_position_and_policy(self, *, query: str, jd_text: str = "", **_: Any) -> dict[str, Any]:
        q = str(query or "").strip()
        jd = str(jd_text or "").strip()
        active = self._active_positions()

        matched_positions: list[dict[str, Any]] = []
        if active:
            matched_positions = self._match_position_entries(q, active)
            if not matched_positions and self.intake_source is not None and getattr(self.intake_source, "position_matcher", None):
                try:
                    llm_match = self.intake_source.position_matcher(jd or q, active, title_hint=q)
                    ids = [int(pid) for pid in (llm_match.get("matched_position_ids") or [])]
                    if ids:
                        id_set = set(ids)
                        suggested = [p for p in active if int(p["id"]) in id_set]
                        if llm_match.get("confidence") == "high" and len(suggested) == 1:
                            matched_positions = suggested
                        elif suggested:
                            return {
                                "status": "AMBIGUOUS_POSITION",
                                "reason": str(llm_match.get("reason") or "匹配到多个候选岗位"),
                                "candidate_positions": [
                                    {
                                        "position_id": int(p["id"]),
                                        "position_name": str(p.get("position_name") or ""),
                                        "candidate_count": int(p.get("app_count") or 0),
                                        "has_policy": _match_route_by_titles(self.policy_registry, [str(p.get("position_name") or "")]) is not None,
                                    }
                                    for p in suggested
                                ],
                            }
                except Exception as exc:
                    _diagnose("position_matcher_failed", error=f"{type(exc).__name__}: {exc}")

        if len(matched_positions) > 1:
            return {
                "status": "AMBIGUOUS_POSITION",
                "candidate_positions": [
                    {
                        "position_id": int(p["id"]),
                        "position_name": str(p.get("position_name") or ""),
                        "candidate_count": int(p.get("app_count") or 0),
                        "has_policy": _match_route_by_titles(self.policy_registry, [str(p.get("position_name") or "")]) is not None,
                    }
                    for p in matched_positions
                ],
            }

        title_candidates = [q]
        pos_entry = matched_positions[0] if len(matched_positions) == 1 else None
        if pos_entry is not None:
            title_candidates.insert(0, str(pos_entry.get("position_name") or ""))

        route = _match_route_by_titles(self.policy_registry, title_candidates)
        if route is not None:
            snapshot = None
            try:
                snapshot = self.policy_registry.store.load_snapshot(route.policy_id, version=route.version)
            except Exception as exc:
                _diagnose("policy_snapshot_load_failed", policy=route.policy_id, error=str(exc))
            summary = _sanitize_policy_summary(snapshot) if snapshot else {}
            if pos_entry is None and active:
                for p in active:
                    if _normalize_title(p.get("position_name")) in route.titles:
                        pos_entry = p
                        break
            return {
                "status": "MATCHED_READY",
                "position_id": int(pos_entry["id"]) if pos_entry is not None else None,
                "position_name": str(pos_entry.get("position_name")) if pos_entry is not None else (route.titles[0] if route.titles else q),
                "candidate_count": int(pos_entry.get("app_count") or 0) if pos_entry is not None else None,
                "default_window_months": 6,
                "default_location": route.default_location or "",
                "policy_summary": summary,
            }

        supported = self._supported_positions_payload(active)
        if pos_entry is not None:
            return {
                "status": "POSITION_WITHOUT_POLICY",
                "position_id": int(pos_entry["id"]),
                "position_name": str(pos_entry.get("position_name") or q),
                "candidate_count": int(pos_entry.get("app_count") or 0),
                **supported,
            }

        return {
            "status": "NOT_FOUND",
            "query": q,
            **supported,
        }

    def _create_or_update_request(
        self,
        *,
        owner: str,
        conversation_id: str,
        side_effects: dict[str, Any],
        position_title: str,
        position_id: int | None = None,
        extra_requirements: list[str] | None = None,
        resume_window_months: int | str | None = None,
        jd_text: str = "",
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        title = str(position_title or "").strip()
        extras = [str(x).strip() for x in (extra_requirements or []) if str(x).strip()]
        window: int | str = 6
        if resume_window_months == "all":
            window = "all"
        elif isinstance(resume_window_months, int) and resume_window_months >= 1:
            window = resume_window_months

        rid = str(request_id or "").strip().upper()
        if rid:
            existing = self._resolve_target_request(owner, rid)
            if existing is None:
                return {"error": "REQUEST_NOT_FOUND_OR_NOT_OWNED"}
            payload = dict(existing.get("request") or {})
            fields = dict(payload.get("fields") or {})
            old_title = fields.get("position_title")
            old_pid = int(fields["position_id"]) if fields.get("position_id") else None
            old_window = fields.get("resume_window_months", 6)
            position_changed = (
                (bool(title) and title != old_title)
                or (position_id is not None and int(position_id) != old_pid)
            )
            if title:
                fields["position_title"] = title
            if position_id is not None:
                fields["position_id"] = int(position_id)
            elif bool(title) and title != old_title:
                fields.pop("position_id", None)
            if position_changed:
                fields.pop("extra_hard_requirements", None)
                payload.pop("jd_text", None)
                payload.pop("temp_policy_snapshot", None)
            if extras:
                old_extras = list(fields.get("extra_hard_requirements") or [])
                fields["extra_hard_requirements"] = list(dict.fromkeys([*old_extras, *extras]))
            if resume_window_months is not None:
                fields["resume_window_months"] = window
            jd_changed = bool(str(jd_text or "").strip()) and str(jd_text).strip() != payload.get("jd_text")
            if jd_changed:
                payload.pop("temp_policy_snapshot", None)
            scope_changed = (
                position_changed or jd_changed or fields.get("resume_window_months", 6) != old_window
                or fields.get("extra_hard_requirements") != (existing["request"].get("fields") or {}).get("extra_hard_requirements")
            )
            payload["fields"] = fields
            if jd_text:
                payload["jd_text"] = str(jd_text).strip()
            new_status = "JD_READY" if (existing["status"] == "DRAFT" or scope_changed) else existing["status"]
            updated = self.requests.update_for_owner(
                owner,
                rid,
                request=payload,
                jd={} if position_changed or jd_changed else None,
                status=new_status,
                event_type="AGENT_REQUEST_UPDATED",
                reset_screening=scope_changed,
            )
            self.requests.focus_for_owner(owner, rid)
            side_effects["request_id"] = updated["request_id"]
            side_effects["state"] = updated["status"]
            return {
                "request_id": updated["request_id"],
                "status": updated["status"],
                "position_title": updated.get("position_title"),
                "resume_window_months": fields.get("resume_window_months", 6),
                "extra_requirements": fields.get("extra_hard_requirements") or [],
            }

        previous = self._focused_active(owner)
        if previous and previous["status"] != "PAUSED":
            self.requests.update_for_owner(
                owner,
                previous["request_id"],
                status="PAUSED",
                extra={"previous_status": previous["status"]},
                event_type="NEW_REQUEST_CONTEXT_SWITCH",
            )

        fields: dict[str, Any] = {
            "position_title": title,
            "resume_window_months": window,
            "extra_hard_requirements": extras,
        }
        if position_id is not None:
            fields["position_id"] = int(position_id)

        created = self.requests.create(
            owner,
            {
                "status": "JD_READY",
                "fields": fields,
                "provided_fields": list(fields.keys()),
                "profile_match": {"status": "POLICY_DIRECT"},
                "source_text": jd_text or title,
            },
            owner_conversation_id=conversation_id,
        )
        if jd_text:
            payload = dict(created.get("request") or {})
            payload["jd_text"] = str(jd_text).strip()
            created = self.requests.update_for_owner(
                owner, created["request_id"], request=payload, status="JD_READY", event_type="AGENT_JD_ATTACHED"
            )
        side_effects["request_id"] = created["request_id"]
        side_effects["state"] = created["status"]
        return {
            "request_id": created["request_id"],
            "status": created["status"],
            "position_title": created.get("position_title"),
            "resume_window_months": window,
            "extra_requirements": extras,
        }

    def _start_screening(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST", "message": "请先说明要筛选的岗位并创建需求。"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        req_id = str(request["request_id"])
        if request.get("status") == "SCREENING":
            from datetime import datetime, timezone
            updated_raw = str(request.get("updated_at") or "").strip()
            in_flight = True
            if updated_raw:
                try:
                    dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    in_flight = (datetime.now(timezone.utc) - dt).total_seconds() < 600
                except ValueError:
                    in_flight = True
            if in_flight:
                return {
                    "status": "SCREENING_IN_PROGRESS",
                    "request_id": req_id,
                    "message": "当前岗位正在评估中，完成后会自动推送结果，请稍候片刻（如需取消可回复「取消当前工单」）。",
                }
        revision = request["request"].get("screening_revision", 0)
        payload = request["request"]
        snapshot = payload.get("temp_policy_snapshot")
        if snapshot:
            if contains_sensitive_criteria(snapshot):
                return {"error": "TEMP_POLICY_BLOCKED", "message": "临时标准含敏感条件，请修订后再筛选。"}
            digest = snapshot.get("snapshot_sha256")
            if not digest or payload.get("temp_policy_confirmed_hash") != digest:
                side_effects["request_id"] = req_id
                side_effects["state"] = request["status"]
                return {"error": "TEMP_POLICY_CONFIRMATION_REQUIRED", "request_id": req_id,
                        "message": "请先确认本次工单的筛选标准。"}
        from_waiting = request.get("status") == "WAITING_HR_SOURCING"
        old_seen = set(request.get("recommended_candidate_ids") or []) if from_waiting else set()

        emit_progress("SCREENING", "正在建立候选池并执行 Policy 2.0 评估…")
        request = self.requests.update_for_owner(
            owner, req_id, expected_revision=revision, status="SCREENING", event_type="SCREENING_STARTED"
        )
        try:
            screen_req = {**request, "_refresh_intake_snapshot": True} if from_waiting else request
            result = self.screening.screen_request(screen_req)
        except (ScreeningSnapshotChanged, RequestCancelled):
            raise
        except PositionRequired as exc:
            self.requests.update_for_owner(owner, req_id, expected_revision=revision, status="JD_READY", event_type="SCREENING_POSITION_REQUIRED")
            return {
                "status": "POSITION_REQUIRED",
                "request_id": req_id,
                "candidates": [
                    {
                        "position_id": int(p["id"]),
                        "position_name": str(p.get("position_name") or ""),
                        "candidate_count": int(p.get("app_count") or 0),
                    }
                    for p in (exc.candidates or [])
                ],
                "message": "未能唯一确定实际投递岗位，请让用户确认要筛选的岗位。",
            }
        except UnsupportedScreeningPolicy:
            self.requests.update_for_owner(owner, req_id, expected_revision=revision, status="JD_READY", event_type="SCREENING_POLICY_UNSUPPORTED")
            return {
                "status": "POLICY_UNSUPPORTED",
                "request_id": req_id,
                **self._supported_positions_payload(),
                "message": "该岗位尚未配置已冻结的正式 Policy，暂不支持自动评估。",
            }
        except Exception as exc:
            self.requests.update_for_owner(owner, req_id, expected_revision=revision, status="JD_READY", event_type="SCREENING_BACKEND_UNAVAILABLE")
            _diagnose("screening_failed", request=req_id, error=f"{type(exc).__name__}: {exc}")
            return {
                "status": "SCREENING_UNAVAILABLE",
                "request_id": req_id,
                "message": "筛选服务当前不可用，你的招聘需求已保留，请稍后重试或联系管理员。",
            }

        notable_result = result
        recs = result.get("recommendations") or []
        if from_waiting and old_seen:
            recs = [x for x in recs if x.get("candidate_id") not in old_seen]
            result = {**result, "recommendations": recs}

        stored = self._store_evaluations(owner, screen_req, result)
        if from_waiting and old_seen:
            merged_ranking = list(stored.get("ranking") or [])
            reject_count = int(notable_result.get("reject_count") or 0)
            ready_count = sum(1 for r in merged_ranking if r.get("readiness") != "needs_verification")
            needs_verification_count = sum(1 for r in merged_ranking if r.get("readiness") == "needs_verification")
            summary: dict[str, Any] = {
                "evaluated_count": len(merged_ranking) + reject_count,
                "pass_count": len(merged_ranking),
                "ready_count": ready_count,
                "needs_verification_count": needs_verification_count,
                "reject_count": reject_count,
                "technical_failure_count": int(notable_result.get("technical_failure_count") or 0),
            }
            tier_mode = str(notable_result.get("tier_mode") or "").strip()
            if tier_mode:
                t1_count = sum(1 for r in merged_ranking if str(r.get("final_tier") or "T2").upper() == "T1")
                t2_count = sum(1 for r in merged_ranking if str(r.get("final_tier") or "T2").upper() == "T2")
                t3_items = [r for r in merged_ranking if str(r.get("final_tier") or "").upper() == "T3"]
                low_count = sum(1 for r in merged_ranking if str(r.get("final_tier") or "T2").upper() == "LOW")
                summary["tier_mode"] = tier_mode
                summary["tier_counts"] = {
                    "T1": t1_count,
                    "T2": t2_count,
                    "T3": len(t3_items),
                    "LOW": low_count,
                    "REJECTED": reject_count,
                }
                summary["t3_highlights"] = [
                    {
                        "candidate_id": str(item.get("candidate_id") or ""),
                        "name": str(item.get("name") or item.get("candidate_id") or "候选人"),
                        "highlight": str(item.get("tier_highlight") or ""),
                    }
                    for item in t3_items
                ]
                summary["tier_meta"] = notable_result.get("tier_meta") or {}
            if isinstance(notable_result.get("short_labels"), dict) and notable_result["short_labels"]:
                summary["short_labels"] = dict(notable_result["short_labels"])
            if "hard_filter_names" in notable_result and isinstance(notable_result.get("hard_filter_names"), list):
                summary["hard_filter_names"] = [str(x) for x in notable_result["hard_filter_names"] if str(x).strip()]
        else:
            summary = _build_screening_summary(result)
        payload = dict(stored.get("request") or {})
        payload["screening_summary"] = summary
        stored = self.requests.update_for_owner(
            owner, req_id, request=payload, expected_revision=revision,
            status=stored["status"], event_type="SCREENING_SUMMARY_SAVED"
        )
        batch, tier_view = self.requests.next_tier_batch(owner, req_id, expected_revision=revision)
        latest = self.requests.get_for_owner(owner, req_id) or stored
        links = self._download_links(latest, batch)
        markdown = render_candidate_batch(
            latest, batch, download_links=links, include_overview=True, tier_view=tier_view or None
        )

        side_effects["request_id"] = req_id
        side_effects["state"] = latest["status"]
        side_effects["candidates"] = batch
        side_effects["batch_revision"] = revision
        side_effects["decision_summary"] = summary
        side_effects["trace_dir"] = str(result.get("trace_dir") or "")
        side_effects["canonical_markdown"] = markdown
        self.requests.focus_for_owner(owner, req_id)
        self._sync_screening_to_notable(latest, notable_result)

        return {
            "status": latest["status"],
            "request_id": req_id,
            "screening_summary": summary,
            "shown_count": len(batch),
            "shown_candidates": [
                {"ordinal": i, "name": display_candidate_name(c), "readiness": c.get("readiness")}
                for i, c in enumerate(batch, 1)
            ],
            "note": "完整的筛选总览、推荐卡片和下载链接已由系统生成，请勿再调用 get_current_batch，也勿篡改人数或省略下载链接。",
        }

    def _get_next_candidates(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id, allow_selected=True)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        req_id = str(request["request_id"])
        batch, tier_view = self.requests.next_tier_batch(
            owner, req_id, expected_revision=request["request"].get("screening_revision", 0)
        )
        latest = self.requests.get_for_owner(owner, req_id) or request
        links = self._download_links(latest, batch)
        markdown = render_candidate_batch(
            latest, batch, download_links=links, include_overview=False, tier_view=tier_view or None
        )
        side_effects["request_id"] = req_id
        side_effects["state"] = latest["status"]
        side_effects["candidates"] = batch
        side_effects["batch_revision"] = request["request"].get("screening_revision", 0)
        side_effects["canonical_markdown"] = markdown
        self.requests.focus_for_owner(owner, req_id)
        return {
            "status": latest["status"],
            "request_id": req_id,
            "shown_count": len(batch),
            "shown_candidates": [
                {"ordinal": i, "name": c.get("name"), "readiness": c.get("readiness"), "final_tier": c.get("final_tier")}
                for i, c in enumerate(batch, 1)
            ],
        }

    def _get_tier_candidates(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        tier: str,
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id, allow_selected=True)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        target = str(tier or "").strip().upper()
        if target not in {"T1", "T2", "T3"}:
            return {"error": "INVALID_TIER", "message": "梯队参数仅支持 T1、T2、T3。"}
        req_id = str(request["request_id"])
        batch, tier_view = self.requests.next_tier_batch(
            owner, req_id, target_tier=target, expected_revision=request["request"].get("screening_revision", 0)
        )
        latest = self.requests.get_for_owner(owner, req_id) or request
        links = self._download_links(latest, batch)
        markdown = render_candidate_batch(
            latest, batch, download_links=links, include_overview=False, tier_view=tier_view or None
        )
        side_effects["request_id"] = req_id
        side_effects["state"] = latest["status"]
        side_effects["candidates"] = batch
        side_effects["batch_revision"] = request["request"].get("screening_revision", 0)
        side_effects["canonical_markdown"] = markdown
        self.requests.focus_for_owner(owner, req_id)
        return {
            "status": latest["status"],
            "request_id": req_id,
            "tier": target,
            "shown_count": len(batch),
            "shown_candidates": [
                {"ordinal": i, "name": c.get("name"), "readiness": c.get("readiness"), "final_tier": c.get("final_tier")}
                for i, c in enumerate(batch, 1)
            ],
        }

    def _get_current_batch(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id, allow_selected=True)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        req_id = str(request["request_id"])
        shown_ids = set(request.get("recommended_candidate_ids") or [])
        rows = [row for row in (request.get("ranking") or []) if row.get("candidate_id") in shown_ids]
        batch = _latest_batch(request, rows)
        if not batch:
            return {"status": request["status"], "request_id": req_id, "shown_count": 0, "message": "目前还没有已推荐候选人。"}
        links = self._download_links(request, batch)
        if not side_effects.get("canonical_markdown"):
            markdown = render_candidate_batch(request, batch, download_links=links, include_overview=True)
            side_effects["canonical_markdown"] = markdown
        side_effects["request_id"] = req_id
        side_effects["state"] = request["status"]
        side_effects["candidates"] = batch
        side_effects["batch_revision"] = request["request"].get("screening_revision", 0)
        return {
            "status": request["status"],
            "request_id": req_id,
            "shown_count": len(batch),
            "shown_candidates": [
                {"ordinal": i, "name": c.get("name"), "readiness": c.get("readiness")}
                for i, c in enumerate(batch, 1)
            ],
        }

    def _get_candidate_evidence(
        self,
        *,
        owner: str,
        candidate_refs: list[str],
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id, allow_selected=True)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        req_id = str(request["request_id"])
        req_payload = request.get("request") or {}
        trace_candidates: list[Path] = []
        seen_traces: set[str] = set()
        for raw_dir in [request.get("trace_dir"), *reversed(req_payload.get("trace_dirs") or [])]:
            t_str = str(raw_dir or "").strip()
            if t_str and t_str not in seen_traces:
                seen_traces.add(t_str)
                trace_candidates.append(Path(t_str))
        extra_reqs = list((req_payload.get("fields") or {}).get("extra_hard_requirements") or [])

        results: list[dict[str, Any]] = []
        not_found: list[str] = []
        for ref in (candidate_refs or [])[:5]:
            target = self._resolve_shown_candidate(request, str(ref))
            if target is None:
                not_found.append(str(ref))
                continue
            cid = str(target.get("candidate_id") or "")
            expected_ref = str(target.get("source_resume_ref") or "").strip()
            cand_dir: Path | None = None
            source_trace: Path | None = None
            for tdir in trace_candidates:
                candidate_path = tdir / "candidates" / cid
                if not candidate_path.is_dir():
                    continue
                if expected_ref:
                    cand_dec = _read_json(candidate_path / "candidate_decision.json") or {}
                    if str(cand_dec.get("source_resume_ref") or "").strip() == expected_ref:
                        cand_dir = candidate_path
                        source_trace = tdir
                        break
                else:
                    cand_dir = candidate_path
                    source_trace = tdir
                    break
            if expected_ref and cand_dir is None:
                results.append({
                    "ref": str(ref),
                    "name": display_candidate_name(target),
                    "readiness": str(target.get("readiness") or ""),
                    "evidence_unavailable": True,
                    "evidence_note": "该推荐版本对应的原始评估证据已不可用，未混用其他版本简历内容。",
                    "summary": target.get("summary") or {},
                    "hard_checks": (target.get("hard_check_summary") or {}).get("items") or [],
                    "criteria_evidence": [],
                    "needs_verification": [],
                    "interview_focus": target.get("interview_focus") or [],
                    "extra_requirements_to_check": extra_reqs,
                    "resume_highlights": {},
                })
                continue
            policy_defs: dict[str, dict[str, Any]] = {}
            if source_trace is not None:
                snapshot = _read_json(source_trace / "policy_snapshot.json") or {}
                policy_defs = {str(c.get("criterion_id") or ""): c for c in (snapshot.get("criteria") or []) if isinstance(c, dict)}
            decision = (_read_json(cand_dir / "candidate_decision.json") if cand_dir else None) or {}
            review = (_read_json(cand_dir / "review_report.json") if cand_dir else None) or {}
            if not review and cand_dir:
                review = _read_json(cand_dir / "decision_evidence.json") or {}
            facts = (_read_json(cand_dir / "resume_facts.json") if cand_dir else None) or {}

            raw_assessments = review.get("assessments") or review.get("criteria_assessments") or []
            criteria_evidence: list[dict[str, Any]] = []
            for row in raw_assessments:
                if not isinstance(row, dict):
                    continue
                crit_id = str(row.get("criterion_id") or "")
                cdef = policy_defs.get(crit_id) or {}
                ev_list = row.get("evidence") or []
                quote = ""
                if ev_list and isinstance(ev_list[0], dict):
                    src_ref = ev_list[0].get("source_ref")
                    if isinstance(src_ref, dict):
                        quote = str(src_ref.get("quote") or "")
                    if not quote:
                        quote = str(ev_list[0].get("quote") or ev_list[0].get("text") or "")
                criteria_evidence.append({
                    "name": str(cdef.get("name") or row.get("criterion") or crit_id),
                    "criterion_result": str(row.get("criterion_result") or "unknown"),
                    "evidence_status": str(row.get("evidence_status") or "none"),
                    "quote": quote[:200],
                    "reason": str(row.get("reasoning_summary") or row.get("uncertainty_reason") or "").strip()[:200],
                })

            raw_text = str(facts.get("raw_text") or "").strip()
            redacted_excerpt = redact_text(raw_text)["redacted_text"][:2500] if raw_text else ""
            filtered_verification = [
                row for row in (target.get("needs_verification") or [])
                if "需查验相关证明材料" not in (
                    str(row.get("reason") or row.get("evidence") or row.get("detail") or "")
                    if isinstance(row, dict)
                    else str(row or "")
                )
            ]
            results.append({
                "ref": str(ref),
                "name": display_candidate_name(target),
                "readiness": str(target.get("readiness") or ""),
                "summary": target.get("summary") or decision.get("candidate_summary") or {},
                "hard_checks": (decision.get("hard_check_summary") or target.get("hard_check_summary") or {}).get("items") or [],
                "criteria_evidence": criteria_evidence,
                "needs_verification": filtered_verification,
                "interview_focus": target.get("interview_focus") or [],
                "extra_requirements_to_check": extra_reqs,
                "resume_highlights": {
                    "education": facts.get("education") or {},
                    "work_experiences": (facts.get("work_experiences") or [])[:5],
                    "projects": (facts.get("projects") or [])[:5],
                    "skills": (facts.get("skills") or [])[:15],
                    "certifications": (facts.get("certifications") or [])[:10],
                    "redacted_excerpt": redacted_excerpt,
                },
            })

        return {
            "request_id": req_id,
            "candidates": results,
            "not_found_or_not_shown": not_found,
            "grounding_rule": "strictly distinguish 'unknown' (简历未写明/证据不足，需核实) from 'not_satisfied' (明确不满足).",
        }

    def _select_candidate(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        candidate_ref: str,
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id, allow_selected=True)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        target = self._resolve_shown_candidate(request, candidate_ref)
        if target is None:
            side_effects.pop("resume_delivery", None)
            return {"error": "CANDIDATE_NOT_IN_SHOWN_BATCH", "message": "未能唯一确定候选人，请使用当前批次序号或完整候选人编号。"}
        req_id = str(request["request_id"])
        selected = self.requests.select_candidate(
            owner, req_id, str(target["candidate_id"]),
            contact_name=str(target.get("name") or ""),
            expected_revision=request["request"].get("screening_revision", 0),
        )
        delivery_ok = self._prepare_delivery(selected, side_effects)
        side_effects["request_id"] = req_id
        side_effects["state"] = selected["status"]
        return {
            "request_id": req_id,
            "status": selected["status"],
            "selected_name": display_candidate_name(target),
            "resume_delivery_prepared": delivery_ok,
        }

    def _redeliver_resume(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        rid = str(request_id or "").strip().upper()
        if rid:
            request = self.requests.get_for_owner(owner, rid)
        else:
            request = self.requests.focused_for_owner(owner)
            if request is None:
                selected_list = self.requests.list_for_owner(owner, statuses={"SELECTED"}, limit=1)
                request = selected_list[0] if selected_list else None
        if (request is None or request["status"] in {"CANCELLED", "DELETED"}
                or not request.get("selected_candidate_id")):
            return {"error": "NO_SELECTED_REQUEST"}
        delivery_ok = self._prepare_delivery(request, side_effects)
        side_effects["request_id"] = request["request_id"]
        side_effects["state"] = request["status"]
        return {
            "request_id": request["request_id"],
            "status": request["status"],
            "resume_delivery_prepared": delivery_ok,
        }

    def _list_my_requests(self, *, owner: str, **_: Any) -> dict[str, Any]:
        items = self.requests.list_for_owner(owner, limit=20)
        return {
            "count": len(items),
            "requests": [
                {
                    "request_id": item["request_id"],
                    "position_title": item.get("position_title") or "未命名岗位",
                    "status": item["status"],
                    "status_label": STATUS_LABELS.get(item["status"], item["status"]),
                    "shown_count": len(item.get("recommended_candidate_ids") or []),
                    "total_recommended": len(item.get("ranking") or []),
                    "screening_summary": (item.get("request") or {}).get("screening_summary"),
                }
                for item in items
            ],
        }

    def _pause_or_resume_request(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        action: str,
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        req_id = str(request["request_id"])
        if action == "pause":
            paused = self.requests.update_for_owner(
                owner,
                req_id,
                status="PAUSED",
                extra={"previous_status": request["status"]},
                event_type="REQUEST_PAUSED",
            )
            side_effects["request_id"] = req_id
            side_effects["state"] = paused["status"]
            return {"request_id": req_id, "status": paused["status"], "position_title": paused.get("position_title")}
        if action == "resume":
            target_status = request.get("previous_status") or (
                "REVIEWING_CANDIDATES" if request.get("ranking") else "JD_READY"
            )
            restored = self.requests.update_for_owner(
                owner, req_id, status=target_status, event_type="REQUEST_RESUMED"
            )
            self.requests.focus_for_owner(owner, req_id)
            side_effects["request_id"] = req_id
            side_effects["state"] = restored["status"]
            return {"request_id": req_id, "status": restored["status"], "position_title": restored.get("position_title")}
        return {"error": f"INVALID_ACTION:{action}"}

    def _delete_my_request(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        request_id: str = "",
        position_title: str = "",
        delete_current: bool = False,
        action: str = "delete",
        **_: Any,
    ) -> dict[str, Any]:
        act = str(action or "delete").strip().lower()
        if act not in {"delete", "cancel"}:
            return {"error": f"INVALID_ACTION:{action}"}
        rid = str(request_id or "").strip().upper()
        title_q = _normalize_title(position_title)
        target: dict[str, Any] | None = None
        if rid:
            target = self.requests.get_for_owner(owner, rid)
            if target is None:
                return {"error": "REQUEST_NOT_FOUND_OR_NOT_OWNED"}
        elif title_q:
            active_items = [
                item for item in self.requests.list_for_owner(owner, limit=50)
                if item.get("status") not in {"CANCELLED", "CLOSED", "DELETED"}
            ]
            matches = [
                item for item in active_items
                if title_q in _normalize_title(item.get("position_title"))
                or _normalize_title(item.get("position_title")) in title_q
            ]
            if not matches:
                return {"error": "REQUEST_NOT_FOUND_BY_TITLE", "position_title": position_title}
            if len(matches) > 1:
                return {
                    "status": "AMBIGUOUS_DELETE_TARGET",
                    "candidates": [
                        {
                            "request_id": m["request_id"],
                            "position_title": m.get("position_title") or "未命名需求",
                            "status": m["status"],
                            "status_label": STATUS_LABELS.get(m["status"], m["status"]),
                        }
                        for m in matches
                    ],
                    "message": "你有多条同名活跃工单，请指定要取消/删除的需求编号。",
                }
            target = matches[0]
        elif delete_current:
            target = self.requests.focused_for_owner(owner) or self._focused_active(owner)
            if target is None:
                return {"error": "NO_FOCUSED_REQUEST"}
        else:
            active_items = [
                item for item in self.requests.list_for_owner(owner, limit=20)
                if item.get("status") not in {"CANCELLED", "CLOSED", "DELETED"}
            ]
            return {
                "error": "DELETE_TARGET_REQUIRED",
                "active_requests": [
                    {
                        "request_id": m["request_id"],
                        "position_title": m.get("position_title") or "未命名需求",
                        "status_label": STATUS_LABELS.get(m["status"], m["status"]),
                    }
                    for m in active_items
                ],
                "message": "请指定要取消/删除的需求编号，或明确说取消/删除当前工单。",
            }

        if act == "cancel":
            cancelled = self.requests.update_for_owner(
                owner,
                target["request_id"],
                status="CANCELLED",
                event_type="REQUEST_CANCELLED",
            )
            side_effects["request_id"] = cancelled["request_id"]
            side_effects["state"] = "CANCELLED"
            return {
                "request_id": cancelled["request_id"],
                "status": "CANCELLED",
                "action": "cancel",
                "position_title": cancelled.get("position_title") or "未命名需求",
            }

        self.requests.delete_for_owner(owner, target["request_id"])
        side_effects["request_id"] = target["request_id"]
        side_effects["state"] = "DELETED"
        return {
            "request_id": target["request_id"],
            "status": "DELETED",
            "action": "delete",
            "position_title": target.get("position_title") or "未命名需求",
        }

    def _retry_pending_evaluations(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        request = self._resolve_target_request(owner, request_id)
        if request is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        if request["status"] == "CANCELLED":
            return {"error": "REQUEST_CANCELLED"}
        pending = (request.get("request") or {}).get("pending_evaluations") or []
        if not pending:
            return {"status": request["status"], "request_id": request["request_id"], "retried": 0, "message": "当前没有待重试的技术失败候选人。"}
        req_id = str(request["request_id"])
        try:
            result = self.screening.screen_request(request, retry_only=pending)
        except Exception as exc:
            _diagnose("evaluation_retry_failed", request=req_id, error=str(exc))
            return {"error": "RETRY_FAILED", "message": "重试暂未完成，待核实候选人已保留。"}
        stored = self._store_evaluations(owner, request, result, append=True)
        old_summary = (request.get("request") or {}).get("screening_summary") or {}
        merged_ranking = list(stored.get("ranking") or [])
        ready_count = sum(1 for r in merged_ranking if r.get("readiness") != "needs_verification")
        needs_verification_count = sum(1 for r in merged_ranking if r.get("readiness") == "needs_verification")
        pass_count = len(merged_ranking)
        reject_count = int(old_summary.get("reject_count") or 0) + int(result.get("reject_count") or 0)
        still_pending = list((stored.get("request") or {}).get("pending_evaluations") or [])
        merged_summary: dict[str, Any] = {
            "evaluated_count": pass_count + reject_count,
            "pass_count": pass_count,
            "ready_count": ready_count,
            "needs_verification_count": needs_verification_count,
            "reject_count": reject_count,
            "technical_failure_count": len(still_pending),
        }
        tier_mode = str(old_summary.get("tier_mode") or result.get("tier_mode") or "").strip()
        if tier_mode:
            t1_count = sum(1 for r in merged_ranking if str(r.get("final_tier") or "T2").upper() == "T1")
            t2_count = sum(1 for r in merged_ranking if str(r.get("final_tier") or "T2").upper() == "T2")
            t3_items = [r for r in merged_ranking if str(r.get("final_tier") or "").upper() == "T3"]
            low_count = sum(1 for r in merged_ranking if str(r.get("final_tier") or "T2").upper() == "LOW")
            merged_summary["tier_mode"] = tier_mode
            merged_summary["tier_counts"] = {
                "T1": t1_count,
                "T2": t2_count,
                "T3": len(t3_items),
                "LOW": low_count,
                "REJECTED": reject_count,
            }
            merged_summary["t3_highlights"] = [
                {
                    "candidate_id": str(item.get("candidate_id") or ""),
                    "name": str(item.get("name") or item.get("candidate_id") or "候选人"),
                    "highlight": str(item.get("tier_highlight") or ""),
                }
                for item in t3_items
            ]
        payload = dict(stored.get("request") or {})
        payload["screening_summary"] = merged_summary
        stored = self.requests.update_for_owner(
            owner, req_id, request=payload, expected_revision=request["request"].get("screening_revision", 0),
            status=stored["status"], event_type="SCREENING_SUMMARY_MERGED"
        )
        retried_attempted = len(result.get("attempted_candidate_ids") or []) or len(pending)
        retried_passed = len(result.get("recommendations") or [])
        retried_rejected = int(result.get("reject_count") or 0)
        retried_failed = len(result.get("failures") or [])
        retry_notice = (
            f"🔄 **已完成 {retried_attempted} 位待重试候选人评估**"
            f"（通过 {retried_passed} 人、未通过 {retried_rejected} 人、仍失败 {retried_failed} 人），"
            "已合并至原候选池并重新排序。"
        )
        batch, tier_view = self.requests.next_tier_batch(
            owner, req_id, expected_revision=request["request"].get("screening_revision", 0)
        )
        latest = self.requests.get_for_owner(owner, req_id) or stored
        links = self._download_links(latest, batch)
        markdown = render_candidate_batch(
            latest, batch, download_links=links, include_overview=True, retry_notice=retry_notice, tier_view=tier_view or None
        )
        side_effects["request_id"] = req_id
        side_effects["state"] = latest["status"]
        side_effects["candidates"] = batch
        side_effects["batch_revision"] = request["request"].get("screening_revision", 0)
        side_effects["decision_summary"] = merged_summary
        side_effects["canonical_markdown"] = markdown
        merged_rejected: list[dict[str, Any]] = []
        seen_rejected: set[str] = set()
        for raw_dir in (payload.get("trace_dirs") or []):
            snap = _read_json(Path(str(raw_dir)) / "decision_snapshot.json") or {}
            for rej in (snap.get("rejected_candidates") or []):
                if not isinstance(rej, dict):
                    continue
                rcid = str(rej.get("candidate_id") or "")
                if rcid and rcid not in seen_rejected:
                    seen_rejected.add(rcid)
                    merged_rejected.append(rej)
        for rej in (result.get("rejected_candidates") or []):
            if not isinstance(rej, dict):
                continue
            rcid = str(rej.get("candidate_id") or "")
            if rcid and rcid not in seen_rejected:
                seen_rejected.add(rcid)
                merged_rejected.append(rej)
        self._sync_screening_to_notable(
            latest,
            {"recommendations": merged_ranking, "rejected_candidates": merged_rejected},
        )
        return {
            "request_id": req_id,
            "status": latest["status"],
            "screening_summary": merged_summary,
            "retried_attempted": retried_attempted,
            "retried_passed": retried_passed,
            "retried_rejected": retried_rejected,
            "retried_failed": retried_failed,
            "shown_count": len(batch),
            "note": "完整合并总览、推荐卡片和下载链接已由系统生成，请勿篡改人数或省略下载链接。",
        }

    def _browse_position_resumes(
        self,
        *,
        owner: str,
        position_title: str = "",
        position_id: int | None = None,
        offset: int = 0,
        limit: int = 4,
        resume_window_months: int | str | None = 6,
        **_: Any,
    ) -> dict[str, Any]:
        if not _is_hr_allowed(owner):
            return {"error": "HR_ROLE_REQUIRED", "message": "当前账号暂无权限直接浏览岗位简历池。"}
        if self.intake_source is None or not hasattr(self.intake_source, "browse_position"):
            return {"error": "INTAKE_SOURCE_UNAVAILABLE", "message": "当前环境未开启新版简历池浏览。"}
        active = self._active_positions()
        pid = int(position_id) if position_id is not None else None
        pos_name = str(position_title or "").strip()
        if pid is None and pos_name:
            matches = self._match_position_entries(pos_name, active)
            if len(matches) == 1:
                pid = int(matches[0]["id"])
                pos_name = str(matches[0].get("position_name") or pos_name)
            elif len(matches) > 1:
                return {
                    "status": "AMBIGUOUS_POSITION",
                    "candidate_positions": [
                        {"position_id": int(p["id"]), "position_name": str(p.get("position_name") or ""), "candidate_count": int(p.get("app_count") or 0)}
                        for p in matches
                    ],
                }
        if pid is None:
            return {"error": "POSITION_REQUIRED", "available_positions": [{"position_id": int(p["id"]), "position_name": str(p.get("position_name") or ""), "candidate_count": int(p.get("app_count") or 0)} for p in active]}
        if not pos_name:
            hit = next((p for p in active if int(p["id"]) == pid), None)
            pos_name = str(hit.get("position_name") or "") if hit else f"岗位#{pid}"

        months: int | None = 6
        if resume_window_months == "all":
            months = None
        elif isinstance(resume_window_months, int) and resume_window_months >= 1:
            months = resume_window_months

        rows = list(self.intake_source.browse_position(pid, months=months) or [])
        deg_counter = Counter(str(r.get("degree") or "未知") for r in rows)
        exp_counter = Counter(_experience_bucket(r.get("total_work_years")) for r in rows)
        pos_counter = Counter(str(r.get("current_position") or "").strip() for r in rows if str(r.get("current_position") or "").strip())
        skill_counter = Counter(str(s).strip() for r in rows for s in (r.get("skills") or []) if str(s).strip())

        start = max(0, int(offset or 0))
        page_size = min(5, max(1, int(limit or 4)))
        page = rows[start: start + page_size]
        previews = []
        for idx, r in enumerate(page, start + 1):
            raw_text = str(r.get("raw_text") or "").strip()
            snippet = redact_text(raw_text)["redacted_text"][:260] if raw_text else ""
            previews.append({
                "index": idx,
                "name": display_candidate_name(r),
                "degree": r.get("degree") or "未知",
                "total_work_years": r.get("total_work_years"),
                "current_position": r.get("current_position") or "",
                "location": r.get("location") or "",
                "skills": list(r.get("skills") or [])[:6],
                "highlight_excerpt": snippet,
            })

        return {
            "position_id": pid,
            "position_name": pos_name,
            "window_months": months if months is not None else "all",
            "distribution": {
                "total_count": len(rows),
                "degree_distribution": dict(deg_counter.most_common(6)),
                "experience_distribution": dict(exp_counter.most_common(6)),
                "top_positions": [k for k, _ in pos_counter.most_common(5)],
                "top_skills": [k for k, _ in skill_counter.most_common(8)],
            },
            "offset": start,
            "limit": page_size,
            "has_more": (start + page_size) < len(rows),
            "previews": previews,
        }

    def _build_temp_policy_from_jd(
        self,
        *,
        owner: str,
        conversation_id: str,
        side_effects: dict[str, Any],
        jd_text: str,
        position_title: str = "",
        position_id: int | None = None,
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        if not _is_hr_allowed(owner):
            return {"error": "HR_ROLE_REQUIRED", "message": "当前账号暂无权限在线生成临时 Policy。"}
        rid = str(request_id or "").strip().upper()
        req = self._resolve_target_request(owner, rid) if rid else None
        if rid and req is None:
            return {"error": "REQUEST_NOT_FOUND_OR_NOT_OWNED"}
        model = self.policy_builder_model
        if model is None and hasattr(self.screening, "_get_policy_model"):
            model = self.screening._get_policy_model()
        if model is None:
            return {"error": "POLICY_MODEL_UNAVAILABLE"}

        title = str(position_title or "").strip() or (req or {}).get("position_title") or "未命名岗位"
        built = _build_temp_policy(jd_text, position_title=title, owner_staff_id=owner, model=model)
        snapshot = built["snapshot"]
        issues = [*built["issues"], *(built.get("semantic_review") or {}).get("remaining_issues", [])]
        blocking = [row for row in issues if str(row.get("severity")).lower() == "blocking"]
        if str((built.get("semantic_review") or {}).get("outcome", "")).startswith("BLOCKED"):
            return {"error": "TEMP_POLICY_BLOCKED", "message": "临时筛选标准仍有阻塞项，请修订后再生成。"}
        if blocking or contains_sensitive_criteria(snapshot):
            return {"error": "TEMP_POLICY_BLOCKED", "blocking_count": len(blocking),
                    "message": "筛选标准存在阻塞项或敏感条件，请修订岗位说明后重新生成。"}

        if req is None:
            created = self._create_or_update_request(
                owner=owner,
                conversation_id=conversation_id,
                side_effects=side_effects,
                position_title=title,
                position_id=position_id,
                jd_text=jd_text,
            )
            if "error" in created:
                return created
            req = self.requests.get_for_owner(owner, created["request_id"])
            assert req is not None

        payload = dict(req.get("request") or {})
        payload["temp_policy_snapshot"] = pending_temp_policy(snapshot)
        payload["jd_text"] = str(jd_text).strip()
        fields = payload.setdefault("fields", {})
        if title != req.get("position_title") or (
            position_id is not None and fields.get("position_id") and int(position_id) != int(fields["position_id"])
        ):
            fields.pop("extra_hard_requirements", None)
            fields.pop("position_id", None)
        fields["position_title"] = title
        if position_id is not None:
            fields["position_id"] = int(position_id)
        updated = self.requests.update_for_owner(
            owner,
            req["request_id"],
            request=payload,
            jd={},
            status="JD_READY",
            event_type="TEMP_POLICY_BUILT",
            reset_screening=True,
        )
        self.requests.focus_for_owner(owner, updated["request_id"])
        side_effects["request_id"] = updated["request_id"]
        side_effects["state"] = updated["status"]
        out: dict[str, Any] = {
            "request_id": updated["request_id"],
            "status": updated["status"],
            "position_title": updated.get("position_title") or title,
            "is_temp_policy": True,
            "policy_summary": built["summary"],
            "issue_count": len(built["issues"]),
            "note": "这是本次工单专属的临时 Policy（未修改正式库）。请用人话向 HR 展示硬门槛/重点评估项/加分项，确认或微调后再调用 start_screening。",
        }
        if isinstance(built.get("semantic_review"), dict):
            out["semantic_review"] = built["semantic_review"]
        return out

    def _adjust_temp_policy(
        self,
        *,
        owner: str,
        side_effects: dict[str, Any],
        operations: list[dict[str, Any]],
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        if not _is_hr_allowed(owner):
            return {"error": "HR_ROLE_REQUIRED"}
        req = self._resolve_target_request(owner, request_id)
        if req is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        payload = dict(req.get("request") or {})
        temp_snap = payload.get("temp_policy_snapshot")
        if not isinstance(temp_snap, dict):
            return {"error": "NO_TEMP_POLICY", "message": "当前工单还没有可微调的临时 Policy，请先根据 JD 生成临时标准。"}
        updated_snap, notes = adjust_temp_policy_snapshot(temp_snap, operations)
        if updated_snap == temp_snap:
            return {
                "request_id": req["request_id"], "status": req["status"],
                "changes": notes, "policy_summary": sanitize_policy_summary(temp_snap),
            }
        if contains_sensitive_criteria(updated_snap):
            return {"error": "TEMP_POLICY_BLOCKED", "message": "临时标准含敏感条件，请先移除。"}
        payload["temp_policy_snapshot"] = updated_snap if updated_snap.get("state") == "draft" else pending_temp_policy(updated_snap)
        updated = self.requests.update_for_owner(
            owner,
            req["request_id"],
            request=payload,
            status="JD_READY",
            event_type="TEMP_POLICY_ADJUSTED",
            reset_screening=True,
        )
        side_effects["request_id"] = updated["request_id"]
        side_effects["state"] = updated["status"]
        return {
            "request_id": updated["request_id"],
            "status": updated["status"],
            "changes": notes,
            "policy_summary": sanitize_policy_summary(updated_snap),
        }

    def _export_temp_policy_for_review(
        self,
        *,
        owner: str,
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        if not _is_hr_allowed(owner):
            return {"error": "HR_ROLE_REQUIRED"}
        req = self._resolve_target_request(owner, request_id, allow_selected=True)
        if req is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        payload = req.get("request") or {}
        temp_snap = payload.get("temp_policy_snapshot")
        if not isinstance(temp_snap, dict):
            return {"error": "NO_TEMP_POLICY", "message": "当前工单没有临时 Policy 可导出。"}
        exported = export_temp_policy(
            temp_snap,
            request_id=req["request_id"],
            owner_staff_id=owner,
            jd_text=str(payload.get("jd_text") or ""),
        )
        return {
            "request_id": req["request_id"],
            "status": "EXPORTED_FOR_REVIEW",
            **exported,
            "note": "已导出到待审核目录，未直接修改正式冻结 Policy 库。",
        }

    def _list_rejected_candidates(
        self,
        *,
        owner: str,
        request_id: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        req = self._resolve_target_request(owner, request_id, allow_selected=True)
        if req is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        req_payload = req.get("request") or {}
        seen_traces: set[str] = set()
        rejected_by_id: dict[str, dict[str, Any]] = {}
        for raw_dir in [*reversed(req_payload.get("trace_dirs") or []), req.get("trace_dir")]:
            t_str = str(raw_dir or "").strip()
            if not t_str or t_str in seen_traces:
                continue
            seen_traces.add(t_str)
            snap = _read_json(Path(t_str) / "decision_snapshot.json") or {}
            for row in (snap.get("rejected_candidates") or []):
                if not isinstance(row, dict):
                    continue
                cid = str(row.get("candidate_id") or "")
                if not cid or cid in rejected_by_id:
                    continue
                rejected_by_id[cid] = {
                    "name": display_candidate_name(row),
                    "fail_reasons": list(row.get("fail_reasons") or []),
                    "veto_items": list(row.get("veto_items") or []),
                }
        return {
            "request_id": req["request_id"],
            "position_title": req.get("position_title") or "",
            "rejected_count": len(rejected_by_id),
            "rejected_candidates": list(rejected_by_id.values()),
        }

    def _get_policy_builder_model(self) -> Any | None:
        model = self.policy_builder_model
        if model is None and hasattr(self.screening, "_get_policy_model"):
            model = self.screening._get_policy_model()
        return model

    def _resolve_target_policy_id(self, policy_id: str, position_title: str) -> tuple[str | None, dict[str, Any] | None]:
        pid = str(policy_id or "").strip()
        if pid:
            route = self.policy_registry.find_route_by_policy_id(pid, include_inactive=True)
            if route is None:
                return None, {"error": "POLICY_NOT_FOUND", "policy_id": pid}
            return route.policy_id, None
        title = str(position_title or "").strip()
        if not title:
            return None, {"error": "POLICY_IDENTIFIER_REQUIRED", "message": "请提供岗位名称或 Policy ID。"}
        matches = self.policy_registry.find_similar_routes(title, include_inactive=True)
        if not matches:
            return None, {"error": "POLICY_NOT_FOUND", "position_title": title}
        exact = [r for k, r in matches if k == "exact"]
        if len(exact) == 1:
            return exact[0].policy_id, None
        if len(matches) == 1:
            return matches[0][1].policy_id, None
        return None, {
            "status": "AMBIGUOUS_POLICY",
            "candidate_policies": [
                {
                    "policy_id": r.policy_id,
                    "titles": list(r.titles),
                    "version": r.version,
                    "notable_status": STATUS_TO_NOTABLE.get(r.status, r.status),
                }
                for _, r in matches
            ],
        }

    def _register_policy_from_jd(
        self,
        *,
        owner: str,
        jd_text: str,
        position_title: str = "",
        mode: str = "auto",
        target_policy_id: str = "",
        aliases: list[str] | None = None,
        default_location: str = "",
        force_publish: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        if not is_policy_admin_allowed(owner):
            return {"error": "POLICY_ADMIN_REQUIRED", "message": "当前账号暂无权限注册或修改正式 Policy。"}
        model = self._get_policy_builder_model()
        if model is None:
            return {"error": "POLICY_MODEL_UNAVAILABLE"}
        return self.policy_lifecycle.register_policy_from_jd(
            jd_text,
            position_title=position_title,
            owner_staff_id=owner,
            model=model,
            mode=mode,
            target_policy_id=target_policy_id,
            aliases=aliases,
            default_location=default_location,
            force_publish=force_publish,
        )

    def _adjust_registered_policy(
        self,
        *,
        owner: str,
        operations: list[dict[str, Any]],
        policy_id: str = "",
        position_title: str = "",
        reason: str = "",
        resolve_blocking: bool = False,
        **_: Any,
    ) -> dict[str, Any]:
        if not is_policy_admin_allowed(owner):
            return {"error": "POLICY_ADMIN_REQUIRED"}
        resolved_pid, err = self._resolve_target_policy_id(policy_id, position_title)
        if err is not None:
            return err
        assert resolved_pid is not None
        return self.policy_lifecycle.adjust_registered_policy(
            resolved_pid,
            operations=operations,
            owner_staff_id=owner,
            reason=reason,
            resolve_blocking=resolve_blocking,
            model=self._get_policy_builder_model(),
        )

    def _promote_temp_policy_to_formal(
        self,
        *,
        owner: str,
        request_id: str = "",
        position_title: str = "",
        mode: str = "auto",
        target_policy_id: str = "",
        aliases: list[str] | None = None,
        default_location: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        if not is_policy_admin_allowed(owner):
            return {"error": "POLICY_ADMIN_REQUIRED"}
        req = self._resolve_target_request(owner, request_id, allow_selected=True)
        if req is None:
            return {"error": "NO_ACTIVE_REQUEST"}
        payload = req.get("request") or {}
        temp_snap = payload.get("temp_policy_snapshot")
        if not isinstance(temp_snap, dict):
            return {"error": "NO_TEMP_POLICY", "message": "当前工单没有临时 Policy 可转正。"}
        if contains_sensitive_criteria(temp_snap):
            return {"error": "TEMP_POLICY_BLOCKED"}
        if not temp_snap.get("snapshot_sha256") or payload.get("temp_policy_confirmed_hash") != temp_snap["snapshot_sha256"]:
            return {"error": "TEMP_POLICY_CONFIRMATION_REQUIRED"}
        model = self._get_policy_builder_model()
        if model is None:
            return {"error": "POLICY_MODEL_UNAVAILABLE"}
        return self.policy_lifecycle.promote_temp_policy(
            temp_snap,
            jd_text=str(payload.get("jd_text") or ""),
            position_title=position_title or str(req.get("position_title") or ""),
            owner_staff_id=owner,
            model=model,
            mode=mode,
            target_policy_id=target_policy_id,
            aliases=aliases,
            default_location=default_location,
        )

    def _manage_registered_policy(
        self,
        *,
        owner: str,
        action: str,
        policy_id: str = "",
        position_title: str = "",
        aliases: list[str] | None = None,
        default_location: str | None = None,
        hr_note: str | None = None,
        resolution_reason: str = "",
        **_: Any,
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        if not is_policy_admin_allowed(owner):
            return {"error": "POLICY_ADMIN_REQUIRED"}

        if act == "list":
            self.policy_registry.reload()
            rows = []
            for r in self.policy_registry.routes(include_inactive=True):
                rows.append({
                    "policy_id": r.policy_id,
                    "titles": list(r.titles),
                    "version": r.version,
                    "status": r.status,
                    "notable_status": STATUS_TO_NOTABLE.get(r.status, r.status),
                    "default_location": r.default_location,
                    "blocking_issues_count": r.blocking_issues_count,
                    "hr_note": r.hr_note,
                })
            return {"count": len(rows), "policies": rows}

        if act == "sync_notable":
            import os

            base_id = (os.environ.get("DINGTALK_NOTABLE_BASE_ID") or "").strip()
            if not base_id:
                return {"status": "SKIPPED", "reason": "DINGTALK_NOTABLE_BASE_ID_MISSING"}
            from rn.notable_sync.__main__ import _build_client
            from rn.notable_sync.policy_sync import PolicyNotableSyncEngine

            engine = PolicyNotableSyncEngine(self.policy_registry, _build_client(), lifecycle=self.policy_lifecycle)
            return engine.sync_once(direction="both")

        resolved_pid, err = self._resolve_target_policy_id(policy_id, position_title)
        if err is not None:
            return err
        assert resolved_pid is not None
        route = self.policy_registry.find_route_by_policy_id(resolved_pid, include_inactive=True)
        assert route is not None

        if act == "get":
            human_view = None
            if route.pending_draft_id and route.status == "pending_blocking_review":
                bundle = self.policy_lifecycle.load_pending_bundle(resolved_pid, route.pending_draft_id)
                if bundle:
                    human_view = build_policy_human_view(bundle["draft"], jd_text=str(bundle.get("jd_text") or ""))
            elif route.version is not None:
                snap = self.policy_registry.store.load_snapshot(resolved_pid, version=route.version)
                human_view = build_policy_human_view(snap)
            return {
                "policy_id": route.policy_id,
                "titles": list(route.titles),
                "version": route.version,
                "status": route.status,
                "notable_status": STATUS_TO_NOTABLE.get(route.status, route.status),
                "default_location": route.default_location,
                "hr_note": route.hr_note,
                "human_view": human_view,
            }

        if act == "disable":
            return self.policy_lifecycle.update_policy_status_or_metadata(
                resolved_pid, status="disabled", owner_staff_id=owner,
            )
        if act == "enable":
            if route.version is None:
                return {"error": "CANNOT_ENABLE_UNPUBLISHED", "message": "该 Policy 尚有阻塞项未发布，请先使用 approve 确认放行。"}
            return self.policy_lifecycle.update_policy_status_or_metadata(
                resolved_pid, status="active", owner_staff_id=owner,
            )
        if act == "approve":
            if route.pending_draft_id:
                return self.policy_lifecycle.publish_pending_policy(
                    resolved_pid, owner_staff_id=owner, resolution_reason=resolution_reason, source="dingtalk",
                )
            return self.policy_lifecycle.update_policy_status_or_metadata(
                resolved_pid, status="active", owner_staff_id=owner,
            )
        if act == "update_meta":
            parsed_titles = parse_alias_list(aliases) if aliases is not None else None
            return self.policy_lifecycle.update_policy_status_or_metadata(
                resolved_pid,
                titles=parsed_titles,
                default_location=default_location,
                hr_note=hr_note,
                owner_staff_id=owner,
            )
        return {"error": f"UNKNOWN_POLICY_ACTION:{act}"}
