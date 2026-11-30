"""Hiring-manager product workflow for Recruiter-Na v5 Candidate Decision."""
from __future__ import annotations

import json
import re
import sys
from typing import Any

from rn.hiring_requests import HiringRequestRepository
from rn.progress import emit_progress
from rn.resume_screening.decision.screening_v5 import UnsupportedScreeningPolicy
from rn.resume_screening.analysis.jd_card_tags import jd_tag_groups
from rn.resume_screening.decision.criteria_adapter_v5 import build_actual_criteria, supports_inspection_technician
from rn.resume_screening.jd.generator import build_request_jd
from rn.presentation import (
    ProgressRow, RenderedReply, candidate_actions, render_candidate_batch,
    render_intake, render_jd_confirmation, render_progress, render_selection, status_label,
)
from rn.resume_delivery import ResumeDeliveryError


def _diagnose(event: str, **fields: Any) -> None:
    """Host-side diagnostics for journalctl. Never part of a hiring-manager reply."""
    detail = " ".join(f"{key}={value}" for key, value in fields.items() if value not in (None, ""))
    print(f"[workflow] {event}{' ' + detail if detail else ''}", file=sys.stderr, flush=True)


# 这条消息是否可能与"已选需求"有关（简历补发 / 联系安排）。只用来决定要不要把
# 消息交给已选需求解释，不构成意图判定本身。
SELECTED_CONTEXT_HINT = re.compile(
    r"简历|附件|原件|下载|链接|没看到|没收到|重发|补发|改选|换成|改成|联系|外呼|电话|沟通|语音"
)


def _candidate_contact(request: dict[str, Any]) -> dict[str, Any]:
    contact = (request.get("request") or {}).get("candidate_contact") or {}
    return contact if isinstance(contact, dict) else {}


def _contact_reference(text: str, contact: dict[str, Any]) -> bool:
    """True only when the message explicitly names the already-selected candidate."""
    name = str(contact.get("candidate_name") or "").strip()
    return len(name) >= 2 and name in str(text or "")


BASIC_REQUIRED = ["position_title", "department", "headcount", "location", "salary_range", "urgency", "extra_hard_requirements"]
NO_PROFILE_REQUIRED = ["core_responsibilities", "hard_requirements", "key_experience_skills", "bonus_points"]
ACTIVE_INPUT_STATUSES = {"DRAFT", "JD_READY", "SCREENING", "EVALUATION_PENDING", "CANDIDATES_READY", "REVIEWING_CANDIDATES", "WAITING_HR_SOURCING", "NEW_CANDIDATES_AVAILABLE", "PAUSED"}

FIELD_LABELS = {
    "position_title": "岗位名称",
    "department": "用人部门/团队",
    "headcount": "HC 数量",
    "location": "工作地点",
    "salary_range": "薪资预算",
    "urgency": "期望到岗时间/紧急程度",
    "extra_hard_requirements": "本次招聘额外必须满足的条件（没有请写「没有」）",
    "core_responsibilities": "核心职责（3–5 条即可）",
    "hard_requirements": "硬性门槛",
    "key_experience_skills": "关键经验/技能",
    "bonus_points": "加分项（没有请写「没有」）",
}


def _profiles(repo: Any) -> list[Any]:
    if hasattr(repo, "list_all"):
        return list(repo.list_all())
    if hasattr(repo, "all"):
        return list(repo.all())
    return []


# ── 语义意图分类 ──

INTENT_CLASSIFY_PROMPT = """你是招聘助手意图分类器。根据用户消息和当前招聘需求状态，输出 JSON 判断用户最可能的意图。

当前需求状态: {status}
岗位名称: {title}
当前待补字段: {missing}
用户消息: {text}

可能的意图（选一个）:
- next_batch: 想换一批/继续推荐/继续筛选/再筛/再推/不合适/都看看/还有其他人/下一组/还有吗
- show_current_batch: 再次查看当前这一批已推荐候选人或他们的简历下载链接；不是换一批，也不是选择某人
- retry_pending: 重试尚未完成/技术失败的候选人评估，或请重新核实这些人
- select: 选某人/确定了/这个人可以/要这个/就这个
- start_screen: 开始筛选/开始推荐/确认JD/可以筛选
- pause: 暂停/挂起/先不招/暂时停
- restart_hiring: 放弃当前未完成需求并重新开始/重来/从头再来
- show_progress: 查看进展/我的需求/招聘列表
- new_hiring: 自然语言发起新的招聘诉求，包括“我要找一个”“需要招聘”“另开一个”；与旧岗位同名也可新建
- delete_request: 删除本人招聘需求/工单；不包括删除简历、其他人的需求或全库数据
- modify_jd: 修改JD/加条件/改需求/补充信息
- resend_resume: 没看到已选候选人的简历/要求补发简历或下载链接
- confirm_ccc_contact: 同意/确认让企业云联络中心或语音智能体联系已选候选人
- decline_ccc_contact: 明确暂不让企业云联络中心联系已选候选人
- restricted: 想浏览简历库、画像库、JD库、所有招聘需求或其他人的需求
- generic: 其他/闲聊/不知道

若 intent 为 select，必须同时判断用户选择的是当前批次的第几位：
- selection_ordinal: 只能是 1、2、3 或 null；“第二个”“第2个”“选 2 位”等都填写对应数字。
- selection_name: 仅用户明确说出候选人姓名时填写，否则为空字符串。
- delete_current: 仅用户明确要求删除当前/这条招聘需求时为 true；删除目标不明确或提及他人时为 false。没有编号且目标不明确必须先澄清，不能默认删除当前需求。

按用户真正想推进的动作理解，不依赖固定触发词；不能因为用户没有使用示例措辞而返回 generic。
不得把补充岗位字段、应届/社招画像区分、候选人选择或单纯回答问题误判成 new_hiring。

决策边界：
- 候选评审、等待寻源、已暂停阶段，用户重新完整描述想招聘的岗位与条件，而非明确修改旧需求，应判断 new_hiring；不能因岗位同名而把用户锁在旧评审。
- 在 DRAFT 追问岗位字段时，用户补充完整岗位描述属于 modify_jd，继续当前草稿。删除招聘需求是 delete_request；删除简历或他人数据是 restricted。
- 「当前待补字段」不是“无”时，说明助手刚追问过这些字段。只要用户消息是在提供这些字段的取值，意图就是 modify_jd（继续当前草稿）——哪怕一次给出部门、人数、地点、薪资、到岗多个字段，哪怕整段读起来像一段招聘描述，都不得判成 new_hiring。
- 「当前待补字段」是“无”，且消息本身是一段可独立成立的完整招聘描述时，意图才是 new_hiring。
- 用户明确表达“另外再招一个 / 新开一个 / 换成招某个岗位”（引入新的岗位或新招聘诉求）时，无论待补字段是否为空，都是 new_hiring。
- 只有用户明确在已确认的 JD 上增删、替换或调整某项要求时，才是 modify_jd；DRAFT 仍是未确认采集。

严格输出 JSON，不要额外文字:
{{"intent":"<意图>","selection_ordinal":null,"selection_name":"","delete_current":false,"confidence":0.0}}
"""


def _missing_labels(request: dict[str, Any]) -> str:
    if request.get("status", "DRAFT") != "DRAFT":
        return "无"
    # 助手当前还在追问的字段（人类可读）。分类器据此区分“补充字段”与“另起新需求”。
    try:
        fields = _missing_fields(request)
    except Exception:
        return "无"
    return "、".join(FIELD_LABELS.get(str(name), str(name)) for name in fields) or "无"


def _classify_intent_semantic(analyzer: Any, text: str, status: str, title: str,
                              missing: str = "无") -> dict[str, Any] | None:
    """Use the configured LLM as the sole natural-language action interpreter."""
    if analyzer is None:
        return None
    try:
        prompt = INTENT_CLASSIFY_PROMPT.format(status=status, title=title or "无", text=text,
                                                missing=str(missing or "无"))
        result = analyzer._call(prompt)
        intent = str(result.get("intent", "")).strip().lower()
        valid = {"retry_pending", "next_batch", "show_current_batch", "select", "start_screen", "pause", "restart_hiring", "show_progress", "new_hiring", "delete_request", "modify_jd", "resend_resume", "confirm_ccc_contact", "decline_ccc_contact", "restricted", "generic"}
        if intent in valid:
            ordinal = result.get("selection_ordinal")
            ordinal = ordinal if isinstance(ordinal, int) and ordinal in {1, 2, 3} else None
            return {"intent": intent, "selection_ordinal": ordinal,
                    "selection_name": str(result.get("selection_name") or "").strip(),
                    "delete_current": result.get("delete_current") is True}
        _diagnose("intent_classify_unusable", status=status, returned=intent or "<empty>")
    except Exception as exc:
        # 分类失败必须留下运维可见的原因，否则用户只会看到"暂时无法理解"。
        _diagnose("intent_classify_failed", status=status,
                  error=f"{type(exc).__name__}: {exc}")
    return None


def _selection_reference(text: str, semantic: dict[str, Any] | None) -> tuple[int | None, str]:
    """Candidate selection is entirely supplied by the semantic turn decision."""
    if (semantic or {}).get("intent") == "select":
        ordinal = semantic.get("selection_ordinal")
        if ordinal in {1, 2, 3}:
            return int(ordinal) - 1, ""
        name = str(semantic.get("selection_name") or "").strip()
        if name:
            return None, name
    return None, ""


def _missing_fields(request: dict[str, Any]) -> list[str]:
    req = request.get("request") or {}
    fields = req.get("fields") or {}
    provided = set(req.get("provided_fields") or [])
    match = req.get("profile_match") or {}
    required = list(BASIC_REQUIRED)
    if match.get("status") != "MATCHED":
        required += NO_PROFILE_REQUIRED
    missing = []
    for key in required:
        value = fields.get(key)
        if key in provided:
            continue
        if value not in (None, "", []):
            continue
        missing.append(key)
    return missing


def _merge_analysis(request: dict[str, Any], analysis: dict[str, Any]) -> dict[str, Any]:
    payload = dict(request.get("request") or {})
    fields = dict(payload.get("fields") or {})
    fields.update({k: v for k, v in (analysis.get("fields") or {}).items() if v is not None})
    provided = list(dict.fromkeys([*(payload.get("provided_fields") or []), *(analysis.get("provided_fields") or [])]))
    payload["fields"] = fields
    payload["provided_fields"] = provided
    if analysis.get("profile_match"):
        payload["profile_match"] = analysis["profile_match"]
    return payload


def _intake_reply(request: dict[str, Any]) -> RenderedReply:
    match = (request.get("request") or {}).get("profile_match") or {}
    labels = [FIELD_LABELS[key] for key in _missing_fields(request)]
    return render_intake(request.get("position_title") or "", match.get("status") or "", labels,
                         question=match.get("clarifying_question") or "")


def _missing_prompt(request: dict[str, Any]) -> str:
    return _intake_reply(request).message


def _latest_batch(request: dict[str, Any], shown: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ids = (request.get("request") or {}).get("last_batch_candidate_ids")
    if ids is None:  # old snapshots remain selectable without a data migration
        return shown[-3:]
    by_id = {x["candidate_id"]: x for x in shown}
    return [by_id[cid] for cid in ids if cid in by_id]


def _candidate_reply(request: dict[str, Any], batch: list[dict[str, Any]], *,
                     download_links: dict[str, str] | None = None) -> RenderedReply:
    pending = (request.get("request") or {}).get("pending_evaluations") or []
    return render_candidate_batch(request.get("position_title") or "", batch,
                                  pending_count=len(pending), download_links=download_links)


def _render_candidates(request: dict[str, Any], batch: list[dict[str, Any]], *,
                       download_links: dict[str, str] | None = None) -> str:
    return _candidate_reply(request, batch, download_links=download_links).message


class HiringManagerWorkflow:
    def __init__(self, *, request_repo: HiringRequestRepository, profile_repo: Any, jd_repo: Any, resume_repo: Any,
                 analyzer: Any, screening_service: Any, delivery_service: Any | None = None,
                 download_service: Any | None = None):
        self.requests = request_repo
        self.profiles = profile_repo
        self.jds = jd_repo
        self.resumes = resume_repo
        self.analyzer = analyzer
        self.screening = screening_service
        self.delivery = delivery_service
        self.downloads = download_service

    def _candidate_reply(self, request: dict[str, Any], batch: list[dict[str, Any]]) -> RenderedReply:
        links = {}
        if self.downloads is not None:
            from rn.resume_downloads import DownloadDenied
            for candidate in batch:
                cid = str(candidate.get("candidate_id") or "")
                try:
                    links[cid] = self.downloads.url_for(request, cid)
                except (DownloadDenied, OSError, RuntimeError, ValueError):
                    _diagnose("resume_download_unavailable")
        return _candidate_reply(request, batch, download_links=links)

    def _latest(self, owner: str) -> dict[str, Any] | None:
        return (self.requests.focused_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES)
                or self.requests.latest_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES))

    def _show_current_batch(self, request: dict[str, Any]) -> dict[str, Any]:
        shown = set(request.get("recommended_candidate_ids") or [])
        rows = [row for row in request.get("ranking") or [] if row.get("candidate_id") in shown]
        batch = _latest_batch(request, rows)
        reply = self._candidate_reply(request, batch) if batch else RenderedReply(
            "candidate_recommendation", "这个需求目前还没有已推荐候选人，请先完成需求并开始筛选。")
        return {"handled": True, "request_id": request["request_id"], "state": request["status"],
                "candidates": batch, **reply.as_payload()}

    def _request_from_text(self, owner: str, text: str) -> dict[str, Any] | None:
        items = self.requests.list_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES, limit=50)
        t = str(text or "").casefold()
        for item in items:
            if str(item.get("request_id") or "").casefold() in t:
                return item
        # A job description answers the current draft; its title must not
        # silently switch to an older, same-role candidate-review request.
        current = self._latest(owner)
        if current and current.get("status") == "DRAFT":
            return current
        title_hits = [item for item in items if item.get("position_title") and str(item["position_title"]).casefold() in t]
        if len(title_hits) == 1:
            return title_hits[0]
        return current

    def _profile_for(self, request: dict[str, Any]) -> Any | None:
        profile_id = ((request.get("request") or {}).get("profile_match") or {}).get("profile_id")
        return self.profiles.get(profile_id) if profile_id and hasattr(self.profiles, "get") else None

    def _complete_intake(self, owner: str, request: dict[str, Any]) -> dict[str, Any]:
        emit_progress("JD_GENERATION", "正在合并本次招聘信息并生成专属 JD…")
        profile = self._profile_for(request)
        related = []
        try:
            related = self.jds.search_related(request.get("position_title") or "") if hasattr(self.jds, "search_related") else []
        except Exception:
            related = []
        jd = build_request_jd(request["request_id"], request["request"]["fields"], getattr(profile, "raw", None), related[0] if related else None)
        criteria = build_actual_criteria(request, profile) if supports_inspection_technician(request, profile) else None
        jd.update(jd_tag_groups(jd, criteria))
        request = self.requests.update_for_owner(owner, request["request_id"], jd=jd, status="JD_READY", event_type="JD_READY")
        return {"handled": True, "request_id": request["request_id"], "state": "JD_READY", **render_jd_confirmation(jd).as_payload()}

    def _start(self, owner: str, text: str, conversation_id: str) -> dict[str, Any]:
        emit_progress("PROFILE_MATCH", "正在判断这次招聘需求是否匹配公司标准岗位画像…")
        analysis = self.analyzer.analyze_initial(text, _profiles(self.profiles))
        previous = self._latest(owner)
        if previous and previous["status"] != "PAUSED":
            self.requests.update_for_owner(owner, previous["request_id"], status="PAUSED",
                extra={"previous_status": previous["status"]}, event_type="NEW_REQUEST_CONTEXT_SWITCH")
        request = self.requests.create(owner, {
            "fields": analysis.get("fields") or {},
            "provided_fields": analysis.get("provided_fields") or [],
            "profile_match": analysis.get("profile_match") or {"status": "UNASSESSED"},
            "source_text": text,
        }, owner_conversation_id=conversation_id)
        profile = self._profile_for(request)
        match = (request.get("request") or {}).get("profile_match") or {}
        if match.get("status") == "MATCHED" and profile is None:
            payload = dict(request.get("request") or {})
            payload["profile_match"] = {
                "status": "NO_MATCH", "profile_id": "", "confidence": 0.0,
                "reason": "匹配结果引用的标准画像不存在，已按无画像完整采集处理。", "candidates": [],
            }
            request = self.requests.update_for_owner(owner, request["request_id"], request=payload, status="DRAFT", event_type="PROFILE_MATCH_INVALID")
            profile = None
        if profile:
            request["profile_name"] = getattr(profile, "name", "")
        if not _missing_fields(request):
            return self._complete_intake(owner, request)
        return {"handled": True, "request_id": request["request_id"], "state": "DRAFT", **_intake_reply(request).as_payload()}

    def _restart(self, owner: str, request: dict[str, Any]) -> dict[str, Any]:
        self.requests.update_for_owner(owner, request["request_id"], status="CANCELLED", event_type="REQUEST_RESTARTED")
        return {
            "handled": True,
            "request_id": request["request_id"],
            "state": "CANCELLED",
            "message": "好的，刚才未完成的招聘需求已重新开始。请直接描述这次想招的岗位和已知信息即可。",
        }

    def _redeliver_selected_resume(self, owner: str, request: dict[str, Any]) -> dict[str, Any]:
        """Prepare the already-authorized original again without changing selection."""
        result = {
            "handled": True,
            "request_id": request["request_id"],
            "state": request["status"],
            "message": "已重新准备你刚才选中的候选人简历。",
        }
        if self.delivery is None:
            result["message"] = "该候选人已选中，但简历原件暂未准备完成，HR 将协助补发。"
            return result
        try:
            result["resume_delivery"] = self.delivery.prepare(request)
        except ResumeDeliveryError as exc:
            _diagnose("resume_delivery_failed", request=request.get("request_id"),
                      candidate=request.get("selected_candidate_id"),
                      reason=str(exc) or type(exc).__name__)
            result["message"] = "该候选人已选中，但简历原件暂未准备完成，HR 将协助补发。"
        return result

    def _set_candidate_contact_status(self, owner: str, request: dict[str, Any], target: dict[str, Any], status: str,
                                      event_type: str) -> dict[str, Any]:
        payload = dict(request.get("request") or {})
        payload["candidate_contact"] = {
            "status": status,
            "candidate_id": str(target.get("candidate_id") or request.get("selected_candidate_id") or ""),
            "candidate_name": str(target.get("name") or ""),
        }
        return self.requests.update_for_owner(
            owner, request["request_id"], request=payload, status="SELECTED", event_type=event_type,
        )

    @staticmethod
    def _selected_target(request: dict[str, Any]) -> dict[str, Any]:
        candidate_id = str(request.get("selected_candidate_id") or "")
        return next((x for x in request.get("ranking") or [] if str(x.get("candidate_id") or "") == candidate_id), {})

    @staticmethod
    def _shown_selection_target(request: dict[str, Any], semantic: dict[str, Any] | None) -> dict[str, Any]:
        idx, name = _selection_reference("", semantic)
        shown_ids = {str(x) for x in request.get("recommended_candidate_ids") or []}
        shown = [x for x in request.get("ranking") or [] if str(x.get("candidate_id") or "") in shown_ids]
        latest_batch = _latest_batch(request, shown)
        if idx is not None and 0 <= idx < len(latest_batch):
            return latest_batch[idx]
        if name:
            return next((x for x in shown if name in str(x.get("name") or "")), {})
        return {}

    def _correct_selected_candidate(self, owner: str, request: dict[str, Any], semantic: dict[str, Any] | None) -> dict[str, Any]:
        target = self._shown_selection_target(request, semantic)
        if not target:
            return {
                "handled": True, "request_id": request["request_id"], "state": "SELECTED",
                "message": "当前已选候选人保持不变。请从本次已推荐的候选人中说明想改选的人。",
            }
        return self._select_candidate(owner, request, target, changed=True)

    def _select_candidate(self, owner: str, request: dict[str, Any], target: dict[str, Any], *,
                          changed: bool = False) -> dict[str, Any]:
        candidate_id = str(target["candidate_id"])
        selected = self.requests.select_candidate(owner, request["request_id"], candidate_id)
        event = "CANDIDATE_SELECTION_CORRECTED" if changed else "CANDIDATE_CONTACT_PENDING_HR"
        selected = self._set_candidate_contact_status(owner, selected, target, "AWAITING_CONFIRMATION", event)
        result = {"handled": True, "request_id": request["request_id"], "state": selected["status"]}
        unavailable = False
        if self.delivery is not None:
            try:
                result["resume_delivery"] = self.delivery.prepare(selected)
            except ResumeDeliveryError as exc:
                _diagnose("resume_delivery_failed", request=request.get("request_id"),
                          candidate=candidate_id, reason=str(exc) or type(exc).__name__)
                unavailable = True
        result.update(render_selection(target.get("name") or "", changed=changed,
                                       resume_unavailable=unavailable).as_payload())
        return result

    def _confirm_ccc_contact(self, owner: str, request: dict[str, Any]) -> dict[str, Any]:
        target = self._selected_target(request)
        if not target:
            return {"handled": True, "request_id": request["request_id"], "state": "SELECTED",
                    "message": "当前未能定位已选候选人，暂不能安排企业云联络中心联系。"}
        self._set_candidate_contact_status(owner, request, target, "CONTACT_REQUESTED", "CCC_CONTACT_REQUESTED")
        _diagnose("candidate_contact_requested", request=request["request_id"],
                  candidate=target.get("candidate_id"), capability="CCC_NOT_INTEGRATED")
        # 企业云联络中心外呼尚未接入（见 docs/reports/TENCENT_CCC_CONTACT_IMPLEMENTATION_HANDOFF_20260921.md）。
        # 不得向用人经理承诺电话、录音或语音智能体动作。
        return {"handled": True, "request_id": request["request_id"], "state": "SELECTED",
                "message": "已记录你的联系意向。企业云联络中心外呼能力尚未接入，本次不会发起电话或录音；请联系 HR 跟进该候选人的联系安排。"}

    def _decline_ccc_contact(self, owner: str, request: dict[str, Any]) -> dict[str, Any]:
        target = self._selected_target(request)
        if target:
            self._set_candidate_contact_status(owner, request, target, "DECLINED", "CCC_CONTACT_DECLINED")
        return {"handled": True, "request_id": request["request_id"], "state": "SELECTED",
                "message": "已记录，本次暂不通过企业云联络中心联系该候选人。"}

    def _update_draft(self, owner: str, request: dict[str, Any], text: str) -> dict[str, Any]:
        current_match = (request.get("request") or {}).get("profile_match") or {}
        if current_match.get("status") == "AMBIGUOUS" or not (request.get("request", {}).get("fields") or {}).get("position_title"):
            original = str((request.get("request") or {}).get("source_text") or "")
            known = json.dumps((request.get("request") or {}).get("fields") or {}, ensure_ascii=False)
            analysis = self.analyzer.analyze_initial((original + "\n已知需求：" + known + "\n补充：" + text).strip(), _profiles(self.profiles))
        else:
            missing = _missing_fields(request)
            analysis = self.analyzer.analyze_update(text, request, missing)
        payload = _merge_analysis(request, analysis)
        request = self.requests.update_for_owner(owner, request["request_id"], request=payload, status="DRAFT", event_type="INTAKE_UPDATED")
        profile = self._profile_for(request)
        if profile:
            request["profile_name"] = getattr(profile, "name", "")
        if _missing_fields(request):
            return {"handled": True, "request_id": request["request_id"], "state": "DRAFT", **_intake_reply(request).as_payload()}
        return self._complete_intake(owner, request)

    def _delete_request(self, owner: str, text: str, delete_current: bool = False) -> dict[str, Any]:
        ids = list(dict.fromkeys(re.findall(r"\bREQ-[A-Za-z0-9-]+\b", text, re.IGNORECASE)))
        if len(ids) > 1:
            return {"handled": True, "message": "请一次指定一个要删除的招聘需求编号。"}
        if ids:
            target = self.requests.get_for_owner(owner, ids[0].upper())
            if target is None:
                return {"handled": True, "message": "该招聘需求不存在或不属于你，未执行删除。"}
        else:
            if not delete_current:
                return {"handled": True, "message": "请指定要删除的需求编号，或明确说「删除当前招聘需求」。"}
            # Deletion must not use the active-input fallback: the actual focus
            # can be SELECTED/closed while an older request remains paused.
            target = self.requests.focused_for_owner(owner)
        if target is None:
            return {"handled": True, "message": "请先查看我的招聘进展，再指定要删除的招聘需求编号。"}
        self.requests.delete_for_owner(owner, target["request_id"])
        return {"handled": True, "request_id": target["request_id"], "state": "DELETED",
                "message": f"已删除你创建的招聘需求 **{target.get('position_title') or '未命名需求'}**（{target['request_id']}）。"}

    def _store_evaluations(self, owner: str, request: dict[str, Any], result: dict[str, Any], *, append: bool = False) -> dict[str, Any]:
        old = {x["candidate_id"]: x for x in (request["request"].get("pending_evaluations") or [])}
        attempted = set(result.get("attempted_candidate_ids") or [])
        pending = [x for cid, x in old.items() if cid not in attempted] if append else []
        for failed in result.get("failures") or []:
            cid = failed["candidate_id"]
            pending.append({"candidate_id": cid, "source_resume_ref": failed["source_resume_ref"],
                            "attempts": int(old.get(cid, {}).get("attempts", 0)) + 1})
        return self.requests.set_recommendations_for_owner(
            owner, request["request_id"], result.get("recommendations") or [],
            resume_count=int(result.get("resume_count") or 0), trace_dir=str(result.get("trace_dir") or ""),
            pending_evaluations=pending, append=append)

    def _retry_pending(self, owner: str, request: dict[str, Any]) -> dict[str, Any]:
        pending = request["request"].get("pending_evaluations") or []
        if not pending:
            return {"handled": True, "state": request["status"], "candidates": [], "message": "目前没有技术未完成的候选人需要重试。"}
        try:
            result = self.screening.screen_request(request, retry_only=pending)
        except Exception as exc:
            _diagnose("evaluation_retry_failed", request=request["request_id"], error=str(exc))
            return {"handled": True, "state": request["status"], "candidates": [],
                    "message": "重试暂未完成，待核实候选人已保留，可稍后重试或请 HR 人工核实。"}
        self._store_evaluations(owner, request, result, append=True)
        batch = self.requests.next_batch(owner, request["request_id"], 3)
        latest = self.requests.get_for_owner(owner, request["request_id"]) or request
        return {"handled": True, "request_id": request["request_id"], "state": latest["status"],
                "candidates": batch, **self._candidate_reply(latest, batch).as_payload()}

    def _screen(self, owner: str, request: dict[str, Any]) -> dict[str, Any]:
        emit_progress("SCREENING", "正在建立候选池并执行 Candidate Decision…")
        self.requests.update_for_owner(owner, request["request_id"], status="SCREENING", event_type="SCREENING_STARTED")
        try:
            result = self.screening.screen_request(request)
        except UnsupportedScreeningPolicy:
            restored = self.requests.update_for_owner(owner, request["request_id"], status="JD_READY", event_type="SCREENING_POLICY_UNSUPPORTED")
            return {
                "handled": True,
                "request_id": request["request_id"],
                "state": restored["status"],
                "message": "当前 v5.0.2 的候选人决策策略只对 **检验技术员（应届/社招）** 完成业务验收。这个岗位的招聘需求与 JD 已保留，但不会回退到旧评分系统；等对应岗位 Decision Policy 完成后再启用候选筛选。",
            }
        except Exception as exc:
            # 后端/凭据类故障只对运维可见，绝不把内部错误原文回给用人经理。
            restored = self.requests.update_for_owner(owner, request["request_id"], status="JD_READY", event_type="SCREENING_BACKEND_UNAVAILABLE")
            _diagnose("screening_failed", request=request["request_id"],
                      error=f"{type(exc).__name__}: {exc}")
            return {
                "handled": True,
                "request_id": request["request_id"],
                "state": restored["status"],
                "message": "筛选服务当前不可用，你的招聘需求与 JD 已保留。请联系管理员处理后再回复「开始筛选」。",
            }
        recommendations = result.get("recommendations") or []
        stored = self._store_evaluations(owner, request, result)
        batch = self.requests.next_batch(owner, request["request_id"], 3)
        stored = self.requests.get_for_owner(owner, request["request_id"]) or stored
        return {
            "handled": True, "request_id": request["request_id"], "state": stored["status"],
            "candidates": batch, **self._candidate_reply(stored, batch).as_payload(), "trace_dir": result.get("trace_dir", ""),
            "decision_summary": {
                "pass_count": int(result.get("pass_count") or len(recommendations)),
                "reject_count": int(result.get("reject_count") or 0),
                "technical_failure_count": int(result.get("technical_failure_count") or 0),
            },
        }

    def _list_progress(self, owner: str) -> dict[str, Any]:
        items = self.requests.list_for_owner(owner)
        rows = []
        for item in items[:20]:
            status = item["status"]
            has_new_resumes = False
            if status == "WAITING_HR_SOURCING":
                try:
                    has_new_resumes = int(self.resumes.count()) > int(item.get("last_screen_resume_count") or 0)
                except Exception:
                    pass
            rows.append(ProgressRow(
                request_id=item["request_id"], title=item.get("position_title") or "", status=status,
                shown=len(item.get("recommended_candidate_ids") or []), total=len(item.get("ranking") or []),
                pending=len(item["request"].get("pending_evaluations") or []), has_new_resumes=has_new_resumes,
            ))
        return {"handled": True, "request_count": len(items), **render_progress(rows).as_payload()}

    def handle(self, owner_staff_id: str, text: str, conversation_id: str = "") -> dict[str, Any]:
        owner = str(owner_staff_id or "").strip()
        t = str(text or "").strip()
        if not owner:
            return {"handled": True, "message": "当前无法识别你的钉钉身份，不能创建或查看招聘需求。"}
        if not t:
            return {"handled": True, "message": "我可以帮你发起招聘需求，或查看你自己的招聘进展。"}

        # 选中（SELECTED）不是可继续填写的采集状态，但它也**不得接管该账号之后的
        # 每一条消息**：否则会吞掉新招聘需求的字段补充（"紧急"），并把不相关的话
        # 误判成"确认联系"。因此改为——活跃需求优先；只有在该消息确实指向已选需求
        # 时（没有活跃需求，或消息谈到简历/联系）才用已选需求解释意图。
        active = self._request_from_text(owner, t)
        selected = self.requests.list_for_owner(owner, statuses={"SELECTED"}, limit=1)
        if selected:
            selected_request = selected[0]
            contact = _candidate_contact(selected_request)
            has_selection = bool(str(selected_request.get("selected_candidate_id") or contact.get("candidate_id") or "").strip())
            related = bool(SELECTED_CONTEXT_HINT.search(t))
            if has_selection and (active is None or related):
                selected_semantic = _classify_intent_semantic(
                    self.analyzer, t, "SELECTED", str(selected_request.get("position_title") or ""),
                )
                selected_intent = (selected_semantic or {}).get("intent")
                if selected_intent == "show_current_batch" and active is None:
                    return self._show_current_batch(selected_request)
                if selected_intent == "resend_resume":
                    return self._redeliver_selected_resume(owner, selected_request)
                # 改选只发生在没有活跃需求时；否则"选第 N 个"属于当前批次所在的需求。
                if selected_intent == "select" and active is None:
                    return self._correct_selected_candidate(owner, selected_request, selected_semantic)
                # 联系意向必须由消息本身谈到"联系"来佐证，避免任何肯定式回复都被当成同意外呼。
                contact_routed = related and (active is None or _contact_reference(t, contact))
                if contact_routed and selected_intent == "confirm_ccc_contact":
                    return self._confirm_ccc_contact(owner, selected_request)
                if contact_routed and selected_intent == "decline_ccc_contact":
                    return self._decline_ccc_contact(owner, selected_request)

        request = active
        if request is None:
            top_decision = _classify_intent_semantic(self.analyzer, t, "none", "")
            top_intent = (top_decision or {}).get("intent")
            if top_intent == "new_hiring":
                return self._start(owner, t, conversation_id)
            if top_intent == "delete_request":
                return self._delete_request(owner, t, bool(top_decision.get("delete_current")))
            if top_intent == "show_progress":
                return self._list_progress(owner)
            if top_intent == "restricted":
                return {"handled": True, "message": "这个机器人面向用人部门，不提供全库浏览、其他人的招聘需求或简历数据库管理。我可以帮你发起招聘需求，或查看你自己的招聘进展。"}
            if top_intent == "restart_hiring":
                return {"handled": True, "message": "好的，请直接描述这次想招的岗位和已知信息即可，我会从新的招聘需求开始。"}
            if top_decision is None:
                return {"handled": True, "message": "当前暂时无法理解这条消息，请稍后换一种说法再试。"}
            return {"handled": True, "message": "我是面向用人部门的招聘娜。你可以直接说 **\"我要招一个……\"** 发起招聘需求，或说 **\"查看我的招聘进展\"**。"}

        # ── 所有普通自然语言由模型统一解释为工作流行动 ──
        req_status = request.get("status", "")
        req_title = request.get("position_title", "")
        semantic = _classify_intent_semantic(self.analyzer, t, req_status, req_title, _missing_labels(request))
        intent = (semantic or {}).get("intent")

        if semantic is None:
            return {"handled": True, "request_id": request["request_id"], "state": req_status,
                    "message": "当前暂时无法理解这条消息，请稍后换一种说法再试。"}

        # A semantic resume action may explicitly refer to an older own request.
        # Ordinary role descriptions remain answers to the newest draft.
        if intent == "next_batch" and request["request_id"].casefold() not in t.casefold():
            named = [item for item in self.requests.list_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES)
                     if item.get("position_title") and item["position_title"] in t]
            if len(named) > 1:
                return {"handled": True, "message": "你有多条同名招聘需求，请指定要继续的需求编号。"}
            if named:
                request = named[0]
                req_status = request["status"]

        if intent == "restricted":
            return {"handled": True, "message": "这个机器人面向用人部门，不提供全库浏览、其他人的招聘需求或简历数据库管理。我可以帮你发起招聘需求，或查看你自己的招聘进展。"}

        if intent == "delete_request":
            return self._delete_request(owner, t, bool(semantic.get("delete_current")))

        if intent in {"next_batch", "select", "start_screen", "modify_jd", "pause", "restart_hiring", "retry_pending"}:
            self.requests.focus_for_owner(owner, request["request_id"])

        if intent == "pause":
            paused = self.requests.update_for_owner(owner, request["request_id"], status="PAUSED", extra={"previous_status": request["status"]}, event_type="REQUEST_PAUSED")
            return {"handled": True, "request_id": request["request_id"], "state": paused["status"], "message": f"已暂停 **{request.get('position_title')}** 的招聘需求。之后说「继续 {request.get('position_title')}」即可恢复。"}

        if intent == "restart_hiring":
            return self._restart(owner, request)

        if intent == "show_progress":
            return self._list_progress(owner)

        if intent == "show_current_batch":
            return self._show_current_batch(request)

        if intent == "new_hiring":
            return self._start(owner, t, conversation_id)

        if intent == "retry_pending" and req_status in {"CANDIDATES_READY", "REVIEWING_CANDIDATES", "EVALUATION_PENDING", "WAITING_HR_SOURCING"}:
            return self._retry_pending(owner, request)

        # ── 按状态路由 ──
        if req_status == "DRAFT":
            return self._update_draft(owner, request, t)

        if req_status == "JD_READY":
            if intent == "start_screen":
                return self._screen(owner, request)
            if intent == "modify_jd":
                analysis = self.analyzer.analyze_update(t, request, [])
                payload = _merge_analysis(request, analysis)
                request = self.requests.update_for_owner(owner, request["request_id"], request=payload, status="DRAFT", event_type="JD_CHANGE_REQUESTED")
                return self._complete_intake(owner, request)
            return {"handled": True, "request_id": request["request_id"], "state": "JD_READY", "message": "JD 已经整理完成，回复 **\"开始筛选\"** 即可开始筛选候选人。"}

        if req_status in {"CANDIDATES_READY", "REVIEWING_CANDIDATES", "EVALUATION_PENDING"}:
            if intent == "select":
                target = self._shown_selection_target(request, semantic)
                if target:
                    return self._select_candidate(owner, request, target)
            if intent == "next_batch":
                batch = self.requests.next_batch(owner, request["request_id"], 3)
                latest = self.requests.get_for_owner(owner, request["request_id"]) or request
                return {"handled": True, "request_id": request["request_id"], "state": latest["status"], "candidates": batch, **self._candidate_reply(latest, batch).as_payload()}
            shown = set(request.get("recommended_candidate_ids") or [])
            shown_rows = [row for row in request.get("ranking") or [] if row.get("candidate_id") in shown]
            actions = candidate_actions(len(_latest_batch(request, shown_rows)))
            reply = RenderedReply("candidate_recommendation", f"当前正在评审候选人。{actions}")
            return {"handled": True, "request_id": request["request_id"], "state": request["status"], **reply.as_payload()}

        if req_status == "SCREENING":
            if intent == "next_batch":
                old_seen = set(request.get("recommended_candidate_ids") or [])
                result = self.screening.screen_request(request)
                recs = result.get("recommendations") or []
                new_ranking = [x for x in recs if x.get("candidate_id") not in old_seen]
                self._store_evaluations(owner, request, {**result, "recommendations": new_ranking})
                batch = self.requests.next_batch(owner, request["request_id"], 3)
                latest = self.requests.get_for_owner(owner, request["request_id"]) or request
                return {"handled": True, "request_id": request["request_id"], "state": latest["status"], "candidates": batch, **self._candidate_reply(latest, batch).as_payload()}
            return {"handled": True, "request_id": request["request_id"], "state": req_status, "message": "服务中断后状态重置中。回复「继续推荐」从断点恢复。"}
        if req_status == "WAITING_HR_SOURCING":
            if intent == "next_batch":
                old_seen = set(request.get("recommended_candidate_ids") or [])
                result = self.screening.screen_request(request)
                new_ranking = [x for x in (result.get("recommendations") or []) if x.get("candidate_id") not in old_seen]
                self._store_evaluations(owner, request, {**result, "recommendations": new_ranking})
                batch = self.requests.next_batch(owner, request["request_id"], 3)
                latest = self.requests.get_for_owner(owner, request["request_id"]) or request
                return {"handled": True, "request_id": request["request_id"], "state": latest["status"], "candidates": batch, **self._candidate_reply(latest, batch).as_payload()}
            if intent is None:
                return {"handled": True, "request_id": request["request_id"], "state": req_status, "message": "这个招聘需求当前在 **等待 HR 寻源**。有新简历进入后，回复「继续推荐」即可重新筛选。"}
            return {"handled": True, "request_id": request["request_id"], "state": req_status, "message": "这个招聘需求在等待新简历。有新简历入库后随时告诉我。"}

        if req_status == "PAUSED":
            if intent == "next_batch":
                target_status = request.get("previous_status") or ("REVIEWING_CANDIDATES" if request.get("ranking") else "JD_READY")
                restored = self.requests.update_for_owner(owner, request["request_id"], status=target_status, event_type="REQUEST_RESUMED")
                if restored["status"] in {"CANDIDATES_READY", "REVIEWING_CANDIDATES", "EVALUATION_PENDING"}:
                    batch = self.requests.next_batch(owner, restored["request_id"], 3)
                    latest = self.requests.get_for_owner(owner, restored["request_id"]) or restored
                    return {"handled": True, "request_id": restored["request_id"], "state": latest["status"], "candidates": batch, **self._candidate_reply(latest, batch).as_payload()}
                return {"handled": True, "request_id": restored["request_id"], "state": restored["status"], "message": "已恢复这个招聘需求，可以继续处理。"}
            return {"handled": True, "request_id": request["request_id"], "state": "PAUSED", "message": "这个招聘需求目前已暂停。说「继续」可恢复。"}

        return {"handled": True, "request_id": request["request_id"], "state": req_status, "message": f"这条招聘需求的进展为「{status_label(req_status)}」。"}
