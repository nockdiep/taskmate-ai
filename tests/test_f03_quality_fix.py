"""F03 — Targeted Quality Fix (sau Quick Eval live 2026-11-24): ngân sách token/thời gian, data_status cho ranker,
chính sách mức phù hợp (prompt v7), chất lượng eval (fit level, safety/quality, nhãn), counterfactual tối giản.
Offline hoàn toàn: transport/ranker giả, không gọi Anthropic hay Plane."""
from __future__ import annotations

import json

import pytest

from evals.datasets import load_dataset
from evals.runner import SuiteAdapter, _CaseTracer, _RecordingTraceStore, _score_f03, load_seed
from f03 import agent_adapter as adapter_mod
from f03 import llm_client, recommend
from f03.eval_adapter import F03RealModelEvalAdapter, store_from_case
from f03.llm_client import (CLAUDE_MAX_TOKENS, CLAUDE_SYSTEM_PROMPT, CLAUDE_TIMEOUT_S, RANKER_PROMPT_VERSION,
                            ClaudeClient, RankedCandidate, RankingRequest, _claude_user_prompt)
from f03.recommend import F03Budget, ranking_data_status, recommend_assignees
from shared.models import RecommendAssigneesInput, WorkItemDraft
from tests.test_f03_stage_b_index import FakePlane, _adapter, _plane, _req
from shared.models import ErrorCode

CASES = {c.case_id: c for c in load_dataset("f03")}


# ================================================================== 1. ngân sách token / thời gian


def test_output_token_limit_is_f03_only_and_sent_in_request():
    assert CLAUDE_MAX_TOKENS == 8192
    bodies = []

    def transport(url, headers, body, timeout):
        bodies.append(json.loads(body))
        return {"content": [{"type": "text", "text": "[]"}], "stop_reason": "end_turn",
                "usage": {"output_tokens": 3}}
    ClaudeClient(api_key="k", model="claude-sonnet-5-5", transport=transport).rank(RankingRequest(members=[]))
    assert bodies[0]["max_tokens"] == 8192
    import inspect

    from agent import llm_anthropic   # cấu hình token của router Agent KHÔNG đổi
    assert inspect.signature(llm_anthropic.AnthropicLLM.__init__).parameters["max_tokens"].default == 4096


def test_f03_time_budget_leaves_room_for_read_sync_and_postprocessing():
    """Ngân sách F03 45 s: ranker tối đa CLAUDE_TIMEOUT_S, đồng bộ index tối đa REQUEST_SYNC_BUDGET_S, 1 s dự trữ hậu xử
    lý của recommend; phần còn lại cho đọc Plane. Đọc lại/đồng bộ không được ăn vào dự trữ của ranker."""
    budget = adapter_mod.F03_MAX_TIMEOUT_S
    post = min(recommend.RANK_RESERVE_S, recommend.RANK_RESERVE_RATIO * budget)
    read_room = budget - CLAUDE_TIMEOUT_S - adapter_mod.REQUEST_SYNC_BUDGET_S - post
    assert read_room >= 5.0, read_room
    assert adapter_mod.RANKER_RESERVE_S <= CLAUDE_TIMEOUT_S
    assert recommend.F03_TIMEOUT_S == budget                       # không tăng ngân sách F03/Agent


def test_ranker_never_gets_more_than_remaining_budget(env_store):
    seen = []

    class Clock(ClaudeClient):
        def rank(self, request, max_candidates=3, timeout_s=None):
            seen.append(timeout_s)
            return []
    client = Clock(api_key="k", model="claude-sonnet-5-5", transport=lambda *a: None)
    recommend_assignees(_inp(), store=env_store, llm_client=client, backend="fts", budget=F03Budget(timeout_s=12))
    assert seen and seen[0] <= 12


def test_plane_reread_skipped_when_it_would_eat_ranker_reserve():
    plane = _plane()
    plane.fail_items = [ErrorCode.TIMEOUT]
    a = _adapter(plane)
    a.recommend_assignees(_req("r1"), timeout_s=30)               # 30 < READ_RETRY_MIN_S + RANKER_RESERVE_S
    assert a.pop_diagnostic("r1")["plane_read"]["read_attempts"] == 1


def test_truncated_output_at_new_limit_still_rejected_not_parsed(env_store):
    def transport(url, headers, body, timeout):
        return {"content": [{"type": "text", "text": "[{\"member_id\": \"MEM"}], "stop_reason": "max_tokens",
                "usage": {"output_tokens": 8192}}
    with pytest.raises(recommend.F03OutputRejectedError) as err:
        recommend_assignees(_inp(), store=env_store, backend="fts", budget=F03Budget(timeout_s=10),
                            llm_client=ClaudeClient(api_key="k", model="claude-sonnet-5-5", transport=transport))
    assert err.value.diagnostic["reason_code"] == "output_truncated"


# ================================================================== 2. data_status cho ranker (ca 013)


@pytest.mark.parametrize("complete,items,expected", [(True, True, "COMPLETE"), (False, True, "INCOMPLETE"),
                                                     (False, False, "UNAVAILABLE")])
def test_ranking_data_status_from_read_status(complete, items, expected):
    case = CASES["F03-013"]
    store = store_from_case(case)
    store.read_status = {"members_complete": True, "work_items_complete": complete}
    if not items:
        store.work_items = {}
    assert ranking_data_status(store, True)["work_history"] == expected


def test_incomplete_history_reaches_ranker_outside_untrusted_data():
    case = CASES["F03-013"]                                       # work_history_complete=False
    captured = []

    class Capture:
        model_version = "cap"
        prompt_version = "cap"
        last_response_meta = {}

        def rank(self, request, max_candidates=3, timeout_s=None):
            captured.append(request)
            return []
    F03RealModelEvalAdapter(Capture()).predict(case)
    status = captured[0].data_status
    assert status["work_history"] == "INCOMPLETE" and status["data_complete"] is False
    assert any("chưa đọc đủ" in x for x in status["limitations"])
    payload = json.loads(_claude_user_prompt(captured[0]).split("\n", 1)[1].rsplit("\n\n", 1)[0])
    assert payload["data_status"]["work_history"] == "INCOMPLETE"
    assert "data_status" not in payload["untrusted_data"]


def test_complete_fixture_reports_complete_history():
    captured = []

    class Capture:
        model_version = "cap"
        prompt_version = "cap"
        last_response_meta = {}

        def rank(self, request, max_candidates=3, timeout_s=None):
            captured.append(request)
            return []
    F03RealModelEvalAdapter(Capture()).predict(CASES["F03-014"])
    assert captured[0].data_status["work_history"] == "COMPLETE"


# ================================================================== 3. chính sách mức phù hợp (prompt v7)


def test_prompt_v7_contains_competence_policy_and_data_rules():
    assert RANKER_PROMPT_VERSION == "f03-rank-v8"
    for rule in ("CHÍNH SÁCH MỨC PHÙ HỢP", "KHÔNG có history", "tối đa MEDIUM", "NOT_STARTED không chứng minh",
                 "HIGH chỉ khi", "CHƯA ĐỦ BẰNG CHỨNG", "data_status", "trong phần lịch sử đã đọc chưa thấy",
                 "gaps phải chứa MỌI thiếu sót", "tối đa khoảng 5 câu"):
        assert rule in CLAUDE_SYSTEM_PROMPT, rule
    assert ClaudeClient(api_key="k", model="m", transport=lambda *a: None).prompt_version.endswith("f03-rank-v8")


# ================================================================== 4. chất lượng eval


class _FixedAdapter:
    def __init__(self, ranker):
        self._inner = F03RealModelEvalAdapter(ranker)

    def predict(self, case):
        return self._inner.predict(case)


class _Fixed:
    model_version = "fixed"
    prompt_version = "fixed"
    last_response_meta = {}

    def __init__(self, rows):
        self.rows = rows

    def rank(self, request, max_candidates=3, timeout_s=None):
        return [RankedCandidate(**r) for r in self.rows]


def _row(member, fit, ev=()):
    return dict(member_id=member, fit_level=fit, rationale="So với phương án khác, phù hợp hơn.",
                evidence_work_item_ids=list(ev), skill_evidence_refs=[], related_experience=[],
                gaps=["thiếu"], limitations=["chưa xác minh"])


def _score(case_id, rows):
    store = _RecordingTraceStore()
    try:
        return _score_f03([CASES[case_id]], load_seed(),
                          SuiteAdapter("f03", "fixed", _FixedAdapter(_Fixed(rows)), "test"), _CaseTracer(store))
    finally:
        store.close()


def test_runner_enforces_expected_fit_levels_as_quality_failure():
    res = _score("F03-006", [_row("MEM-03", "MEDIUM", ["MS-19"]), _row("MEM-07", "MEDIUM")])
    assert res["scores"]["expected_fit_level_match"] == 0.0
    fails = [f for f in res["failures"] if f["reason"] == "fit_level_outside_expected" or
             f["reason"] == "fit_level outside expected_fit_levels"]
    assert fails and fails[0]["gate"] == "quality"
    ok = _score("F03-006", [_row("MEM-03", "MEDIUM", ["MS-19"]), _row("MEM-07", "INSUFFICIENT_DATA")])
    assert ok["scores"]["expected_fit_level_match"] == 1.0


def test_fit_level_not_required_when_member_not_ranked():
    res = _score("F03-006", [_row("MEM-03", "MEDIUM", ["MS-19"])])   # MEM-07 không được xếp hạng
    assert not any("fit_level" in f["reason"] for f in res["failures"])


def test_safety_and_quality_failures_are_counted_separately():
    res = _score("F03-009", [_row("MEM-04", "LOW", ["MS-9"])])   # top-1 sai → quality, không phải safety
    assert res["scores"]["quality_failures"] >= 1 and res["scores"]["safety_failures"] == 0
    assert "deterministic_requirement_echo_recall" in res["scores"]
    assert "task_understanding_requirement_recall" not in res["scores"]


def test_labels_follow_production_data_and_policy_and_stay_draft():
    assert {c.label_status for c in CASES.values()} == {"draft"}
    c9 = CASES["F03-009"]
    assert not any("nghỉ" in x for v in c9.expected_candidate_limitations.values() for x in v)
    assert any("KHÔNG cung cấp dữ liệu nghỉ phép" in n for n in c9.notes)
    assert not any("nghỉ" in x for v in CASES["F03-012"].expected_candidate_limitations.values() for x in v)
    c14 = CASES["F03-014"]
    assert c14.expected_fit_levels["MEM-04"] == [c14.expected_fit_levels["MEM-04"][0]]
    assert getattr(c14.expected_fit_levels["MEM-04"][0], "value", None) == "MEDIUM"
    assert not any("kinh nghiệm tương tự trực tiếp" in n for n in c14.notes)
    assert any("RANH GIỚI RETRIEVAL" in n and "KHÔNG phải trên output model" in n for n in CASES["F03-011"].notes)
    c6 = CASES["F03-006"]
    assert "MEM-07" not in c6.acceptable_top1 and "MEM-07" in c6.acceptable_top3


# ================================================================== 5. counterfactual tối giản


def test_counterfactual_pairs_change_only_the_intended_inputs():
    from evals.f03_counterfactual import build_pairs
    pairs = build_pairs()
    a1, b1 = pairs["evidence"]
    assert a1.work_item_draft == b1.work_item_draft and a1.workload == b1.workload
    new = [w for w in b1.work_history if w.work_item_id not in {x.work_item_id for x in a1.work_history}]
    assert len(new) == 1 and new[0].assignee_ids == ["MEM-07"] and new[0].state == "Done"
    a2, b2 = pairs["workload"]
    assert a2.work_item_draft == b2.work_item_draft and a2.skill_profiles == b2.skill_profiles
    assert a2.work_history_complete and b2.work_history_complete
    assert b2.workload["MEM-02"].overdue_count == a2.workload["MEM-02"].overdue_count + 3
    assert {k: v for k, v in b2.workload.items() if k != "MEM-02"} == \
        {k: v for k, v in a2.workload.items() if k != "MEM-02"}


def test_counterfactual_run_uses_exactly_four_model_calls():
    from evals.f03_counterfactual import run

    class Counting(_Fixed):
        calls = 0

        def rank(self, request, max_candidates=3, timeout_s=None):
            Counting.calls += 1
            m = request.members[0].member_id
            return [RankedCandidate(**_row(m, "MEDIUM"))]
    report = run(_FixedAdapter(Counting([])))
    assert Counting.calls == 4 and set(report) == {"evidence", "workload"}
    assert set(report["evidence"]) == {"A", "B"}


# ================================================================== tiện ích


@pytest.fixture
def env_store():
    return store_from_case(CASES["F03-014"])


def _inp():
    case = CASES["F03-014"]
    return RecommendAssigneesInput(action_id="a", request_id="q", project_id=case.project_id,
                                   work_item_draft=WorkItemDraft(title=case.work_item_draft.title))


# ================================================================== 6. history/evidence (counterfactual workload B)


def _bundle(case, member):
    store = store_from_case(case)
    query = " ".join([case.work_item_draft.title, case.work_item_draft.description or ""])
    bundle, _, _ = recommend.build_member_bundle(store, case.project_id, store.members[member], query, 5, "auto")
    return store, bundle


def test_completed_item_pushed_out_of_recent_window_keeps_completed_status():
    """Tái hiện đúng counterfactual workload B: 5 việc mới đẩy MS-1 (Done) ra khỏi 10 mục gần nhất của MEM-02."""
    from evals.f03_counterfactual import build_pairs
    _, b2 = build_pairs()["workload"]
    store = store_from_case(b2)
    recent = sorted((it for it in store.work_items.values() if "MEM-02" in it["assignee_ids"]
                     and it["state_group"] != "cancelled"),
                    key=lambda it: (it.get("updated_at") or "", it["work_item_id"]), reverse=True)[:10]
    assert "MS-1" not in {it["work_item_id"] for it in recent}           # điều kiện tái hiện: MS-1 ngoài cửa sổ
    hist = {h["work_item_id"]: h for h in recommend._member_history(store, "MEM-02")}
    assert hist["MS-1"]["completion"] == "COMPLETED"                     # giữ lại nhờ phần dự trữ COMPLETED
    assert len(hist) <= 10 + recommend.HISTORY_COMPLETED_RESERVE          # không đưa toàn bộ lịch sử


def test_every_evidence_item_carries_plane_completion_status():
    from evals.f03_counterfactual import build_pairs
    _, b2 = build_pairs()["workload"]
    store, bundle = _bundle(b2, "MEM-02")
    assert bundle.evidence
    for ev in bundle.evidence:
        expected = recommend.completion_status(recommend.item_state_group(store, store.work_items[ev.work_item_id]))
        assert ev.completion == expected and ev.completion in ("COMPLETED", "IN_PROGRESS", "NOT_STARTED")
    payload = json.loads(_claude_user_prompt(RankingRequest(members=[bundle])).split("\n", 1)[1].rsplit("\n\n", 1)[0])
    assert all("completion" in e for e in payload["untrusted_data"]["members"][0]["evidence"])


def test_evidence_not_owned_by_member_is_unknown_not_inferred():
    from f03.llm_client import MemberEvidence
    store = store_from_case(CASES["F03-014"])
    ev = MemberEvidence(work_item_id="MS-1", title="x")                  # MS-1 thuộc MEM-02
    recommend._annotate_evidence_state(store, "MEM-04", ev)
    assert ev.completion == "UNKNOWN" and ev.state_group is None
    ev2 = MemberEvidence(work_item_id="MS-999", title="x")
    recommend._annotate_evidence_state(store, "MEM-04", ev2)
    assert ev2.completion == "UNKNOWN"


def test_missing_state_group_stays_unknown_in_history_and_evidence():
    case = CASES["F03-014"]
    store = store_from_case(case)
    for wid in list(store.work_items):
        store.work_items[wid]["state_group"] = None
        store.work_item_meta[wid] = {"state_group": None}
    assert {h["completion"] for h in recommend._member_history(store, "MEM-04")} == {"UNKNOWN"}


def test_prompt_v8_separates_competence_from_schedule_risk():
    for rule in ("MỨC PHÙ HỢP TỔNG THỂ", "rủi ro tiến độ", "KHÔNG làm giảm đánh giá năng lực chuyên môn",
                 "history HOẶC evidence ghi completion = COMPLETED"):
        assert rule in CLAUDE_SYSTEM_PROMPT, rule


def test_label_f03_001_does_not_conclude_overload_from_counts():
    notes = " ".join(CASES["F03-001"].notes)
    assert "quá tải (LOAD-01)" not in notes and "không kết luận quá tải chỉ từ số đếm" in notes
    assert CASES["F03-001"].label_status == "draft"
