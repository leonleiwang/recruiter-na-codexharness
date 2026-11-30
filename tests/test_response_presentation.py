from rn.hiring_workflow_v5 import _render_candidates, _missing_prompt


def test_candidate_verification_uses_structured_rows_and_keeps_all_eligibility_details():
    rows = [{"item": f"风险{index}", "reason": "需要复核；尚未确认"} for index in range(1, 7)]
    reply = _render_candidates(
        {"position_title": "检验技术员"},
        [{"candidate_id": "private-id", "name": "示例候选人", "needs_verification": rows,
          "hard_check_summary": {"details": {"certification": {"status": "pending_exam"}}},
          "recommendation_reasons": ["依据甲", "依据乙", "依据丙"]}],
    )
    assert reply.count("需要复核；尚未确认") == 6
    assert "风险6" in reply and "检验资格证：已报名待考（未持证）" in reply
    assert reply.index("待核实") < reply.index("依据甲")
    assert "依据乙" in reply and "依据丙" not in reply


def test_short_batch_shows_only_usable_ordinals_and_does_not_expose_internal_id():
    reply = _render_candidates(
        {"position_title": "检验技术员"}, [{"candidate_id": "private-id"}],
        download_links={"private-id": "https://example.invalid/resume/a"},
    )
    assert "选第1个" in reply
    assert "第2个" not in reply and "第3个" not in reply and "private-id" not in reply
    assert "[下载个人简历](https://example.invalid/resume/a)" in reply


def test_markdown_uses_only_approved_download_link_and_escapes_candidate_display_text():
    reply = _render_candidates(
        {"position_title": "检验技术员"},
        [{"candidate_id": "c1", "name": "[伪链接](https://example.invalid/other)"}],
        download_links={"c1": "https://example.invalid/file)\n[外链](https://example.invalid/injected"},
    )
    assert "[伪链接](" not in reply
    assert "[下载个人简历](" not in reply
    assert "简历暂不可下载" in reply


def test_intake_uses_business_title_and_never_displays_matched_profile_identifier():
    reply = _missing_prompt({
        "profile_name": "企业内部画像编号", "position_title": "检验技术员",
        "request": {"profile_match": {"status": "MATCHED"}, "provided_fields": ["position_title"]},
    })
    assert "检验技术员" in reply and "企业内部画像编号" not in reply
    assert "用人部门/团队" in reply and "核心职责" not in reply


def test_oversized_verification_list_and_old_snapshot_are_rendered_in_text_as_well():
    from rn.presentation import render_candidate_batch

    result = render_candidate_batch("示例岗位", [{
        "candidate_id": "sample", "name": "示例*A", "needs_verification": ["核实资格；留存记录"],
    }], download_links={"sample": "https://example.invalid/resume/sample"})
    payload = result.as_payload()
    assert payload["presentation"] == {"kind": "candidate_recommendation", "version": "1.0.0"}
    assert "**1. 示例\\*A**" in payload["message"]
    assert "1. 示例*A" in payload["plain_text"]
    assert "核实资格；留存记录" in payload["plain_text"]
    assert "下载个人简历（https://example.invalid/resume/sample）" in payload["plain_text"]
    assert "**" not in payload["plain_text"] and "###" not in payload["plain_text"]


def test_presentation_config_cannot_remove_critical_verification_section(tmp_path):
    import pytest

    from rn.presentation.config import DEFAULT_PATH, load_config

    edited = tmp_path / "edited.yaml"
    edited.write_text(DEFAULT_PATH.read_text(encoding="utf-8").replace("    - verification\n", ""), encoding="utf-8")
    with pytest.raises(ValueError, match="every supported section"):
        load_config(edited)


def test_unknown_status_and_selection_confirmation_hide_internal_states():
    from rn.presentation import ProgressRow, render_progress, render_selection

    assert "LEGACY_INTERNAL" not in render_progress([ProgressRow("REQ-DEMO", "示例岗位", "LEGACY_INTERNAL", 1, 2)]).message
    chosen = render_selection("示例候选人", resume_unavailable=True).message
    assert "示例候选人" in chosen and "简历原件暂未准备完成" in chosen
    assert "SELECTED" not in chosen


def test_editable_download_label_cannot_change_the_approved_link_target(tmp_path):
    import pytest

    from rn.presentation.config import DEFAULT_PATH, load_config

    edited = tmp_path / "edited.yaml"
    edited.write_text(
        DEFAULT_PATH.read_text(encoding="utf-8").replace(
            "resume_download: 下载个人简历", "resume_download: 'X](https://a.invalid)'",
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="resume_download"):
        load_config(edited)
