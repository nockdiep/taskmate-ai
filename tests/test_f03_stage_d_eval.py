from __future__ import annotations

import pytest

from evals.datasets import load_dataset
from evals.runner import QUICK_F03_CASE_IDS, _resolve_adapter
from f03.eval_adapter import F03RealModelEvalAdapter, store_from_case
from f03.llm_client import RankedCandidate


class FixtureAwareRanker:
    model_version = "offline-stage-d"
    prompt_version = "offline+f03-rank-v6"
    last_response_meta = {"input_tokens": 456, "output_tokens": 123}

    def __init__(self):
        self.requests = []

    def rank(self, request, max_candidates=3, timeout_s=None):
        self.requests.append(request)
        member = request.members[0]
        evidence = [item.work_item_id for item in member.evidence[:1]]
        return [RankedCandidate(member_id=member.member_id, fit_level="MEDIUM",
                                rationale="Phù hợp hơn phương án còn lại theo evidence fixture.",
                                evidence_work_item_ids=evidence, skill_evidence_refs=[],
                                related_experience=[], gaps=["Cần human review"], limitations=[])]


def test_eval_adapter_calls_production_pipeline_with_controlled_fixture():
    case = load_dataset("f03")[6]  # F03-007: controlled retrieval misses a candidate.
    ranker = FixtureAwareRanker()
    result = F03RealModelEvalAdapter(ranker).predict(case)
    assert ranker.requests and ranker.requests[0].task_understanding is not None
    assert set(result["evaluated_member_ids"]) == set(case.eligible_member_ids())
    assert result["_eval_meta"]["output_tokens"] == 123
    assert result["_eval_meta"]["input_tokens"] == 456
    assert result["_eval_meta"]["prompt_version"].endswith("f03-rank-v6")


def test_controlled_retrieval_filters_cross_project_fixture_hit():
    case = load_dataset("f03")[10]  # F03-011 contains OT-2 from another project.
    store = store_from_case(case)
    result = store.live_index.retrieve(case.project_id, "MEM-05", "map mobile",
                                       expected_hashes={}, top_k=5)
    assert [row["work_item_id"] for row in result["evidence"]] == ["MS-13"]


def test_real_model_mode_fails_closed_without_key(monkeypatch):
    monkeypatch.setenv('LLM_PROVIDER', 'anthropic')
    monkeypatch.setenv('LLM_MODEL', 'claude-sonnet-5-5')
    monkeypatch.setenv('GEMINI_API_KEY', '')
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="requires LLM_API_KEY"):
        _resolve_adapter("f03", f03_real_model=True)


def test_quick_profile_is_six_to_eight_high_value_cases():
    cases = load_dataset("f03")
    selected = [case for case in cases if case.case_id in QUICK_F03_CASE_IDS]
    assert 6 <= len(selected) <= 8
    assert {"F03-006", "F03-007", "F03-009", "F03-013"} <= {case.case_id for case in selected}


def test_stage_d_labels_remain_draft_and_include_human_rubric():
    for case in load_dataset("f03"):
        assert case.label_status == "draft"
        assert case.expected_facts and case.acceptable_outcomes and case.prohibited_claims
        assert case.expected_evidence == case.gold_evidence
        assert case.rationale_rubric.required_points
