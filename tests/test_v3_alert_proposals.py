"""Proactive → đề xuất → phê duyệt → thực thi (mock) → read-back (OFFLINE: Plane MOCK, F06/F07/F08 thật).

Khuyến nghị ĐÃ KIỂM CHỨNG của cảnh báo (gợi ý F03 / phương án có proposal do Agent chọn) → người dùng bấm hành động →
backend đọc LẠI Plane ngay lúc bấm → ProposedAction ASSIGN / UPDATE_WORK_ITEM → graph seed_proposal → F07 → F06 →
phê duyệt → worker F08 → read-back. Không gọi LLM ở bước này. KHÔNG phải bằng chứng Live.
"""
from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from proactive.detectors import Finding
from proactive.store import AlertStore
from shared.models import ActionStatus, ErrorCode, Operation
from tests.agent_doubles import ScriptedLLM
from tests.test_workspace_multiproject import M1, OWNER_M, SBX
from tests.test_workspace_plane_roles import Env, _approve_pending
from ui.demo_backend import BackendError

NOW = datetime.now(timezone.utc)
REC = str(uuid.uuid4())


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([]))           # không một lời gọi LLM nào trong luồng này
    store = AlertStore(tmp_path / 'alerts.sqlite3')
    e.backend.v3 = NS(alerts=store, workspace='ws', sync_store=None, gateway=None)
    yield e
    e.backend.v3 = None
    store.close()
    e.backend.close()


def _item(e, *, unassigned=True):
    page = e.read.search_work_items(project_id=SBX, query=None, page_cursor=None, timeout_s=5).data
    return next(w for w in page.items if not unassigned or not w.assignee_ids)


def _ready_alert(e, rule, subject, claim):
    store = e.backend.v3.alerts
    evidence = {'overdue': True} if rule == 'P01' else {}       # P01 chưa quá hạn → kho tự bỏ qua (quy tắc sẵn có)
    store.upsert_findings('ws', SBX, 'g1', [Finding(rule, subject, 'MEDIUM', f'{rule}: tiêu đề', evidence, (subject,),
                                                    f'fp-{rule}-{subject}')], NOW)
    aid = next(a['alert_id'] for a in store.list_alerts('ws', [SBX], OWNER_M) if a['subject_id'] == subject)
    job = store.claim_job(NOW + timedelta(days=2), lease_s=600)
    assert store.complete_job(job, {'status': 'READY', 'conclusion': claim['conclusion'], 'claim': claim},
                              NOW + timedelta(days=2))
    return aid


def _staffing(wid):
    return {'conclusion': 'STAFFING_RECOMMENDATION', 'work_item_id': wid, 'recommendation_id': REC,
            'candidates': [{'member_id': M1, 'display_name': 'Thành viên 1', 'rank': 1, 'fit_level': 'HIGH',
                            'evidence': [wid]}]}


def _run_f08(e):
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    return [r.status for r in e.run_worker(approved_from=cutoff)]


def test_p02_staffing_alert_to_assign_proposal_review_execution_and_readback(env):
    b = env.backend
    w = _item(env)
    aid = _ready_alert(env, 'P02', w.work_item_id, _staffing(w.work_item_id))
    member_token = b.login_member(OWNER_M)
    res = b.act_on_alert(member_token, aid)
    assert res['outcome'] == 'REVIEW'
    token = res['token']
    assert b.act_on_alert(member_token, aid)['outcome'] == 'REVIEW'
    [group] = [g for g in b.get_review_view(token).groups if g.review.status == 'PENDING']
    action = group.actions[0].action
    assert action.operation == Operation.ASSIGN and action.payload.assignee_ids == [M1]
    assert action.source_feature.value == 'PROACTIVE' and action.before_state_fingerprint
    assert action.status == ActionStatus.PENDING_REVIEW                       # F07 đạt, chờ F06
    assert env.read.get_work_item(project_id=SBX, work_item_id=w.work_item_id, timeout_s=5).data.assignee_ids == []
    _approve_pending(b, token)
    assert _run_f08(env) == [ActionStatus.SUCCESS]
    after = env.read.get_work_item(project_id=SBX, work_item_id=w.work_item_id, timeout_s=5).data
    assert after.assignee_ids == [M1]                                          # read-back từ Plane (mock)
    assert b.get_result_view(token).find(action.action_id).action.status == ActionStatus.SUCCESS


def test_user_may_pick_another_verified_candidate_but_not_an_unverified_member(env):
    b = env.backend
    w = _item(env)
    claim = _staffing(w.work_item_id)
    claim['candidates'].append({'member_id': OWNER_M, 'display_name': 'Chủ dự án', 'rank': 2, 'fit_level': 'MEDIUM',
                                'evidence': [w.work_item_id]})
    aid = _ready_alert(env, 'P02', w.work_item_id, claim)
    mt = b.login_member(OWNER_M)
    with pytest.raises(BackendError):
        b.act_on_alert(mt, aid, member_id=str(uuid.uuid4()))                   # không thuộc gợi ý đã kiểm chứng
    res = b.act_on_alert(mt, aid, member_id=OWNER_M)
    [group] = [g for g in b.get_review_view(res['token']).groups if g.review.status == 'PENDING']
    assert group.actions[0].action.payload.assignee_ids == [OWNER_M]


def test_action_plan_update_due_date_goes_through_review_and_execution(env):
    b = env.backend
    w = _item(env)
    new_due = (date.today() + timedelta(days=10)).isoformat()
    claim = {'conclusion': 'ACTION_PLAN', 'work_item_id': w.work_item_id, 'situation': 'Quá hạn do thiếu người.',
             'recommended_option': 0,
             'options': [{'title': 'Dời hạn', 'steps': ['Thống nhất hạn mới'], 'evidence_refs': [w.work_item_id],
                          'member_ids': [], 'proposal': {'operation': 'UPDATE_WORK_ITEM',
                                                          'work_item_id': w.work_item_id, 'due_date': new_due}}]}
    aid = _ready_alert(env, 'P01', w.work_item_id, claim)
    res = b.act_on_alert(b.login_member(OWNER_M), aid)
    assert res['outcome'] == 'REVIEW'
    action = _approve_pending(b, res['token'])
    assert action.operation == Operation.UPDATE_WORK_ITEM
    assert _run_f08(env) == [ActionStatus.SUCCESS]
    after = env.read.get_work_item(project_id=SBX, work_item_id=w.work_item_id, timeout_s=5).data
    assert after.due_date.isoformat() == new_due


def test_changed_current_data_blocks_proposal_instead_of_using_stale_recommendation(env):
    b = env.backend
    w = _item(env)
    aid = _ready_alert(env, 'P02', w.work_item_id, _staffing(w.work_item_id))
    with env.plane._lock:                                                    # trên Plane: đã có người nhận việc
        detail = env.plane._detail(SBX, w.work_item_id)
        detail['assignees'] = [M1]
        env.plane._touch(SBX, detail, datetime.now(timezone.utc).isoformat())
    with pytest.raises(BackendError) as e:
        b.act_on_alert(b.login_member(OWNER_M), aid)
    assert 'đã là người phụ trách' in e.value.error.safe_message


def test_revoked_permission_blocks_action_and_cached_view_scope_is_dropped(env):
    b = env.backend
    w = _item(env)
    aid = _ready_alert(env, 'P02', w.work_item_id, _staffing(w.work_item_id))
    mt = b.login_member(OWNER_M)
    assert SBX in b.list_alerts(mt)['projects']                                 # phạm vi đã kiểm live được ghi nhớ
    del env.state.roles[SBX][OWNER_M]                                           # Plane thu hồi quyền
    with pytest.raises(BackendError):
        b.act_on_alert(mt, aid)                                                 # thao tác: luôn kiểm live
    assert SBX not in b.list_alerts(mt)['projects']                             # lần kiểm live đã loại dự án khỏi cache


def test_recommendation_without_concrete_change_falls_back_to_agent_conversation(env, monkeypatch):
    b = env.backend
    w = _item(env)
    claim = {'conclusion': 'ACTION_PLAN', 'work_item_id': w.work_item_id, 'recommended_option': 0,
             'options': [{'title': 'Trao đổi với nhóm', 'steps': ['Họp ngắn'], 'evidence_refs': [w.work_item_id],
                          'member_ids': []}]}
    aid = _ready_alert(env, 'P07', w.work_item_id, claim)
    sent = []
    monkeypatch.setattr(b, 'send_chat', lambda token, text: sent.append(text) or 'ok')
    res = b.act_on_alert(b.login_member(OWNER_M), aid)
    assert res['outcome'] == 'CHAT' and 'Phương án đã chọn: Trao đổi với nhóm' in sent[0]


# --------------------------------------------------------------------------- P03 / P07 end-to-end (final fix)


def _by_title(e, title):
    page = e.read.search_work_items(project_id=SBX, query=None, page_cursor=None, timeout_s=5).data
    return next(w for w in page.items if w.title == title)


def _plan(subject_wid, proposal, members=()):
    return {'conclusion': 'ACTION_PLAN', 'work_item_id': subject_wid, 'situation': 'x', 'recommended_option': 0,
            'options': [{'title': 'Phương án', 'steps': ['Thực hiện'], 'evidence_refs': [proposal['work_item_id']],
                         'member_ids': list(members), 'proposal': proposal}]}


def test_p03_workload_plan_reassigns_an_item_through_review_execution_and_readback(env):
    """P03 (cấp dự án): phương án của Agent chuyển một việc của người đang quá tải sang ứng viên F03 đã kiểm chứng."""
    b = env.backend
    w = _by_title(env, 'Thử tạo Work Item cơ bản')                      # đang thuộc người khác
    assert M1 not in w.assignee_ids
    claim = _plan(None, {'operation': 'ASSIGN', 'work_item_id': w.work_item_id, 'assignee_id': M1}, members=[M1])
    aid = _ready_alert(env, 'P03', SBX, claim)
    mt = b.login_member(OWNER_M)
    res = b.act_on_alert(mt, aid)
    assert res['outcome'] == 'REVIEW'
    action = _approve_pending(b, res['token'])
    assert action.operation == Operation.ASSIGN and action.payload.assignee_ids == [M1]
    assert _run_f08(env) == [ActionStatus.SUCCESS]
    assert env.read.get_work_item(project_id=SBX, work_item_id=w.work_item_id, timeout_s=5).data.assignee_ids == [M1]
    row = next(a for a in b.list_alerts(mt)['alerts'] if a['alert_id'] == aid)
    assert row['read_at'] is not None                                        # N1: đánh dấu SAU khi lập đề xuất xong


def test_p07_stalled_item_plan_raises_priority_through_review_execution_and_readback(env):
    b = env.backend
    w = _by_title(env, 'Thử đổi State và Label')
    claim = _plan(w.work_item_id, {'operation': 'UPDATE_WORK_ITEM', 'work_item_id': w.work_item_id,
                                   'priority': 'urgent'})
    aid = _ready_alert(env, 'P07', w.work_item_id, claim)
    res = b.act_on_alert(b.login_member(OWNER_M), aid)
    assert res['outcome'] == 'REVIEW'
    action = _approve_pending(b, res['token'])
    assert action.operation == Operation.UPDATE_WORK_ITEM and action.payload.priority.value == 'urgent'
    assert _run_f08(env) == [ActionStatus.SUCCESS]
    assert env.read.get_work_item(project_id=SBX, work_item_id=w.work_item_id, timeout_s=5).data.priority.value \
        == 'urgent'


def test_failed_action_does_not_mark_alert_read(env):
    """N1: thao tác lỗi (dữ liệu đã đổi) → cảnh báo vẫn CHƯA đọc."""
    b = env.backend
    w = _item(env)
    aid = _ready_alert(env, 'P02', w.work_item_id, _staffing(w.work_item_id))
    with env.plane._lock:
        detail = env.plane._detail(SBX, w.work_item_id)
        detail['assignees'] = [M1]
        env.plane._touch(SBX, detail, datetime.now(timezone.utc).isoformat())
    mt = b.login_member(OWNER_M)
    with pytest.raises(BackendError):
        b.act_on_alert(mt, aid)
    row = next(a for a in b.list_alerts(mt)['alerts'] if a['alert_id'] == aid)
    assert row['read_at'] is None


def test_alert_list_rechecks_permission_every_time_by_default(env):
    """RBAC: mặc định không phục vụ danh sách cảnh báo từ phạm vi đã nhớ — quyền bị thu hồi có hiệu lực ngay lần xem
    tiếp theo, không cần thao tác nào xen giữa (đóng khe hở 60 giây)."""
    b = env.backend
    w = _item(env)
    _ready_alert(env, 'P02', w.work_item_id, _staffing(w.work_item_id))
    mt = b.login_member(OWNER_M)
    assert b.VERIFIED_SCOPE_TTL_S == 0
    assert SBX in b.list_alerts(mt)['projects']
    del env.state.roles[SBX][OWNER_M]                                           # Plane thu hồi quyền
    assert SBX not in b.list_alerts(mt)['projects'] and b.list_alerts(mt)['alerts'] == []
