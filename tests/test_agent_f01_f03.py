"""F01 → F03 do Agent TỰ quyết định (SPEC v7.2 §4.5: "F03 được gọi riêng cho từng action chưa có assignee").

Không có chuỗi F01 → F03 cố định: LLM (ScriptedLLM/PolicyLLM) tự chọn có gọi recommend_assignees cho hạng mục nào, theo
thứ tự nào; guard chỉ phủ quyết (recommendation_id phải là gợi ý F03 đã trả cho ĐÚNG hạng mục, đúng project). Có gợi ý
→ action RECOMMENDED (assignee trống, người dùng chọn ở F06); không gọi / F03 lỗi → UNASSIGNED. Không tự gán top-1.
"""
from __future__ import annotations

import pytest

from agent.graph import AgentDeps
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import AssignmentResolution, ErrorCode, Intent, SourceFeature, WaitState
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, InMemoryTraceSink, ScriptedLLM, T
from tests.test_agent_day3 import KNOWN_MEMBERS, InMemoryReviewService, MockProposalValidator
from tests.test_agent_f01 import GOAL, ITEMS, P, SEARCH_ALL

CREATE_A, CREATE_B = ITEMS[2], ITEMS[3]        # 'Triển khai giao diện đăng nhập', 'Thiết lập giám sát lỗi production'


class RecordingRecommender(FakeRecommender):
    """FakeRecommender ghi lại bản nháp nhận được và recommendation_id đã trả (để kịch bản LLM đọc lại)."""

    def __init__(self, clock, **kw):
        super().__init__(clock, **kw)
        self.issued: dict[str, str] = {}      # title → recommendation_id

    def recommend_assignees(self, request, *, timeout_s):
        res = super().recommend_assignees(request, timeout_s=timeout_s)
        if res.data is not None:
            self.issued[request.work_item_draft.title] = res.data.recommendation_id
        return res


class Agent:
    def __init__(self, route, *, rec_error=None, rec_factory=None):
        self.clock = FakeClock()
        self.rec = rec_factory(self.clock) if rec_factory else RecordingRecommender(self.clock, error=rec_error)
        self.llm = ScriptedLLM(route)
        self.sink = InMemoryTraceSink()
        self.runner = AgentRunner(AgentDeps(plane=FakePlaneRead(self.clock), llm=self.llm, clock=self.clock,
                                            recommender=self.rec, limits=AgentLimits(), review=InMemoryReviewService(),
                                            validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
                                  trace_sink=self.sink)

    def goal(self):
        return self.runner.start_turn(thread_id='th-f01-f03', session_user_id='u-ngan', user_request=GOAL, project_id=P,
                                      session_member_id='mem-ngan')

    def vetoes(self):
        return [e.payload['guard_reason'] for e in self.sink.of('agent.step') if not e.payload['accepted']]


def f03_for(item, summary='hạng mục chưa có người phụ trách, gọi F03'):
    return T('recommend_assignees', summary, project_id=P, title=item['title'], description=item.get('description'))


def build(agent_ref, with_rec=('A', 'B')):
    """Bước BUILD_PROPOSAL 'phản ứng': LLM dùng recommendation_id ĐÃ THẤY trong observation cho đúng hạng mục."""
    def step(_ctx):
        issued = agent_ref[0].rec.issued
        items = [dict(i) for i in ITEMS]
        for key, idx in (('A', 2), ('B', 3)):
            if key in with_rec and items[idx]['title'] in issued:
                items[idx]['recommendation_id'] = issued[items[idx]['title']]
        return D('BUILD_PROPOSAL', 'đối chiếu mục tiêu, kèm gợi ý F03 cho hạng mục mới', intent=Intent.GOAL_TO_WORK,
                 proposal={'f01_items': items})
    return step


def run(route_fn, **kw):
    ref = []
    a = Agent([], **kw)
    ref.append(a)
    a.llm._route = route_fn(ref)
    return a, a.goal()


def by_title(state):
    return {a.payload.title: a for a in state.draft_actions}


# ------------------------------------------------------------------ Agent tự gọi F03 cho từng hạng mục CREATE


def test_agent_calls_f03_per_create_item_and_proposals_are_recommended_without_auto_assign():
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), f03_for(CREATE_B), build(ref)])
    assert a.vetoes() == [] and s.wait_state == WaitState.PENDING_REVIEW
    assert [r.work_item_draft.title for r in a.rec.calls] == [CREATE_A['title'], CREATE_B['title']]
    assert a.rec.calls[0].work_item_draft.description == CREATE_A['description']      # đúng bản nháp hạng mục
    acts = by_title(s)
    for item in (CREATE_A, CREATE_B):
        act = acts[item['title']]
        assert act.source_feature == SourceFeature.F01
        assert act.assignment_resolution == AssignmentResolution.RECOMMENDED
        assert act.recommendation_id == a.rec.issued[item['title']]
        assert act.payload.assignee_ids is None                                       # không tự chọn top-1
        assert act.recommendation_id in s.item_recommendations
    assert len(a.sink.of('f03.recommendation')) == 2                                  # bằng chứng F03 trong trace
    assert s.recommendation is None                                                   # không ghi đè luồng F05


def test_agent_may_decide_not_to_call_f03_and_items_stay_unassigned():
    a, s = run(lambda ref: [SEARCH_ALL, build(ref, with_rec=())])
    assert a.rec.calls == [] and a.vetoes() == []
    assert {x.assignment_resolution for x in s.draft_actions} == {AssignmentResolution.UNASSIGNED}


def test_agent_chooses_order_and_subset_f03_before_search_for_one_item_only():
    a, s = run(lambda ref: [f03_for(CREATE_B), SEARCH_ALL, build(ref, with_rec=('B',))])
    assert a.vetoes() == [] and s.wait_state == WaitState.PENDING_REVIEW
    acts = by_title(s)
    assert acts[CREATE_B['title']].assignment_resolution == AssignmentResolution.RECOMMENDED
    assert acts[CREATE_A['title']].assignment_resolution == AssignmentResolution.UNASSIGNED


def test_f03_failure_for_item_leaves_it_unassigned_no_invented_assignee():
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), build(ref)], rec_error=ErrorCode.UPSTREAM_ERROR)
    # 1 lời gọi logic (dispatcher tự thử lại lỗi UPSTREAM_ERROR → 2 lần vật lý), không có gợi ý nào
    assert {r.work_item_draft.title for r in a.rec.calls} == {CREATE_A['title']} and a.rec.issued == {}
    assert [c.tool_contract for c in s.tool_calls].count('recommend_assignees') == 1
    assert s.wait_state == WaitState.PENDING_REVIEW
    assert all(x.assignment_resolution == AssignmentResolution.UNASSIGNED and x.payload.assignee_ids is None
               for x in s.draft_actions)


# ------------------------------------------------------------------ guard: không bịa / không mượn gợi ý


def test_recommendation_of_another_item_or_invented_id_is_vetoed_then_llm_corrects():
    def wrong(ref):
        def step(_ctx):
            issued = ref[0].rec.issued
            items = [dict(i) for i in ITEMS]
            items[2]['recommendation_id'] = issued[CREATE_A['title']]          # A giữ đúng gợi ý của mình
            items[3]['recommendation_id'] = issued[CREATE_A['title']]          # gợi ý của hạng mục A gán cho B
            return D('BUILD_PROPOSAL', 'x', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': items})
        return step

    def invented(_ctx):
        items = [dict(i) for i in ITEMS]
        items[2]['recommendation_id'] = 'REC-bia-dat'                           # A: ID bịa (B để trống, chưa gọi F03)
        return D('BUILD_PROPOSAL', 'x', intent=Intent.GOAL_TO_WORK, proposal={'f01_items': items})
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), wrong(ref), invented, build(ref)])
    assert a.vetoes() == ['F01_RECOMMENDATION_MISMATCH', 'F01_RECOMMENDATION_UNKNOWN']
    assert s.wait_state == WaitState.PENDING_REVIEW
    assert by_title(s)[CREATE_A['title']].assignment_resolution == AssignmentResolution.RECOMMENDED


def test_recommendation_id_on_non_create_item_is_rejected_by_schema():
    from agent.routing import F01GoalItem
    with pytest.raises(ValueError):
        F01GoalItem.model_validate({**ITEMS[0], 'recommendation_id': 'REC-1'})


def test_item_draft_f03_is_not_available_inside_f05_flow_and_cannot_bypass_f03_required():
    from tests.test_agent_day3 import f05
    req = 'Tạo task "API quên mật khẩu" trong TaskMate Web'
    route = [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
             T('recommend_assignees', 'thử bản nháp tự đặt', project_id=P, title='Việc khác hoàn toàn'),
             T('search_work_items', 'trùng', project_id=P, query='mật khẩu'),
             D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'}),
             T('recommend_assignees', 'gợi ý cho bản nháp F05', project_id=P),
             D('BUILD_PROPOSAL', 'đề xuất', intent=Intent.CHAT_TO_WORK, proposal={'assignment_resolution': 'RECOMMENDED'})]
    clock = FakeClock()
    rec = RecordingRecommender(clock)
    sink = InMemoryTraceSink()
    runner = AgentRunner(AgentDeps(plane=FakePlaneRead(clock), llm=ScriptedLLM(route, [f05()]), clock=clock,
                                   recommender=rec, limits=AgentLimits(), review=InMemoryReviewService(),
                                   validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)), trace_sink=sink)
    s = runner.start_turn(thread_id='th-f05', session_user_id='u-ngan', user_request=req, project_id=P,
                          session_member_id='mem-ngan')
    vetoes = [e.payload['guard_reason'] for e in sink.of('agent.step') if not e.payload['accepted']]
    assert vetoes == ['F03_ITEM_DRAFT_F01_ONLY', 'F03_REQUIRED']       # không mở đường vòng cho F05
    assert [r.work_item_draft.title for r in rec.calls] == ['API quên mật khẩu']
    [act] = s.draft_actions
    assert act.assignment_resolution == AssignmentResolution.RECOMMENDED and s.item_recommendations == {}


# ------------------------------------------------------------------ Live trace 01a20892: liên kết gợi ý + chống gọi lặp


def test_model_omits_recommendation_id_after_f03_is_vetoed_with_guidance_then_attaches_itself():
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), build(ref, with_rec=()), build(ref, with_rec=('A',))])
    assert a.vetoes() == ['F01_RECOMMENDATION_MISSING']                    # không âm thầm thành UNASSIGNED
    rec_id = a.rec.issued[CREATE_A['title']]
    assert any(rec_id in f for ctx in a.llm.contexts for f in ctx.guard_feedback)   # hướng dẫn có ID để model tự ghi
    acts = by_title(s)
    assert acts[CREATE_A['title']].assignment_resolution == AssignmentResolution.RECOMMENDED
    assert acts[CREATE_A['title']].recommendation_id == rec_id and acts[CREATE_A['title']].payload.assignee_ids is None
    assert acts[CREATE_B['title']].assignment_resolution == AssignmentResolution.UNASSIGNED   # B chưa gọi F03: không ép


def test_repeat_f03_for_same_item_with_reworded_description_is_vetoed():
    reworded = T('recommend_assignees', 'gọi lại', project_id=P, title=CREATE_A['title'], description='diễn đạt khác hẳn')
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), reworded, build(ref, with_rec=('A',))])
    assert a.vetoes() == ['F03_ITEM_ALREADY_RECOMMENDED'] and len(a.rec.calls) == 1
    assert any(a.rec.issued[CREATE_A['title']] in f for ctx in a.llm.contexts for f in ctx.guard_feedback)
    assert by_title(s)[CREATE_A['title']].assignment_resolution == AssignmentResolution.RECOMMENDED


class FlakyRecommender(RecordingRecommender):
    """F03 lỗi ở lời gọi LOGIC đầu tiên (cả 2 lần thử của dispatcher), sau đó trả gợi ý bình thường."""

    def __init__(self, clock, failures=2):
        super().__init__(clock)
        self.failures = failures

    def recommend_assignees(self, request, *, timeout_s):
        if self.failures:
            self.failures -= 1
            self.calls.append(request)
            from shared.contracts import ToolResult
            return ToolResult(tool_name='recommend_assignees', call_id='adapter', status='ERROR', read_complete=False,
                              error_code=ErrorCode.UPSTREAM_ERROR, observed_at=self.clock.now())
        return super().recommend_assignees(request, timeout_s=timeout_s)


def test_retry_allowed_after_f03_error_and_item_without_valid_recommendation_may_stay_unassigned():
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), f03_for(CREATE_A), build(ref, with_rec=('A',))],
               rec_factory=FlakyRecommender)
    assert a.vetoes() == []                                                  # lần trước lỗi → gọi lại được
    statuses = [c.status for c in s.tool_calls if c.tool_contract == 'recommend_assignees']
    assert statuses == ['ERROR', 'INCOMPLETE'] or statuses == ['ERROR', 'SUCCESS']
    assert by_title(s)[CREATE_A['title']].assignment_resolution == AssignmentResolution.RECOMMENDED


def test_f03_error_only_item_stays_unassigned_without_missing_veto():
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), build(ref, with_rec=())],
               rec_factory=lambda clock: FlakyRecommender(clock, failures=99))
    assert a.vetoes() == [] and s.item_recommendations == {}                 # không có gợi ý hợp lệ → không ép
    assert by_title(s)[CREATE_A['title']].assignment_resolution == AssignmentResolution.UNASSIGNED


def test_already_recommended_guard_is_scoped_to_current_run():
    from agent.routing import item_recommended_in_run, norm_name
    _, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), build(ref, with_rec=('A',))])
    key = norm_name(CREATE_A['title'])
    assert item_recommended_in_run(s, P, key)
    assert not item_recommended_in_run(s.model_copy(update={'run_id': 'run-continuation'}), P, key)
    assert not item_recommended_in_run(s, P, norm_name(CREATE_B['title']))           # hạng mục khác: không chặn


def test_wire_description_requires_title_in_f01_create_items_and_keeps_f05_f02_rule():
    from agent.llm_wire import RouterDecisionWire
    desc = RouterDecisionWire.model_fields['proposal_json'].description
    assert 'F05/F02: KHÔNG đưa title/description/priority/due_date ở cấp proposal' in desc
    assert 'coverage CREATE BẮT BUỘC có "title"' in desc and 'recommendation_id' in desc


# ------------------------------------------------------------------ UI: gợi ý của hạng mục F01 hiển thị để chọn


def test_ui_recommendation_view_shows_item_recommendation_for_f01_action():
    from ui.agent_backend import _recommendation_view
    a, s = run(lambda ref: [SEARCH_ALL, f03_for(CREATE_A), build(ref, with_rec=('A',))])
    acts = by_title(s)
    view = _recommendation_view(s, acts[CREATE_A['title']])
    assert view is not None and view.verified
    assert view.recommendation.recommendation_id == acts[CREATE_A['title']].recommendation_id
    assert _recommendation_view(s, acts[CREATE_B['title']]) is None                    # chưa gán → không có gợi ý
