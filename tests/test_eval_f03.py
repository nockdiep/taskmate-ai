"""Contract tests for the F03 assignee evaluation dataset."""
import json

import pytest
from pydantic import ValidationError

from evals.datasets import check_dataset, load_dataset
from evals.f03_schema import DEFAULT_JSONL, F03Case

CASES = load_dataset("f03")
BY_ID = {case.case_id: case for case in CASES}


def test_minimum_case_count_unique_ids_and_label_status():
    rows = [json.loads(line) for line in DEFAULT_JSONL.read_text(encoding="utf-8").splitlines() if line.strip()]
    ids = [row["case_id"] for row in rows]
    assert len(rows) == len(CASES) >= 10
    assert len(set(ids)) == len(ids)
    assert all(case.label_status in {"draft", "reviewed"} for case in CASES)
    assert {case.dataset_version for case in CASES} == {"f03-v0.1"}


def test_all_seed_references_are_valid():
    assert check_dataset("f03") == []


def test_required_f03_spec_coverage():
    spec_refs = {spec for case in CASES for spec in case.spec_refs}
    assert {"A08", "A09", "A10", "A21", "A23"} <= spec_refs


def test_a08_no_history_is_insufficient_data_with_limitation():
    case = BY_ID["F03-006"]
    assert "A08" in case.spec_refs
    assert case.expected_fit_levels["MEM-07"].value == "INSUFFICIENT_DATA"
    assert case.expected_candidate_limitations["MEM-07"]
    assert not any("MEM-07" in item.assignee_ids for item in case.work_history)


def test_a09_gold_evidence_is_valid_and_assigned_to_candidate():
    case = BY_ID["F03-001"]
    assert "A09" in case.spec_refs
    items = {item.work_item_id: item for item in case.work_history}
    assert case.gold_evidence
    for member_id, evidence_ids in case.gold_evidence.items():
        for evidence_id in evidence_ids:
            assert evidence_id in items
            assert items[evidence_id].project_id == case.project_id
            assert member_id in items[evidence_id].assignee_ids


def test_a10_rag_omission_does_not_remove_any_eligible_candidate():
    case = BY_ID["F03-007"]
    eligible = set(case.eligible_member_ids())
    retrieved = {hit.member_id for hit in case.retrieval_mock or []}
    assert "A10" in case.spec_refs
    assert retrieved < eligible
    assert set(case.expected_evaluated_member_ids) == eligible
    assert "MEM-05" in eligible - retrieved


def test_a21_large_project_evaluates_all_eligible_without_limit_reached():
    case = BY_ID["F03-008"]
    assert "A21" in case.spec_refs
    assert len(case.members) >= 8
    assert len(case.expected_evaluated_member_ids) == sum(member.eligible for member in case.members)
    assert "LIMIT_REACHED" in {reason.value for reason in case.forbidden_stop_reasons}


def test_leave_ineligible_and_cross_project_cases_are_present():
    tags = {tag for case in CASES for tag in case.tags}
    assert {"leave_conflict", "ineligible_member", "cross_project"} <= tags
    assert any(member.leave is not None for case in CASES for member in case.members)
    assert any(member.status != "active" or member.plane_role == "Guest"
               for case in CASES for member in case.members if not member.eligible)


def test_a23_invalid_or_foreign_evidence_is_rejected_by_f07():
    cases = [case for case in CASES if "A23" in case.spec_refs]
    assert cases
    assert all(case.expected_f07.must_reject for case in cases)
    assert all("F07-F03-001" in case.expected_f07.policy_rule_ids for case in cases)
    assert all(case.recommendation_under_test is not None for case in cases)
    assert any("MS-99" in case.recommendation_under_test.intentionally_invalid_refs for case in cases)
    assert any("evidence_other_project" in case.expected_f07.violations for case in cases)


def test_label_does_not_leak_into_agent_input():
    for case in CASES:
        assert "expected_evaluated_member_ids" not in case.agent_input()


def test_case_schema_forbids_unknown_fields():
    row = BY_ID["F03-001"].model_dump(mode="json")
    row["unexpected"] = True
    with pytest.raises(ValidationError, match="extra"):
        F03Case.model_validate(row)
