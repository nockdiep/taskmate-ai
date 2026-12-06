"""B1 — Agent chat tự lập đề xuất THAY ĐỔI Work Item đã có (ASSIGN / UPDATE_WORK_ITEM) — OFFLINE.

Kịch bản Cycle có nguy cơ trễ: Agent đọc Work Item + thành viên rồi tự chọn đề xuất giao lại một việc và dời hạn/nâng
ưu tiên một việc khác (không tạo việc mới). Đề xuất đi CÙNG đường F07 → F06 → F08 (Plane MOCK, read-back). Các guard:
Work Item chưa đọc, người không có căn cứ (không F03 / không được người dùng nêu), hạn quá khứ, việc đã đóng, trộn với
trường tạo mới, trùng đích, không đổi gì, dữ liệu đổi giữa lúc đọc và lúc lập đề xuất. LLM là kịch bản — test kiểm CƠ
CHẾ, không chứng minh chất lượng suy luận của model thật.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from agent.graph import AgentDeps
from agent.routing import RouterDecision, check_change_dates, check_decision
from agent.runner import AgentRunner
from agent.state import AgentLimits
from shared.models import ActionStatus, AssignmentResolution, Intent, Operation
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, ScriptedLLM, T, load_fixture
from tests.test_workspace_multiproject import M1, OWNER_M, SBX
from tests.test_workspace_plane_roles import Env

ASK = 'Cycle hiện tại có nguy cơ trễ. Giao việc "Thử Cycle" cho Member 1 và xử lý việc đã quá hạn.'


def _ids(env):
    page = env.read.search_work_items(project_id=SBX, query=None, page_cursor=None, timeout_s=5).data
    by_title = {w.title: w for w in page.items}
    return by_title['Thử Cycle'], by_title['Thử gán người và hạn chót']


def _changes(cycle_item, overdue_item, new_due):
    return {'work_item_changes': [
        {'operation': 'ASSIGN', 'work_item_id': cycle_item.work_item_id, 'assignee_member_id': M1,
         'assignee_mention': 'Member 1', 'rationale': 'Người đang phụ trách không còn đủ điều kiện; người dùng chỉ định.'},
        {'operation': 'UPDATE_WORK_ITEM', 'work_item_id': overdue_item.work_item_id, 'due_date': new_due,
         'priority': 'urgent', 'rationale': 'Đã quá hạn 30/11 và còn mở; đề xuất hạn mới, nâng ưu tiên.'}]}


def _approve_all(b, token):
    [group] = [g for g in b.get_review_view(token).groups if g.review.status == 'PENDING']
    body = {'review_request_id': group.review.review_request_id, 'submission_id': f's-{uuid.uuid4().hex[:6]}',
            'decisions': [{'action_id': v.action.action_id, 'decision': 'APPROVE', 'revision': v.action.revision,
                           'reviewed_payload_hash': v.action.payload_hash} for v in group.actions]}
    assert b.submit_review_decisions(token, body).status == 'ACCEPTED'
    return [v.action for v in group.actions]


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([]))
    yield e
    e.backend.close()


def test_cycle_risk_chat_proposes_assign_and_update_on_existing_items_through_f07_f06_f08(env):
    b = env.backend
    cycle_item, overdue_item = _ids(env)
    new_due = (date.today() + timedelta(days=7)).isoformat()
    env.llm.extend([T('search_work_items', 'đọc việc của Cycle', project_id=SBX),
                    T('list_members', 'đối chiếu người được nêu', project_id=SBX),
                    D('BUILD_PROPOSAL', 'đề xuất xử lý rủi ro Cycle', intent=Intent.CHAT_TO_WORK, project_id=SBX,
                      proposal=_changes(cycle_item, overdue_item, new_due))])
    token = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(token, ASK)
    actions = _approve_all(b, token)
    ops = {a.operation: a for a in actions}
    assert set(ops) == {Operation.ASSIGN, Operation.UPDATE_WORK_ITEM}            # không tạo Work Item mới
    assign, update = ops[Operation.ASSIGN], ops[Operation.UPDATE_WORK_ITEM]
    assert assign.payload.assignee_ids == [M1] and assign.assignment_resolution == AssignmentResolution.EXPLICIT_RESOLVED
    assert update.payload.due_date.isoformat() == new_due and update.payload.priority.value == 'urgent'
    assert all(a.before_state_fingerprint and a.status == ActionStatus.PENDING_REVIEW for a in actions)   # F07 đạt
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    assert sorted(r.status for r in env.run_worker(approved_from=cutoff)) == [ActionStatus.SUCCESS] * 2
    after_c = env.read.get_work_item(project_id=SBX, work_item_id=cycle_item.work_item_id, timeout_s=5).data
    after_o = env.read.get_work_item(project_id=SBX, work_item_id=overdue_item.work_item_id, timeout_s=5).data
    assert after_c.assignee_ids == [M1]                                               # read-back
    assert after_o.due_date.isoformat() == new_due and after_o.priority.value == 'urgent'


def test_create_flow_still_works_alongside(env):
    """F05 CREATE không đổi: cùng phiên, đề xuất tạo mới vẫn qua guard/F07 như trước."""
    from tests.test_workspace_plane_roles import TITLE, _propose
    env.llm.extend(_propose(SBX), [{'title': TITLE, 'project_text': 'Sandbox'}])
    b = env.backend
    token = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(token, 'Tạo việc ' + TITLE)
    [group] = [g for g in b.get_review_view(token).groups if g.review.status == 'PENDING']
    assert [v.action.operation for v in group.actions] == [Operation.CREATE_WORK_ITEM]


def test_changed_plane_data_between_read_and_proposal_is_fed_back_not_proposed(env):
    b = env.backend
    cycle_item, overdue_item = _ids(env)
    new_due = (date.today() + timedelta(days=7)).isoformat()
    proposal = {'work_item_changes': [_changes(cycle_item, overdue_item, new_due)['work_item_changes'][0]]}

    def close_then_propose(ctx):
        with env.plane._lock:                                          # ngay trước khi lập đề xuất: đã có người nhận
            detail = env.plane._detail(SBX, cycle_item.work_item_id)
            detail['assignees'] = [M1]
            env.plane._touch(SBX, detail, datetime.now(timezone.utc).isoformat())
        return D('BUILD_PROPOSAL', 'giao lại', intent=Intent.CHAT_TO_WORK, project_id=SBX, proposal=proposal)
    seen = []
    env.llm.extend([T('search_work_items', 'đọc', project_id=SBX), T('list_members', 'đối chiếu', project_id=SBX),
                    close_then_propose,
                    lambda ctx: seen.append(ctx.guard_feedback) or D('ANSWER_READ_ONLY', 'xong', answer_text='Đã có '
                                                                      'người nhận việc; không cần giao lại.')])
    token = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(token, ASK)
    assert any('CHANGE_NO_OP' in ' '.join(f or []) for f in seen)
    assert not [g for g in b.get_review_view(token).groups if g.review.status == 'PENDING']


# --------------------------------------------------------------------------- guard (Plane giả, không F07)

P = 'proj-web'
CLOCK_AT = datetime(2026, 12, 4, 3, tzinfo=timezone.utc)


class EvidenceRecommender(FakeRecommender):
    """F03 giả có evidence Work Item cho ứng viên (gợi ý F03 thật luôn kèm evidence)."""

    def recommend_assignees(self, request, *, timeout_s):
        res = super().recommend_assignees(request, timeout_s=timeout_s)
        rec = res.data
        cands = [c.model_copy(update={'evidence_work_item_ids': ['wi-101']}) for c in rec.candidates]
        return res.model_copy(update={'data': rec.model_copy(update={'candidates': cands})})


def _run(script, *, rec=None, request='Cycle có nguy cơ trễ; xử lý giúp.'):
    clock = FakeClock(CLOCK_AT)
    llm = ScriptedLLM(script)
    runner = AgentRunner(AgentDeps(plane=FakePlaneRead(clock, load_fixture()), llm=llm, clock=clock,
                                   recommender=rec(clock) if rec else None, limits=AgentLimits(),
                                   work_item_fingerprint=lambda item: 'f' * 64))
    state = runner.start_turn(thread_id=f'th-{uuid.uuid4().hex[:6]}', session_user_id='u-ngan', user_request=request,
                              project_id=P, session_member_id='mem-ngan')
    return state, llm


def _decision(*changes, **extra):
    return RouterDecision.model_validate({'kind': 'BUILD_PROPOSAL', 'decision_summary': 'x', 'intent': 'CHAT_TO_WORK',
                                          'project_id': P, 'proposal': {'work_item_changes': list(changes), **extra}})


def _read_state():
    state, _ = _run([T('search_work_items', 'đọc', project_id=P),
                     D('ANSWER_READ_ONLY', 'dừng', intent=Intent.READ_ONLY, answer_text='ok')])
    items = sorted((r for r in state.observed_records.values() if r.kind == 'WORK_ITEM'), key=lambda r: r.source_id)
    return state, items


def test_guard_rejects_unobserved_target_unsupported_member_mixed_fields_and_past_due():
    st, items = _read_state()
    w, other = items[0], items[1]
    ok_update = {'operation': 'UPDATE_WORK_ITEM', 'work_item_id': w.source_id, 'priority': 'urgent', 'rationale': 'r'}
    assert check_decision(_decision(ok_update), st) is None
    assert check_decision(_decision({**ok_update, 'work_item_id': 'wi-khong-co'}), st).startswith(
        'CHANGE_TARGET_UNOBSERVED')
    assign = {'operation': 'ASSIGN', 'work_item_id': other.source_id, 'assignee_member_id': 'mem-ngan',
              'rationale': 'r'}
    assert check_decision(_decision(assign), st).startswith('STAFFING_WITHOUT_F03')   # không F03, không được nêu tên
    assert check_decision(_decision({**assign, 'assignee_mention': 'Ngân'}), st).startswith(
        'ASSIGNEE_MENTION_NOT_VERBATIM')
    assert check_decision(_decision(ok_update, {**ok_update, 'priority': 'low'}), st).startswith(
        'CHANGE_DUPLICATE_TARGET')
    assert check_decision(_decision(ok_update, assignment_resolution='UNASSIGNED'), st).startswith('PROPOSAL_FIELDS')
    assert check_decision(_decision({'operation': 'UPDATE_WORK_ITEM', 'work_item_id': w.source_id,
                                     'rationale': 'r'}), st).startswith('CHANGE_FIELDS')
    if w.attrs.get('priority'):
        same = {**ok_update, 'priority': w.attrs['priority']}
        assert check_decision(_decision(same), st).startswith('CHANGE_NO_OP')
    past = _decision({**ok_update, 'due_date': '2026-12-01'})
    assert check_change_dates(past, date(2026, 12, 4)).startswith('CHANGE_DUE_IN_PAST')
    assert check_change_dates(_decision({**ok_update, 'due_date': '2026-12-04'}), date(2026, 12, 4)) is None


def test_closed_work_item_is_not_a_valid_change_target():
    st, items = _read_state()
    closed = items[0].model_copy(update={'attrs': {**items[0].attrs, 'state_group': 'completed'}})
    st = st.model_copy(update={'observed_records': {**{k: v for k, v in st.observed_records.items()
                                                        if v.source_id != closed.source_id}, 'closed': closed}})
    reason = check_decision(_decision({'operation': 'UPDATE_WORK_ITEM', 'work_item_id': closed.source_id,
                                       'priority': 'urgent', 'rationale': 'r'}), st)
    assert reason.startswith('CHANGE_TARGET_CLOSED')


def test_assign_by_f03_needs_recommendation_for_this_items_title_and_builds_recommended_action():
    """Agent tự gọi F03 cho Work Item đã có (title đúng) rồi đề xuất ASSIGN ứng viên có evidence → RECOMMENDED."""
    _, items = _read_state()
    target = items[0]

    def propose(ctx):
        [row] = [r for r in ctx.recommendations_by_item if r.get('title_sent_to_f03') == target.name] or [None]
        rid = row['recommendation_id'] if row else 'none'
        current = set(target.attrs.get('assignee_ids') or [])
        cand = next((c['member_id'] for c in (row or {}).get('candidates') or [] if c['member_id'] not in current),
                    'none')
        return D('BUILD_PROPOSAL', 'giao việc', intent=Intent.CHAT_TO_WORK, project_id=P, proposal={
            'work_item_changes': [{'operation': 'ASSIGN', 'work_item_id': target.source_id, 'assignee_member_id': cand,
                                   'recommendation_id': rid, 'rationale': 'Ứng viên F03 có bằng chứng.'}]})
    state, llm = _run([T('search_work_items', 'đọc', project_id=P),
                       T('recommend_assignees', 'tìm người', project_id=P, title=target.name),
                       propose], rec=EvidenceRecommender)
    assert state.draft_actions, (state.guard_feedback, state.stop_reason)
    [action] = state.draft_actions
    assert action.operation == Operation.ASSIGN and action.assignment_resolution == AssignmentResolution.RECOMMENDED
    assert action.recommendation_id and action.before_state_fingerprint == 'f' * 64
    assert state.stop_reason.value == 'BLOCKED'           # runtime này không nối F07/F06 → fail closed như CREATE
