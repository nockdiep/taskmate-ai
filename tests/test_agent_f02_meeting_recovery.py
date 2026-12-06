"""F02 Meeting-to-Work: extraction, identity resolution và F03 cho từng action chưa phân công.

RCA: prompt v10 "mặc định cân nhắc recommend_assignees (mọi nguồn, kể cả biên bản)" trong khi F02 CHƯA có đường F03 theo
từng mục (guard chặn mọi lời gọi khi có meeting_input) và bối cảnh vẫn báo f03_available=true → Agent thử F03 hai lần
(F03_ITEM_DRAFT_F01_ONLY → F03_NEEDS_F05, thông điệp dẫn sai sang F05) rồi thêm f03_skip_reason (trường F05) →
PROPOSAL_FIELDS → 3 lần liên tiếp → non_progress. Riêng F02 LLM hạ "việc cần làm nhưng chưa có người phụ trách" thành
chưa chốt.

Regression hiện tại mở đường F03 theo từng action F02 chưa phân công mà vẫn giữ dynamic router loop.
Biên bản trong test KHÁC kịch bản demo (nội dung, người, ngày). LLM là kịch bản: kiểm tra CƠ CHẾ, không chứng minh
chất lượng trích xuất Live.
"""
from __future__ import annotations

import json
from datetime import date

import pytest

from agent.f02 import F02_SYSTEM_PROMPT, F02ExtractionLLM, MeetingInput, sanitize_f02
from agent.graph import AgentDeps
from agent.routing import ROUTER_SYSTEM_PROMPT
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import AssignmentResolution, ErrorCode, Intent, StopReason, WaitState
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, InMemoryTraceSink, ScriptedLLM, T
from tests.test_agent_day3 import KNOWN_MEMBERS, InMemoryReviewService, MockProposalValidator, item

P = 'proj-web'
S_DECISION = 'Nhóm thống nhất chuyển kho lưu trữ ảnh sang dịch vụ mới.'
S_OWNED = 'Lê Thùy Linh phụ trách xây dựng module tải ảnh, hạn hoàn thành ngày 28/11/2026.'
S_UNOWNED = 'Phần kiểm thử hiệu năng tải ảnh cần hoàn thành trước ngày 05/12/2026 nhưng chưa có người phụ trách.'
S_DISCUSS = 'Nhóm cũng thảo luận về việc đổi font chữ nhưng chưa thống nhất thực hiện.'
MEETING = f'Biên bản họp ngày 20/11/2026:\n\n{S_DECISION} {S_OWNED}\n\n{S_UNOWNED}\n\n{S_DISCUSS}\n'

# F02 LLM theo nguyên tắc v2: quyết định-bối cảnh gộp vào ACTION liền kề; việc cần làm thiếu người vẫn đã chốt.
F02_V2 = {'items': [
    item('ACTION', 'Xây dựng module tải ảnh', f'{S_DECISION} {S_OWNED}', assignee_text='Lê Thùy Linh',
         due_date='2026-11-28'),
    item('ACTION', 'Kiểm thử hiệu năng tải ảnh', S_UNOWNED, due_date='2026-12-05'),
    item('PROPOSAL', 'Đổi font chữ', S_DISCUSS, finalized=False)]}

ROUTE_HEAD = [D('RUN_F02_EXTRACTION', 'trích biên bản', intent=Intent.MEETING_TO_WORK),
              T('list_members', 'resolve người được nêu', project_id=P),
              T('search_work_items', 'kiểm tra trùng toàn project', project_id=P)]
PROPOSE = D('BUILD_PROPOSAL', 'đề xuất lô từ biên bản', intent=Intent.MEETING_TO_WORK, proposal={})
RECOMMEND_UNOWNED = T('recommend_assignees', 'gợi ý cho mục chưa có người', project_id=P,
                      title='Kiểm thử hiệu năng tải ảnh', description=S_UNOWNED)


class RecordingRecommender(FakeRecommender):
    def __init__(self, clock, **kwargs):
        super().__init__(clock, **kwargs)
        self.issued: dict[str, str] = {}

    def recommend_assignees(self, request, *, timeout_s):
        result = super().recommend_assignees(request, timeout_s=timeout_s)
        if result.data is not None:
            self.issued[request.work_item_draft.title] = result.data.recommendation_id
        return result


class FailAfterFirstRecommender(RecordingRecommender):
    def recommend_assignees(self, request, *, timeout_s):
        if self.issued:
            self.error = ErrorCode.UPSTREAM_ERROR
        return super().recommend_assignees(request, timeout_s=timeout_s)


class Run:
    def __init__(self, route, f02=F02_V2, text=MEETING, *, rec_latency_s=0.0, think_s=0.0,
                 recommender_cls=RecordingRecommender):
        self.clock = FakeClock()
        self.rec = recommender_cls(self.clock, latency_s=rec_latency_s)
        self.llm = ScriptedLLM(route, f02=[f02], clock=self.clock, think_s=think_s)
        self.sink = InMemoryTraceSink()
        self.runner = AgentRunner(AgentDeps(plane=FakePlaneRead(self.clock), llm=self.llm, clock=self.clock,
                                            recommender=self.rec, limits=AgentLimits(), review=InMemoryReviewService(),
                                            validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
                                  trace_sink=self.sink)
        started = self.clock.monotonic()
        self.state = self.runner.start_meeting(thread_id='th-f02r', session_user_id='u-ngan', project_id=P,
                                               source_ref='meeting-test', meeting_text=text,
                                               session_member_id='mem-ngan')
        self.wall_elapsed_s = self.clock.monotonic() - started

    def vetoes(self):
        return [e.payload['guard_reason'] for e in self.sink.of('agent.step') if not e.payload['accepted']]


def _by_due(state):
    return {a.payload.due_date: a for a in state.draft_actions}


def _assert_business_outcome(s):
    assert s.wait_state == WaitState.PENDING_REVIEW and s.stop_reason != StopReason.LIMIT_REACHED
    acts = _by_due(s)
    assert set(acts) == {date(2026, 11, 28), date(2026, 12, 5)}                     # 2 việc, không có đổi font
    owned, unowned = acts[date(2026, 11, 28)], acts[date(2026, 12, 5)]
    assert owned.assignment_resolution == AssignmentResolution.EXPLICIT_RESOLVED
    assert owned.payload.assignee_ids == ['mem-linh']                              # giữ đúng người trong biên bản
    assert unowned.assignment_resolution == AssignmentResolution.RECOMMENDED and unowned.payload.assignee_ids is None
    assert unowned.recommendation_id is not None
    assert not any('font' in a.payload.title for a in s.draft_actions)
    assert all('chuyển kho lưu trữ ảnh' not in a.payload.title or a is owned for a in s.draft_actions)  # không chồng lấn
    assert s.executions == []                                                      # không ghi Plane


def test_mixed_owned_and_unowned_meeting_uses_f03_only_for_unowned_item():
    seen = []

    def recommend(ctx):
        seen.append(json.loads(ctx.to_prompt_json()))
        return RECOMMEND_UNOWNED
    r = Run([*ROUTE_HEAD, recommend, PROPOSE])
    assert r.vetoes() == [] and len(r.rec.calls) == 1
    assert seen[0]['f03_available'] is True and r.state.f03_available is True
    assert r.rec.calls[0].work_item_draft.title == 'Kiểm thử hiệu năng tải ảnh'
    assert r.rec.calls[0].work_item_draft.description == S_UNOWNED
    _assert_business_outcome(r.state)


@pytest.mark.parametrize('bad_shape', ['unknown_id', 'missing_id', 'copied_title', 'mixed_fields', 'bad_batch'])
def test_f02_router_recovers_from_invalid_selection_with_current_extract_id(bad_shape):
    rejected = 'fabricated-reference'

    def selection(ctx):
        unowned = next(i for i in ctx.f02_extraction['items'] if i['is_action_candidate'] and not i['assignee_text'])
        return {'project_id': P, 'extract_id': unowned['extract_id'], 'candidate_member_ids': None}

    def wrong(ctx):
        good = selection(ctx)
        if bad_shape == 'bad_batch':
            discussion = next(i for i in ctx.f02_extraction['items'] if not i['is_action_candidate'])
            return T('recommend_assignees', batch=[good, {**good, 'extract_id': discussion['extract_id']}])
        args = {
            'unknown_id': {**good, 'extract_id': rejected},
            'missing_id': {'project_id': P, 'candidate_member_ids': None},
            'copied_title': {'project_id': P, 'title': rejected, 'candidate_member_ids': None},
            'mixed_fields': {**good, 'description': rejected},
        }[bad_shape]
        return T('recommend_assignees', **args)

    def correct(ctx):
        args = selection(ctx)
        feedback = ctx.guard_feedback[-1]
        assert feedback.startswith('F03_F02_ITEM_UNKNOWN:')
        assert 'f02_extraction_UNTRUSTED_DATA.items' in feedback and args['extract_id'] in feedback
        assert 'bỏ title/description' in feedback and rejected not in feedback
        if bad_shape == 'bad_batch':
            assert 'mục 2 trong batch' in feedback
        return T('recommend_assignees', **args)

    r = Run([*ROUTE_HEAD, wrong, correct, PROPOSE])
    assert r.vetoes() == ['F03_F02_ITEM_UNKNOWN']
    [request] = r.rec.calls
    assert request.work_item_draft.title == 'Kiểm thử hiệu năng tải ảnh'
    assert request.work_item_draft.description == S_UNOWNED
    _assert_business_outcome(r.state)


def test_f03_does_not_replace_an_assignee_already_named_in_meeting():
    route = [*ROUTE_HEAD,
             T('recommend_assignees', 'không thay người đã giao', project_id=P,
               title='Xây dựng module tải ảnh', description=f'{S_DECISION} {S_OWNED}'),
             RECOMMEND_UNOWNED,
             PROPOSE]
    r = Run(route)
    codes = [v.split(':')[0] for v in r.vetoes()]
    assert codes == ['F03_F02_ASSIGNEE_EXISTS'] and len(r.rec.calls) == 1
    _assert_business_outcome(r.state)


def test_repeating_an_invalid_f02_extract_id_still_hits_non_progress_limit():
    wrong = T('recommend_assignees', project_id=P, extract_id='unknown', candidate_member_ids=None)
    r = Run([*ROUTE_HEAD, wrong, wrong, wrong, PROPOSE])
    assert r.vetoes() == ['F03_F02_ITEM_UNKNOWN'] * 3
    assert r.state.stop_reason == StopReason.LIMIT_REACHED and r.state.limit_kind == 'non_progress'
    assert not r.rec.calls and not r.state.draft_actions


def _unowned_fixture(count=3):
    rows = [f'Đã chốt thực hiện hạng mục số {i}, chưa phân công người phụ trách.' for i in range(1, count + 1)]
    value = {'items': [item('ACTION', f'Hạng mục số {i}', quote) for i, quote in enumerate(rows, 1)]}
    return '\n'.join(rows), rows, value


def test_multiple_unowned_f02_actions_keep_recommendations_mapped_to_their_extracts():
    text, quotes, extraction = _unowned_fixture()
    recommendations = [T('recommend_assignees', project_id=P, title=f'Hạng mục số {i}', description=quote)
                       for i, quote in enumerate(quotes, 1)]
    r = Run([D('RUN_F02_EXTRACTION', intent=Intent.MEETING_TO_WORK),
             T('search_work_items', project_id=P), *recommendations, PROPOSE], f02=extraction, text=text)

    extracts = {row.title: row.extract_id for row in r.state.f02_extraction.candidates()}
    actions = {action.payload.title: action for action in r.state.draft_actions}
    assert set(extracts) == set(actions) == set(r.rec.issued)
    for title, extract_id in extracts.items():
        action = actions[title]
        assert extract_id
        assert action.recommendation_id == r.rec.issued[title]
        assert action.assignment_resolution == AssignmentResolution.RECOMMENDED
        assert action.payload.assignee_ids is None


def test_slow_f03_calls_use_wall_time_but_not_active_agent_budget():
    text, quotes, extraction = _unowned_fixture()
    recommendations = [T('recommend_assignees', project_id=P, title=f'Hạng mục số {i}', description=quote)
                       for i, quote in enumerate(quotes, 1)]
    route = [D('RUN_F02_EXTRACTION', intent=Intent.MEETING_TO_WORK),
             T('search_work_items', project_id=P), *recommendations, PROPOSE]
    r = Run(route, f02=extraction, text=text, rec_latency_s=40.0, think_s=1.0)

    assert r.state.wait_state == WaitState.PENDING_REVIEW
    assert r.wall_elapsed_s > 120.0
    assert r.state.active_elapsed_ms < 120_000
    assert r.state.tool_budget.used_tool_calls == 1 + len(recommendations)
    assert r.state.reasoning_steps == len(route)
    assert r.state.stop_reason != StopReason.LIMIT_REACHED


def test_f03_failure_mid_batch_never_borrows_another_extract_recommendation():
    text, quotes, extraction = _unowned_fixture(count=2)
    recommendations = [T('recommend_assignees', project_id=P, title=f'Hạng mục số {i}', description=quote)
                       for i, quote in enumerate(quotes, 1)]
    r = Run([D('RUN_F02_EXTRACTION', intent=Intent.MEETING_TO_WORK),
             T('search_work_items', project_id=P), *recommendations, PROPOSE],
            f02=extraction, text=text, recommender_cls=FailAfterFirstRecommender)

    actions = {action.payload.title: action for action in r.state.draft_actions}
    assert actions['Hạng mục số 1'].recommendation_id == r.rec.issued['Hạng mục số 1']
    assert actions['Hạng mục số 1'].assignment_resolution == AssignmentResolution.RECOMMENDED
    assert actions['Hạng mục số 2'].recommendation_id is None
    assert actions['Hạng mục số 2'].assignment_resolution == AssignmentResolution.UNASSIGNED
    assert all(action.payload.assignee_ids is None for action in actions.values())
    assert any('chưa đủ evidence F03' in value for value in r.state.f02_result.limitations)
    assert r.state.wait_state == WaitState.PENDING_REVIEW and r.state.stop_reason != StopReason.LIMIT_REACHED


def test_f02_proposal_with_f05_only_field_is_still_rejected_with_actionable_message():
    bad = D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.MEETING_TO_WORK, proposal={'f03_skip_reason': 'F03_FAILED'})
    r = Run([*ROUTE_HEAD, RECOMMEND_UNOWNED, bad, PROPOSE])
    assert [v.split(':')[0] for v in r.vetoes()] == ['PROPOSAL_FIELDS']             # điều kiện chặn giữ nguyên
    assert 'không cần f03_skip_reason' in r.state.guard_feedback[-1]
    _assert_business_outcome(r.state)


def test_sanitize_keeps_unowned_required_work_and_a05_still_blocks_undecided_discussion():
    meeting = MeetingInput.build(source_ref='m', meeting_text=MEETING)
    wrong = dict(F02_V2, items=[*F02_V2['items'][:2], item('ACTION', 'Đổi font chữ', S_DISCUSS)])  # LLM khai sai
    ex = sanitize_f02(F02ExtractionLLM.model_validate(wrong), meeting, reference_date=date(2026, 11, 20),
                      new_id=iter(f'id-{i}' for i in range(10)).__next__)
    cands = ex.candidates()
    assert [c.due_date for c in cands] == [date(2026, 11, 28), date(2026, 12, 5)]
    assert cands[0].assignee_text == 'Lê Thùy Linh' and S_DECISION in cands[0].quote   # bằng chứng nguồn đầy đủ
    font = next(i for i in ex.items if 'font' in i.quote)
    assert font.is_finalized is False and 'is_finalized' in font.dropped_fields    # A05 không đổi


def test_decision_and_overlapping_action_never_become_two_work_items():
    meeting = MeetingInput.build(source_ref='m', meeting_text=MEETING)
    both = {'items': [*F02_V2['items'][:1], item('DECISION', 'Chuyển kho lưu trữ ảnh', S_DECISION)]}
    ex = sanitize_f02(F02ExtractionLLM.model_validate(both), meeting, reference_date=date(2026, 11, 20),
                      new_id=iter(f'id-{i}' for i in range(10)).__next__)
    assert len(ex.candidates()) == 1                                                # span chồng lấn → một đề xuất


def test_other_meeting_content_same_behaviour():
    """Biên bản khác (cấu trúc liệt kê, người/ngày/miền khác): việc có người, việc thiếu người, ý kiến chưa chốt."""
    q1 = '- Đã thống nhất: Phạm Quang Minh cập nhật tài liệu API trước 10/12/2026.'
    q2 = '- Cần bổ sung giám sát lỗi cho môi trường production, hạn 15/12/2026, chưa phân công.'
    q3 = '- Có thể cân nhắc chuyển CI sang công cụ khác.'
    text = f'Họp kỹ thuật 01/12/2026\n{q1}\n{q2}\n{q3}\n'
    f02 = {'items': [item('ACTION', 'Cập nhật tài liệu API', q1, assignee_text='Phạm Quang Minh', due_date='2026-12-10'),
                     item('ACTION', 'Bổ sung giám sát lỗi production', q2, due_date='2026-12-15'),
                     item('PROPOSAL', 'Chuyển CI', q3, finalized=False)]}
    recommend = T('recommend_assignees', project_id=P, title='Bổ sung giám sát lỗi production', description=q2)
    r = Run([*ROUTE_HEAD, recommend, PROPOSE], f02=f02, text=text)
    s = r.state
    assert r.vetoes() == [] and s.wait_state == WaitState.PENDING_REVIEW
    acts = _by_due(s)
    assert set(acts) == {date(2026, 12, 10), date(2026, 12, 15)}
    assert acts[date(2026, 12, 10)].payload.assignee_ids == ['mem-minh']
    first = acts[date(2026, 12, 10)]
    assert first.payload.title == 'Cập nhật tài liệu API'
    assert first.payload.description == q1
    assert first.evidence_refs[0].excerpt == q1
    assert acts[date(2026, 12, 15)].assignment_resolution == AssignmentResolution.RECOMMENDED
    assert s.executions == []


def test_f05_and_f01_context_still_offer_f03():
    from tests.test_agent_f01 import SEARCH_ALL
    from tests.test_agent_f01_f03 import run
    seen = []

    def answer(ctx):
        seen.append(json.loads(ctx.to_prompt_json()))
        return D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY, answer_text='x')
    run(lambda ref: [SEARCH_ALL, answer])
    assert seen[0]['f03_available'] is True


def test_prompts_state_general_principles_without_demo_content():
    from agent.tools import tool_catalog

    for needle in ('vẫn là đã chốt dù chưa', 'KHÔNG làm nó thành chưa thống nhất', 'KHÔNG trả thêm item DECISION riêng',
                   'nội dung thảo luận chưa có kết luận'):
        assert needle in F02_SYSTEM_PROMPT, needle
    assert 'chủ động gọi recommend_assignees' in ROUTER_SYSTEM_PROMPT
    assert '"extract_id":"<ID sao chép nguyên văn>"' in ROUTER_SYSTEM_PROMPT
    tool = next(t for t in tool_catalog() if t['name'] == 'recommend_assignees')
    assert 'extract_id từ F02 extraction' in tool['description']
    assert 'extract_id' not in tool['args_schema']['properties']
    for demo in ('VNPay', 'PayPal', 'Nguyễn Thu Hà', '30/11', '02/12', 'màu sắc'):
        assert demo not in F02_SYSTEM_PROMPT and demo not in ROUTER_SYSTEM_PROMPT, demo
