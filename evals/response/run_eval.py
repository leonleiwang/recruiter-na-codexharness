"""Replay actual Recruiter-Na renderers locally with fictional business results."""
from __future__ import annotations

import argparse
from collections import defaultdict
import html
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from types import SimpleNamespace

from fixtures import Case, all_cases


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
_URL = re.compile(r"https?://[^\s\]>)]+")
_MARKDOWN_ESCAPE = re.compile(r"\\([\\`*_{}\[\]()#+\-.!|>~])")


def _legacy_progress(workflow, rows):
    items = [
        {
            "request_id": row["request_id"], "position_title": row["title"], "status": row["status"],
            "ranking": [None] * row["total"], "recommended_candidate_ids": [None] * row["shown"],
            "request": {"pending_evaluations": [None] * row.get("pending", 0)},
            "last_screen_resume_count": int(not row.get("has_new_resumes")),
            "creator_oa_account": "fictional-evaluator",
        }
        for row in rows
    ]
    manager = workflow.HiringManagerWorkflow(
        request_repo=SimpleNamespace(list_for_owner=lambda owner: items),
        resume_repo=SimpleNamespace(count=lambda: 1),
        profile_repo=None, jd_repo=None, analyzer=None, screening_service=None,
    )
    return manager._list_progress("fictional-evaluator")["message"]


def _renderers(runtime: Path, legacy: bool):
    sys.path.insert(0, str(runtime))
    from rn import hiring_workflow_v5 as workflow
    from rn.resume_screening.jd.generator import render_jd_summary

    renderers = {
        "candidates": workflow._render_candidates,
        "intake": workflow._missing_prompt,
        "jd": render_jd_summary,
    }
    if legacy:
        renderers["progress"] = lambda rows: _legacy_progress(workflow, rows)
    else:
        from rn.presentation import ProgressRow, render_jd_confirmation, render_progress, render_selection

        renderers.update(
            candidates=workflow._candidate_reply,
            intake=workflow._intake_reply,
            jd=render_jd_confirmation,
            progress=lambda rows: render_progress([ProgressRow(**row) for row in rows]),
            selection=render_selection,
        )
    return renderers


def _issues(case: Case, message: str) -> list[str]:
    text = _MARKDOWN_ESCAPE.sub(r"\1", html.unescape(message))
    issues = [f"缺少 {value!r}" for value in case.required if value not in text]
    issues.extend(f"显示了禁止内容 {value!r}" for value in case.forbidden if value in text)
    if tuple(_URL.findall(text)) != case.links:
        issues.append("链接不全、顺序不符或出现意外链接")
    position = 0
    for element in case.ordered:
        index = text.find(element, position)
        if index < 0:
            issues.append(f"候选人或链接顺序不符 {element!r}")
            break
        position = index + len(element)
    for index, (name, facts) in enumerate(case.candidate_facts):
        start = text.find(name)
        if start < 0:
            continue  # Covered by the ordered-candidate assertion.
        end = (
            text.find(case.candidate_facts[index + 1][0], start + len(name))
            if index + 1 < len(case.candidate_facts)
            else -1
        )
        block = text[start:] if end < 0 else text[start:end]
        issues.extend(f"{name}缺少资格事实 {fact!r}" for fact in facts if fact not in block)
    return issues


def _worker(runtime: Path, *, legacy: bool) -> dict:
    renderers = _renderers(runtime, legacy)
    cases = all_cases()
    rows = []
    # Resolve the versioned config and import paths before timing. Record errors
    # once per fixture in the actual run so one failure cannot interrupt the set.
    for renderer in renderers:
        warmup = next(case for case in cases if case.renderer == renderer)
        try:
            renderers[renderer](*warmup.args, **warmup.kwargs)
        except Exception:
            pass
    for case in cases:
        render = renderers.get(case.renderer)
        if render is None:
            rows.append({"id": case.case_id, "status": "unavailable", "issues": []})
            continue
        started = perf_counter_ns()
        try:
            reply = render(*case.args, **case.kwargs)
            elapsed = perf_counter_ns() - started
            message = reply if isinstance(reply, str) else reply.message
            if not isinstance(message, str) or not message.strip():
                raise ValueError("缺少非空的最终回复")
        except Exception as exception:
            rows.append({
                "id": case.case_id, "status": "error", "issues": [f"{type(exception).__name__}: {exception}"],
            })
            continue
        issues = _issues(case, message)
        rows.append({
            "id": case.case_id, "status": "fail" if issues else "pass", "issues": issues,
            "message": message, "chars": len(message), "visible_chars": len(_URL.sub("", message)),
            "render_ms": elapsed / 1_000_000,
            "editable_lines": getattr(reply, "editable_lines", ()),
        })
    return {"runtime": str(runtime), "cases": rows}


def _replay(runtime: Path, *, legacy: bool = False, config: Path | None = None) -> dict:
    env = os.environ.copy()
    if config:
        env["RECRUITER_PRESENTATION_CONFIG"] = str(config)
    elif legacy or runtime != ROOT / "runtime":
        env.pop("RECRUITER_PRESENTATION_CONFIG", None)
    command = [sys.executable, str(Path(__file__).resolve()), "--worker", str(runtime)]
    if legacy:
        command.append("--legacy")
    result = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise RuntimeError(f"无法运行 {runtime} 的渲染器\n{result.stderr.strip()}")
    return json.loads(result.stdout)


def _percentile(values: list[int | float], rank: float) -> int | float | None:
    return sorted(values)[math.ceil(len(values) * rank) - 1] if values else None


def _stats(rows: list[dict]) -> dict:
    elapsed = [r["render_ms"] for r in rows if "render_ms" in r]
    return {
        "total": len(rows),
        "passed": sum(r["status"] == "pass" for r in rows),
        "failed": sum(r["status"] in {"fail", "error"} for r in rows),
        "unavailable": sum(r["status"] == "unavailable" for r in rows),
        "p90_chars": _percentile([r["chars"] for r in rows if "chars" in r], .90),
        "p90_visible_chars": _percentile([r["visible_chars"] for r in rows if "visible_chars" in r], .90),
        "p95_render_ms": _percentile(elapsed, .95),
    }


def _report(cases: list[Case], versions: dict[str, dict]) -> dict:
    groups = {case.case_id: case.group for case in cases}
    results = {}
    for version, output in versions.items():
        by_group = defaultdict(list)
        for row in output["cases"]:
            by_group[groups[row["id"]]].append(row)
        stats = _stats(output["cases"])
        results[version] = {
            **output, "metrics": stats,
            "groups": {group: _stats(rows) for group, rows in by_group.items()},
        }

    comparisons = {}
    current = {row["id"]: row for row in versions["当前"]["cases"] if "chars" in row}
    for version, output in versions.items():
        if version == "当前":
            continue
        pairs = [
            (current[row["id"]], row) for row in output["cases"]
            if groups[row["id"]] == "候选推荐" and "chars" in row and row["id"] in current
        ]
        is_baseline = output.get("source", {}).get("kind") == "git_ref" or version == "v0.2.4"
        reference_index = 1 if is_baseline else 0
        tested_index = 1 - reference_index
        comparison = comparisons[version] = {
            "reference_version": version if is_baseline else "当前",
            "tested_version": "当前" if is_baseline else version,
            "paired_candidate_cases": len(pairs),
        }
        for field in ("chars", "visible_chars"):
            reference = _percentile([pair[reference_index][field] for pair in pairs], .90)
            tested = _percentile([pair[tested_index][field] for pair in pairs], .90)
            comparison[field] = {
                "reference_p90": reference,
                "tested_p90": tested,
                "reduction_percent": round((reference - tested) / reference * 100, 1) if reference and tested is not None else None,
            }
    return {
        "synthetic": True,
        "cases": [{"id": c.case_id, "group": c.group, "title": c.title} for c in cases],
        "versions": results,
        "comparisons": comparisons,
    }


def _render_html(report: dict) -> str:
    data = json.dumps(report, ensure_ascii=False).replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
    template = (HERE / "studio.html").read_text(encoding="utf-8")
    return template.replace("<!-- REPORT_DATA -->", data)


def _write_html(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_render_html(report), encoding="utf-8")


def _runtime(path: Path) -> Path:
    runtime = path.resolve()
    if (runtime / "runtime" / "rn").is_dir():
        runtime = runtime / "runtime"
    if not (runtime / "rn" / "hiring_workflow_v5.py").is_file():
        raise ValueError(f"找不到运行时目录 {path}")
    return runtime


def _git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, timeout=30)


def _current_source() -> dict:
    try:
        head = _git("rev-parse", "--verify", "HEAD")
        if head.returncode:
            return {"kind": "worktree", "ref": "本地源码"}
        branch = _git("symbolic-ref", "--quiet", "--short", "HEAD")
        status = _git("status", "--porcelain")
        return {
            "kind": "worktree", "ref": branch.stdout.decode().strip() or "HEAD",
            "commit": head.stdout.decode().strip(), "dirty": bool(status.stdout),
        }
    except FileNotFoundError:
        return {"kind": "worktree", "ref": "本地源码"}


def _compare_ref(ref: str) -> dict:
    resolved = _git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    if resolved.returncode:
        raise ValueError(f"找不到 Git 版本 {ref!r}，请先在本地准备对应分支或标签")
    commit = resolved.stdout.decode().strip()
    archive = _git("archive", "--format=tar", commit, "--", "runtime")
    if archive.returncode:
        raise ValueError(f"Git 版本 {ref!r} 无法导出运行时代码")
    with TemporaryDirectory(prefix="recruiter-response-") as directory:
        with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as source:
            for member in source.getmembers():
                path = PurePosixPath(member.name)
                if (not path.parts or path.parts[0] != "runtime" or ".." in path.parts
                        or not (member.isfile() or member.isdir())):
                    raise ValueError(f"Git 版本 {ref!r} 的运行时含不支持的归档条目")
            source.extractall(directory)
        runtime = _runtime(Path(directory))
        result = _replay(runtime, legacy=not (runtime / "rn" / "presentation" / "__init__.py").is_file())
    result["runtime"] = "runtime"
    result["source"] = {"kind": "git_ref", "ref": ref, "commit": commit}
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare", action="append", default=[], metavar="GIT_REF", help="从本地 Git 分支、标签或提交回放对照，可重复")
    parser.add_argument("--baseline", type=Path, help="v0.2.4 源码导出目录或 runtime 目录")
    parser.add_argument("--variant", action="append", default=[], metavar="NAME=YAML", help="同一渲染器的另一份完整展示配置，可重复")
    parser.add_argument("--json", type=Path, help="写入逐例报告")
    parser.add_argument("--html", type=Path, help="写入可离线打开的预览工作台")
    parser.add_argument("--worker", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--legacy", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(_worker(args.worker, legacy=args.legacy), ensure_ascii=False))
        return 0

    try:
        taken = {"当前"}
        for ref in args.compare:
            if not ref.strip() or ref in taken:
                raise ValueError(f"对照版本名称为空或重复 {ref!r}")
            taken.add(ref)
        if args.baseline:
            if "v0.2.4" in taken:
                raise ValueError("v0.2.4 已由 --compare 指定")
            taken.add("v0.2.4")
        variants = {}
        for spec in args.variant:
            name, sep, config = spec.partition("=")
            name = name.strip()
            if not sep or not name or name in taken or name == "v0.2.4" or not Path(config).is_file():
                raise ValueError(f"无效变体 {spec!r}，请使用唯一的名称和已有 YAML 文件")
            taken.add(name)
            variants[name] = Path(config).resolve()
        current = _runtime(ROOT)
        versions = {"当前": {**_replay(current), "source": _current_source()}}
        for ref in args.compare:
            versions[ref] = _compare_ref(ref)
        if args.baseline:
            versions["v0.2.4"] = {
                **_replay(_runtime(args.baseline), legacy=True),
                "source": {"kind": "archive", "ref": "v0.2.4"},
            }
        versions.update((name, _replay(current, config=config)) for name, config in variants.items())
        report = _report(all_cases(), versions)
    except (ValueError, RuntimeError, FileNotFoundError, tarfile.TarError, subprocess.TimeoutExpired) as error:
        parser.exit(2, f"{error}\n")

    for version, output in report["versions"].items():
        metrics = output["metrics"]
        print(f"{version}  通过 {metrics['passed']}/{metrics['total']}，失败 {metrics['failed']}，无法回放 {metrics['unavailable']}")
        print(f"  渲染 P95 {metrics['p95_render_ms']:.3f} ms" if metrics["p95_render_ms"] is not None else "  无渲染耗时")
        if version != "v0.2.4" and output.get("source", {}).get("kind") != "git_ref":
            for row in output["cases"]:
                if row["status"] != "pass":
                    print(f"  {row['id']}  {'；'.join(row['issues']) or row['status']}")
    for comparison in report["comparisons"].values():
        raw, visible = comparison["chars"], comparison["visible_chars"]
        print(f"{comparison['reference_version']} → {comparison['tested_version']} · 同样例候选卡 {comparison['paired_candidate_cases']} 组")
        print(f"  P90 原始字符 {raw['reference_p90']} → {raw['tested_p90']}，缩减率 {raw['reduction_percent']}%")
        print(f"  P90 除链接地址字符 {visible['reference_p90']} → {visible['tested_p90']}，缩减率 {visible['reduction_percent']}%")
        if comparison["reference_version"] == "v0.2.4" and visible["reduction_percent"] is not None:
            target_status = "达到" if visible["reduction_percent"] >= 30 else "未达到"
            print(f"  {target_status}首轮建议的 30% 缩减目标")
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if args.html:
        _write_html(args.html, report)
    return int(any(
        report["versions"][name]["metrics"]["passed"] != len(report["cases"])
        for name in ("当前", *variants)
    ))


if __name__ == "__main__":
    raise SystemExit(main())
