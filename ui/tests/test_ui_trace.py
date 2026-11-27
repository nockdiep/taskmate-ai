"""Trace store (bảng trace_events) + Trace Viewer backend + dữ liệu demo MiniShop (WI-03). Không cần Streamlit."""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from shared.models import (
    ErrorCode,
    EventEnvelope,
    EventType,
    RecommendAssigneesInput,
    ReviewDecisionInput,
    ReviewDecisionItem,
    WorkItemDraft,
)
from ui.demo_backend import BackendError, DemoBackend, load_fixture
from ui.services.trace_store import SqliteTraceStore

MS = 'proj-minishop'
HUNG, HA, TUNG = 'ms-user-hung', 'ms-user-ha', 'ms-user-tung'


@pytest.fixture
def backend():
    return DemoBackend.from_fixture()


def new_action(backend, before):
    return [a for aid, a in backend._state[MS].actions.items() if aid not in before]


def chat(backend, token, text):
    before = set(backend._state[MS].actions)
    reply = backend.send_chat(token, text)
    created = new_action(backend, before)
    return reply, (created[0] if created else None)


def decide(backend, token, action_id, decision='APPROVE', **kw):
    view = backend.get_review_view(token)
    a = view.find(action_id).action
    rr = next(g.review for g in view.groups if any(av.action.action_id == action_id for av in g.actions))
    return backend.submit_review_decisions(token, ReviewDecisionInput(
        review_request_id=rr.review_request_id, submission_id=str(uuid.uuid4()), decisions=[ReviewDecisionItem(
            action_id=action_id, decision=decision, revision=a.revision, reviewed_payload_hash=a.payload_hash, **kw)]))


# ------------------------------------------------------------------ SqliteTraceStore

def _env(trace='t1', project='p1', event_type=EventType.AGENT_RUN_STARTED, when=None, event_id=None, **payload):
    return EventEnvelope(event_id=event_id or f'evt-{uuid.uuid4().hex}', event_type=event_type,
                         occurred_at=when or datetime.now(timezone.utc), trace_id=trace, run_id='run-1',
                         project_id=project, payload=payload or {'intent': 'CHAT_TO_WORK'})


def test_store_reads_by_trace_id_in_order_and_scoped_by_project():
    s = SqliteTraceStore()
    e1, e2 = _env(), _env(event_type=EventType.F07_VALIDATION, passed=False, action_id='a1')
    s.append(e1)
    s.append(e2)
    s.append(_env(trace='t1', project='p2'))          # cùng trace_id, project khác
    assert [e.event_id for e in s.get_trace('p1', 't1')] == [e1.event_id, e2.event_id]
    assert len(s.get_trace('p2', 't1')) == 1 and s.get_trace('p1', 'khong-co') == []
    [summary] = s.list_traces('p1')
    assert summary.trace_id == 't1' and summary.f07_blocked and summary.event_count == 2


def test_store_is_idempotent_on_event_id_and_purges_after_30_days():
    s = SqliteTraceStore()
    e = _env(event_id='evt-fixed')
    s.append(e)
    s.append(e)
    assert s.count() == 1
    now = datetime.now(timezone.utc)
    s.append(_env(trace='old', when=now - timedelta(days=31)))
    assert s.purge_older_than(now=now) == 1 and s.count() == 1


def test_store_can_persist_to_file(tmp_path):
    path = str(tmp_path / 'trace.db')
    SqliteTraceStore(path).append(_env(event_id='evt-file'))
    assert [e.event_id for e in SqliteTraceStore(path).get_trace('p1', 't1')] == ['evt-file']


# ------------------------------------------------------------------ trace xuyên suốt + Trace Viewer

def test_chat_to_execution_is_one_trace_with_all_sections(backend):
    ha, hung = backend.login_sandbox(HA, MS), backend.login_sandbox(HUNG, MS)
    _, a = chat(backend, ha, 'Tạo task sửa lỗi màn hình theo dõi đơn hàng khi mất mạng, ưu tiên cao')
    tid = backend.get_review_view(hung).find(a.action_id).trace_id
    assert tid and backend.trace_for_action(hung, a.action_id) == tid
    assert decide(backend, hung, a.action_id, 'EDIT', edited_payload=a.payload.model_copy(
        update={'assignee_ids': ['MEM-04']})).action_results[0].decision_status == 'PENDING_REVIEW'
    assert decide(backend, hung, a.action_id).action_results[0].decision_status == 'SUCCESS'

    v = backend.get_trace_view(hung, tid)
    assert [c['tool'] for c in v.tool_calls] == ['list_members', 'search_work_items', 'recommend_assignees']
    assert all(c['reason'] for c in v.tool_calls)                                     # có lý do chọn tool
    assert all(c['complete'] for c in v.tool_calls if c['tool'] != 'recommend_assignees')
    [f03_call] = v.f03_calls                                          # mock F03: data_complete=false → INCOMPLETE trung thực
    assert f03_call['status'] == 'INCOMPLETE' and f03_call['has_event'] and f03_call['recommendation_id']
    rec = v.f03[0]
    assert rec['verified'] is True and 1 <= len(rec['candidates']) <= 3
    assert rec['recommendation_id'] == f03_call['recommendation_id'] and rec['tool_status'] == 'INCOMPLETE'
    assert rec['evidence'] and all(title for _, title in rec['evidence'])            # evidence tra được tiêu đề
    assert v.f03_state == 'INSUFFICIENT_DATA'                                         # data_complete=false
    assert [x['phase'] for x in v.f07] == ['pre_review', 'verify_recommendation', 'edit', 'revalidate']
    assert [(h['kind'], h['decision']) for h in v.hitl] == [('ISSUED', None), ('DECISION', 'EDIT'),
                                                            ('DECISION', 'APPROVE')]
    assert all(h['reviewer'] is None or h['reviewer'].startswith('pseud-') for h in v.hitl)
    [ex] = v.f08
    assert ex['result'] == 'SUCCESS' and ex['readback'] is True and ex['plane_work_item_id'].startswith('MOCK-')
    assert v.summary.f08_results == ['SUCCESS'] and not v.summary.waiting_review


def test_f07_block_is_visible_in_trace(backend):
    ha = backend.login_sandbox(HA, MS)
    reply, a = chat(backend, ha, 'Giao cho Lan kiểm tra nội dung trang khuyến mãi')
    assert a is None and 'F07-SCOPE-001' in reply                         # Lan là guest (đại diện khách)
    t = backend.list_traces(ha)[0]
    assert t.f07_blocked and t.counts.get('f06.review') is None              # bị chặn trước HITL
    v = backend.get_trace_view(ha, t.trace_id)
    [blk] = [x for x in v.f07 if not x['passed']]
    assert blk['rules'] == ['F07-SCOPE-001'] and blk['errors'][0]['message']
    assert v.agent_runs[0]['stop_reason'] == 'BLOCKED' and v.f08 == []


def test_clarification_answer_continues_same_trace(backend):
    ha = backend.login_sandbox(HA, MS)
    chat(backend, ha, 'Tạo task Xuất báo cáo doanh thu ra file Excel')     # trùng MS-22 → hỏi lại
    tid = backend.list_traces(ha)[0].trace_id
    before = set(backend._state[MS].actions)
    backend.answer_clarification(ha, 'create')
    [a] = new_action(backend, before)
    assert backend.trace_for_action(ha, a.action_id) == tid
    v = backend.get_trace_view(ha, tid)
    assert [r['wait_state'] for r in v.agent_runs] == ['WAIT_USER', 'PENDING_REVIEW']


def test_seed_batch_trace_collects_batch_decisions(backend):
    hung = backend.login_sandbox(HUNG, MS)
    tid = backend.get_review_view(hung).find('act-ms-0003').trace_id
    assert tid == backend.get_review_view(hung).find('act-ms-0004').trace_id      # cùng lô F02 → cùng trace
    decide(backend, hung, 'act-ms-0003', 'REJECT')
    decide(backend, hung, 'act-ms-0004')
    assert not backend.get_trace_view(hung, tid).f08          # cổng nhóm: act-ms-0002 chưa quyết định → chưa F08
    decide(backend, hung, 'act-ms-0002', 'REJECT')            # quyết định cuối → nhóm hoàn tất → F08 cho 0004
    v = backend.get_trace_view(hung, tid)
    assert {h['decision'] for h in v.hitl if h['kind'] == 'DECISION'} == {'REJECT', 'APPROVE'}
    assert [x['action_id'] for x in v.f08] == ['act-ms-0004']
    assert [s.split(':')[0] for s in v.f08[0]['steps']] == ['CREATE', 'ATTACH_CYCLE', 'READBACK']


def test_trace_is_scoped_to_session_project(backend):
    ms = backend.login_sandbox(HUNG, MS)
    other = backend.login_sandbox('demo-user-an', 'proj-taskmate-demo')
    tid = backend.list_traces(ms)[0].trace_id
    with pytest.raises(BackendError) as e:
        backend.get_trace_view(other, tid)
    assert e.value.error.code == ErrorCode.NOT_FOUND
    assert tid not in {t.trace_id for t in backend.list_traces(other)}


def test_reset_keeps_old_traces(backend):
    hung = backend.login_sandbox(HUNG, MS)
    old = {t.trace_id for t in backend.list_traces(hung)}
    backend.reset_project(hung)
    new = {t.trace_id for t in backend.list_traces(hung)}
    assert old < new                                                      # trace cũ còn, thêm trace mẫu mới


def test_result_view_reports_plane_writes(backend):
    hung = backend.login_sandbox(HUNG, MS)
    assert backend.get_result_view(hung).plane_writes == []
    decide(backend, hung, 'act-ms-0001')
    [(aid, item)] = backend.get_result_view(hung).plane_writes
    assert aid == 'act-ms-0001' and item.assignee_ids == ['MEM-06'] and item.cycle_id == 'cyc-ms-s13'
    assert backend.get_result_view(hung).trace_events                    # Result đọc trace từ SQLite


# ------------------------------------------------------------------ dữ liệu MiniShop (WI-03)

def test_minishop_fixture_matches_wi03():
    fx = load_fixture()
    seed = fx.plane_seed[MS]
    assert fx.projects[0].project_id == MS                                # project demo mặc định
    assert len(seed.work_items) == 40 and {c.name for c in seed.cycles} == {f'Sprint {i}' for i in range(10, 14)}
    members = {m.member_id: m for m in fx.members if m.project_id == MS}
    assert {f'MEM-0{i}' for i in range(1, 7)} <= set(members) and members['MEM-01'].role == 'admin'
    assert members['MS-GUEST-LAN'].role == 'guest' and not members['MS-GUEST-LAN'].eligible
    assert [(lv.member_id, lv.start, lv.end) for lv in fx.member_leaves] == [('MEM-05', date(2026, 11, 19),
                                                                             date(2026, 11, 20))]
    unassigned = [w.work_item_id for w in seed.work_items if not w.assignee_ids]
    assert {'MS-29', 'MS-30', 'MS-32'} <= set(unassigned)                 # UNA-01


def test_minishop_review_roles(backend):
    ha = backend.login_sandbox(HA, MS)
    g = next(g for g in backend.get_review_view(ha).groups if g.review.review_request_id == 'rr-ms-0002')
    assert g.decidable_ids == ['act-ms-0002']                             # Member chỉ tự duyệt việc chưa giao/low
    assert backend.get_review_view(ha).find('act-ms-0001').required_role.value == 'OWNER'


def test_minishop_honorific_and_duplicate(backend):
    hung = backend.login_sandbox(HUNG, MS)
    _, a = chat(backend, hung, 'Tạo task viết API hoàn tiền VNPay, giao cho anh Khoa')
    assert a.payload.assignee_ids == ['MEM-03']                           # bỏ kính ngữ "anh"
    reply, a = chat(backend, hung, 'Tạo task Xuất báo cáo doanh thu ra file Excel')
    assert a is None and 'MS-22' in reply                                 # DUP-02


def test_f03_warns_about_known_leave_without_excluding():
    b = DemoBackend.from_fixture()
    rec = b._state[MS].svc.recommender.recommend(RecommendAssigneesInput(
        action_id='act-x', project_id=MS, request_id='req-x',
        work_item_draft=WorkItemDraft(title='Sửa lỗi ứng dụng di động Android', due_date=date(2026, 11, 20))),
        now=datetime(2026, 11, 18, 2, tzinfo=timezone.utc))
    tung = next(c for c in rec.candidates if c.member_id == 'MEM-05')     # vẫn có mặt (không tự loại)
    assert any('Nghỉ phép 19/11–20/11' in g for g in tung.gaps)
