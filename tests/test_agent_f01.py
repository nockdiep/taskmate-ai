"""F01 Goal-to-Work (SPEC v7.2 §4.1, §4.5, A06) — năng lực của Agent trung tâm (offline: LLM kịch bản, Plane giả).

Không có node/DecisionKind riêng: LLM tự đọc Work Item rồi chọn BUILD_PROPOSAL intent=GOAL_TO_WORK với
proposal.f01_items; guard chỉ phủ quyết; mục CREATE → lô ProposedAction → F07 → F06 (cơ chế sẵn có).
"""
from __future__ import annotations

import pytest
from pydantic import ValidationError

from agent.f01 import goal_ref
from agent.graph import AgentDeps
from agent.routing import F01GoalItem, RouterDecision
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import ActionStatus, AssignmentResolution, Intent, Operation, SourceFeature, StopReason, WaitState
from tests.agent_doubles import D, FakeClock, FakePlaneRead, InMemoryTraceSink, PolicyLLM, ScriptedLLM, T
from tests.test_agent_day3 import KNOWN_MEMBERS, MEETING, OWNER, InMemoryReviewService, MockProposalValidator, decide

P = 'proj-web'
GOAL = ('Mục tiêu sprint: hoàn thiện đăng nhập (API và giao diện), có tài liệu triển khai, '
        'bổ sung giám sát lỗi production và làm rõ phạm vi tối ưu hiệu năng.')
def stated(quote: str) -> dict:
    """v16: căn cứ phạm vi F01 — đoạn nguyên văn trong hội thoại nêu phạm vi của hạng mục."""
    return {'scope_quote': quote, 'scope_basis': 'STATED'}


ITEMS = [
    {'goal_part': 'API đăng nhập', 'coverage': 'KEEP', 'work_item_refs': ['wi-101'],
     'rationale': 'wi-101 đã xây dựng API đăng nhập JWT', **stated('đăng nhập')},
    {'goal_part': 'Giao diện đăng nhập', 'coverage': 'PARTIAL', 'work_item_refs': ['wi-102'],
     'rationale': 'wi-102 mới ở mức thiết kế, chưa có triển khai', **stated('đăng nhập')},
    {'goal_part': 'Triển khai giao diện đăng nhập', 'coverage': 'CREATE', 'work_item_refs': ['wi-102'],
     'rationale': 'phần còn thiếu của mục PARTIAL', 'title': 'Triển khai giao diện đăng nhập',
     'description': 'Hiện thực màn hình đăng nhập theo thiết kế wi-102', **stated('đăng nhập')},
    {'goal_part': 'Giám sát lỗi production', 'coverage': 'CREATE', 'work_item_refs': [],
     'rationale': 'chưa có Work Item nào về giám sát lỗi', 'title': 'Thiết lập giám sát lỗi production',
     **stated('giám sát lỗi production')},
    {'goal_part': 'Phạm vi tối ưu hiệu năng', 'coverage': 'CLARIFY', 'work_item_refs': ['wi-104'],
     'rationale': 'chưa rõ tối ưu phần nào ngoài truy vấn báo cáo (wi-104)', **stated('phạm vi tối ưu hiệu năng')},
]
SEARCH_ALL = T('search_work_items', 'đọc toàn bộ Work Item của project', project_id=P)


def _f01(items=ITEMS, **kw):
    return D('BUILD_PROPOSAL', 'đối chiếu mục tiêu', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': items, **kw})


def _agent(llm, *, page_size=100, review=None):
    clock = FakeClock()
    plane = FakePlaneRead(clock, page_size=page_size)
    sink = InMemoryTraceSink()
    review = review or InMemoryReviewService()
    runner = AgentRunner(AgentDeps(plane=plane, llm=llm, clock=clock, recommender=None, limits=AgentLimits(),
                                   validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS), review=review),
                         trace_sink=sink)
    return runner, plane, sink, review


def _goal(runner, text=GOAL):
    return runner.start_turn(thread_id='th-f01', session_user_id='u-ngan', user_request=text, project_id=P,
                             session_member_id='mem-ngan')


def _vetoes(sink):
    return [e.payload['guard_reason'] for e in sink.of('agent.step') if not e.payload['accepted']]


# ------------------------------------------------------------------ luồng chính


def test_f01_create_items_become_batch_through_f07_and_f06_others_stay_in_result():
    llm = ScriptedLLM([SEARCH_ALL, _f01()])
    runner, plane, sink, _ = _agent(llm)
    state = _goal(runner)
    assert state.wait_state == WaitState.PENDING_REVIEW and state.review_request_id
    assert [c.tool_contract for c in state.tool_calls] == ['search_work_items']   # LLM tự chọn đọc
    actions = state.draft_actions
    assert [a.payload.title for a in actions] == ['Triển khai giao diện đăng nhập', 'Thiết lập giám sát lỗi production']
    for a in actions:
        assert a.source_feature == SourceFeature.F01 and a.operation == Operation.CREATE_WORK_ITEM
        assert a.status == ActionStatus.PENDING_REVIEW and a.read_complete is True
        assert a.assignment_resolution == AssignmentResolution.UNASSIGNED
        p = a.payload
        assert (p.assignee_ids, p.priority, p.due_date, p.cycle_id, p.label_ids) == (None, None, None, None, None)
        assert a.evidence_refs[0].kind == 'GOAL_REFERENCE' and a.evidence_refs[0].source_id == goal_ref(GOAL)
    assert [e.source_id for e in actions[0].evidence_refs[1:]] == ['wi-102']    # Work Item liên quan, F07 kiểm ID
    batch = state.proposal_batch
    assert batch.source_feature == SourceFeature.F01 and batch.source_ref == goal_ref(GOAL)
    assert batch.action_ids == [a.action_id for a in actions]
    assert all(v.passed for v in state.validation_results) and len(sink.of('f07.validation')) == 2

    r = state.f01_result
    assert r.read_complete and r.batch_id == batch.batch_id and r.goal_text == GOAL
    assert [i.coverage for i in r.items] == ['KEEP', 'PARTIAL', 'CREATE', 'CREATE', 'CLARIFY']
    assert [i.proposed_action_id for i in r.items] == [None, None, actions[0].action_id, actions[1].action_id, None]
    assert r.items[0].work_item_refs == ['wi-101'] and r.items[4].work_item_refs == ['wi-104']
    assert all(m in ('list_projects', 'list_members', 'search_work_items') for m, _ in plane.calls)  # chỉ READ


def test_f01_batch_is_reviewed_per_action():
    llm = ScriptedLLM([SEARCH_ALL, _f01()])
    runner, _, _, _ = _agent(llm)
    state = _goal(runner)
    keep, drop = state.draft_actions
    res = runner.submit_review(thread_id=state.thread_id, reviewer=OWNER,
                               decision=decide(state, {keep.action_id: 'APPROVE', drop.action_id: 'REJECT'}))
    assert res.status == 'RESUMED'
    by_id = {a.action_id: a.status for a in res.state.draft_actions}
    assert by_id[drop.action_id] == ActionStatus.REJECTED
    assert by_id[keep.action_id] in (ActionStatus.APPROVED, ActionStatus.SUCCESS)    # executor không nối: APPROVED


def test_a06_goal_already_covered_keep_partial_answers_without_hitl():
    items = [ITEMS[0], {**ITEMS[1], 'coverage': 'KEEP', 'rationale': 'wi-102 đáp ứng phần giao diện'},
             {'goal_part': 'Tài liệu triển khai', 'coverage': 'KEEP', 'work_item_refs': ['wi-103'],
              'rationale': 'wi-103 là tài liệu triển khai', **stated('tài liệu triển khai')}]
    llm = ScriptedLLM([SEARCH_ALL, _f01(items)])
    runner, _, _, _ = _agent(llm)
    state = _goal(runner, 'Mục tiêu: hoàn thiện đăng nhập và có tài liệu triển khai')
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY and state.review_request_id is None
    assert state.draft_actions == [] and state.proposal_batch is None              # không tạo trùng
    assert [i.coverage for i in state.f01_result.items] == ['KEEP', 'KEEP', 'KEEP']
    assert 'Xây dựng API đăng nhập JWT (wi-101)' in state.answer_text
    assert 'Không có hạng mục được đề xuất tạo mới' in state.answer_text and state.intent == Intent.GOAL_TO_WORK
    assert state.answer_basis == 'LLM_VERIFIED_READ' and state.answer_limitations == []


# ------------------------------------------------------------------ guard (chỉ phủ quyết; LLM chọn lại)


def test_create_without_full_project_read_is_vetoed_then_llm_reads_all():
    seen_only = ITEMS[:4]                                     # chỉ tham chiếu wi-101/wi-102 (đã thấy qua tìm có lọc)
    llm = ScriptedLLM([T('search_work_items', 'tìm theo từ khóa', project_id=P, query='đăng nhập'), _f01(seen_only),
                       SEARCH_ALL, _f01()])
    runner, _, sink, _ = _agent(llm)
    state = _goal(runner)
    assert _vetoes(sink) == ['F01_READ_INCOMPLETE']
    assert any(f.startswith('F01_READ_INCOMPLETE') for f in llm.contexts[2].guard_feedback)
    assert state.wait_state == WaitState.PENDING_REVIEW and len(state.draft_actions) == 2


def test_create_with_incomplete_pages_is_vetoed_but_keep_only_is_allowed():
    keep_only = [ITEMS[0]]
    llm = ScriptedLLM([SEARCH_ALL, _f01(ITEMS[:4]), _f01(keep_only)])
    runner, _, sink, _ = _agent(llm, page_size=2)                                 # chỉ trang 1 (wi-101, wi-102)
    state = _goal(runner)
    assert _vetoes(sink) == ['F01_READ_INCOMPLETE']
    assert state.draft_actions == [] and state.f01_result.read_complete is False
    # Đọc chưa đủ: câu trả lời cuối do backend thay bằng câu an toàn (B2), không khẳng định thiếu/đủ.
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY and state.answer_basis == 'BACKEND_UNVERIFIED_READ'
    assert state.answer_text.startswith('Chưa thể trả lời chắc chắn') and 'PAGINATION_INCOMPLETE' in state.answer_text
    assert [i.coverage for i in state.f01_result.items] == ['KEEP']                # kết quả có cấu trúc vẫn được lưu


@pytest.mark.parametrize('items, kw, reason', [
    ([{**ITEMS[0], 'work_item_refs': ['wi-999']}], {}, 'F01_REF_UNOBSERVED'),
    ([{**ITEMS[3], 'title': 'Viết tài liệu triển khai'}], {}, 'F01_DUPLICATE_CREATE'),          # A06: trùng wi-103
    ([ITEMS[3], {**ITEMS[3], 'goal_part': 'lặp'}], {}, 'F01_DUPLICATE_ITEMS'),
    (ITEMS, {'assignee_member_id': 'mem-linh'}, 'PROPOSAL_FIELDS'),
    (ITEMS, {'cycle_id': 'cyc-12'}, 'PROPOSAL_FIELDS'),
    ([], {}, 'F01_NO_ITEMS'),
])
def test_f01_guard_vetoes(items, kw, reason):
    llm = ScriptedLLM([SEARCH_ALL, _f01(items, **kw),
                       D('ANSWER_READ_ONLY', 'dừng', intent=Intent.READ_ONLY, answer_text='Chưa thể đề xuất.')])
    runner, _, sink, _ = _agent(llm)
    state = _goal(runner)
    assert _vetoes(sink) == [reason] and state.draft_actions == []


def test_f01_items_not_accepted_in_f05_or_f02_proposals():
    f05 = D('BUILD_PROPOSAL', 'F05 lẫn F01', intent=Intent.CHAT_TO_WORK,
            proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE', 'f01_items': ITEMS})
    llm = ScriptedLLM([D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', 'trùng', project_id=P, query='mật khẩu'),
                       f05, D('ANSWER_READ_ONLY', 'dừng', answer_text='x')], [{'title': 'API quên mật khẩu'}])
    runner, _, sink, _ = _agent(llm)
    _goal(runner, 'Tạo task API quên mật khẩu')
    assert 'PROPOSAL_FIELDS' in _vetoes(sink)

    llm2 = ScriptedLLM([_f01(), D('ANSWER_READ_ONLY', 'dừng', intent=Intent.READ_ONLY, answer_text='x')])
    runner2, _, sink2, _ = _agent(llm2)
    runner2.start_meeting(thread_id='th-m', session_user_id='u-ngan', project_id=P, source_ref='m', meeting_text=MEETING,
                          session_member_id='mem-ngan')
    assert _vetoes(sink2) == ['INTENT_MISMATCH']


# ------------------------------------------------------------------ dynamic loop & schema


def test_f01_is_chosen_by_llm_not_by_keywords():
    llm = ScriptedLLM([D('ASK_CLARIFY', 'mục tiêu chung chung', clarification_question='Mục tiêu cụ thể là gì?')])
    runner, plane, _, _ = _agent(llm)
    state = _goal(runner, 'Mục tiêu sprint là làm tốt hơn')
    assert state.wait_state == WaitState.WAIT_USER and state.f01_result is None and plane.calls == []


def test_f01_dynamic_reading_order_chosen_by_llm():
    def policy(ctx):
        seen = [o['tool'] for o in ctx.observations]
        if 'list_cycles' not in seen:
            return T('list_cycles', 'xem cycle trước', project_id=P)
        if 'search_work_items' not in seen:
            return SEARCH_ALL
        return _f01()
    runner, _, _, _ = _agent(PolicyLLM(policy))
    state = _goal(runner)
    assert [c.tool_contract for c in state.tool_calls] == ['list_cycles', 'search_work_items']
    assert state.wait_state == WaitState.PENDING_REVIEW


def test_f01_item_schema_rules():
    with pytest.raises(ValidationError):
        F01GoalItem(goal_part='x', coverage='CREATE', rationale='thiếu title')
    with pytest.raises(ValidationError):
        F01GoalItem(goal_part='x', coverage='KEEP', rationale='thiếu ref')
    with pytest.raises(ValidationError):
        F01GoalItem(goal_part='x', coverage='CLARIFY', rationale='r', title='không được có title')
    with pytest.raises(ValidationError):
        RouterDecision(kind='BUILD_PROPOSAL', decision_summary='x', intent=Intent.GOAL_TO_WORK,
                       proposal={'f01_items': [{'goal_part': 'x', 'coverage': 'MAYBE', 'rationale': 'r'}]})


def test_f01_wire_proposal_json_decodes_and_schema_stays_flat():
    import json

    from agent.llm_anthropic import AnthropicLLM
    from agent.llm_wire import RouterDecisionWire
    from tests.test_agent_units import _ctx, _FakeClient, _Resp, _router_wire, _sent_schema_stats
    assert 'f01_items' in RouterDecisionWire.model_fields['proposal_json'].description
    assert _sent_schema_stats(RouterDecisionWire) == (0, 0)                    # f01 nằm trong chuỗi proposal_json
    raw = _router_wire(kind='BUILD_PROPOSAL', answer_text='', intent='GOAL_TO_WORK',
                       proposal_json=json.dumps({'f01_items': ITEMS}, ensure_ascii=False))
    call = AnthropicLLM(model='claude-sonnet-5-5',
                        client=_FakeClient([_Resp(RouterDecisionWire.model_validate(raw))])).route(_ctx())
    assert [i.coverage for i in call.value.proposal.f01_items] == ['KEEP', 'PARTIAL', 'CREATE', 'CREATE', 'CLARIFY']
