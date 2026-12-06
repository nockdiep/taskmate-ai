"""V3 WI-01 — regression cho 3 lỗi Codex (Plane MOCK, không gọi API thật).

1. Work Items đọc cache phải kiểm quyền LIVE trước (như Dashboard); thu hồi quyền / xác minh lỗi → fail closed.
2. assignees thiếu/null ≠ [] đã xác nhận: adapter → DTO → sync → detector không phát P02 khi chưa đủ dữ liệu.
3. Detector MATCH/NO_MATCH/UNKNOWN: UNKNOWN không resolve alert; chỉ resolve khi hết điều kiện hoặc đối tượng mất.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from plane.mcp_read_adapter import map_work_item_summary
from proactive.detectors import Finding, detect, evaluate, fingerprint
from proactive.service import ProactiveService
from proactive.store import AlertStore
from shared.models import WorkItemSummary
from tests.test_v3_integration import FLAGS, _login, clean_env  # noqa: F401 — fixture dùng chung
from ui.agent_backend import AgentBackend
from shared.errors import ErrorCode
from ui.demo_backend.service import BackendError

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)


def wi(i, **kw):
    base = {'work_item_id': f'w{i}', 'project_id': 'p1', 'title': f'Việc {i}', 'description': None,
            'assignee_ids': ['m1'], 'state_group': 'started', 'priority': 'medium', 'due_date': None,
            'updated_at': NOW.isoformat()}
    return {**base, **kw}


def raw(**kw):
    base = {'id': 'w1', 'name': 'Việc 1', 'state': 's1', 'labels': [], 'priority': 'medium',
            'created_at': NOW.isoformat(), 'updated_at': NOW.isoformat(), 'state_group': 'started'}
    return {**base, **kw}


# ------------------------------------------------------------------ 1. quyền live trước cache


def _cached_backend(clean_env):  # noqa: F811
    clean_env.setenv('TASKMATE_CACHE_ENABLED', '1')
    b = AgentBackend.from_env()
    token, pid = _login(b)
    assert b.v3.sync_service.sync_project(pid).status == 'PUBLISHED'
    clean_env.setattr(b.v3.gateway, '_now', lambda: datetime(2026, 11, 19, tzinfo=timezone.utc))  # snapshot còn mới
    assert str(b.get_work_items_view(token).provenance).startswith('local_snapshot')       # tiền đề: đang đọc cache
    b.plane_live = True                     # bật nhánh kiểm quyền live (roster Plane) như production
    return b, token


@pytest.mark.parametrize('roster, code', [({}, 'FORBIDDEN'), (None, 'PAGINATION_INCOMPLETE')])
def test_work_items_view_checks_live_permission_before_cache(clean_env, roster, code):  # noqa: F811
    b, token = _cached_backend(clean_env)
    try:
        hits = dict(b.v3.gateway.stats)
        clean_env.setattr(b, '_roster_or_none', lambda *a, **k: roster)   # quyền bị thu hồi / roster đọc thiếu
        with pytest.raises(BackendError) as exc:
            b.get_work_items_view(token)
        assert exc.value.error.code == ErrorCode[code]
        assert dict(b.v3.gateway.stats) == hits                            # không đọc cache khi chưa xác minh
    finally:
        b.close()


# ------------------------------------------------------------------ 2. assignees thiếu/null ≠ []


@pytest.mark.parametrize('payload, known', [({}, False), ({'assignees': None}, False), ({'assignees': []}, True)])
def test_adapter_marks_missing_assignees_unknown(payload, known):
    item = map_work_item_summary(raw(**payload), project_id='p1')
    assert item.assignee_ids == [] and item.assignees_known is known
    # đi qua sync (model_dump_json → json) tới detector
    row = json.loads(item.model_dump_json())
    got = [(f.rule, f.subject_id) for f in detect([row], [], now=NOW)]
    assert got == ([('P02', 'w1')] if known else [])


def test_assignees_known_not_in_before_state_fingerprint():
    from validator.fingerprint import compute_work_item_fingerprint
    a = map_work_item_summary(raw(assignees=[]), project_id='p1')
    b = WorkItemSummary.model_validate({**a.model_dump(), 'assignees_known': False})
    assert compute_work_item_fingerprint(a) == compute_work_item_fingerprint(b)


# ------------------------------------------------------------------ 3. UNKNOWN không resolve


def test_evaluate_reports_unknown_not_no_match():
    items = [wi(1, assignee_ids=None),                       # assignee chưa xác nhận
             wi(2, assignee_ids=[], assignees_known=False),  # DTO đánh dấu thiếu
             wi(3, state_group=None),                        # không rõ mở/đóng
             wi(4, assignee_ids=[]),                         # MATCH
             wi(5, state_group='completed', assignee_ids=[])]  # NO_MATCH
    findings, unknown = evaluate(items, [], now=NOW)
    assert [(f.rule, f.subject_id) for f in findings] == [('P02', 'w4')]
    assert {('P02', 'w1'), ('P02', 'w2'), ('P01', 'w3'), ('P02', 'w3'), ('P07', 'w3')} <= unknown
    assert not any(s == 'w5' for _, s in unknown)
    members = [{'member_id': f'm{i}', 'eligible': True, 'status': 'active'} for i in range(1, 4)]
    assert ('P03', 'p1') in evaluate(items, members, now=NOW)[1]          # workload chưa đủ → P03 UNKNOWN


@pytest.fixture
def alerts(tmp_path):
    s = AlertStore(tmp_path / 'alerts.sqlite3')
    yield s
    s.close()


def _f(subject):
    fields = {'assignee_ids': []}
    return Finding('P02', subject, 'MEDIUM', 'x', fields, (subject,), fingerprint('P02', subject, fields))


def test_unknown_keeps_alert_open_and_no_match_or_missing_resolves(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [_f('w1'), _f('w2'), _f('w3')], NOW)
    # g2: w1 chưa đủ dữ liệu (UNKNOWN), w2 đã gán (NO_MATCH), w3 không còn trong snapshot
    s = alerts.upsert_findings('ws', 'p1', 'g2', [], NOW + timedelta(minutes=5), unknown={('P02', 'w1')})
    assert s['resolved'] == 2
    assert {a['subject_id'] for a in alerts.list_alerts('ws', ['p1'], 'm')} == {'w1'}


class _Store:
    def __init__(self, items):
        self.items = items

    def entities(self, ws, pid, kind, gen=None):
        return (self.items if kind == 'WORK_ITEM' else []), {'observed_at': NOW.isoformat()}


def test_service_does_not_resolve_p02_when_assignees_become_unknown(alerts):
    svc = ProactiveService(alerts, _Store([wi(1, assignee_ids=[])]), workspace='ws', now=lambda: NOW)
    assert svc.on_snapshot_published('p1', 'g1')['new'] == 1
    for unknown in (wi(1, assignee_ids=None), wi(1, assignee_ids=[], assignees_known=False), wi(1, state_group=None)):
        svc.sync_store = _Store([unknown])                                   # chưa đủ dữ liệu để kết luận
        assert svc.on_snapshot_published('p1', 'g2')['resolved'] == 0
    assert [a['subject_id'] for a in alerts.list_alerts('ws', ['p1'], 'm')] == ['w1']
    svc.sync_store = _Store([wi(1, assignee_ids=['m1'])])                     # đã xác minh có người phụ trách
    assert svc.on_snapshot_published('p1', 'g3')['resolved'] == 1


# ------------------------------------------------------------------ follow-up: cache cũ thiếu cờ + F07 RBAC


def _old_cache(tmp_path):
    """Snapshot đã publish rồi bỏ khóa assignees_known như DB ghi trước WI-01 (không xóa DB)."""
    from sync.service import SyncService
    from sync.store import SyncStore
    from tests.agent_doubles import FakeClock, FakePlaneRead
    clock = FakeClock()
    store = SyncStore(tmp_path / 'sync.sqlite3')
    out = SyncService(store, FakePlaneRead(clock), workspace='ws', project_ids=lambda: ['proj-web'],
                      now=clock.now).sync_project('proj-web', mode='FULL')
    assert out.status == 'PUBLISHED'
    with store._lock:
        store._conn.execute("UPDATE sync_entities SET payload_json=json_remove(payload_json, '$.assignees_known') "
                            "WHERE kind='WORK_ITEM'")
        first = store._conn.execute("SELECT MIN(entity_id) FROM sync_entities WHERE kind='WORK_ITEM'").fetchone()[0]
        store._conn.execute("UPDATE sync_entities SET payload_json=json_set(payload_json, '$.assignee_ids', "
                            "json('[]')) WHERE kind='WORK_ITEM' AND entity_id=?", (first,))
    return clock, store, out.generation_id


def test_old_cache_rows_without_flag_are_not_confirmed_unassigned(tmp_path, alerts):
    from sync.read_adapter import CachedPlaneRead
    clock, store, gen = _old_cache(tmp_path)
    try:
        rows, _ = store.entities('ws', 'proj-web', 'WORK_ITEM')
        assert any(not r['assignee_ids'] for r in rows)
        for r in rows:                                   # [] mơ hồ → chưa xác minh; danh sách khác rỗng → đã xác nhận
            assert r['assignees_known'] is bool(r['assignee_ids'])
        gw = CachedPlaneRead(None, store, workspace='ws', mode='LOCAL', now=clock.now)   # không fallback live
        page = gw.search_work_items(project_id='proj-web', query=None, page_cursor=None, timeout_s=1).data
        assert {i.work_item_id: i.assignees_known for i in page.items} == \
            {r['work_item_id']: r['assignees_known'] for r in rows}
        svc = ProactiveService(alerts, store, workspace='ws', now=clock.now)
        svc.on_snapshot_published('proj-web', gen)
        unknown = {r['work_item_id'] for r in rows if not r['assignees_known']}
        assert not [a for a in alerts.list_alerts('ws', ['proj-web'], 'm')
                    if a['rule'] == 'P02' and a['subject_id'] in unknown]
    finally:
        store.close()


def test_rbac_unverified_current_assignees_require_owner():
    import sys
    sys.path.insert(0, str(__import__('pathlib').Path(__file__).parent))
    from f07_helpers import HA, NOW as F07_NOW, action, actor, wi as f07_wi
    from shared.models import ApproverRole, AssignPayload, UpdateWorkItemPayload
    from validator.rbac import check_approver, required_role
    known = f07_wi('wi-17')                                          # [] đã xác nhận: hành vi cũ giữ nguyên
    unverified = known.model_copy(update={'assignees_known': False})  # thực tế có thể đang giao người khác
    for payload in (UpdateWorkItemPayload(work_item_id='wi-17', title='x'),
                    AssignPayload(work_item_id='wi-17', assignee_ids=['m-ha'])):
        act = action(payload)
        assert required_role(act, 'm-ha', F07_NOW, current=known) == (ApproverRole.MEMBER, [])
        assert required_role(act, 'm-ha', F07_NOW, current=unverified) == (
            ApproverRole.OWNER, ['current_assignees_unknown'])
        errs = check_approver(act, ApproverRole.MEMBER, HA, F07_NOW, requester_member_id='m-ha', current=unverified)
        assert errs and errs[0].policy_rule_id is not None             # MEMBER không tự duyệt được
