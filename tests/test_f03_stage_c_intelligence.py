from __future__ import annotations

import json
import pytest
from datetime import date
from pathlib import Path

from f03 import recommend
from f03.llm_client import (CLAUDE_SYSTEM_PROMPT, MemberBundle, RankingRequest,
                            RankedCandidate, _claude_user_prompt)
from f03.recommend import recommend_assignees, understand_task
from shared.models import Priority, WorkItemDraft
from tests.test_f03_pr3_fixes import _GOOD, _inp, env  # noqa: F401


class CaptureRanker:
    model_version = "capture-stage-c"

    def __init__(self, candidates=None):
        self.requests = []
        self.candidates = candidates or [_GOOD]

    def rank(self, request, max_candidates=3, timeout_s=None):
        self.requests.append(request)
        return [RankedCandidate(**c) for c in self.candidates]


def test_task_understanding_separates_explicit_inferred_and_unknown():
    task = understand_task(WorkItemDraft(
        title="Xây dựng đăng nhập và phân quyền",
        description="Người dùng đăng nhập an toàn",
        required_skills=["Python"], priority=Priority.HIGH,
    ))
    assert task.explicit_required_skills == ["Python"]
    assert {"authentication", "authorization"} <= set(task.inferred_concepts)
    assert task.constraints["priority_explicit"] == "high"
    assert task.constraints["due_date_explicit"] is None
    assert task.complexity == "UNKNOWN" and any("Deadline" in x for x in task.unknowns)
    assert "JWT" in task.retrieval_query and "Python" in task.retrieval_query


def test_short_domain_trigger_matches_whole_token_not_build_substring():
    task = understand_task(WorkItemDraft(title="Build backend API"))
    assert "frontend" not in task.inferred_concepts


def test_task_understanding_drives_retrieval_before_ranking(env, monkeypatch):
    queries = []
    original = recommend.build_member_bundle

    def capture(store, project_id, member, query_text, *args, **kwargs):
        queries.append(query_text)
        return original(store, project_id, member, query_text, *args, **kwargs)

    monkeypatch.setattr(recommend, "build_member_bundle", capture)
    ranker = CaptureRanker()
    request = _inp().model_copy(update={"work_item_draft": WorkItemDraft(title="Tích hợp đăng nhập người dùng")})
    recommend_assignees(request, store=env["store"], llm_client=ranker, backend="fts")
    assert queries and all("authentication" in q and "JWT" in q for q in queries)
    assert ranker.requests[0].task_understanding.retrieval_query == queries[0]
    assert any("INFERENCE" in r and "không phải yêu cầu bắt buộc" in r
               for r in ranker.requests[0].requirements)
    assert any("Độ phức tạp: UNKNOWN" in r for r in ranker.requests[0].requirements)


def test_ranker_prompt_contains_comparison_grounding_and_same_call_self_check():
    for phrase in ("TƯƠNG ĐỐI", "trade-off", "FACT", "INFERENCE", "UNKNOWN", "CÙNG lần trả lời",
                   "có vẻ mâu thuẫn", "không thấy lịch sử liên quan KHÔNG", "CHUYỂN GIAO"):
        assert phrase in CLAUDE_SYSTEM_PROMPT


def test_scoped_ranker_cannot_return_another_eligible_member(env):
    ranker = CaptureRanker([_GOOD])  # MEM-01 is eligible in the project, outside this comparison.
    scope = frozenset({'MEM-02', 'MEM-03'})
    with pytest.raises(recommend.F03OutputRejectedError) as error:
        recommend_assignees(_inp(), store=env['store'], llm_client=ranker, backend='fts', member_ids=scope)
    assert {m.member_id for m in ranker.requests[0].members} == scope
    assert error.value.diagnostic['reason_code'] == 'member_not_in_ranking_input'


def test_candidate_evidence_quality_is_preserved_in_ranker_prompt():
    member = MemberBundle(
        member_id="MEM-1",
        display_name="",
        skill_profiles=[{
            "skill_id": "SK-1", "skill": "OAuth", "level": "INTERMEDIATE",
            "provenance": "self_reported", "evidence_excerpts": ["Google login integration"],
        }],
        retrieval_backend="structured_fallback",
        structured_fallback_used=True,
    )
    prompt = _claude_user_prompt(RankingRequest(draft_title="Login", members=[member]))
    payload = json.loads(prompt[prompt.index("{"):prompt.rindex("}") + 1])
    view = payload["untrusted_data"]["members"][0]
    assert view["skill_profiles"][0]["evidence_excerpts"] == ["Google login integration"]
    assert view["retrieval_backend"] == "structured_fallback"
    assert view["structured_fallback_used"] is True


def test_professional_role_is_context_not_skill_evidence():
    member = MemberBundle(
        member_id="MEM-1",
        display_name="",
        professional_role="Backend Engineer",
        professional_role_provenance="verified",
    )
    prompt = _claude_user_prompt(RankingRequest(draft_title="API", members=[member]))
    payload = json.loads(prompt[prompt.index("{"):prompt.rindex("}") + 1])
    view = payload["untrusted_data"]["members"][0]
    assert view["professional_role"] == "Backend Engineer"
    assert view["professional_role_provenance"] == "verified"
    assert "không coi chức danh" in CLAUDE_SYSTEM_PROMPT


def test_task_understanding_is_serialized_as_untrusted_data():
    task = understand_task(WorkItemDraft(title="Thanh toán đơn hàng", priority=Priority.URGENT))
    prompt = _claude_user_prompt(RankingRequest(draft_title="Thanh toán đơn hàng", task_understanding=task))
    payload = json.loads(prompt[prompt.index("{"):prompt.rindex("}") + 1])
    view = payload["untrusted_data"]["task_understanding"]
    assert view["constraints"]["priority_explicit"] == "urgent"
    assert "payment" in view["inferred_concepts"] and view["complexity"] == "UNKNOWN"


def test_deadline_change_changes_context_without_inventing_complexity():
    base = WorkItemDraft(title="Kiểm thử tích hợp")
    no_due = understand_task(base)
    due = understand_task(base.model_copy(update={"due_date": date(2026, 11, 26)}))
    assert no_due.constraints["due_date_explicit"] is None
    assert due.constraints["due_date_explicit"] == "2026-11-26"
    assert no_due.complexity == due.complexity == "UNKNOWN"


def test_insufficient_data_remains_allowed_without_fake_refs(env):
    candidate = {**_GOOD, "fit_level": "INSUFFICIENT_DATA", "skill_evidence_refs": [],
                 "evidence_work_item_ids": []}
    rec = recommend_assignees(_inp(), store=env["store"], llm_client=CaptureRanker([candidate]), backend="fts")
    assert rec.candidates == [] and any("NO_RANKING_INSUFFICIENT_EVIDENCE" in x for x in rec.limitations)


def test_v72_f03_golden_dataset_stays_the_single_eval_source():
    path = Path(__file__).resolve().parents[1] / "evals" / "f03_assignee.jsonl"
    cases = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(cases) >= 10
    assert all({"acceptable_top1", "acceptable_top3", "gold_evidence"} <= set(c)
               for c in cases)
