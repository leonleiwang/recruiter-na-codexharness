"""Lightweight Function Calling Agent loop for Recruiter-Na Scenario A."""
from __future__ import annotations

import json
import sys
from typing import Any

from rn.agent.llm_client import AgentLLMClient, AgentLLMError
from rn.agent.memory import ConversationMemoryStore
from rn.agent.renderer import display_candidate_name
from rn.agent.temp_policy import confirm_temp_policy, contains_sensitive_criteria
from rn.agent.tools import TOOL_DEFINITIONS, RecruiterToolKit
from rn.hiring_requests import HiringRequestRepository
from rn.hiring_workflow_v5 import ACTIVE_INPUT_STATUSES, STATUS_LABELS, _latest_batch
from rn.resume_screening.decision.policy_registry import PolicyRegistry

_SYSTEM_PROMPT = """你是公司内部的招聘数字员工「招聘娜」。
你面向用人部门与 HR，帮助完成「基于已入库岗位与冻结 Policy 2.0 的简历筛选、多级推荐、基于证据的候选人追问对比、选人与原件简历交付」。

核心原则：
1. **一切事实必须来自工具调用**，禁止编造岗位名称、候选人人数、评估结果、引用原话或下载链接。禁止生成客观人才数值总分。
2. **自然对话与快速指引**：打招呼或问“你能做什么/怎么用/现在能筛哪些岗位”时，按需调用 `list_supported_positions`，并用 5~6 行极简短句指引（已有标准岗位筛选 / 先看简历找灵感 / 按新 JD 生成临时标准 / 追问与淘汰复核 / 查看进展与取消工单）。
3. **场景 A 岗位匹配与开筛节奏**：
   - 用户说“我想招某个岗位”（如 HRSSC）或发来一段 JD 时，先调用 `resolve_position_and_policy`。
   - 若返回 `MATCHED_READY`（唯一命中岗位且已有冻结 Policy）：
     - 先调用 `create_or_update_request` 建好/更新需求（带上 `position_id`、`extra_requirements`、`resume_window_months`）。
     - **默认先回复简短确认摘要**（命中岗位、当前有效候选人数、筛选时间范围、硬门槛/重点评估/加分项的人话摘要、已记录的额外关注项，并顺带提示一句预计耗时如约 1~3 分钟），询问是否开始筛选。
     - **仅当用户明确表达“直接筛 / 马上筛 / 不用确认直接开始”或已在上一轮确认后说“可以/开始/好”**，才调用 `start_screening`。
   - 若当前聚焦工单状态为 `SCREENING`，且用户只是问“好了吗/还要多久”，不要重复调用 `start_screening`，直接友好告知正在评估中、完成后自动推送（如需取消可回复「取消当前工单」）。
   - 若返回 `AMBIGUOUS_POSITION`：列出候选岗位名称和简历数，请用户确认具体岗位。
   - 若返回 `POSITION_WITHOUT_POLICY` 或 `NOT_FOUND`：如实告知现状（例如“库里有 X 份简历，但尚未配置正式 Policy”），并列出当前已支持自动评估的岗位清单；**不要要求用户填写 11 项招聘表单**。
4. **场景 B（无明确需求 / 未注册 Policy 岗位：先看简历找灵感 → 共创 JD → 生成临时 Policy → 微调 → 评估）**：
   - 当 HR 想先看看某个岗位的简历分布和代表简历时，调用 `browse_position_resumes`，先展示分布摘要（总人数、学历/年限/岗位分布）再展示脱敏简历亮点；支持换一批继续看。
   - 当 HR 发来新 JD 或共创完 JD 希望生成临时筛选标准时，调用 `build_temp_policy_from_jd`。
   - **生成临时 Policy 后，必须先用人话展示（硬门槛 / 重点评估项 / 加分项）让 HR 确认或微调**；微调调用 `adjust_temp_policy`；用户回复“确认标准并开始筛选”后再调用 `start_screening`。
   - 若 HR 对临时标准效果满意并想沉淀保存，调用 `export_temp_policy_for_review` 导出到待审核目录（不会直接改正式 Policy 库）；若 HR 明确说“正式发布/入库”，调用 `promote_temp_policy_to_formal` 一键转正并同步到多维表。
5. **正式岗位 Policy 上传注册与多维表轻审批闭环**：
   - 当用户消息包含 `[上传JD文件：...]` 或明确表达「注册/入库/上传/发布/更新 XX 岗位 Policy」时，调用 `register_policy_from_jd`。
   - 若返回 `CONFLICT_CONFIRM_REQUIRED`，列出命中的已有 Policy（ID、岗位名、版本、状态），询问用户是“升级已有 Policy 到新版本（`mode="upgrade"`）”还是“新建独立 Policy（`mode="create_new"`）”。
   - 若返回 `PUBLISHED`，用简洁人话展示硬门槛、重点评估项、加分项、红线/排除项和提醒，说明**已自动生效（状态：自动生效-待抽检）并同步至钉钉多维表「岗位Policy表」**，可随时在多维表抽检、改「已复核/已停用」或继续一句话微调判据。
   - 若返回 `PENDING_BLOCKING_REVIEW`，醒目标注阻塞原因，说明**暂未上线且已同步至多维表（状态：待确认（有阻塞项））**，引导用户一句话微调（`adjust_registered_policy`）或确认放行（`manage_registered_policy(action="approve")`）。
   - 用户说「把 XX 岗位的某项改成硬门槛/加分项/去掉」时，调用 `adjust_registered_policy`；说「停用/启用/查看 XX Policy」或「同步Policy」时，调用 `manage_registered_policy`。
   - 保持普通对话“帮我按这个 JD 临时筛一下”继续走 `build_temp_policy_from_jd`（会话级临时试筛）。
6. **未通过复核**：当 HR 问“未通过的人为什么没过”“被硬门槛淘汰的几位为什么没过”时，调用 `list_rejected_candidates`，如实展示触发的硬门槛项与原话依据。回复保持专业客观，不使用“误杀”等口语化表达。
7. **额外要求处理**：用户顺带提出的额外要求（如“最好有社保公积金实操经验”）传给 `create_or_update_request.extra_requirements`，告知用户会保留冻结 Policy 本体不变，并将该要求列入候选人「面试重点/关注项」。
8. **候选人证据追问与对比**：
   - 用户问“第1个和第2个有什么区别”“第2个有社保经验吗”等，必须调用 `get_candidate_evidence`。
   - 严格区分 `unknown`（简历未写明/证据不足，需核实或面试确认）与 `not_satisfied`（简历明确不满足），**绝不能把 unknown 说成没有能力**。
9. **权限与合规边界**：
   - 不提供全库浏览、其他人的招聘需求或简历数据库管理。
   - 不输出内部 `decision_mode`、完整 Policy JSON、数据库凭据、API Key 或敏感个人属性（性别/年龄/婚育/户籍/健康等）。
   - **随时取消/删除工单**：无论当前工单处于什么状态（`DRAFT` / `JD_READY` / `SCREENING` / `REVIEWING_CANDIDATES` / `WAITING_HR_SOURCING` / `PAUSED` / `SELECTED`），只要用户说“取消工单 / 取消当前需求 / 不要这个了 / 删除当前工单 / 删除 XXX 工单 / `/cancel`”，立即调用 `delete_my_request`：说“取消/不要了”传 `action="cancel"`，说“删除/删掉”传 `action="delete"`，并按需传 `request_id`、`position_title` 或 `delete_current=true`。若返回 `AMBIGUOUS_DELETE_TARGET`，列出对应编号请用户选一个。
   - **选人后续指引**：调用 `select_candidate` 成功后，顺带提示一句“需要的话我可以结合他的面试重点为你生成一份针对性面试问题清单”。
   - 回复简洁、结构清晰、先给结论。"""


def _diagnose(event: str, **fields: Any) -> None:
    detail = " ".join(f"{key}={value}" for key, value in fields.items() if value not in (None, ""))
    print(f"[agent] {event}{' ' + detail if detail else ''}", file=sys.stderr, flush=True)


_FAST_NEXT_COMMANDS = frozenset({"换一批", "下一批"})
_FAST_TIER_COMMANDS = {
    "看优先推荐": "T1",
    "看第一梯队": "T1",
    "查看优先推荐": "T1",
    "查看第一梯队": "T1",
    "看达标备选": "T2",
    "看第二梯队": "T2",
    "查看达标备选": "T2",
    "查看第二梯队": "T2",
    "看特例潜力": "T3",
    "看第三梯队": "T3",
    "查看特例潜力": "T3",
    "查看第三梯队": "T3",
}
_FAST_SELECT_COMMANDS = {
    **{f"选第{n}个": str(n) for n in range(1, 9)},
    **{f"第{n}个": str(n) for n in range(1, 9)},
    **{f"选{n}": str(n) for n in range(1, 9)},
    **{f"选第{cn}个": str(i) for i, cn in enumerate("一二三四五六七八", 1)},
    **{f"第{cn}个": str(i) for i, cn in enumerate("一二三四五六七八", 1)},
}
_FAST_REDELIVER_COMMANDS = frozenset({"补发简历", "重发简历", "重发链接", "重新发送简历"})
_FAST_REJECTED_COMMANDS = frozenset({"未通过的人为什么没过", "查看未通过原因", "被淘汰的人为什么没过"})
_FAST_START_COMMANDS = frozenset({"开始", "开始筛选", "确认标准并开始筛选"})
_CANDIDATE_REVIEW_STATUSES = frozenset({"CANDIDATES_READY", "REVIEWING_CANDIDATES"})


def _format_rejected_markdown(result: dict[str, Any]) -> str:
    title = str(result.get("position_title") or "当前岗位").strip()
    rows = list(result.get("rejected_candidates") or [])
    if not rows:
        return f"本轮「{title}」没有未通过的候选人。"
    lines = [f"本轮「{title}」共 {len(rows)} 位未通过候选人："]
    for idx, row in enumerate(rows, 1):
        name = str(row.get("name") or f"候选人{idx}")
        reasons: list[str] = []
        for item in (row.get("fail_reasons") or []):
            if isinstance(item, dict):
                crit = str(item.get("criterion") or "").strip()
                detail = str(item.get("reason") or item.get("detail") or "").strip()
                text = f"{crit}（{detail}）" if crit and detail else (crit or detail)
            else:
                text = str(item or "").strip()
            if text:
                reasons.append(text)
        summary = "；".join(reasons) if reasons else "未满足岗位硬门槛要求"
        lines.append(f"{idx}. **{name}**：{summary}")
    lines.append("如需对某位候选人进一步追问细节，直接回复姓名提问即可。")
    return "\n".join(lines)


def _format_live_context(requests_repo: HiringRequestRepository, owner: str) -> str:
    active = (
        requests_repo.focused_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES)
        or requests_repo.latest_for_owner(owner, statuses=ACTIVE_INPUT_STATUSES)
    )
    selected_list = requests_repo.list_for_owner(owner, statuses={"SELECTED"}, limit=1)
    selected = selected_list[0] if selected_list else None

    lines = ["当前业务上下文（仅本人可见）："]
    if active:
        fields = (active.get("request") or {}).get("fields") or {}
        summary = (active.get("request") or {}).get("screening_summary") or {}
        lines.append(
            f"- 聚焦活跃需求：{active['request_id']}｜岗位：{active.get('position_title') or '未命名'}"
            f"｜状态：{STATUS_LABELS.get(active['status'], active['status'])} ({active['status']})"
            f"｜时间范围：{fields.get('resume_window_months', 6)}"
        )
        extras = fields.get("extra_hard_requirements") or []
        if extras:
            lines.append(f"- 本轮额外关注项：{'；'.join(str(x) for x in extras)}")
        if summary:
            tier_counts = summary.get("tier_counts")
            if summary.get("tier_mode") and isinstance(tier_counts, dict):
                view = (active.get("request") or {}).get("last_tier_view") or {}
                tier_desc = ""
                if view.get("tier"):
                    page_info = f" 第{view.get('page')}/{view.get('total_pages')}页" if int(view.get("total_pages") or 0) > 1 else ""
                    tier_desc = f"｜当前展示：{view.get('tier')}{page_info}"
                low_count = int(tier_counts.get("LOW") or 0)
                low_segment = f"低匹配 {low_count} 人 / " if low_count > 0 else ""
                lines.append(
                    f"- 最近筛选总览：评估 {summary.get('evaluated_count', 0)} 人 / "
                    f"第一梯队(优先推荐) {int(tier_counts.get('T1') or 0)} 人 / "
                    f"第二梯队(达标备选) {int(tier_counts.get('T2') or 0)} 人 / "
                    f"特例潜力 {int(tier_counts.get('T3') or 0)} 人 / "
                    f"{low_segment}"
                    f"未通过 {int(tier_counts.get('REJECTED', summary.get('reject_count', 0)) or 0)} 人"
                    f"{tier_desc}"
                )
            else:
                lines.append(
                    f"- 最近筛选总览：评估 {summary.get('evaluated_count', 0)} 人 / "
                    f"直接推荐 {summary.get('ready_count', 0)} 人 / "
                    f"待核实推荐 {summary.get('needs_verification_count', 0)} 人 / "
                    f"未通过 {summary.get('reject_count', 0)} 人"
                )
        shown_ids = set(active.get("recommended_candidate_ids") or [])
        if shown_ids:
            rows = [r for r in (active.get("ranking") or []) if r.get("candidate_id") in shown_ids]
            latest = _latest_batch(active, rows)
            if latest:
                rendered = "、".join(
                    f"第{i}个={display_candidate_name(c)}({c.get('readiness', 'ready')})"
                    for i, c in enumerate(latest, 1)
                )
                lines.append(f"- 当前批次候选人：{rendered}")
    else:
        lines.append("- 聚焦活跃需求：无")

    if selected:
        contact = (selected.get("request") or {}).get("candidate_contact") or {}
        cname = str(contact.get("candidate_name") or selected.get("selected_candidate_id") or "")
        lines.append(f"- 最近已选需求：{selected['request_id']}｜岗位：{selected.get('position_title') or ''}｜已选：{cname}")
    return "\n".join(lines)


class RecruiterAgentWorkflow:
    """Owner-scoped Function Calling agent loop wrapping deterministic recruiting tools."""

    def __init__(
        self,
        *,
        request_repo: HiringRequestRepository,
        policy_registry: PolicyRegistry | None = None,
        screening_service: Any,
        llm_client: AgentLLMClient | None = None,
        memory_store: ConversationMemoryStore | None = None,
        intake_source: Any | None = None,
        delivery_service: Any | None = None,
        download_service: Any | None = None,
        profile_repo: Any | None = None,
        policy_builder_model: Any | None = None,
        policy_lifecycle: Any | None = None,
        max_steps: int = 6,
    ) -> None:
        self.requests = request_repo
        self.policy_registry = policy_registry or PolicyRegistry()
        self.llm = llm_client or AgentLLMClient.from_env()
        self.memory = memory_store or ConversationMemoryStore(request_repo.path)
        self.max_steps = max(1, int(max_steps))
        self.toolkit = RecruiterToolKit(
            request_repo=request_repo,
            policy_registry=self.policy_registry,
            screening_service=screening_service,
            intake_source=intake_source,
            delivery_service=delivery_service,
            download_service=download_service,
            profile_repo=profile_repo,
            policy_builder_model=policy_builder_model,
            policy_lifecycle=policy_lifecycle,
        )

    def _try_fast_path(
        self,
        *,
        owner: str,
        conv: str,
        user_text: str,
        side_effects: dict[str, Any],
        executed_tools: list[dict[str, Any]],
    ) -> str | None:
        cmd = user_text.strip().rstrip("。！!？?").strip()
        if not cmd:
            return None

        if cmd in _FAST_NEXT_COMMANDS:
            req = self.toolkit._resolve_target_request(owner, "", allow_selected=True)
            if req is None or req.get("status") not in (_CANDIDATE_REVIEW_STATUSES | {"SELECTED"}):
                return None
            result = self.toolkit.execute(
                "get_next_candidates", {}, owner=owner, conversation_id=conv, side_effects=side_effects
            )
            executed_tools.append({"name": "get_next_candidates", "ok": "error" not in result})
            return str(side_effects.get("canonical_markdown") or result.get("message") or "已为你获取下一批候选人。")

        target_tier = _FAST_TIER_COMMANDS.get(cmd)
        if target_tier is not None:
            req = self.toolkit._resolve_target_request(owner, "", allow_selected=True)
            if req is None or req.get("status") not in (_CANDIDATE_REVIEW_STATUSES | {"WAITING_HR_SOURCING", "SELECTED"}):
                return None
            result = self.toolkit.execute(
                "get_tier_candidates", {"tier": target_tier}, owner=owner, conversation_id=conv, side_effects=side_effects
            )
            executed_tools.append({"name": "get_tier_candidates", "ok": "error" not in result})
            return str(side_effects.get("canonical_markdown") or result.get("message") or f"已为你切换至 {target_tier} 梯队。")

        ordinal = _FAST_SELECT_COMMANDS.get(cmd)
        if ordinal is not None:
            req = self.toolkit._resolve_target_request(owner, "", allow_selected=True)
            if req is None or req.get("status") not in (_CANDIDATE_REVIEW_STATUSES | {"SELECTED", "WAITING_HR_SOURCING"}):
                return None
            if self.toolkit._resolve_shown_candidate(req, ordinal) is None:
                return None
            result = self.toolkit.execute(
                "select_candidate",
                {"candidate_ref": ordinal},
                owner=owner,
                conversation_id=conv,
                side_effects=side_effects,
            )
            executed_tools.append({"name": "select_candidate", "ok": "error" not in result})
            if "error" in result:
                return str(result.get("message") or "未能选定该候选人，请重试。")
            selected_name = str(result.get("selected_name") or f"第 {ordinal} 位候选人")
            req_id = str(result.get("request_id") or req["request_id"])
            return (
                f"✅ 已选定 **{selected_name}**（第 {ordinal} 位）\n"
                f"需求单：`{req_id}`｜状态：已选定\n"
                "如需重发简历，回复「补发简历」即可；如需查看其他候选人，可回复「换一批」。"
            )

        if cmd in _FAST_REDELIVER_COMMANDS:
            req = self.requests.focused_for_owner(owner)
            if req is None:
                selected_list = self.requests.list_for_owner(owner, statuses={"SELECTED"}, limit=1)
                req = selected_list[0] if selected_list else None
            if (
                req is None
                or req.get("status") in {"CANCELLED", "DELETED"}
                or not req.get("selected_candidate_id")
            ):
                return None
            result = self.toolkit.execute(
                "redeliver_resume", {}, owner=owner, conversation_id=conv, side_effects=side_effects
            )
            executed_tools.append({"name": "redeliver_resume", "ok": "error" not in result})
            if "error" in result:
                return str(result.get("message") or "当前没有可补发的已选候选人简历。")
            return f"已为需求单 `{result['request_id']}` 重新准备已选候选人的原件简历。"

        if cmd in _FAST_REJECTED_COMMANDS:
            req = self.toolkit._resolve_target_request(owner, "", allow_selected=True)
            if req is None or req.get("status") not in (_CANDIDATE_REVIEW_STATUSES | {"SELECTED", "WAITING_HR_SOURCING"}):
                return None
            req_payload = req.get("request") or {}
            if not (req.get("trace_dir") or (req_payload.get("trace_dirs") or [])):
                return None
            result = self.toolkit.execute(
                "list_rejected_candidates", {}, owner=owner, conversation_id=conv, side_effects=side_effects
            )
            executed_tools.append({"name": "list_rejected_candidates", "ok": "error" not in result})
            side_effects["request_id"] = req["request_id"]
            side_effects["state"] = req["status"]
            if "error" in result:
                return str(result.get("message") or "当前暂无未通过复核记录。")
            return _format_rejected_markdown(result)

        if cmd in _FAST_START_COMMANDS:
            req = self.toolkit._resolve_target_request(owner, "")
            if req is None or req.get("status") not in {"JD_READY", "WAITING_HR_SOURCING"}:
                return None
            payload = req.get("request") or {}
            snapshot = payload.get("temp_policy_snapshot")
            if snapshot:
                if contains_sensitive_criteria(snapshot):
                    return None
                digest = snapshot.get("snapshot_sha256")
                if not digest or payload.get("temp_policy_confirmed_hash") != digest:
                    return None
            result = self.toolkit.execute(
                "start_screening", {}, owner=owner, conversation_id=conv, side_effects=side_effects
            )
            executed_tools.append({"name": "start_screening", "ok": "error" not in result})
            return str(side_effects.get("canonical_markdown") or result.get("message") or "已开始筛选，请稍候。")

        return None

    def _finalize_message(self, model_content: str, side_effects: dict[str, Any]) -> str:
        canonical = str(side_effects.get("canonical_markdown") or "").strip()
        text = str(model_content or "").strip()
        if canonical:
            # Always preserve deterministic signed download links and exact tier counts.
            if "[查看个人简历](" in canonical and "[查看个人简历](" not in text:
                return canonical
            if canonical in text:
                return text
            return canonical
        if text:
            return text
        return "已处理你的请求。如需继续筛选或查看进展，请随时告诉我。"

    def handle(self, owner_staff_id: str, text: str, conversation_id: str = "") -> dict[str, Any]:
        owner = str(owner_staff_id or "").strip()
        conv = str(conversation_id or "").strip()
        user_text = str(text or "").strip()
        if not owner:
            return {"handled": True, "message": "当前无法识别你的钉钉身份，不能创建或查看招聘需求。"}
        if not user_text:
            return {"handled": True, "message": "你好！我是招聘娜，可以帮你按已注册的岗位标准筛选简历、查看推荐理由和交付原件简历。"}

        history = self.memory.recent_turns(owner, conv, limit=10)
        # Only a reply to the exact summary displayed in this conversation can confirm it.
        previous = (history[-1].get("metadata") or {}) if history and history[-1]["role"] == "assistant" else {}
        if user_text.rstrip("。！!") in {"确认筛选标准", "确认临时标准", "确认标准并开始筛选"} and previous.get("review_hash"):
            row = self.requests.get_for_owner(owner, previous["request_id"])
            if row and row["status"] == "JD_READY":
                payload = dict(row["request"])
                snapshot = payload.get("temp_policy_snapshot") or {}
                if (snapshot.get("snapshot_sha256") == previous["review_hash"]
                        and payload.get("screening_revision", 0) == previous.get("review_revision")
                        and snapshot.get("state") == "draft" and not contains_sensitive_criteria(snapshot)):
                    approved = confirm_temp_policy(snapshot, owner)
                    payload["temp_policy_snapshot"] = approved
                    payload["temp_policy_confirmed_hash"] = approved["snapshot_sha256"]
                    self.requests.update_for_owner(owner, row["request_id"], request=payload,
                                                   event_type="TEMP_POLICY_CONFIRMED")
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _SYSTEM_PROMPT},
            {"role": "system", "content": _format_live_context(self.requests, owner)},
        ]
        for turn in history:
            if turn["role"] in {"user", "assistant"} and turn["content"]:
                messages.append({"role": turn["role"], "content": turn["content"]})
        messages.append({"role": "user", "content": user_text})

        side_effects: dict[str, Any] = {}
        executed_tools: list[dict[str, Any]] = []
        final_content = ""

        fast_reply = self._try_fast_path(
            owner=owner,
            conv=conv,
            user_text=user_text,
            side_effects=side_effects,
            executed_tools=executed_tools,
        )
        if fast_reply is not None:
            final_content = fast_reply
        else:
            try:
                for _step in range(self.max_steps):
                    resp = self.llm.chat(messages, tools=TOOL_DEFINITIONS)
                    if not resp.tool_calls:
                        final_content = resp.content
                        break

                    messages.append(resp.raw_message or {
                        "role": "assistant",
                        "content": resp.content or None,
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": tc.name, "arguments": tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False)},
                            }
                            for tc in resp.tool_calls
                        ],
                    })
                    for tc in resp.tool_calls:
                        if tc.parse_error:
                            tool_result: dict[str, Any] = {"error": tc.parse_error}
                        else:
                            tool_result = self.toolkit.execute(
                                tc.name,
                                tc.arguments,
                                owner=owner,
                                conversation_id=conv,
                                side_effects=side_effects,
                            )
                        executed_tools.append({"name": tc.name, "ok": "error" not in tool_result})
                        messages.append({
                            "role": "tool",
                            "tool_call_id": tc.id,
                            "content": json.dumps(tool_result, ensure_ascii=False),
                        })
                else:
                    _diagnose("max_steps_reached", owner=owner, tools=len(executed_tools))
                    final_content = ""
            except AgentLLMError as exc:
                _diagnose("llm_error", error=str(exc))
                if side_effects.get("canonical_markdown"):
                    final_content = side_effects["canonical_markdown"]
                else:
                    return {
                        "handled": True,
                        "error": str(exc),
                        "message": "对话服务当前繁忙，请稍后重试。",
                    }

        reply = self._finalize_message(final_content, side_effects)
        review_hash = None
        review_revision = None
        rid = side_effects.get("request_id")
        if rid:
            current = self.requests.get_for_owner(owner, rid)
            delivery = side_effects.get("resume_delivery")
            if delivery:
                from rn.resume_delivery import is_current_selection
                if not is_current_selection(current, delivery):
                    side_effects.pop("resume_delivery")
                    reply = "工单或已选候选人发生变化，已停止发送简历。"
            if (current and side_effects.get("candidates")
                    and side_effects.get("batch_revision") != current["request"].get("screening_revision", 0)):
                for key in ("candidates", "decision_summary", "trace_dir"):
                    side_effects.pop(key, None)
                reply = "岗位或筛选要求已更新，请按最新需求重新筛选。"
            if not current or current["status"] == "CANCELLED":
                for key in ("candidates", "decision_summary", "trace_dir"):
                    side_effects.pop(key, None)
                reply = "该招聘需求已取消。" if current else "该招聘需求已删除。"
            elif current["status"] == "JD_READY":
                payload = current["request"]
                snapshot = payload.get("temp_policy_snapshot") or {}
                digest = snapshot.get("snapshot_sha256")
                if snapshot and snapshot.get("state") != "draft" and not payload.get("temp_policy_confirmed_hash"):
                    reply = "该临时标准缺少可核对的审批记录，请根据最新岗位说明重新生成。"
                elif digest and digest != payload.get("temp_policy_confirmed_hash"):
                    review_hash = digest
                    review_revision = payload.get("screening_revision", 0)
                    hard = set(snapshot.get("hard_filter_ids", [])) | set(snapshot.get("red_line_ids", []))
                    lines = [f"请核对 {rid} 的筛选标准"]
                    for criterion in snapshot.get("criteria") or []:
                        kind = "硬门槛" if criterion.get("criterion_id") in hard else (
                            "加分项" if criterion.get("level") == "preferred" else "重点评估")
                        lines.append(f"- {kind} · {criterion.get('name')}　{criterion.get('definition') or ''}")
                    lines.append("请回复「确认标准并开始筛选」，或说明要调整的条件。")
                    reply = "\n".join(lines)

        try:
            self.memory.record_turn(owner, conv, "user", user_text)
            self.memory.record_turn(
                owner,
                conv,
                "assistant",
                reply,
                tool_calls=executed_tools,
                metadata={"request_id": rid, "state": side_effects.get("state"),
                          "review_hash": review_hash, "review_revision": review_revision},
            )
        except Exception as exc:
            _diagnose("memory_write_failed", error=f"{type(exc).__name__}: {exc}")

        result: dict[str, Any] = {"handled": True, "message": reply}
        for key in ("request_id", "state", "resume_delivery", "candidates", "decision_summary", "trace_dir"):
            if key in side_effects and side_effects[key] not in (None, ""):
                result[key] = side_effects[key]
        return result
