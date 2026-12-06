"""v11 — F01 business reasoning: tồn tại ≠ phạm vi ≠ trạng thái ≠ mức đáp ứng (Live run 01a20fdc).

RCA: 17 Work Item đọc trọn, 16 ở nhóm "completed" trên Plane, nhưng observation của Agent bỏ state_group (F03 thì
thấy) → completion luôn UNKNOWN; model tách mục tiêu theo danh từ trong câu và gán KEEP chỉ vì tiêu đề khớp.

Sửa: (1) state_group đã có trong WorkItemSummary đi vào observation/record → completion_status COMPLETED/
NOT_COMPLETED/CANCELLED, thiếu → UNKNOWN (không suy từ tên/ID state). (2) Prompt nguyên tắc chung: chia theo năng lực,
KEEP cần căn cứ phạm vi, COMPLETED ≠ mục tiêu đáp ứng, suy luận phải ghi rõ, rationale định hướng hành động.
Không có guard ép CREATE/KEEP. Các test chỉ kiểm tra CƠ CHẾ (LLM kịch bản), không chứng minh intelligence Live.
"""
from __future__ import annotations

import json

from agent.routing import ROUTER_SYSTEM_PROMPT, completion_status_of
from agent.tools import build_observation
from shared.models import Intent, WaitState
from tests.agent_doubles import D, FakeClock, FakePlaneRead, load_fixture
from tests.test_agent_f01 import GOAL, P, SEARCH_ALL, stated
from tests.test_agent_f01_f03 import Agent, by_title

GROUPS = {'wi-101': 'completed', 'wi-102': 'started'}          # các item khác: không có state_group (UNKNOWN)


class PlaneWithStateGroups(FakePlaneRead):
    """FakePlaneRead + state_group theo dữ liệu nguồn (như READ adapter map từ Plane)."""

    def _summary(self, project_id, w, cls=None, **extra):
        from shared.models import WorkItemSummary
        item = super()._summary(project_id, w, cls or WorkItemSummary, **extra)
        return item.model_copy(update={'state_group': GROUPS.get(item.work_item_id)})


class _Agent(Agent):
    def __init__(self, route):
        from agent.graph import AgentDeps
        from agent.runner import AgentRunner
        from agent.state import AgentLimits
        from tests.agent_doubles import InMemoryTraceSink, ScriptedLLM
        from tests.test_agent_day3 import KNOWN_MEMBERS, InMemoryReviewService, MockProposalValidator
        from tests.test_agent_f01_f03 import RecordingRecommender
        self.clock = FakeClock()
        self.rec = RecordingRecommender(self.clock)
        self.llm = ScriptedLLM(route)
        self.sink = InMemoryTraceSink()
        self.runner = AgentRunner(AgentDeps(plane=PlaneWithStateGroups(self.clock), llm=self.llm, clock=self.clock,
                                            recommender=self.rec, limits=AgentLimits(),
                                            review=InMemoryReviewService(),
                                            validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
                                  trace_sink=self.sink)


def _agent(route):
    return _Agent(route)


def _goal(a):
    return a.runner.start_turn(thread_id='th-br', session_user_id='u-ngan', user_request=GOAL, project_id=P,
                               session_member_id='mem-ngan')


def _prompt(ctx):
    return json.loads(ctx.to_prompt_json())


def test_completion_status_only_from_verified_state_groups():
    assert [completion_status_of(g) for g in ('completed', 'cancelled', 'backlog', 'unstarted', 'started')] == [
        'COMPLETED', 'CANCELLED', 'NOT_COMPLETED', 'NOT_COMPLETED', 'NOT_COMPLETED']
    for missing in (None, '', 'Done', 'st-done', 123):                          # không suy từ tên/ID
        assert completion_status_of(missing) == 'UNKNOWN'


def test_state_group_reaches_observation_and_due_view_unknown_when_missing():
    res = PlaneWithStateGroups(FakeClock()).search_work_items(project_id=P, query=None, page_cursor=None, timeout_s=5)
    obs, visible = build_observation(res, max_chars=12000)
    items = {i['work_item_id']: i for i in json.loads(obs.summary)['items']}
    assert visible and items['wi-101']['state_group'] == 'completed' and items['wi-102']['state_group'] == 'started'
    assert all(i['state_group'] is None for wid, i in items.items() if wid not in GROUPS)
    # Fixture không có state_group (nguồn không cung cấp) → vẫn None/UNKNOWN như trước.
    plain = FakePlaneRead(FakeClock()).search_work_items(project_id=P, query=None, page_cursor=None, timeout_s=5)
    assert all(i['state_group'] is None for i in json.loads(build_observation(plain, max_chars=12000)[0].summary)['items'])

    seen = []

    def answer(ctx):
        seen.append(_prompt(ctx))
        return D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY, answer_text='Đã xem.')
    _goal(_agent([SEARCH_ALL, answer]))
    due = {r['work_item_id']: r['completion_status'] for r in seen[0]['work_item_due_status_COMPUTED']}
    assert due['wi-101'] == 'COMPLETED' and due['wi-102'] == 'NOT_COMPLETED'
    assert {v for k, v in due.items() if k not in GROUPS} == {'UNKNOWN'}


def _f01(items):
    return D('BUILD_PROPOSAL', 'đối chiếu', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': items})


def test_similar_title_or_completed_item_with_insufficient_scope_can_be_partial_plus_create():
    items = [
        {'goal_part': 'API đăng nhập', 'coverage': 'PARTIAL', 'work_item_refs': ['wi-101'],
         'rationale': 'wi-101 (COMPLETED) thể hiện API JWT; chưa thấy làm mới token — suy luận; cần xác minh phạm vi.',
         **stated('hoàn thiện đăng nhập')},
        {'goal_part': 'Làm mới phiên đăng nhập', 'coverage': 'CREATE', 'title': 'Làm mới token và hết hạn phiên',
         'description': 'Giữ nguyên giao thức JWT hiện tại.',
         'rationale': 'Suy luận chuyên môn: cần cho đăng nhập hoàn chỉnh; không Work Item nào thể hiện.',
         'scope_quote': 'đăng nhập', 'scope_basis': 'INFERRED'},          # suy luận BÊN TRONG phạm vi đã nêu
        {'goal_part': 'Phạm vi tối ưu hiệu năng', 'coverage': 'CLARIFY',
         'rationale': 'Chưa rõ người dùng có cần trong mục tiêu này; hỏi rõ trước khi tạo việc.',
         **stated('phạm vi tối ưu hiệu năng')}]
    a = _agent([SEARCH_ALL, _f01(items)])
    s = _goal(a)
    assert a.vetoes() == [] and s.wait_state == WaitState.PENDING_REVIEW
    assert [i.coverage for i in s.f01_result.items] == ['PARTIAL', 'CREATE', 'CLARIFY']
    assert list(by_title(s)) == ['Làm mới token và hết hạn phiên']            # không tạo trùng wi-101
    assert s.draft_actions[0].payload.description == 'Giữ nguyên giao thức JWT hiện tại.'


def test_goal_truly_covered_keep_only_gives_action_oriented_answer_without_proposals():
    items = [{'goal_part': 'API đăng nhập', 'coverage': 'KEEP', 'work_item_refs': ['wi-101'],
              'rationale': 'wi-101 thể hiện đủ phạm vi API đăng nhập JWT và đã COMPLETED; bước tiếp theo: kiểm thử '
                           'hồi quy trước phát hành.', **stated('đăng nhập')}]
    a = _agent([SEARCH_ALL, _f01(items)])
    s = _goal(a)
    assert a.vetoes() == [] and s.draft_actions == [] and s.wait_state == WaitState.NONE
    assert 'bước tiếp theo' in s.answer_text and 'kiểm thử' in s.answer_text


def test_prompt_states_business_reasoning_principles_without_domain_specifics():
    for needle in ('NĂNG LỰC nghiệp vụ', 'Tiêu đề tương đồng không chứng minh phạm vi đủ',
                   'COMPLETED chỉ nói Work', 'ghi rõ là suy luận', 'Cân bằng',
                   'không biến sự thiếu chắc chắn thành KEEP hay CREATE', 'hành động tiếp theo',
                   'mặc định cân nhắc tìm người phù hợp'):                     # v10 giữ nguyên
        assert needle in ROUTER_SYSTEM_PROMPT, needle
    for domain in ('giỏ hàng', 'thanh toán', 'tồn kho', 'đơn hàng'):           # không hardcode nghiệp vụ demo
        assert domain not in ROUTER_SYSTEM_PROMPT, domain
