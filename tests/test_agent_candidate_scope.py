"""Agent Core — phạm vi ứng viên (candidate_member_ids) ở boundary dispatcher và cách ly project.

Live bug: "Giữa Nguyễn Thu Hà và Lê Quang Khoa thì ai phù hợp hơn ...?" trả ba người. Các test này kiểm tra lớp
bảo vệ của Agent: recommender bỏ qua scope bị từ chối (không lọc ngầm), scope đúng đi qua, và scope không thể trỏ
sang thành viên của project khác.
"""
from __future__ import annotations

from agent.tools import DispatchRequest, ToolDispatcher, args_key
from shared.models import ErrorCode, RecommendAssigneesInput, WorkItemDraft
from tests.agent_doubles import FakeClock, FakePlaneRead, FakeRecommender, load_fixture


def _dispatcher(rec, clock):
    return ToolDispatcher(plane=FakePlaneRead(clock), recommender=rec, clock=clock, max_attempts=1,
                          read_timeout_s=5, f03_timeout_s=45, retry_backoff_s=0)


def _build(args):
    return RecommendAssigneesInput(action_id='a', project_id=args.project_id, request_id='q',
                                   work_item_draft=WorkItemDraft(title=args.title or 't'))


def _project_with_members(min_count=3):
    data = load_fixture()
    for pid, members in data['members'].items():
        eligible = [m['member_id'] for m in members if m['eligible']]
        if len(eligible) >= min_count:
            return pid, eligible
    raise AssertionError('fixture needs a project with >=3 eligible members')


def _dispatch(rec, clock, pid, scope):
    raw = {'project_id': pid, 'title': 'Tối ưu truy vấn SQL'}
    if scope is not None:
        raw['candidate_member_ids'] = scope
    return _dispatcher(rec, clock).dispatch(
        DispatchRequest(tool_name='recommend_assignees', raw_args=raw, session_user_id='u', call_id='c1',
                        remaining_agent_ms=30000, tool_calls_exhausted=False, cache_scope='run|u'),
        build_f03_input=_build)


class IgnoresScope(FakeRecommender):
    """Recommender lỗi: nhận scope nhưng vẫn xếp hạng toàn project."""

    def recommend_assignees_for_members(self, request, *, timeout_s, cache_scope, member_ids):
        return self.recommend_assignees(request, timeout_s=timeout_s)


class HonoursScope(FakeRecommender):
    def recommend_assignees_for_members(self, request, *, timeout_s, cache_scope, member_ids):
        result = self.recommend_assignees(request, timeout_s=timeout_s)
        rec = result.data
        kept = [c for c in rec.candidates if c.member_id in member_ids]
        kept = [c.model_copy(update={'rank': i + 1}) for i, c in enumerate(kept)]
        return result.model_copy(update={'data': rec.model_copy(update={'candidates': kept})})


def test_recommender_ignoring_requested_scope_is_rejected_not_filtered():
    clock = FakeClock()
    pid, eligible = _project_with_members()
    out = _dispatch(IgnoresScope(clock), clock, pid, eligible[:2])
    assert out.counted and out.result.status == 'ERROR' and out.result.data is None
    assert out.result.error_code == ErrorCode.VALIDATION_FAILED
    assert out.diagnostic['reason_code'] == 'candidate_outside_requested_scope'


def test_scoped_result_within_group_passes_and_unscoped_keeps_whole_project():
    clock = FakeClock()
    pid, eligible = _project_with_members()
    scoped = _dispatch(HonoursScope(clock), clock, pid, eligible[:2])
    assert scoped.result.status == 'SUCCESS'
    assert {c.member_id for c in scoped.result.data.candidates} == set(eligible[:2])
    # Coverage stays project-wide (F07 completeness check unchanged).
    assert set(scoped.result.data.evaluated_member_ids) == set(eligible)
    whole = _dispatch(HonoursScope(clock), clock, pid, None)
    assert whole.result.status == 'SUCCESS' and len(whole.result.data.candidates) == min(3, len(eligible))


def test_scope_without_scoped_recommender_is_not_silently_widened():
    clock = FakeClock()
    pid, eligible = _project_with_members()
    out = _dispatch(FakeRecommender(clock), clock, pid, eligible[:2])
    assert not out.counted and out.rejected_reason.startswith('F03_SCOPE_UNAVAILABLE')


def _two_projects():
    """Fixture data + a second project with its own, disjoint roster (different names and IDs)."""
    data = load_fixture()
    pb = next(p['project_id'] for p in data['projects'] if p['project_id'] != 'proj-web')
    data['members'][pb] = [
        {'member_id': 'mob-an', 'display_name': 'Trần Bảo An', 'status': 'active', 'role': 'member', 'eligible': True},
        {'member_id': 'mob-vy', 'display_name': 'Phạm Tường Vy', 'status': 'active', 'role': 'member', 'eligible': True},
        {'member_id': 'mob-tu', 'display_name': 'Đỗ Minh Tú', 'status': 'active', 'role': 'member', 'eligible': True}]
    ma = [m['member_id'] for m in data['members']['proj-web'] if m['eligible']]
    mb = [m['member_id'] for m in data['members'][pb]]
    assert not set(ma) & set(mb)
    return data, 'proj-web', ma, pb, mb


def _run_agent(route, project_id, data=None, request=None):
    from agent.graph import AgentDeps
    from agent.runner import AgentRunner
    from agent.state import AgentLimits
    from tests.agent_doubles import InMemoryTraceSink, ScriptedLLM
    from tests.test_agent_day3 import KNOWN_MEMBERS, InMemoryReviewService, MockProposalValidator
    clock = FakeClock()
    rec = HonoursScope(clock, data)
    runner = AgentRunner(AgentDeps(plane=FakePlaneRead(clock, data), llm=ScriptedLLM(route), clock=clock,
                                   recommender=rec,
                                   limits=AgentLimits(), review=InMemoryReviewService(),
                                   validator=MockProposalValidator(known_member_ids=KNOWN_MEMBERS)),
                         trace_sink=InMemoryTraceSink())
    state = runner.start_turn(thread_id='th-scope', session_user_id='u', project_id=project_id,
                              user_request=request or 'Giữa hai bạn này ai phù hợp hơn để tối ưu truy vấn SQL?')
    return state, rec


def test_scope_cannot_reference_members_of_another_project():
    from shared.models import Intent
    from tests.agent_doubles import D, T
    data, pa, ma, pb, mb = _two_projects()
    for project, own, foreign in ((pa, ma, mb), (pb, mb, ma)):
        route = [T('list_members', project_id=project),
                 T('recommend_assignees', project_id=project, title='Tối ưu SQL', candidate_member_ids=foreign[:2]),
                 T('recommend_assignees', project_id=project, title='Tối ưu SQL', candidate_member_ids=own[:2]),
                 D('ANSWER_READ_ONLY', intent=Intent.READ_ONLY, answer_text='Đã so sánh.')]
        state, rec = _run_agent(route, project, data)
        assert any('CANDIDATE_UNVERIFIED' in msg for msg in state.guard_feedback)
        assert len(rec.calls) == 1 and rec.calls[0].project_id == project   # foreign IDs never reached F03
        [result] = state.item_recommendations.values()
        assert result.project_id == project and {c.member_id for c in result.candidates} == set(own[:2])
        assert set(result.eligible_member_ids) == set(own)                    # no roster bleed between projects
        assert not state.draft_actions


def test_unscoped_project_wide_recommendation_in_each_project():
    from shared.models import Intent
    from tests.agent_doubles import D, T
    data, pa, ma, pb, mb = _two_projects()
    for project, own in ((pa, ma), (pb, mb)):
        route = [T('recommend_assignees', project_id=project, title='Tối ưu SQL'),
                 D('ANSWER_READ_ONLY', intent=Intent.READ_ONLY, answer_text='Đã xếp hạng.')]
        state, _ = _run_agent(route, project, data)
        [result] = state.item_recommendations.values()
        assert {c.member_id for c in result.candidates} <= set(own) and len(result.candidates) == 3
        assert state.answer_basis == 'F03_VERIFIED_RECOMMENDATION' and 'nhóm được so sánh' not in state.answer_text


# ------------------------------------------------------------------ kịch bản phạm vi (fixture proj-web)
# Roster: mem-nam-1 Nguyễn Văn Nam, mem-nam-2 Trần Hoài Nam, mem-linh Lê Thùy Linh, mem-minh Phạm Quang Minh,
# mem-ngan Đỗ Kim Ngân. Route là kịch bản LLM; test chỉ kiểm tra backend chấp nhận/từ chối đúng.
ALL = ['mem-linh', 'mem-minh', 'mem-nam-1', 'mem-nam-2', 'mem-ngan']


def _scenario(request, f03_args, *, read_members=True, data=None):
    from shared.models import Intent
    from tests.agent_doubles import D, T
    route = ([T('list_members', project_id='proj-web')] if read_members else []) + [
        T('recommend_assignees', project_id='proj-web', title='Tối ưu truy vấn SQL', **f03_args),
        D('ANSWER_READ_ONLY', intent=Intent.READ_ONLY, answer_text='Đã xem xét.')]
    state, rec = _run_agent(route, 'proj-web', data, request)
    scope_vetoes = [m for m in state.guard_feedback if m.startswith(('CANDIDATE_SCOPE', 'CANDIDATE_UNVERIFIED'))]
    [result] = state.item_recommendations.values()
    return state, scope_vetoes, {c.member_id for c in result.candidates}


def test_compare_exactly_two_named_members():
    _, vetoes, got = _scenario('Giữa Nguyễn Văn Nam và Lê Thùy Linh thì ai phù hợp hơn để tối ưu truy vấn SQL?',
                               {'candidate_member_ids': ['mem-nam-1', 'mem-linh']})
    assert not vetoes and got == {'mem-nam-1', 'mem-linh'}


def test_no_restriction_ranks_whole_project_without_veto():
    state, vetoes, got = _scenario('Ai phù hợp nhất để tối ưu truy vấn SQL?', {}, read_members=False)
    assert not vetoes and len(got) == 3 and got <= set(ALL)
    assert state.answer_basis == 'F03_VERIFIED_RECOMMENDATION'


def test_someone_other_than_named_members_uses_complement():
    excluded = {'mem-nam-1', 'mem-linh'}
    _, vetoes, got = _scenario('Ngoài Nguyễn Văn Nam và Lê Thùy Linh ra, ai khác có thể tối ưu truy vấn SQL?',
                               {'candidate_member_ids': sorted(set(ALL) - excluded)})
    assert not vetoes and got and not got & excluded


def test_one_named_member_as_context_is_not_vetoed():
    _, vetoes, got = _scenario('Nguyễn Văn Nam đang quá tải, còn ai làm được việc tối ưu truy vấn SQL?', {},
                               read_members=True)
    assert not vetoes and len(got) == 3


def test_many_names_but_whole_project_requested_with_explicit_null():
    _, vetoes, got = _scenario('Nguyễn Văn Nam và Lê Thùy Linh đều được nhắc trong cuộc họp, nhưng hãy xét toàn '
                               'project: ai phù hợp nhất để tối ưu truy vấn SQL?', {'candidate_member_ids': None})
    assert not vetoes and len(got) == 3 and got <= set(ALL)


def test_many_names_with_omitted_scope_gets_one_corrective_feedback_then_proceeds():
    """Thiếu khóa scope khi đã nhắc ≥2 tên: guard chỉ yêu cầu quyết định tường minh (một vòng), không chặn yêu cầu."""
    from shared.models import Intent
    from tests.agent_doubles import D, T
    task = dict(project_id='proj-web', title='Tối ưu truy vấn SQL')
    route = [T('list_members', project_id='proj-web'), T('recommend_assignees', **task),
             T('recommend_assignees', **task, candidate_member_ids=None),
             D('ANSWER_READ_ONLY', intent=Intent.READ_ONLY, answer_text='Đã xem xét.')]
    state, rec = _run_agent(route, 'proj-web', None,
                            'Nguyễn Văn Nam và Lê Thùy Linh đều bận; xét toàn project ai tối ưu truy vấn SQL tốt nhất?')
    assert [m for m in state.guard_feedback if 'CANDIDATE_SCOPE_UNSPECIFIED' in m]
    assert len(rec.calls) == 1 and len(next(iter(state.item_recommendations.values())).candidates) == 3


def test_short_names_do_not_trigger_name_heuristic_and_verified_ids_pass():
    # "Nam" khớp hai người: backend không đoán; nhóm chỉ được chấp nhận qua ID đã xác minh từ list_members.
    _, vetoes, got = _scenario('Giữa Nam và Linh ai hợp hơn để tối ưu truy vấn SQL?', {}, read_members=True)
    assert not vetoes and len(got) == 3
    _, vetoes, got = _scenario('Giữa Nam và Linh ai hợp hơn để tối ưu truy vấn SQL?',
                               {'candidate_member_ids': ['mem-nam-2', 'mem-linh']})
    assert not vetoes and got == {'mem-nam-2', 'mem-linh'}


def test_unverified_or_invented_scope_ids_are_rejected():
    from shared.models import Intent
    from tests.agent_doubles import D, T
    task = dict(project_id='proj-web', title='Tối ưu truy vấn SQL')
    route = [T('recommend_assignees', **task, candidate_member_ids=['mem-linh', 'mem-nam-1']),  # roster not read
             T('list_members', project_id='proj-web'),
             T('recommend_assignees', **task, candidate_member_ids=['mem-linh', 'mem-ghost']),
             D('ASK_CLARIFY', clarification_question='Bạn muốn so sánh với ai?')]
    state, rec = _run_agent(route, 'proj-web', None, 'Giữa Linh và Khoa ai hợp hơn để tối ưu SQL?')
    assert sum('CANDIDATE_UNVERIFIED' in m for m in state.guard_feedback) == 2 and not rec.calls


def test_one_ambiguous_full_name_is_not_counted_as_many_members():
    """Hai người trùng tên đầy đủ, người dùng nhắc MỘT tên làm bối cảnh: không phải 'nhiều thành viên'."""
    data = load_fixture()
    data['members']['proj-web'][1]['display_name'] = 'Nguyễn Văn Nam'   # mem-nam-2 trùng tên mem-nam-1
    _, vetoes, got = _scenario('Nguyễn Văn Nam đang nghỉ phép, ai khác tối ưu truy vấn SQL được?', {}, data=data)
    assert not vetoes and len(got) == 3


def test_scope_is_part_of_call_identity_order_insensitive():
    a = args_key('recommend_assignees', {'project_id': 'p', 'title': 't', 'candidate_member_ids': ['b', 'a']})
    b = args_key('recommend_assignees', {'project_id': 'p', 'title': 't', 'candidate_member_ids': ['a', 'b', 'a']})
    whole = args_key('recommend_assignees', {'project_id': 'p', 'title': 't'})
    assert a == b != whole
    assert whole == args_key('recommend_assignees', {'project_id': 'p', 'title': 't', 'candidate_member_ids': None})
