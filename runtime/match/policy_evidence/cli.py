"""Policy Evidence MVP 命令行接口（python -m match policy ...，§10）。"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile
from typing import Any

from match import paths
from match.llm.bailian import BailianStructuredModel, BailianTransport
from match.llm.providers import FixedStructuredModel, StructuredModel

from .approval_workbook import build_policy_review_workbook
from .config import RunConfig
from .contracts import (
    FULL_POLICY_DRAFT_SCHEMA_VERSION,
    FULL_POLICY_SCHEMA_VERSION,
    POLICY_V2_SCHEMA_VERSION,
    POLICY_DRAFT_SCHEMA_VERSION,
    POLICY_SCHEMA_VERSION,
    REVIEW_MODES,
    REVIEW_REPORT_SCHEMA_VERSION,
    PolicyEvidenceError,
    compute_draft_hash,
    parse_strict_json,
)
from .policy_draft import build_review_template, prepare_policy_draft
from .policy_store import (
    LocalJsonPolicyStore,
    _atomic_write_json,
    freeze_policy,
    load_policy_snapshot,
)
from .policy_v2_builder import POLICY_V2_DRAFT_SCHEMA_VERSION, PolicyBuildMock
from .policy_v2 import REVIEW_KINDS, validate_policy_v2_snapshot
from .policy_v2_review import revise_v2_draft
from .policy_v2_review_export import export_v2_review
from .prompts import FULL_POLICY_DRAFT_PROMPT_VERSION, POLICY_DRAFT_PROMPT_VERSION, review_prompt_for_mode
from .redactor import redact_file
from .recall_queries import generate_recall_queries, recall_cache_path
from .reviewer import make_document_input, review_document

EXIT_OK = 0
EXIT_INPUT_ERROR = 2
EXIT_RUNTIME_ERROR = 3
DEFAULT_BAILIAN_MODEL = "deepseek-v4.1-flash-1017"


def _default_model_id() -> str:
    return os.getenv("MATCH_POLICY_MODEL") or DEFAULT_BAILIAN_MODEL


def _read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8")


def _read_json(path: str | Path) -> Any:
    return parse_strict_json(Path(path).read_bytes())


def _is_frozen_snapshot_file(path: Path) -> bool:
    """防止 --out 误覆写已冻结的 Policy 快照文件（§10）。"""
    if path.parent.name == "versions" and path.suffix == ".json" and path.stem.isdigit():
        return True
    if path.exists() and path.is_file():
        try:
            obj = parse_strict_json(path.read_bytes())
            if (
                isinstance(obj, dict)
                and obj.get("schema_version") in (POLICY_SCHEMA_VERSION, FULL_POLICY_SCHEMA_VERSION, POLICY_V2_SCHEMA_VERSION)
                and obj.get("state") == "frozen"
            ):
                return True
        except PolicyEvidenceError:
            pass
    return False


def _write_out_json(out_path: str | Path, payload: dict[str, Any]) -> Path:
    target = Path(out_path)
    if _is_frozen_snapshot_file(target):
        raise PolicyEvidenceError("VERSION_CONFLICT", f"禁止将输出覆盖到已冻结 Policy 快照路径: {target}")
    _atomic_write_json(target, payload, allow_overwrite=True)
    return target


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _print_error(code: str, message: str) -> None:
    print(json.dumps({"error_code": code, "message": message}, ensure_ascii=False), file=sys.stderr)


def _resolve_model(args: argparse.Namespace) -> tuple[StructuredModel | None, str, str]:
    mock_path = getattr(args, "mock_response", None)
    allow_network = bool(getattr(args, "allow_network", False))
    text_authorized = bool(getattr(args, "text_authorized", False))

    if mock_path and allow_network:
        raise PolicyEvidenceError("SCHEMA_INVALID", "--mock-response 与 --allow-network 不能同时使用")
    if mock_path:
        raw = _read_json(mock_path)
        if getattr(args, "schema_version", None) == "2.0":
            return PolicyBuildMock(raw), "offline", "mock-fixed"
        return FixedStructuredModel(raw), "offline", "mock-fixed"
    if allow_network:
        if not text_authorized:
            raise PolicyEvidenceError("AUTH_REQUIRED", "启用 --allow-network 时必须同时显式确认 --text-authorized")
        base_url = os.getenv("MATCH_BAILIAN_BASE_URL", "")
        api_key = os.getenv("DASHSCOPE_API_KEY", "")
        transport = BailianTransport(base_url, api_key=api_key)
        model_id = getattr(args, "model", None) or _default_model_id()
        temperature = getattr(args, "temperature", None)
        max_tokens = getattr(args, "max_output_tokens", None)
        return BailianStructuredModel(transport.post, model_id, temperature=temperature, max_tokens=max_tokens), "bailian", model_id
    return None, "offline", "offline"


def register_policy_subparser(subparsers: argparse._SubParsersAction) -> None:
    policy = subparsers.add_parser("policy", help="Policy Evidence MVP 岗位标准与证据核验工具")
    psub = policy.add_subparsers(dest="policy_command", required=True)

    # 1. draft
    p_draft = psub.add_parser("draft", help="根据 JD 与岗位画像起草可审批的 Policy 草稿")
    src_group = p_draft.add_mutually_exclusive_group(required=True)
    src_group.add_argument("--jd", help="JD 文本文件路径")
    src_group.add_argument("--jd-json", help="内部结构化 JD JSON 文件路径（禁止叠加 --profile）")
    p_draft.add_argument("--profile", help="可选岗位画像文件（JSON 或文本，仅可配合 --jd）")
    p_draft.add_argument("--role-id", required=True, help="岗位角色稳定 ID")
    p_draft.add_argument("--role-name", help="岗位显示名称")
    p_draft.add_argument("--policy-id", help="显式指定 policy_id（默认由 role_id 派生）")
    p_draft.add_argument("--profile-id", help="显式指定 profile_id")
    p_draft.add_argument("--department", help="可选部门元数据")
    schema_group = p_draft.add_mutually_exclusive_group()
    schema_group.add_argument("--full-policy", action="store_true", help="生成含背景及审批索引的 1.1 草稿")
    schema_group.add_argument("--schema-version", choices=("1.0", "1.1", "2.0"), help="1.0/1.1 单阶段，2.0 两阶段")
    p_draft.add_argument("--base-version", type=int, help="若基于旧版本修订，指定旧版本号")
    p_draft.add_argument("--mock-response", help="离线模型响应 JSON 文件（2.0 使用按调用顺序排列的数组）")
    p_draft.add_argument("--allow-network", action="store_true", help="显式启用联网模型调用")
    p_draft.add_argument("--text-authorized", action="store_true", help="确认输入文本已获准脱敏送模")
    p_draft.add_argument("--model", default=None, help=f"联网调用模型 ID（默认 {_default_model_id()}，可用 MATCH_POLICY_MODEL 覆盖）")
    p_draft.add_argument("--temperature", type=float, default=0.0, help="采样温度（默认 0.0）")
    p_draft.add_argument("--max-input-chars", type=int, default=20000)
    p_draft.add_argument("--max-output-tokens", type=int, default=None, help="可选最大输出 token 数")
    p_draft.add_argument("--timeout-seconds", type=float, default=45.0)
    p_draft.add_argument("--out", required=True, help="草稿输出 JSON 路径")

    p_recall = psub.add_parser("recall-queries", help="为已有 Policy 2.0 草稿或冻结快照补建召回查询缓存")
    p_recall.add_argument("--policy", required=True)
    p_recall.add_argument("--allow-network", required=True, action="store_true")
    p_recall.add_argument("--text-authorized", required=True, action="store_true")
    p_recall.add_argument("--model", default=None)
    p_recall.add_argument("--temperature", type=float, default=0.0)

    # 2. review-template
    p_tpl = psub.add_parser("review-template", help="从草稿生成人工可编辑审批模板")
    p_tpl.add_argument("--draft", required=True, help="PolicyDraft JSON 文件路径")
    p_tpl.add_argument("--reviewed-by", default="REPLACE_WITH_REVIEWER_ID", help="预填审核人 ID")
    p_tpl.add_argument("--out", required=True, help="审批模板输出 JSON 路径")

    # 3. freeze
    p_freeze = psub.add_parser("freeze", help="校验人工审批并冻结写入不可变 Policy Store")
    p_freeze.add_argument("--draft", required=True, help="PolicyDraft JSON 文件路径")
    p_freeze.add_argument("--review", required=True, help="已完成人工审批的 ReviewDecision JSON 路径")
    p_freeze.add_argument("--store", default=str(paths.POLICY_STORE_ROOT), help="Policy Store 根目录")
    p_freeze.add_argument("--expected-base-version", type=int, default=None, help="并发乐观锁基准版本")
    p_export = psub.add_parser("review-export", help="导出同源 Policy 2.0 Markdown 和 Excel 复核材料")
    p_export.add_argument("--draft", required=True, help="Policy 2.0 草稿 JSON")
    p_export.add_argument("--out-dir", required=True, help="复核材料输出目录")
    p_revise = psub.add_parser("review-revise", help="应用人工修订 JSON，创建待重新复核的 Policy 2.0 草稿")
    p_revise.add_argument("--draft", required=True, help="Policy 2.0 原草稿 JSON")
    p_revise.add_argument("--revision", required=True, help="绑定原草稿指纹的人工修订 JSON")
    p_revise.add_argument("--out", required=True, help="新草稿 JSON 路径")
    for command in (p_tpl, p_freeze, p_export, p_revise):
        command.add_argument("--jd-ir", help="独立 JD IR JSON（默认从草稿旁的 .build 目录读取）")
        command.add_argument("--validation", help="校验报告 JSON（默认从草稿旁的 .build 目录读取）")
        command.add_argument("--review-kind", choices=REVIEW_KINDS, required=command in (p_export, p_revise),
                             help="2.0 复核或冻结用途")

    # 4. inspect
    p_inspect = psub.add_parser("inspect", help="只读校验并查看冻结 Policy 快照与指纹")
    p_inspect.add_argument("--store", default=str(paths.POLICY_STORE_ROOT), help="Policy Store 根目录")
    p_inspect.add_argument("--policy-id", help="待查看的 policy_id")
    p_inspect.add_argument("--version", type=int, help="待查看的整数版本号")
    p_inspect.add_argument("--file", help="直接校验单个冻结 Policy JSON 文件")

    # 5. evidence
    p_ev = psub.add_parser("evidence", help="对照已冻结 Policy 对单份简历执行全文证据核验")
    p_ev.add_argument("--policy", required=True, help="已冻结的 Policy 快照 JSON 文件路径")
    ev_src = p_ev.add_mutually_exclusive_group(required=True)
    ev_src.add_argument("--text-file", help="授权简历纯文本文件路径")
    ev_src.add_argument("--resume-file", help="授权简历文档文件路径（PDF/DOCX/图片/txt）")
    ev_src.add_argument("--text", help="直接传入已授权简历原文")
    p_ev.add_argument("--document-id", help="不透明文档 ID（默认服务端生成）")
    p_ev.add_argument("--mode", choices=list(REVIEW_MODES), default="ternary", help="证据核验模式")
    p_ev.add_argument("--redacted", action="store_true", help="标记输入简历文本已完成脱敏")
    p_ev.add_argument("--mock-response", help="离线固定模型响应 JSON 文件")
    p_ev.add_argument("--allow-network", action="store_true", help="显式启用联网模型调用")
    p_ev.add_argument("--text-authorized", action="store_true", help="确认输入文本已获准脱敏送模")
    p_ev.add_argument("--model", default=None, help=f"联网调用模型 ID（默认 {_default_model_id()}，可用 MATCH_POLICY_MODEL 覆盖）")
    p_ev.add_argument("--temperature", type=float, default=0.0, help="采样温度（默认 0.0）")
    p_ev.add_argument("--max-input-chars", type=int, default=20000)
    p_ev.add_argument("--timeout-seconds", type=float, default=45.0)
    p_ev.add_argument("--out", required=True, help="证据报告输出 JSON 路径")
    p_ev.add_argument("--review-kind", choices=REVIEW_KINDS, help="2.0 核验用途，默认开发实验")

    # 6. evaluate
    p_eval = psub.add_parser("evaluate", help="按离线金标与实验清单执行二级/三级重复性评测")
    p_eval.add_argument("--manifest", required=True, help="实验清单 JSON 路径（match-policy-eval-manifest/1.0）")
    p_eval.add_argument("--mock-response", help="离线固定模型响应 JSON 文件（单模式或按 mode 映射）")
    p_eval.add_argument("--allow-network", action="store_true", help="显式启用联网模型调用")
    p_eval.add_argument("--text-authorized", action="store_true", help="确认实验样本已脱敏并获准送模")
    p_eval.add_argument("--model", default=None, help=f"联网调用模型 ID（默认 {_default_model_id()}，可用 MATCH_POLICY_MODEL 覆盖）")
    p_eval.add_argument("--temperature", type=float, default=0.0, help="采样温度（默认 0.0）")
    p_eval.add_argument("--max-input-chars", type=int, default=20000)
    p_eval.add_argument("--timeout-seconds", type=float, default=45.0)
    p_eval.add_argument("--out", required=True, help="离线评测报告输出 JSON 路径")

    # 7. redact
    p_red = psub.add_parser("redact", help="纯本地确定性脱敏工具（支持单文件或目录批量脱敏为不透明 ID 文本）")
    p_red.add_argument("--input", required=True, help="待脱敏源文件或目录（支持 .txt/.md/.pdf/.docx）")
    p_red.add_argument("--out", required=True, help="输出文件（单文件模式）或输出目录（目录模式）")
    p_red.add_argument("--opaque-prefix", default="DOC", help="目录模式下输出不透明文件名前缀（默认 DOC）")
    p_red.add_argument("--limit", type=int, default=None, help="目录模式下最多处理文件数")
    p_red.add_argument("--no-header-name", action="store_true", help="关闭前 5 行孤立中文姓名行脱敏（JD 文件建议启用）")


def _cmd_draft(args: argparse.Namespace) -> int:
    out = Path(args.out)
    workbook_path = out.with_suffix(".approval.xlsx")
    is_v2 = args.schema_version == "2.0"
    artifact_dir = out.with_name(f"{out.name}.build") if is_v2 else None
    if _is_frozen_snapshot_file(out) or (out.exists() if is_v2 else workbook_path.exists()):
        raise PolicyEvidenceError("VERSION_CONFLICT", "输出路径已有冻结 Policy 或审批表，请使用新的 --out 路径")

    jd: Any = _read_json(args.jd_json) if args.jd_json else _read_text(args.jd)
    profile: Any = None
    if args.profile:
        p_path = Path(args.profile)
        if p_path.suffix.lower() == ".json":
            profile = _read_json(p_path)
        else:
            profile = _read_text(p_path)

    model, provider_id, model_id = _resolve_model(args)
    full_policy = args.full_policy or args.schema_version == "1.1"
    cfg = RunConfig(
        provider_id=provider_id,
        model_id=model_id,
        model_version=getattr(model, "model_version", None) if is_v2 else None,
        prompt_version=FULL_POLICY_DRAFT_PROMPT_VERSION if full_policy else POLICY_DRAFT_PROMPT_VERSION,
        schema_version=FULL_POLICY_DRAFT_SCHEMA_VERSION if full_policy else POLICY_DRAFT_SCHEMA_VERSION,
        temperature=args.temperature,
        timeout_seconds=args.timeout_seconds,
        max_input_chars=args.max_input_chars,
        max_output_tokens=args.max_output_tokens,
        network_authorized=bool(args.allow_network),
        text_authorized=bool(args.text_authorized),
    )
    draft = prepare_policy_draft(
        jd,
        profile,
        role_id=args.role_id,
        role_name=args.role_name,
        policy_id=args.policy_id,
        profile_id=args.profile_id,
        department=args.department,
        base_version=args.base_version,
        full_policy=full_policy,
        schema_version=args.schema_version,
        artifact_dir=artifact_dir,
        model=model,
        config=cfg,
    )
    materials = {}
    recall = {}
    if is_v2:
        materials = export_v2_review(
            draft, _read_json(artifact_dir / "jd_ir.json"), _read_json(artifact_dir / "validation.json"),
            review_kind="developer_experiment", output_dir=artifact_dir,
        )
        _atomic_write_json(out, draft, allow_overwrite=False)
        if args.allow_network:
            try:
                _, cached = generate_recall_queries(draft, model, cfg)
                recall = {"state": "ready", "cache_hit": cached, "file": str(recall_cache_path(draft))}
            except (PolicyEvidenceError, OSError, ValueError) as exc:
                recall = {"state": "fallback", "error_code": getattr(exc, "code", type(exc).__name__)}
    else:
        _write_draft_bundle(out, workbook_path, draft)
    _print_json({
        "file": str(out),
        **({"jd_ir_file": str(artifact_dir / "jd_ir.json"), "validation_file": str(artifact_dir / "validation.json"),
            "review_markdown": materials["markdown"], "review_excel": materials["excel"],
            **({"recall_queries": recall} if recall else {})}
           if artifact_dir is not None else {"approval_workbook": str(workbook_path)}),
        "draft_id": draft["draft_id"],
        "policy_id": draft["policy_id"],
        "draft_sha256": draft["draft_sha256"],
        "criteria_count": len(draft["proposed_criteria"]),
        "groups_count": len(draft["proposed_groups"]),
        "issues_count": len(draft["issues"]),
        "state": draft["state"],
    })
    return EXIT_OK


def _cmd_recall_queries(args: argparse.Namespace) -> int:
    policy = _read_json(args.policy)
    if policy.get("schema_version") == POLICY_V2_SCHEMA_VERSION:
        validate_policy_v2_snapshot(policy)
    elif policy.get("schema_version") != POLICY_V2_DRAFT_SCHEMA_VERSION or compute_draft_hash(policy) != policy.get("draft_sha256"):
        raise PolicyEvidenceError("SCHEMA_INVALID", "召回缓存需要有效的 Policy 2.0 草稿或冻结快照")
    model, provider_id, model_id = _resolve_model(args)
    config = RunConfig(provider_id=provider_id, model_id=model_id, temperature=args.temperature,
                       network_authorized=True, text_authorized=True, timeout_seconds=45)
    queries, reused = generate_recall_queries(policy, model, config)
    _print_json({"file": str(recall_cache_path(policy)), "cache_hit": reused, **queries})
    return EXIT_OK


def _write_draft_bundle(out: Path, workbook_path: Path, draft: dict[str, Any]) -> None:
    workbook_path.parent.mkdir(parents=True, exist_ok=True)
    workbook = build_policy_review_workbook(draft)
    temporary = None
    published = False
    try:
        with NamedTemporaryFile(dir=workbook_path.parent, suffix=".xlsx", delete=False) as handle:
            temporary = Path(handle.name)
            workbook.save(handle)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            if os.name == "nt":
                temporary.rename(workbook_path)  # Windows rename fails if the target exists.
            else:
                os.link(temporary, workbook_path)
        except FileExistsError:
            raise PolicyEvidenceError("VERSION_CONFLICT", "审批表已存在，请使用新的 --out 路径") from None
        published = True
        _write_out_json(out, draft)
    except BaseException:
        if published:
            workbook_path.unlink()
        raise
    finally:
        workbook.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _v2_review_inputs(args: argparse.Namespace) -> dict:
    draft = Path(args.draft)
    artifacts = draft.with_name(f"{draft.name}.build")
    return {"jd_ir": _read_json(args.jd_ir or artifacts / "jd_ir.json"),
            "validation": _read_json(args.validation or artifacts / "validation.json"), "review_kind": args.review_kind}


def _cmd_review_export(args: argparse.Namespace) -> int:
    _print_json(export_v2_review(_read_json(args.draft), **_v2_review_inputs(args), output_dir=args.out_dir))
    return EXIT_OK


def _cmd_review_revise(args: argparse.Namespace) -> int:
    original, revision = _read_json(args.draft), _read_json(args.revision)
    inputs = _v2_review_inputs(args)
    output = Path(args.out)
    directory = output.with_name(f"{output.name}.build")
    if output.exists() or _is_frozen_snapshot_file(output) or directory.exists():
        raise PolicyEvidenceError("VERSION_CONFLICT", "修订必须使用新的草稿输出路径")
    draft, validation = revise_v2_draft(original, inputs["jd_ir"], inputs["validation"], revision)
    directory.mkdir(parents=True, exist_ok=False)
    for name, item in (("jd_ir.json", inputs["jd_ir"]), ("validation.json", validation), ("revision.json", revision)):
        _atomic_write_json(directory / name, item, allow_overwrite=False)
    rendered = export_v2_review(draft, inputs["jd_ir"], validation, review_kind=inputs["review_kind"], output_dir=directory)
    _atomic_write_json(output, draft, allow_overwrite=False)
    _print_json({"file": str(output), "draft_sha256": draft["draft_sha256"], **rendered})
    return EXIT_OK


def _cmd_review_template(args: argparse.Namespace) -> int:
    draft = _read_json(args.draft)
    inputs = _v2_review_inputs(args) if draft.get("schema_version") == POLICY_V2_DRAFT_SCHEMA_VERSION else {}
    tpl = build_review_template(draft, reviewed_by=args.reviewed_by, **inputs)
    out = _write_out_json(args.out, tpl)
    _print_json({
        "file": str(out),
        "draft_id": tpl["draft_id"],
        "draft_sha256": tpl["draft_sha256"],
        "decisions_count": len(tpl["decisions"]),
        "group_decisions_count": len(tpl["group_decisions"]),
        "issue_resolutions_count": len(tpl["issue_resolutions"]),
    })
    return EXIT_OK


def _cmd_freeze(args: argparse.Namespace) -> int:
    draft = _read_json(args.draft)
    review = _read_json(args.review)
    store = LocalJsonPolicyStore(args.store)
    inputs = _v2_review_inputs(args) if draft.get("schema_version") == POLICY_V2_DRAFT_SCHEMA_VERSION else {}
    snapshot = freeze_policy(
        draft,
        review=review,
        store=store,
        expected_base_version=args.expected_base_version,
        **inputs,
    )
    _print_json({
        "policy_id": snapshot["policy_id"],
        "version": snapshot["version"],
        "snapshot_sha256": snapshot["snapshot_sha256"],
        "criteria_count": len(snapshot["criteria"]),
        "groups_count": len(snapshot["groups"]),
        "exclusions_count": len(snapshot["exclusions"]),
        "approval_id": snapshot["approval"]["approval_id"],
        **({"review_kind": snapshot["approval"]["review_kind"]} if inputs else {}),
        "store": str(store.root),
    })
    return EXIT_OK


def _cmd_inspect(args: argparse.Namespace) -> int:
    if args.file:
        snap = load_policy_snapshot(args.file)
    else:
        if not args.policy_id or args.version is None:
            raise PolicyEvidenceError("SCHEMA_INVALID", "inspect 需要 --file，或同时提供 --policy-id 与 --version")
        store = LocalJsonPolicyStore(args.store)
        snap = load_policy_snapshot(store, policy_id=args.policy_id, version=args.version)
    full_policy_metadata = {}
    if snap["schema_version"] in (FULL_POLICY_SCHEMA_VERSION, POLICY_V2_SCHEMA_VERSION):
        full_policy_metadata = {
            "schema_version": snap["schema_version"],
            "hard_filter_count": len(snap["hard_filter_ids"]),
            "red_line_count": len(snap["red_line_ids"]),
        }
    _print_json({
        "policy_id": snap["policy_id"],
        "version": snap["version"],
        "role_id": snap["role_id"],
        "role_name": snap["role_name"],
        "profile_id": snap["profile_id"],
        "state": snap["state"],
        "snapshot_sha256": snap["snapshot_sha256"],
        "verified": True,
        "criteria_count": len(snap["criteria"]),
        "groups_count": len(snap["groups"]),
        "exclusions_count": len(snap["exclusions"]),
        "approval": snap["approval"],
        **full_policy_metadata,
    })
    return EXIT_OK


def _cmd_evidence(args: argparse.Namespace) -> int:
    snapshot = load_policy_snapshot(args.policy)
    if args.text_file:
        doc = make_document_input(
            _read_text(args.text_file),
            kind="text",
            document_id=args.document_id,
            redacted=bool(args.redacted),
            authorized_for_analysis=True,
            authorized_for_network=bool(args.allow_network and args.text_authorized),
        )
    elif args.resume_file:
        doc = make_document_input(
            args.resume_file,
            kind="file",
            document_id=args.document_id,
            redacted=bool(args.redacted),
            authorized_for_analysis=True,
            authorized_for_network=bool(args.allow_network and args.text_authorized),
        )
    else:
        doc = make_document_input(
            args.text,
            kind="text",
            document_id=args.document_id,
            redacted=bool(args.redacted),
            authorized_for_analysis=True,
            authorized_for_network=bool(args.allow_network and args.text_authorized),
        )

    model, provider_id, model_id = _resolve_model(args)
    prompt_version, _ = review_prompt_for_mode(args.mode)
    cfg = RunConfig(
        provider_id=provider_id,
        model_id=model_id,
        prompt_version=prompt_version,
        schema_version=REVIEW_REPORT_SCHEMA_VERSION,
        mode=args.mode,
        temperature=args.temperature,
        timeout_seconds=args.timeout_seconds,
        max_retries=1,
        max_input_chars=args.max_input_chars,
        network_authorized=bool(args.allow_network),
        text_authorized=bool(args.text_authorized),
    )
    report = review_document(snapshot, doc, model=model, config=cfg, mode=args.mode, review_kind=args.review_kind)
    out = _write_out_json(args.out, report)
    _print_json({
        "file": str(out),
        "run_id": report["run_id"],
        "status": report["status"],
        "mode": report["mode"],
        "summary": report["summary"],
        "warnings": report["warnings"],
        "errors": report["errors"],
    })
    if report["status"] == "invalid_input":
        return EXIT_INPUT_ERROR
    if report["status"] == "failed":
        return EXIT_RUNTIME_ERROR
    return EXIT_OK


def _cmd_redact(args: argparse.Namespace) -> int:
    src = Path(args.input)
    out = Path(args.out)
    mask_header = not bool(args.no_header_name)
    supported = {".txt", ".md", ".text", ".pdf", ".docx"}

    if src.is_file():
        if _is_frozen_snapshot_file(out):
            raise PolicyEvidenceError("VERSION_CONFLICT", f"禁止将输出覆盖到已冻结 Policy 快照路径: {out}")
        res = redact_file(src, out, mask_header_name=mask_header)
        _print_json({
            "output_file": res["output_file"],
            "char_count": res["char_count"],
            "redacted_sha256": res["redacted_sha256"],
            "replacements": res["replacements"],
            "total_replacements": res["total_replacements"],
            "passed_sensitive_check": res["passed_sensitive_check"],
            "ingest_warnings": res["ingest_warnings"],
        })
        return EXIT_OK if res["passed_sensitive_check"] else EXIT_RUNTIME_ERROR

    if not src.is_dir():
        raise PolicyEvidenceError("SOURCE_INVALID", f"输入路径不存在: {src}")

    files = [p for p in sorted(src.iterdir()) if p.is_file() and p.suffix.lower() in supported]
    if args.limit is not None:
        files = files[: max(0, args.limit)]

    out.mkdir(parents=True, exist_ok=True)
    items: list[dict[str, Any]] = []
    failed_count = 0
    for idx, fpath in enumerate(files, 1):
        doc_id = f"{args.opaque_prefix}-{idx:02d}"
        dst_file = out / f"{doc_id}.txt"
        try:
            res = redact_file(fpath, dst_file, mask_header_name=mask_header)
            if not res["passed_sensitive_check"]:
                failed_count += 1
            items.append({
                "document_id": doc_id,
                "output_file": res["output_file"],
                "char_count": res["char_count"],
                "redacted_sha256": res["redacted_sha256"],
                "total_replacements": res["total_replacements"],
                "passed_sensitive_check": res["passed_sensitive_check"],
                "ingest_warnings": res["ingest_warnings"],
            })
        except (OSError, RuntimeError, ValueError) as exc:
            failed_count += 1
            items.append({
                "document_id": doc_id,
                "output_file": None,
                "error": type(exc).__name__,
                "passed_sensitive_check": False,
            })

    summary = {
        "output_dir": str(out),
        "processed_count": len(items),
        "passed_count": sum(1 for it in items if it.get("passed_sensitive_check")),
        "failed_count": failed_count,
        "items": items,
    }
    _write_out_json(out / "redaction-summary.json", summary)
    _print_json(summary)
    return EXIT_OK if failed_count == 0 else EXIT_RUNTIME_ERROR


def dispatch_policy_command(args: argparse.Namespace) -> int:
    try:
        if args.policy_command == "draft":
            return _cmd_draft(args)
        if args.policy_command == "recall-queries":
            return _cmd_recall_queries(args)
        if args.policy_command == "review-template":
            return _cmd_review_template(args)
        if args.policy_command == "review-export":
            return _cmd_review_export(args)
        if args.policy_command == "review-revise":
            return _cmd_review_revise(args)
        if args.policy_command == "freeze":
            return _cmd_freeze(args)
        if args.policy_command == "inspect":
            return _cmd_inspect(args)
        if args.policy_command == "evidence":
            return _cmd_evidence(args)
        if args.policy_command == "redact":
            return _cmd_redact(args)
        _print_error("SCHEMA_INVALID", f"未知 policy 子命令: {args.policy_command}")
        return EXIT_INPUT_ERROR
    except PolicyEvidenceError as exc:
        _print_error(exc.code, exc.message)
        return EXIT_INPUT_ERROR
    except (FileNotFoundError, ValueError) as exc:
        _print_error("SOURCE_INVALID", str(exc))
        return EXIT_INPUT_ERROR
    except OSError as exc:
        _print_error("RUNTIME_ERROR", str(exc))
        return EXIT_RUNTIME_ERROR
