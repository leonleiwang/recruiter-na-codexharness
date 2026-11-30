"""Replay fixtures for the presentation layer. Every person and request is fictional."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Case:
    case_id: str
    group: str
    title: str
    renderer: str
    args: tuple[Any, ...]
    kwargs: dict[str, Any]
    required: tuple[str, ...] = ()
    forbidden: tuple[str, ...] = ()
    ordered: tuple[str, ...] = ()
    links: tuple[str, ...] = ()
    candidate_facts: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _batch() -> list[Case]:
    scenarios = (
        "典型推荐",
        "待考与资格状态",
        "待核实内容含分号",
        "历史快照无标签明细",
        "没有可匹配标签",
        "部分缺原件",
        "姓名缺失",
        "仅有必要背景",
        "长推荐依据",
        "部分候选评估未完成",
    )
    evidence = (
        ("标本交接", "请确认是否独立完成交接"),
        ("质控记录", "请核实质控异常处理权限"),
        ("仪器维护", "请确认负责的维护步骤"),
        ("检验记录", "请核实是否负责复核"),
    )
    cases = []
    for size in (1, 2, 3):
        for scenario, title in enumerate(scenarios):
            request = {"position_title": "检验技术员", "request": {}}
            rows, downloads = [], {}
            ordered, required, forbidden, links, candidate_facts = [], [], [], [], []
            if scenario == 9:
                request["request"]["pending_evaluations"] = [{"candidate_id": "eval-pending-internal"}]
                required.append("尚未完成评估")
                forbidden.append("eval-pending-internal")
            for index, letter in enumerate("甲乙丙"[:size]):
                name = f"示例候选{letter}"
                key = f"eval-private-candidate-{size}-{scenario}-{index}"
                # All paths are reserved test names, including any disabled links in previews.
                url = f"https://preview.invalid/recruiter-resumes/d/example-{size}-{scenario}-{index}"
                item = {
                    "candidate_id": key,
                    "name": name,
                    "summary": {"current_position": "医学检验", "degree": "本科", "total_work_years": index + 1, "location": "杭州"},
                    "readiness": "needs_verification" if scenario in (1, 2, 9) else "ready",
                    "hard_check_summary": {"details": {"education": {"status": "matched"}, "location": {"status": "willing"}}},
                    "applicable_tag_count": 4,
                    "matched_tag_count": 2,
                    "matched_tag_names": ["标本检查", "质控记录"],
                    "tag_match_source": "resume_screening_jd_rules",
                    "recommendation_reasons": ["参与临检标本分拣", "整理质控记录", "协助设备校准"],
                    "interview_focus": [
                        {"item": "标本分拣", "question_direction": "描述一次异常标本处理"},
                        {"item": "质控判断", "question_direction": "如何找出质控结果偏差"},
                        {"item": "设备管理", "question_direction": "讲讲设备操作交接"},
                        {"item": "质量回顾", "question_direction": "说明一次检验报告复盘"},
                    ],
                    # Deliberately private canaries exercise the public projection.
                    "decision_mode": "eval-private-policy",
                    "raw_text": "eval-private-resume-raw",
                }
                forbidden.extend((key, "eval-private-policy", "eval-private-resume-raw"))
                details = item["hard_check_summary"]["details"]
                if scenario == 1:
                    details["certification"] = {"status": ("pending_exam", "eligible_to_apply", "unknown")[index]}
                    candidate_facts.append((name, (("已报名待考", "未持证"), ("具备报考资格", "未持证"), ("检验资格证", "待核实"))[index]))
                elif scenario == 2:
                    item["needs_verification"] = [
                        {"item": label, "reason": f"{reason}；以原始记录为准"} for label, reason in evidence
                    ]
                    required.extend(f"{text}；以原始记录为准" for _, text in evidence)
                elif scenario == 3:
                    item.pop("matched_tag_names")
                    required.append("历史记录")
                elif scenario == 4:
                    item.update(applicable_tag_count=0, matched_tag_count=0, matched_tag_names=[])
                    required.append("未解析出可匹配")
                elif scenario == 6 and index == 0:
                    item.pop("name")
                elif scenario == 7:
                    item = {"candidate_id": key, "name": name}
                elif scenario == 8:
                    item["recommendation_reasons"] = [
                        "参与临检标本登记与分类，按流程补齐交接记录并整理每次异常的核实单。",
                        "跟进异常样本的质控复查，更新设备校准和对照试验记录，参与复盘及培训。",
                        "维护历史问题台账，按交班安排记录低频故障，供后续评估追踪。",
                    ]
                if item.get("name"):
                    ordered.append(name)
                if scenario != 5 or index > 0:
                    downloads[key] = url
                    links.append(url)
                    ordered.append(url)
                else:
                    forbidden.append(url)
                rows.append(item)
            required.extend(("换一批", f"{size} 人"))
            if size < 3:
                forbidden.extend(f"第{index}个" for index in range(size + 1, 4))
            cases.append(Case(
                f"candidate-{size}-{scenario:02d}", "候选推荐", f"{size} 人 · {title}", "candidates",
                (request, rows), {"download_links": downloads},
                tuple(dict.fromkeys(required)), tuple(dict.fromkeys(forbidden)), tuple(ordered), tuple(links),
                tuple(candidate_facts),
            ))
    return cases


def _intake() -> list[Case]:
    profiles = (
        ("MATCHED", ("通用能力", "经验不用", "重复填写"), {}),
        ("AMBIGUOUS", ("请确认主要承担临检、质控，还是两者兼顾？",), {"clarifying_question": "请确认主要承担临检、质控，还是两者兼顾？"}),
        ("UNAVAILABLE", ("按新岗位", "完整采集"), {}),
        ("NO_MATCH", ("按新岗位", "采集"), {}),
    )
    known = {
        "position_title": "检验技术员",
        "department": "实验室",
        "headcount": 2,
        "location": "杭州",
        "salary_range": "8–12K",
        "urgency": "四周内",
        "extra_hard_requirements": [],
        "core_responsibilities": ["临检标本检测"],
        "hard_requirements": ["持检验资格证"],
        "key_experience_skills": ["记录异常"],
        "bonus_points": [],
    }
    fields = (
        ("headcount", "HC 数量"),
        ("department", "用人部门"),
        ("location", "工作地点"),
        ("salary_range", "薪资预算"),
        ("extra_hard_requirements", "额外必须满足"),
    )
    cases = []
    for status, explanation, extra in profiles:
        for missing, label in fields:
            values = {k: v for k, v in known.items() if k != missing}
            request = {"position_title": known["position_title"], "profile_name": "内部画像示例", "request": {
                "fields": values,
                "provided_fields": list(values),
                "profile_match": {"status": status, "profile_id": "eval-profile-id", **extra},
            }}
            required = explanation if status == "AMBIGUOUS" else (*explanation, label)
            forbidden = ("eval-profile-id", "内部画像示例", *(
                other_label for field, other_label in fields if status == "AMBIGUOUS" or field != missing
            ))
            cases.append(Case(
                f"intake-{status.lower()}-{missing}", "需求采集", f"{status} · 缺{label}",
                "intake", (request,), {}, required, forbidden,
            ))
    return cases


def _jd() -> list[Case]:
    cases = []
    for title, location in (("检验技术员", "杭州"), ("检验组长", "宁波"), ("质控专员", "绍兴")):
        for variant in range(5):
            jd = {
                "title": title, "location": location, "headcount": variant + 1, "salary_range": "8–12K",
                "hard_requirements": [{"name": "具备独立交接能力", "gate_type": "HARD_GATE"}],
                "related_template": {"reference": {"responsibilities": ["eval-template-private"]}},
            }
            required = [title, location, "具备独立交接能力", "开始筛选"]
            if variant == 0:
                jd["responsibilities"] = ["审核交接记录", "协助质控复盘"]
                required.append("审核交接记录")
            elif variant == 1:
                jd["profile_inherited"] = True
                jd["profile_context"] = "负责常规临检与质量管理。"
                required.append("常规临检与质量管理")
            elif variant == 2:
                jd["screening_tag_names"] = ["交接规范", "质控记录"]
                jd["interview_tag_names"] = ["异常沟通"]
                required.extend(("交接规范", "质控记录", "异常沟通"))
            elif variant == 3:
                jd["screening_tag_names"] = []
                required.append("未解析出可匹配")
            else:
                jd["key_experience_skills"] = ["熟悉质控仪"]
                required.append("熟悉质控仪")
            cases.append(Case(
                f"jd-{location}-{variant}", "JD 确认", f"{title} · {location} · 变体 {variant + 1}",
                "jd", (jd,), {}, tuple(required), ("eval-template-private", "HARD_GATE"),
            ))
    return cases


def _recovery() -> list[Case]:
    cases = []
    for index, title in enumerate(("检验技术员", "质量管理专员", "标本处理专员")):
        for count in (0, 1, 2, 3, 5):
            request = {
                "position_title": title,
                "request": {"pending_evaluations": [{"candidate_id": f"eval-retry-private-{j}"} for j in range(count)]},
            }
            required = ("等待 HR 寻源",) if not count else (str(count), "尚未完成评估", "重试")
            forbidden = ("eval-retry-private", "等待 HR 寻源") if count else ("尚未完成评估",)
            cases.append(Case(
                f"recovery-{index}-{count}", "异常与恢复", f"{title} · {'池耗尽' if not count else f'{count} 人待重试'}",
                "candidates", (request, []), {}, required, forbidden,
            ))
    return cases


def _progress() -> list[Case]:
    cases = [Case(
        "progress-none", "招聘进展", "暂无招聘需求", "progress",
        ([],), {}, ("还没有", "招聘需求"),
    )]
    statuses = (
        ("DRAFT", "需求待补充"),
        ("JD_READY", "JD"),
        ("SCREENING", "正在筛选"),
        ("REVIEWING_CANDIDATES", "候选人评审中"),
        ("EVALUATION_PENDING", "重试"),
        ("WAITING_HR_SOURCING", "新简历"),
        ("SELECTED", "已选中候选人"),
        ("PAUSED", "已暂停"),
        ("SYNTHETIC_UNMAPPED_STATE", "状态"),
    )
    for index, (status, label) in enumerate(statuses, 1):
        row = {
            "request_id": f"REQ-SYNTHETIC-{index}", "title": f"合成招聘需求{index}", "status": status,
            "shown": 2 if index >= 4 else 0, "total": 3 if index in (4, 5) else 0,
            "pending": 1 if index == 5 else 0, "has_new_resumes": index == 6,
        }
        cases.append(Case(
            f"progress-{index}", "招聘进展", f"{row['title']} · {label}", "progress",
            ([row],), {}, (row["request_id"], row["title"], label), (status, "eval-foreign-owner"),
        ))
    return cases


def _selection() -> list[Case]:
    combinations = (
        ("样例甲", False, False), ("样例乙", False, True),
        ("样例丙", True, False), ("样例丁", True, True),
        ("样例姓名（括号）", False, False), ("样例甲·乙", True, True),
        ("样例甲&乙", False, True), ("样例甲；乙", True, False),
        ("样例壬", False, False), ("样例癸", True, True),
    )
    cases = []
    for index, (name, changed, unavailable) in enumerate(combinations, 1):
        required = (name, "HR") + (("补发",) if unavailable else ())
        cases.append(Case(
            f"selection-{index:02d}", "候选选择", f"{'改选' if changed else '选择'} · {'待补发' if unavailable else '待跟进'} · {name}",
            "selection", (name,), {"changed": changed, "resume_unavailable": unavailable},
            required, ("SELECTED", "已录用", "已送达", "https://"),
        ))
    return cases


def all_cases() -> list[Case]:
    return _batch() + _intake() + _jd() + _recovery() + _progress() + _selection()
