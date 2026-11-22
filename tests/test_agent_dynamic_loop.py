"""Audit SPEC v7.2 §0, §3, §3.1, §4.4 — Agent trung tâm điều phối ĐỘNG (offline, LLM kịch bản/policy, Plane giả).

Mỗi test trả lời một câu hỏi audit:
  Q1 graph đúng §3: mọi nút vòng lặp quay về reason_and_route; WRITE chỉ sau review.
  Q2 LLM được gọi lại sau MỖI observation, và thấy observation đó.
  Q3 thứ tự READ tool do LLM chọn (cùng yêu cầu, hai policy khác nhau → hai thứ tự khác nhau, cùng hợp lệ).
  Q4 F05/F02 chỉ chạy khi LLM chọn (không pipeline cố định theo loại input).
  Q5 F03 theo ngữ cảnh: assignee nêu rõ → không gọi; không có assignee → backend chỉ PHỦ QUYẾT, LLM tự gọi.
  Q6 ASK_CLARIFY / ANSWER_READ_ONLY / dừng khi thiếu bằng chứng — không có tool nào bị ép gọi.
  Q7 guard chỉ phủ quyết + trả lý do; quyết định kế tiếp vẫn của LLM.
"""
from __future__ import annotations

from agent.graph import AgentDeps, build_graph
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import AssignmentResolution, Intent, StopReason, WaitState
from tests.agent_doubles import (
    D,
    FakeClock,
    FakePlaneRead,
    FakeRecommender,
    InMemoryTraceSink,
    PolicyLLM,
    ScriptedLLM,
    T,
)
from tests.test_agent_day3 import KNOWN_MEMBERS, MEETING, InMemoryReviewService, MockProposalValidator

P = 'proj-web'
REQ = 'Tạo task "API quên mật khẩu" trong TaskMate Web'


def _f05(**kw):
    return {'title': 'API quên mật khẩu', 'project_text': 'TaskMate Web', **kw}


def _agent(llm, *, recommender=None, clock=None):
    clock = clock or FakeClock()
    plane = FakePlaneRead(clock)
    sink = InMemoryTraceSink()
    runner = AgentRunner(AgentDeps(plane=plane, llm=llm, clock=clock, recommender=recommender, limits=AgentLimits(),
                                   validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS),
                                   review=InMemoryReviewService()), trace_sink=sink)
    return runner, plane, sink


def _chat(runner, text=REQ):
    return runner.start_turn(thread_id='th', session_user_id='u-ngan', user_request=text, project_id=P,
                             session_member_id='mem-ngan')


def _tools(state):
    return [c.tool_contract for c in state.tool_calls]


def _steps(sink):
    return [(e.payload['decision_kind'], e.payload['accepted'], e.payload['guard_reason']) for e in sink.of('agent.step')]


# ------------------------------------------------------------------ Q1


def test_q1_graph_topology_matches_spec_section_3():
    clock = FakeClock()
    g = build_graph(AgentDeps(plane=FakePlaneRead(clock), llm=ScriptedLLM([]), clock=clock, recommender=None))
    edges = {(e.source, e.target) for e in g.get_graph().edges}
    assert ('__start__', 'load_minimal_context') in edges and ('load_minimal_context', 'reason_and_route') in edges
    for node in ('observe', 'run_f05', 'run_f02', 'start_continuation'):            # vòng lặp quay về LLM
        assert (node, 'reason_and_route') in edges, node
    assert ('execute_read_tool', 'observe') in edges and ('ask_clarify', 'wait_user') in edges
    # Không nút nào nối thẳng tool → tool, hay build_proposal → finish "thành công" bỏ qua review.
    targets = {t for s, t in edges if s == 'execute_read_tool'}
    assert targets <= {'observe', 'reason_and_route', 'finish'}
    assert {t for s, t in edges if s == 'build_proposal'} <= {'request_review', 'reason_and_route', 'finish'}
    assert ('request_review', 'wait_review') in edges and ('wait_review', 'apply_review') in edges
    # reason_and_route là nút DUY NHẤT dẫn tới tool/F05/F02/proposal.
    for node in ('execute_read_tool', 'run_f05', 'run_f02', 'build_proposal', 'answer_read_only', 'ask_clarify'):
        assert {s for s, t in edges if t == node} == {'reason_and_route'}, node


# ------------------------------------------------------------------ Q2


def test_q2_llm_is_called_again_after_every_observation_and_sees_it():
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', 'kiểm tra trùng', project_id=P, query='mật khẩu'),
              T('list_members', 'xem thành viên', project_id=P),
              D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})]
    llm = ScriptedLLM(script, [_f05()])
    runner, _, _ = _agent(llm)
    state = _chat(runner)
    assert state.wait_state == WaitState.PENDING_REVIEW
    assert len(llm.contexts) == 4                                              # 1 lời gọi router / bước
    seen = [[o['tool'] for o in ctx.observations] for ctx in llm.contexts]
    assert seen == [[], [], ['search_work_items'], ['search_work_items', 'list_members']]
    assert llm.contexts[1].f05_extraction is not None                          # kết quả F05 đưa lại cho LLM


# ------------------------------------------------------------------ Q3


def _policy(order):
    def policy(ctx):
        seen = [o['tool'] for o in ctx.observations]
        if ctx.f05_extraction is None:
            return D('RUN_F05_EXTRACTION', 'trích')
        for tool, args in order:
            if tool not in seen:
                return T(tool, 'đọc', project_id=P, **args)
        return D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.CHAT_TO_WORK,
                 proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'})
    return policy


def test_q3_read_tool_order_is_chosen_by_llm_not_backend():
    a_order = [('search_work_items', {'query': 'mật khẩu'}), ('list_members', {}), ('list_cycles', {})]
    b_order = [('list_cycles', {}), ('list_members', {}), ('search_work_items', {'query': 'mật khẩu'})]
    sa = _chat(_agent(PolicyLLM(_policy(a_order), [_f05()]))[0])
    sb = _chat(_agent(PolicyLLM(_policy(b_order), [_f05()]))[0])
    assert _tools(sa) == ['search_work_items', 'list_members', 'list_cycles']
    assert _tools(sb) == ['list_cycles', 'list_members', 'search_work_items']
    assert sa.wait_state == sb.wait_state == WaitState.PENDING_REVIEW
    minimal = _chat(_agent(PolicyLLM(_policy([('search_work_items', {'query': 'mật khẩu'})]), [_f05()]))[0])
    assert _tools(minimal) == ['search_work_items']                            # không ép đọc mọi tool


# ------------------------------------------------------------------ Q4


def test_q4_f05_runs_only_when_llm_chooses_it():
    llm = ScriptedLLM([D('ANSWER_READ_ONLY', 'chỉ hỏi', intent=Intent.READ_ONLY, answer_text='Chào bạn')], [_f05()])
    runner, plane, _ = _agent(llm)
    state = _chat(runner, 'Tạo task là gì vậy?')
    assert llm.f05_inputs == [] and state.f05_extraction is None               # câu có chữ "tạo task" ≠ pipeline F05
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY and plane.calls == []


def test_q4_meeting_input_does_not_auto_run_f02():
    llm = ScriptedLLM([D('ANSWER_READ_ONLY', 'tóm tắt', intent=Intent.READ_ONLY, answer_text='Đã nhận biên bản')])
    runner, plane, _ = _agent(llm)
    state = runner.start_meeting(thread_id='th-m', session_user_id='u-ngan', project_id=P, source_ref='m-1',
                                 meeting_text=MEETING, session_member_id='mem-ngan')
    assert llm.f02_inputs == [] and state.f02_extraction is None and state.draft_actions == []
    assert state.stop_reason == StopReason.ANSWER_READ_ONLY and plane.calls == []


# ------------------------------------------------------------------ Q5


def test_q5_f03_not_called_when_assignee_is_explicit_even_if_available():
    rec_clock = FakeClock()
    rec = FakeRecommender(rec_clock)
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('list_members', 'resolve Linh', project_id=P),
              T('search_work_items', 'trùng', project_id=P, query='mật khẩu'),
              D('BUILD_PROPOSAL', 'giữ Linh', intent=Intent.CHAT_TO_WORK,
                proposal={'assignee_member_id': 'mem-linh', 'assignment_resolution': 'EXPLICIT_RESOLVED'})]
    runner, _, _ = _agent(ScriptedLLM(script, [_f05(assignee_text='Linh')]), recommender=rec, clock=rec_clock)
    state = _chat(runner, REQ + ', giao cho Linh')         # tên phải có trong câu (F05 kiểm căn cứ nguyên văn)
    assert state.wait_state == WaitState.PENDING_REVIEW and rec.calls == []
    assert state.draft_actions[0].payload.assignee_ids == ['mem-linh']


def test_q5_missing_assignee_backend_vetoes_but_llm_decides_to_call_f03():
    clock = FakeClock()
    rec = FakeRecommender(clock)
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', 'trùng', project_id=P, query='mật khẩu'),
              D('BUILD_PROPOSAL', 'để trống', intent=Intent.CHAT_TO_WORK,                 # F03 có sẵn: bị phủ quyết
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'}),
              T('recommend_assignees', 'LLM tự chọn gọi F03', project_id=P),
              D('BUILD_PROPOSAL', 'có gợi ý', intent=Intent.CHAT_TO_WORK,
                proposal={'assignment_resolution': 'RECOMMENDED'})]
    llm = ScriptedLLM(script, [_f05()])
    runner, _, sink = _agent(llm, recommender=rec, clock=clock)
    state = _chat(runner)
    steps = _steps(sink)
    veto = next(s for s in steps if s[0] == 'BUILD_PROPOSAL' and not s[1])
    assert veto[2] == 'F03_SKIP_REASON_INVALID'                                 # backend chỉ phủ quyết
    assert len(rec.calls) == 1 and _tools(state)[-1] == 'recommend_assignees'   # gọi do LLM chọn ở bước sau
    assert state.draft_actions[0].assignment_resolution == AssignmentResolution.RECOMMENDED
    assert state.draft_actions[0].payload.assignee_ids is None                 # không tự gán top-1


# ------------------------------------------------------------------ Q6


def test_q6_clarify_and_read_only_without_forced_reads():
    llm = ScriptedLLM([D('ASK_CLARIFY', 'thiếu đối tượng', clarification_question='Bạn muốn tạo việc cho dự án nào?',
                         missing_fields=['project'])])
    runner, plane, _ = _agent(llm)
    state = runner.start_turn(thread_id='th-c', session_user_id='u-ngan', user_request='Tạo việc giúp tôi')
    assert state.wait_state == WaitState.WAIT_USER and plane.calls == []

    llm2 = ScriptedLLM([T('search_work_items', 'tra cứu', project_id=P),
                        D('ANSWER_READ_ONLY', 'trả lời', intent=Intent.READ_ONLY, answer_text='Có 4 Work Item.')])
    runner2, _, _ = _agent(llm2)
    s2 = _chat(runner2, 'Dự án đang có những việc gì?')
    assert s2.stop_reason == StopReason.ANSWER_READ_ONLY and s2.review_request_id is None
    assert _tools(s2) == ['search_work_items']


# ------------------------------------------------------------------ Q7


def test_q7_guard_veto_returns_control_to_llm_with_reason():
    script = [D('RUN_F05_EXTRACTION', 'trích'),
              D('BUILD_PROPOSAL', 'vội đề xuất', intent=Intent.CHAT_TO_WORK,      # chưa kiểm tra trùng → phủ quyết
                proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'}),
              D('ASK_CLARIFY', 'LLM đổi hướng', clarification_question='Bạn có muốn tôi kiểm tra việc trùng trước?')]
    llm = ScriptedLLM(script, [_f05()])
    runner, plane, sink = _agent(llm)
    state = _chat(runner)
    assert ('BUILD_PROPOSAL', False, 'PROPOSAL_NO_DUP_CHECK') in _steps(sink)
    assert any(f.startswith('PROPOSAL_NO_DUP_CHECK') for f in llm.contexts[2].guard_feedback)
    assert state.wait_state == WaitState.WAIT_USER                              # LLM chọn hỏi lại, backend không tự đọc
    assert plane.calls == [] and state.draft_actions == []
