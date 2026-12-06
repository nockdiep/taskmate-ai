"""P0 2026-11-23 (duyệt A1 + B) — khôi phục hoàn thành F01/F02 trên project 16 Work Item, giữ dynamic agent loop.

RCA (trace live 01a207f5 / 01a20802): project tăng 7 → 16 Work Item; observation search_work_items bị lược ở 4000 ký tự
(~10 item) → guard "LLM thấy trọn" của F01 (F01_READ_INCOMPLETE) / F02 (F02_DUP_CHECK_INCOMPLETE) không thể đạt, get_work_item
không gỡ được → LIMIT_REACHED. Lời gọi y hệt vừa TIMEOUT (sau retry nội bộ) được LLM gọi lại → mất thêm 20 s.

A1: observation_summary_max_chars 4000 → 12000 (logic lược/visible_complete/guard giữ nguyên).
B : guard REPEATED_TIMEOUT — chặn CHỈ lời gọi y hệt (cùng tool + tham số) vừa TIMEOUT sau retry trong CÙNG run.
Mọi kịch bản: LLM (ScriptedLLM/PolicyLLM) tự chọn tool; guard chỉ phủ quyết. Không Anthropic, không Plane WRITE.
"""
from __future__ import annotations

import copy
import json

import pytest

from agent.graph import AgentDeps
from agent.routing import timed_out_after_retry, unresolved_reads
from agent.runner import AgentRunner
from agent.state import AgentLimits
from agent.tools import build_observation
from shared.models import ErrorCode, Intent, StopReason, WaitState
from tests.agent_doubles import D, FakeClock, FakePlaneRead, InMemoryTraceSink, PolicyLLM, ScriptedLLM, T, load_fixture
from tests.test_agent_day3 import (F02_GOOD, KNOWN_MEMBERS, MEETING, PROPOSE_F02, Q_DOC, Q_PAY, InMemoryReviewService,
                                   MockProposalValidator)
from tests.test_agent_f01 import GOAL, ITEMS, SEARCH_ALL, _f01

P = 'proj-web'
ROUTE_S, SEARCH_S = 4.0, 8.0          # thời gian giả lập gần live: mỗi lượt route ~4 s, search 16 item ~7–9 s
DESC = ('Mô tả chi tiết phạm vi công việc, tiêu chí chấp nhận, phụ thuộc giữa các module và ghi chú kiểm thử '
        'cho môi trường staging; cần phối hợp với nhóm backend và QA trước khi bàn giao cho khách hàng.')


def _project(n: int) -> dict:
    """Fixture agent + Work Item thật đủ dài (~366 ký tự/item trong observation, như dữ liệu live) tới tổng n item."""
    data = copy.deepcopy(load_fixture())
    items = data['work_items'][P]
    members = ['mem-nam-1', 'mem-linh', 'mem-minh', 'mem-ngan']
    for i in range(len(items), n):
        items.append({'work_item_id': f'wi-2{i:02d}', 'title': f'Hạng mục mở rộng số {i:02d} cho module thanh toán',
                      'description': DESC, 'assignee_ids': [members[i % 4]], 'state_id': 'st-todo', 'priority': 'medium',
                      'due_date': '2026-12-15'})
    return data


class Agent:
    def __init__(self, llm, n_items: int = 16, *, plane_errors: dict | None = None,
                 limits: AgentLimits | None = None):
        self.clock = llm.clock
        self.plane = FakePlaneRead(self.clock, _project(n_items))
        self.plane.latency_s['search_work_items'] = SEARCH_S
        for method, codes in (plane_errors or {}).items():
            self.plane.errors[method] = list(codes)
        self.sink = InMemoryTraceSink()
        self.llm = llm
        self.runner = AgentRunner(AgentDeps(plane=self.plane, llm=llm, clock=self.clock, recommender=None,
                                            limits=limits or AgentLimits(), review=InMemoryReviewService(),
                                            validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
                                  trace_sink=self.sink)

    def goal(self):
        return self.runner.start_turn(thread_id='th-goal', session_user_id='u-ngan', user_request=GOAL, project_id=P,
                                      session_member_id='mem-ngan')

    def meeting(self):
        return self.runner.start_meeting(thread_id='th-meet', session_user_id='u-ngan', project_id=P, source_ref='m-p0',
                                         meeting_text=MEETING, session_member_id='mem-ngan')

    def vetoes(self):
        return [e.payload['guard_reason'] for e in self.sink.of('agent.step') if not e.payload['accepted']]

    @staticmethod
    def tools(state):
        """Lời gọi LOGIC theo đúng thứ tự thực thi (trace che query → đọc args_key nội bộ của ToolCallRecord)."""
        return [(c.tool_contract, json.loads(c.args_key.split(':', 1)[1]).get('query')) for c in state.tool_calls]


def _llm(route, **kw):
    return ScriptedLLM(route, clock=FakeClock(), think_s=ROUTE_S, **kw)


def _search_result(n):
    clock = FakeClock()
    return FakePlaneRead(clock, _project(n)).search_work_items(project_id=P, query=None, page_cursor=None, timeout_s=10)


# ------------------------------------------------------------------ A1: 16 item vừa observation; project lớn vẫn bị lược


def test_a1_default_limit_is_12000_and_16_items_fit_while_old_limit_truncated():
    assert AgentLimits().observation_summary_max_chars == 12000
    res = _search_result(16)
    obs_new, visible_new = build_observation(res, max_chars=AgentLimits().observation_summary_max_chars)
    obs_old, visible_old = build_observation(res, max_chars=4000)
    assert visible_new and obs_new.complete is True and 'omitted_items' not in obs_new.summary
    assert not visible_old and '"omitted_items"' in obs_old.summary          # tái hiện RCA với giới hạn cũ


def test_a1_large_project_is_still_truncated_and_marked_not_visible_complete():
    obs, visible = build_observation(_search_result(60), max_chars=AgentLimits().observation_summary_max_chars)
    assert not visible and obs.complete is False and '"omitted_items"' in obs.summary


def test_f01_goal_on_16_items_completes_within_60s_with_one_search():
    a = Agent(_llm([SEARCH_ALL, _f01()]))
    s = a.goal()
    assert s.wait_state == WaitState.PENDING_REVIEW and len(s.draft_actions) == 2
    assert a.vetoes() == [] and a.tools(s) == [('search_work_items', None)]
    assert s.active_elapsed_ms < 60_000 and s.f01_result.read_complete


def test_f02_meeting_on_16_items_one_unfiltered_search_covers_every_extract():
    script = [D('RUN_F02_EXTRACTION', 'trích biên bản', intent=Intent.MEETING_TO_WORK),
              T('list_members', 'resolve người được nêu', project_id=P),
              T('search_work_items', 'kiểm tra trùng toàn project', project_id=P), PROPOSE_F02]
    a = Agent(_llm(script, f02=[F02_GOOD]))
    s = a.meeting()
    assert s.wait_state == WaitState.PENDING_REVIEW and len(s.draft_actions) == 2       # ACTION + DECISION đã chốt
    assert a.vetoes() == [] and s.active_elapsed_ms < 60_000


@pytest.mark.parametrize('flow', ['f01', 'f02'])
def test_16_item_agent_flow_reproduces_incomplete_guard_with_old_4000_limit(flow):
    """Integration proof for the RCA: the limit must reach AgentDeps, not only build_observation in isolation."""
    if flow == 'f01':
        llm = _llm([SEARCH_ALL, _f01(), _f01(), _f01()])
        agent = Agent(llm, limits=AgentLimits(observation_summary_max_chars=4000))
        state = agent.goal()
        expected_guard = 'F01_READ_INCOMPLETE'
    else:
        script = [D('RUN_F02_EXTRACTION', 'trích biên bản', intent=Intent.MEETING_TO_WORK),
                  T('list_members', 'resolve người được nêu', project_id=P),
                  T('search_work_items', 'kiểm tra trùng toàn project', project_id=P),
                  PROPOSE_F02, PROPOSE_F02, PROPOSE_F02]
        llm = _llm(script, f02=[F02_GOOD])
        agent = Agent(llm, limits=AgentLimits(observation_summary_max_chars=4000))
        state = agent.meeting()
        expected_guard = 'F02_DUP_CHECK_INCOMPLETE'
    assert agent.vetoes() == [expected_guard] * 3
    assert state.stop_reason == StopReason.LIMIT_REACHED and state.limit_kind == 'non_progress'
    assert state.draft_actions == []
    search = next(c for c in state.tool_calls if c.tool_contract == 'search_work_items')
    assert search.visible_complete is False
    observation = next(o for o in state.observations if o.call_id == search.call_id)
    assert observation.complete is False and '"omitted_items"' in observation.summary


def test_large_project_safety_kept_f01_create_still_vetoed_keep_only_allowed():
    keep_only = [ITEMS[0]]
    a = Agent(_llm([SEARCH_ALL, _f01(), _f01(keep_only)]), n_items=60)
    s = a.goal()
    assert a.vetoes() == ['F01_READ_INCOMPLETE']                     # vẫn không kết luận CREATE khi LLM không thấy trọn
    assert s.draft_actions == [] and s.f01_result.read_complete is False


# ------------------------------------------------------------------ B: REPEATED_TIMEOUT


def test_b_identical_read_after_timeout_and_internal_retry_is_vetoed_other_args_allowed():
    filtered = T('search_work_items', 'thử truy vấn hẹp hơn', project_id=P, query='đăng nhập')
    script = [SEARCH_ALL, SEARCH_ALL, filtered, _f01([ITEMS[0]])]
    a = Agent(_llm(script), plane_errors={'search_work_items': [ErrorCode.TIMEOUT, ErrorCode.TIMEOUT]})
    s = a.goal()
    assert a.vetoes() == ['REPEATED_TIMEOUT']                          # chỉ lời gọi y hệt bị chặn
    assert a.tools(s) == [('search_work_items', None), ('search_work_items', 'đăng nhập')]   # khác tham số: được gọi
    first = s.tool_calls[0]
    assert (first.status, first.attempt_count, first.run_id) == ('ERROR', 2, s.run_id)      # đã retry nội bộ
    assert any(r['reason'] == 'TIMEOUT' for r in unresolved_reads(s))                       # TIMEOUT ≠ đã đọc
    assert sum(1 for m, _ in a.plane.calls if m == 'search_work_items') == 3                 # 2 lần thử + 1 lời gọi lọc
    assert any('REPEATED_TIMEOUT' in f for ctx in a.llm.contexts for f in ctx.guard_feedback)  # LLM được báo lý do
    assert s.stop_reason == StopReason.ANSWER_READ_ONLY                                      # LLM tự chọn bước kế tiếp


def test_b_timeout_is_never_treated_as_success_and_guard_is_scoped():
    a = Agent(_llm([SEARCH_ALL, D('STOP_READ_FAILED', 'không đọc được danh sách')]),
              plane_errors={'search_work_items': [ErrorCode.TIMEOUT, ErrorCode.TIMEOUT]})
    s = a.goal()
    assert s.stop_reason == StopReason.READ_FAILED                     # TIMEOUT vẫn là lỗi đọc, không thành "đã đọc"
    key = s.tool_calls[0].args_key
    assert timed_out_after_retry(s, key)
    assert not timed_out_after_retry(s.model_copy(update={'run_id': 'run-khac'}), key)        # continuation: không chặn
    no_retry = s.tool_calls[0].model_copy(update={'attempt_count': 1})
    assert timed_out_after_retry(s.model_copy(update={'tool_calls': [no_retry]}), key)      # B chặn mọi TIMEOUT logic
    assert not timed_out_after_retry(s, key.replace('"query": null', '"query": "khác"'))      # khác tham số


def test_b_other_errors_are_not_blocked_by_repeated_timeout_guard():
    script = [SEARCH_ALL, SEARCH_ALL, _f01([ITEMS[0]])]
    a = Agent(_llm(script), plane_errors={'search_work_items': [ErrorCode.FORBIDDEN]})
    s = a.goal()
    assert 'REPEATED_TIMEOUT' not in a.vetoes()
    assert [q for t, q in a.tools(s) if t == 'search_work_items'] == [None, None]


# ------------------------------------------------------------------ dynamic agent loop: thứ tự do LLM chọn


@pytest.mark.parametrize('order', ['members_first', 'search_first', 'filtered_per_title'])
def test_f02_accepts_different_tool_orders_chosen_by_llm(order):
    titles = [item['title'] for item in F02_GOOD['items'][:2]]
    # Guard F02 gắn mỗi filtered search với title extraction hiện hành; thứ tự các tool vẫn hoàn toàn do LLM chọn.
    reads = {
        'members_first': [T('list_members', 'resolve', project_id=P), T('search_work_items', 'trùng', project_id=P)],
        'search_first': [T('search_work_items', 'trùng', project_id=P), T('list_members', 'resolve', project_id=P)],
        'filtered_per_title': [T('list_members', 'resolve', project_id=P),
                               *[T('search_work_items', 'trùng theo tiêu đề', project_id=P, query=t) for t in titles]],
    }[order]
    script = [D('RUN_F02_EXTRACTION', 'trích', intent=Intent.MEETING_TO_WORK), *reads, PROPOSE_F02]
    a = Agent(_llm(script, f02=[F02_GOOD]))
    s = a.meeting()
    expected = [(r.tool_name, r.tool_args().get('query')) for r in reads]
    assert a.tools(s) == expected and a.vetoes() == []                    # thực thi ĐÚNG thứ tự LLM chọn
    assert s.wait_state == WaitState.PENDING_REVIEW and len(s.draft_actions) == 2


def test_f01_adaptive_policy_reads_then_proposes_from_observations():
    def policy(ctx):             # LLM "phản ứng" theo số observation đang có, không theo kịch bản cố định
        if not ctx.observations:
            return T('list_members', 'xem thành viên trước', project_id=P)
        if len(ctx.observations) == 1:
            return SEARCH_ALL
        return _f01()
    a = Agent(PolicyLLM(policy, clock=FakeClock(), think_s=ROUTE_S))
    s = a.goal()
    assert [t for t, _ in a.tools(s)] == ['list_members', 'search_work_items']
    assert s.wait_state == WaitState.PENDING_REVIEW and a.vetoes() == [] and s.active_elapsed_ms < 60_000
