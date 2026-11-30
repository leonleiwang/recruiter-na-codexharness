from collections import Counter

from fixtures import all_cases
from run_eval import _issues, _percentile


def case(case_id):
    return next(fixture for fixture in all_cases() if fixture.case_id == case_id)


def test_cases_have_unique_ids_and_cover_all_replies():
    fixtures = all_cases()
    assert len({fixture.case_id for fixture in fixtures}) == 100
    assert Counter(fixture.group for fixture in fixtures) == {
        "候选推荐": 30, "需求采集": 20, "JD 确认": 15, "异常与恢复": 15, "招聘进展": 10, "候选选择": 10,
    }


def test_candidate_checks_reject_the_wrong_links_and_an_unavailable_selection():
    fixture = case("candidate-2-00")
    left, right = fixture.links
    invalid = f"2 人\n示例候选1\n{right}\n示例候选2\n{left}\n换一批或选第3个"
    issues = _issues(fixture, invalid)
    assert any("第3个" in issue for issue in issues)
    assert "链接不全、顺序不符或出现意外链接" in issues


def test_candidate_check_binds_qualification_facts_to_the_right_candidate():
    fixture = case("candidate-2-01")
    left, right = fixture.links
    wrong = f"2 人\n示例候选1 具备报考资格（未持证）\n{left}\n示例候选2 已报名待考（未持证）\n{right}\n换一批"
    assert _issues(fixture, wrong) == ["示例候选1缺少资格事实 '已报名待考'", "示例候选2缺少资格事实 '具备报考资格'"]


def test_nearest_rank_reports_p90_without_interpolation():
    assert _percentile([10, 100, 5, 3, 6, 8, 9, 4, 7, 2], .90) == 10
    assert _percentile([], .95) is None


def test_candidates_use_numeric_sample_names():
    fixture = case("candidate-3-00")
    assert [item for item in fixture.ordered if item.startswith("示例候选")] == [
        "示例候选1", "示例候选2", "示例候选3",
    ]


def test_cli_can_compare_a_git_ref_and_records_its_exact_commit(tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path

    script = Path(__file__).with_name("run_eval.py")
    report = tmp_path / "report.json"
    result = subprocess.run(
        [sys.executable, str(script), "--compare", "HEAD", "--json", str(report)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    versions = json.loads(report.read_text())["versions"]
    assert list(versions) == ["当前", "HEAD"]
    baseline = versions["HEAD"]
    commit = subprocess.check_output(
        ["git", "rev-parse", "HEAD^{commit}"], cwd=script.parents[2], text=True,
    ).strip()
    assert baseline["source"]["commit"] == commit
    assert baseline["source"]["ref"] == "HEAD"
    assert baseline["metrics"]["passed"] == 100
    assert versions["当前"]["metrics"]["passed"] == 100


def test_studio_previews_real_spacing_and_only_writes_on_save(tmp_path):
    import pytest

    from rn.presentation.config import DEFAULT_PATH, load_config
    from serve_studio import EditConflict, Studio

    local = tmp_path / "default.yaml"
    original = DEFAULT_PATH.read_bytes()
    local.write_bytes(original)
    studio = Studio(local)
    draft, revision = studio.read()
    candidate = draft["candidate_recommendation"]
    candidate["batch_heading"] = "建议查看"
    candidate["blank_lines_between_sections"] = 1
    candidate["labels"]["interview"] = "面试提问"
    candidate["max_interview_items"] = 1
    candidate["sections"][-2:] = ["interview", "reasons"]
    preview = studio.preview(draft)
    row = next(row for row in preview["versions"]["当前"]["cases"] if row["id"] == "candidate-3-00")
    message = row["message"]

    assert "建议查看 3 人" in message
    assert "\n\n**面试提问：**\n" in message
    assert message.index("面试提问") < message.index("推荐依据")
    assert "描述一次异常标本处理" in message
    assert "如何找出质控结果偏差" not in message
    marked = {field: message.splitlines()[index] for index, field in row["editable_lines"]}
    assert marked["candidate_recommendation.section.interview"] == "**面试提问：**"
    assert local.read_bytes() == original
    _, saved_revision = studio.save(draft, revision)
    assert saved_revision != revision
    assert load_config(local) == draft

    draft["jd_confirmation"]["next_step"] = "我会处理后续事项"
    with pytest.raises(ValueError, match="回归"):
        studio.save(draft, saved_revision)
    with pytest.raises(EditConflict):
        studio.save(draft, revision)
