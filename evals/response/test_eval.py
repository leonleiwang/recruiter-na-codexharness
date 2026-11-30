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
