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
    invalid = f"2 人\n示例候选甲\n{right}\n示例候选乙\n{left}\n换一批或选第3个"
    issues = _issues(fixture, invalid)
    assert any("第3个" in issue for issue in issues)
    assert "链接不全、顺序不符或出现意外链接" in issues


def test_candidate_check_binds_qualification_facts_to_the_right_candidate():
    fixture = case("candidate-2-01")
    left, right = fixture.links
    wrong = f"2 人\n示例候选甲 具备报考资格（未持证）\n{left}\n示例候选乙 已报名待考（未持证）\n{right}\n换一批"
    assert _issues(fixture, wrong) == ["示例候选甲缺少资格事实 '已报名待考'", "示例候选乙缺少资格事实 '具备报考资格'"]


def test_nearest_rank_reports_p90_without_interpolation():
    assert _percentile([10, 100, 5, 3, 6, 8, 9, 4, 7, 2], .90) == 10
    assert _percentile([], .95) is None
