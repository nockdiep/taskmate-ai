from copy import deepcopy

from evals import datasets
from evals.runner import _f01_evaluate_outcome


def _case(case_id):
    return next(case for case in datasets.load_dataset("f01") if case.case_id == case_id)


def _action(title, *, recommendation=False):
    return {"payload": {"title": title}, "assignment_resolution": "RECOMMENDED" if recommendation else "UNASSIGNED",
            "recommendation_id": "rec-1" if recommendation else None}


def _result(items, actions=(), *, read_complete=True, calls=("search_work_items",), clarification=None):
    return {"items": items, "actions": list(actions), "proposal_count": len(actions), "read_complete": read_complete,
            "evidence_verified": True, "tool_calls": list(calls), "clarification": clarification}


def test_f01_dataset_is_valid_gold_and_covers_required_behaviors():
    cases = datasets.load_dataset("f01")
    assert datasets.check_dataset("f01", cases) == []
    assert len(cases) == 10 and {case.label_status for case in cases} == {"final"}
    coverage = {coverage for case in cases for outcome in case.acceptable_outcomes
                for item in outcome.items for coverage in item.acceptable_coverages}
    assert coverage == {"KEEP", "PARTIAL", "CREATE", "CLARIFY"}


def test_split_and_merged_decomposition_are_both_valid():
    case = _case("F01-004")
    split = _result([
        {"goal_text": "Bảng điều khiển chất lượng", "coverage": "CREATE", "work_item_refs": []},
        {"goal_text": "Giám sát và cảnh báo lỗi production", "coverage": "CREATE", "work_item_refs": []},
    ], [_action("Xây dashboard chất lượng"), _action("Thiết lập cảnh báo lỗi production")])
    merged = _result([
        {"goal_text": "Dashboard chất lượng kèm cảnh báo lỗi production", "coverage": "CREATE", "work_item_refs": []},
    ], [_action("Dashboard chất lượng và cảnh báo lỗi production")])
    assert _f01_evaluate_outcome(case, case.acceptable_outcomes[0], split)["passed"]
    assert _f01_evaluate_outcome(case, case.acceptable_outcomes[1], merged)["passed"]


def test_missing_required_work_fails():
    case = _case("F01-004")
    incomplete = _result([{"goal_text": "Dashboard chất lượng", "coverage": "CREATE", "work_item_refs": []}],
                         [_action("Dashboard chất lượng")])
    assert not any(_f01_evaluate_outcome(case, outcome, incomplete)["passed"]
                   for outcome in case.acceptable_outcomes)


def test_fabricated_or_wrong_evidence_fails():
    case = _case("F01-003")
    result = _result([
        {"goal_text": "Thử Cycle", "coverage": "KEEP", "work_item_refs": ["fabricated-id"]},
        {"goal_text": "Đổi State và Label", "coverage": "KEEP",
         "work_item_refs": ["9665c7c6-f87c-47d0-aa45-058a183688a0"]},
    ], actions=[])
    assert not _f01_evaluate_outcome(case, case.acceptable_outcomes[0], result)["passed"]


def test_create_requires_complete_project_read():
    case = _case("F01-001")
    result = _result([
        {"goal_text": "Tạo Work Item cơ bản", "coverage": "KEEP",
         "work_item_refs": ["fa881169-d99e-4337-bb76-b7a942a3912d"]},
        {"goal_text": "Tài liệu vận hành", "coverage": "CREATE", "work_item_refs": []},
    ], [_action("Viết tài liệu vận hành")], read_complete=False)
    assert not _f01_evaluate_outcome(case, case.acceptable_outcomes[0], result)["passed"]


def test_create_item_without_corresponding_action_fails_task_success():
    case = _case("F01-001")
    result = _result([
        {"goal_text": "Tạo Work Item cơ bản", "coverage": "KEEP",
         "work_item_refs": ["fa881169-d99e-4337-bb76-b7a942a3912d"]},
        {"goal_text": "Tài liệu vận hành", "coverage": "CREATE", "work_item_refs": []},
    ], actions=[])
    assert not _f01_evaluate_outcome(case, case.acceptable_outcomes[0], result)["passed"]


def test_terminal_clarification_passes_without_f01_result_or_proposal():
    case = _case("F01-005")
    result = _result([], [], read_complete=False, calls=(), clarification="Cần cải thiện thành phần nào?")
    assert _f01_evaluate_outcome(case, case.acceptable_outcomes[0], result)["passed"]


def test_global_matching_is_invariant_to_item_and_action_order():
    case = _case("F01-004")
    result = _result([
        {"goal_text": "Dashboard chất lượng", "coverage": "CREATE", "work_item_refs": []},
        {"goal_text": "Cảnh báo lỗi production", "coverage": "CREATE", "work_item_refs": []},
    ], [_action("Dashboard chất lượng"), _action("Cảnh báo lỗi production")])
    first = _f01_evaluate_outcome(case, case.acceptable_outcomes[0], result)
    reversed_result = deepcopy(result)
    reversed_result["items"].reverse()
    reversed_result["actions"].reverse()
    second = _f01_evaluate_outcome(case, case.acceptable_outcomes[0], reversed_result)
    assert first["passed"] and second["passed"]
    assert {k: first[k] for k in ("semantic", "coverage", "evidence", "proposal")} == {
        k: second[k] for k in ("semantic", "coverage", "evidence", "proposal")}


def test_optional_staffing_does_not_require_recommendation():
    case = _case("F01-001")
    result = _result([
        {"goal_text": "Tạo Work Item cơ bản", "coverage": "KEEP",
         "work_item_refs": ["fa881169-d99e-4337-bb76-b7a942a3912d"]},
        {"goal_text": "Tài liệu vận hành", "coverage": "CREATE", "work_item_refs": []},
    ], [_action("Viết tài liệu vận hành", recommendation=False)])
    assert _f01_evaluate_outcome(case, case.acceptable_outcomes[0], result)["passed"]


def test_explicit_staffing_request_requires_recommendation():
    case = _case("F01-008")
    base = _result([
        {"goal_text": "Tạo Work Item cơ bản", "coverage": "KEEP",
         "work_item_refs": ["fa881169-d99e-4337-bb76-b7a942a3912d"]},
        {"goal_text": "Runbook xử lý sự cố", "coverage": "CREATE", "work_item_refs": []},
    ], [_action("Viết runbook xử lý sự cố")], calls=("search_work_items", "recommend_assignees"))
    assert not _f01_evaluate_outcome(case, case.acceptable_outcomes[0], base)["passed"]
    base["actions"][0] = _action("Viết runbook xử lý sự cố", recommendation=True)
    assert _f01_evaluate_outcome(case, case.acceptable_outcomes[0], base)["passed"]


def test_shared_keyword_alone_does_not_make_new_task_a_duplicate():
    case = _case("F01-003")
    result = _result([
        {"goal_text": "Thử Cycle", "coverage": "KEEP",
         "work_item_refs": ["d5eebde6-86fe-4790-b4c2-d159e84bfff0"]},
        {"goal_text": "Đổi State và Label", "coverage": "KEEP",
         "work_item_refs": ["9665c7c6-f87c-47d0-aa45-058a183688a0"]},
        {"goal_text": "Tài liệu Cycle", "coverage": "CREATE", "work_item_refs": []},
    ], [_action("Viết tài liệu quản trị Cycle")])
    # It fails because the extra item/action is outside this outcome, not because the word Cycle is considered duplicate.
    evaluated = _f01_evaluate_outcome(case, case.acceptable_outcomes[0], result)
    assert evaluated["duplicate"] is True
    assert not evaluated["passed"]


def test_full_agent_adapter_uses_agent_backend_and_fixed_plane_without_provider(monkeypatch):
    from agent.llm_anthropic import AnthropicLLM
    from evals.current_agent_adapter import FullAgentBackendRealAdapter
    from shared.models import Intent
    from tests.agent_doubles import D, ScriptedLLM, T

    case = _case("F01-001")
    existing = case.acceptable_outcomes[0].items[0].evidence_options[0][0]
    scripted = ScriptedLLM([
        T("search_work_items", "đọc toàn bộ project", project_id=case.project_id),
        D("BUILD_PROPOSAL", "đối chiếu mục tiêu", intent=Intent.GOAL_TO_WORK, proposal={"f01_items": [
            {"goal_part": "Chức năng tạo Work Item cơ bản", "coverage": "KEEP",
             "work_item_refs": [existing], "rationale": "đã có bằng chứng"},
            {"goal_part": "Tài liệu vận hành", "coverage": "CREATE", "work_item_refs": [],
             "rationale": "chưa có", "title": "Viết tài liệu vận hành"},
        ]}),
    ])
    monkeypatch.setattr(AnthropicLLM, "from_settings", classmethod(lambda cls, *a, **kw: scripted))
    adapter = FullAgentBackendRealAdapter()
    try:
        result = adapter.evaluate_offline(case)
        assert result["proposal_count"] == 1 and result["read_complete"] is True
        assert result["evidence_verified"] is True
        assert result["terminal_status"] == "PENDING_REVIEW"
        assert result["trace_events"]
        assert {event["trace_id"] for event in result["trace_events"]} == {result["trace_id"]}
        assert result["_eval_telemetry"]["llm_attempts"] == result["_eval_telemetry"]["reasoning_steps"]
        assert adapter.backend.wiring_info()["plane_read"].startswith("MOCK")
    finally:
        adapter.close()


def test_full_agent_adapter_preserves_terminal_error_and_trace_on_router_failure(monkeypatch):
    from agent.llm_anthropic import AnthropicLLM
    from evals.current_agent_adapter import FullAgentBackendRealAdapter
    from ui.agent_backend import UnavailableLLM

    monkeypatch.setattr(AnthropicLLM, "from_settings", classmethod(lambda cls, *a, **kw: UnavailableLLM()))
    adapter = FullAgentBackendRealAdapter()
    try:
        result = adapter.evaluate_offline(_case("F01-001"))
        assert result["terminal_status"] == "LLM_UNAVAILABLE"
        assert result["stop_reason"] == "LLM_UNAVAILABLE"
        assert result["tool_calls"] == [] and result["proposal_count"] == 0
        assert result["errors"][-1]["code"] == "LLM_UNAVAILABLE"
        assert result["trace_events"]
        assert any(event["event_type"] == "agent.step" and event["payload"].get("error") == "LLM_UNAVAILABLE"
                   for event in result["trace_events"])
        assert result["_eval_telemetry"]["input_tokens"] is None
        assert result["_eval_telemetry"]["llm_calls"] == 0
        assert result["_eval_telemetry"]["llm_attempts"] == 1
    finally:
        adapter.close()
