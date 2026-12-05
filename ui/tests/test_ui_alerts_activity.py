"""Trang Cảnh báo — tự cập nhật từ store nội bộ (không Plane / LLM), thống kê theo nhóm, dòng "AI đang phân tích" chỉ khi
Agent nền thực sự chạy, lỗi phân tích + thử lại trên thẻ, ẩn / bỏ ẩn, kiểm quyền (live + roster đồng bộ). OFFLINE.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from proactive.detectors import Finding
from proactive.store import AlertStore
from sync.store import SyncStore
from tests.agent_doubles import ScriptedLLM

NOW = datetime.now(timezone.utc)


# ------------------------------------------------------------------ backend (store nội bộ, phạm vi đã kiểm live)


@pytest.fixture
def env(tmp_path):
    from types import SimpleNamespace as NS

    from tests.test_workspace_plane_roles import Env
    e = Env(tmp_path, ScriptedLLM([]))
    alerts = AlertStore(tmp_path / 'alerts.sqlite3')
    sync = SyncStore(tmp_path / 'sync.sqlite3')
    e.backend.v3 = NS(alerts=alerts, workspace='ws', sync_store=sync, gateway=None)
    yield e
    e.backend.v3 = None
    alerts.close()
    sync.close()
    e.backend.close()


def _work_item_risks(i, *, overdue=True):
    """Ba rủi ro của CÙNG một Work Item (P01 quá hạn, P02 chưa phân công, P07 lâu không cập nhật)."""
    return [Finding('P01', f'w{i}', 'HIGH', f'Quá hạn: Việc {i}', {'overdue': overdue, 'due_date': '2026-11-30'},
                    (f'w{i}',), f'p01-{i}'),
            Finding('P02', f'w{i}', 'MEDIUM', f'Chưa có người phụ trách: Việc {i}', {'assignee_ids': []}, (f'w{i}',),
                    f'p02-{i}'),
            Finding('P07', f'w{i}', 'LOW', f'Lâu không cập nhật: Việc {i}', {'age_days': 9}, (f'w{i}',), f'p07-{i}')]


def test_backend_lists_one_group_per_work_item_with_separate_risks(env):
    from tests.test_workspace_multiproject import OWNER_M, SBX
    b, store = env.backend, env.backend.v3.alerts
    store.upsert_findings('ws', SBX, 'g1', _work_item_risks(1) + _work_item_risks(2)[:1], NOW - timedelta(days=2))
    store.upsert_findings('ws', 'other-project', 'g1', _work_item_risks(9), NOW)       # ngoài phạm vi
    rows = b.list_alerts(b.login_member(OWNER_M))['alerts']
    assert sorted(r['subject_id'] for r in rows) == ['w1', 'w2']                     # một thẻ / Work Item
    w1 = next(r for r in rows if r['subject_id'] == 'w1')
    assert w1['rules'] == ['P01', 'P02', 'P07'] and w1['severity'] == 'HIGH' and w1['hidden'] is False
    assert [r['evidence']['evidence'] for r in w1['risks']] == [
        {'overdue': True, 'due_date': '2026-11-30'}, {'assignee_ids': []}, {'age_days': 9}]   # evidence riêng
    assert len(store.list_alerts('ws', [SBX], OWNER_M)) == 4                          # detector giữ từng rủi ro


def test_activity_reads_no_plane_and_shows_only_real_in_scope_analysis(env, monkeypatch):
    from tests.test_workspace_multiproject import OWNER_M, SBX
    b, store = env.backend, env.backend.v3.alerts
    store.upsert_findings('ws', SBX, 'g1', _work_item_risks(1), NOW - timedelta(days=2))
    store.upsert_findings('ws', 'other-project', 'g1', _work_item_risks(9), NOW - timedelta(days=2))
    mt = b.login_member(OWNER_M)
    [row] = b.list_alerts(mt)['alerts']
    env.state.requests.clear()
    act = b.alert_activity(mt)
    assert env.state.requests == []                                     # không đọc Plane
    assert act['analyzing'] == [] and set(act['alerts']) == {row['alert_id']}
    assert not {'agent', 'sync', 'counts'} & set(act)                   # không còn thông tin kỹ thuật
    running = store.claim_job(NOW, lease_s=600)                         # job của nhóm trong phạm vi (HIGH trước)
    assert running['alert_id'] == row['alert_id']
    [unknown] = b.alert_activity(mt)['analyzing']
    assert unknown['alert_id'] == row['alert_id']
    assert unknown.get('title') is None
    monkeypatch.setattr(b, '_synced_access', lambda member, pid: 'OK')
    [item] = b.alert_activity(mt)['analyzing']
    assert item['alert_id'] == row['alert_id'] and item['title'] == 'Quá hạn: Việc 1'
    store.fail_job(running, 'TIMEOUT', NOW + timedelta(seconds=1))
    other = store.claim_job(NOW + timedelta(seconds=2), lease_s=600)   # nhóm NGOÀI phạm vi đang chạy
    assert other['alert_id'] != row['alert_id']
    assert b.alert_activity(mt)['analyzing'] == []                      # không lộ, không hiện spinner
    assert b.alert_activity(mt, alert_ids=['khong-thuoc-pham-vi'])['alerts'] == {}


def test_activity_returns_current_groups_only_where_synced_roster_still_grants_access(env, monkeypatch):
    from tests.test_workspace_multiproject import OWNER_M, SBX
    b, store = env.backend, env.backend.v3.alerts
    store.upsert_findings('ws', SBX, 'g1', _work_item_risks(1), NOW - timedelta(days=2))
    mt = b.login_member(OWNER_M)
    b.list_alerts(mt)
    act = b.alert_activity(mt)                                          # chưa có roster đồng bộ → chỉ mã trạng thái
    assert act['groups'] == [] and act['content_projects'] == [] and act['revoked_projects'] == []
    store.upsert_findings('ws', SBX, 'g2', _work_item_risks(1) + _work_item_risks(3), NOW)   # nhóm mới phát sinh
    monkeypatch.setattr(b, '_synced_access', lambda member_id, pid: 'OK')
    act = b.alert_activity(mt)
    assert sorted(g['subject_id'] for g in act['groups']) == ['w1', 'w3'] and SBX in act['content_projects']
    assert all(g['project_name'] for g in act['groups'])
    monkeypatch.setattr(b, '_synced_access', lambda member_id, pid: 'REVOKED')
    act = b.alert_activity(mt)
    assert act['groups'] == [] and act['alerts'] == {} and SBX in act['revoked_projects']
    assert act['content_projects'] == []


def test_last_sync_time_comes_from_sync_heads(env):
    from tests.test_workspace_multiproject import OWNER_M, SBX
    b = env.backend
    mt = b.login_member(OWNER_M)
    assert b.list_alerts(mt)['last_sync_at'] is None
    last = NOW - timedelta(minutes=2)
    conn = sqlite3.connect(env.backend.v3.sync_store.path)
    conn.execute('INSERT INTO sync_heads (workspace, project_id, active_generation_id, last_success_at, '
                 'last_attempt_at, last_full_at, failures, next_attempt_at, last_error_code) VALUES (?,?,?,?,?,?,?,?,?)',
                 ('ws', SBX, 'g1', last.isoformat(), last.isoformat(), last.isoformat(), 0, None, None))
    conn.commit()
    conn.close()
    assert b.alert_activity(mt)['last_sync_at'] == last and b.list_alerts(mt)['last_sync_at'] == last


def test_hide_and_unhide_are_per_member_and_verify_permission_live(env, monkeypatch):
    from shared.models import ErrorCode
    from tests.test_workspace_multiproject import OWNER_M, SBX
    from ui.demo_backend import BackendError
    b, store = env.backend, env.backend.v3.alerts
    store.upsert_findings('ws', SBX, 'g1', _work_item_risks(1), NOW - timedelta(days=2))
    mt = b.login_member(OWNER_M)
    [row] = b.list_alerts(mt)['alerts']
    any_risk = row['risks'][-1]['alert_id']                             # id của một rủi ro → cùng nhóm
    b.hide_alert(mt, any_risk, hidden=True)
    [row] = b.list_alerts(mt)['alerts']
    assert row['hidden'] is True and b.list_alerts(mt, visibility='VISIBLE')['alerts'] == []
    assert store.get(any_risk)['status'] == 'OPEN'                      # không đóng rủi ro
    assert len(store.list_groups('ws', [SBX], 'nguoi-khac')) == 1       # người khác vẫn thấy
    b.hide_alert(mt, row['alert_id'], hidden=False)
    assert b.list_alerts(mt)['alerts'][0]['hidden'] is False

    def denied(token, project_id):
        raise BackendError(ErrorCode.FORBIDDEN, 'không còn quyền')
    monkeypatch.setattr(b, '_verify_project', denied)
    with pytest.raises(BackendError):
        b.hide_alert(mt, row['alert_id'], hidden=True)
    assert store.list_groups('ws', [SBX], OWNER_M)[0]['hidden'] is False


# ------------------------------------------------------------------ trang (AppTest, backend giả: giá trị từ backend)


ROW = {'alert_id': 'a1', 'project_id': 'p1', 'rule': 'P01', 'rules': ['P01', 'P02', 'P07'], 'subject_id': 'w1',
       'severity': 'HIGH', 'title': 'Quá hạn: Viết API thanh toán', 'fingerprint': 'fp', 'status': 'OPEN',
       'analysis_status': 'PENDING', 'analysis': None, 'analysis_job': None,
       'evidence': {'evidence': {'due_date': '2026-11-30', 'days': -4}},
       'risks': [{'alert_id': 'r1', 'rule': 'P01', 'severity': 'HIGH',
                  'evidence': {'evidence': {'due_date': '2026-11-30', 'days': -4, 'state_group': 'started'}}},
                 {'alert_id': 'r2', 'rule': 'P02', 'severity': 'MEDIUM',
                  'evidence': {'evidence': {'assignee_ids': [], 'state_group': 'started'}}},
                 {'alert_id': 'r3', 'rule': 'P07', 'severity': 'LOW',
                  'evidence': {'evidence': {'updated_at': '2026-11-20', 'age_days': 9, 'state_group': 'started'}}}],
       'project_name': 'Dự án Web', 'member_names': {}, 'snapshot_as_of': NOW, 'read_at': None, 'hidden': False,
       'updated_at': '2026-12-04T00:00:00+00:00'}


def row(aid='a1', **kw):
    return {**ROW, 'alert_id': aid, **kw}


class LiveBackend:
    alerts_enabled = True

    def __init__(self, live=None, *, rows=None, groups=None, analyzing=(), revoked=()):
        self.live = live
        self.rows = rows if rows is not None else [row()]
        self.groups = groups                     # None = roster đồng bộ chưa có (chỉ mã trạng thái)
        self.analyzing = list(analyzing)
        self.revoked = list(revoked)
        self.list_calls = 0
        self.activity_calls: list = []
        self.reanalyze_calls = 0
        self.hide_calls: list = []

    def list_alerts(self, token, **kw):
        self.list_calls += 1
        return {'alerts': [dict(r) for r in self.rows], 'projects': {'p1': 'Dự án Web'},
                'last_sync_at': NOW - timedelta(minutes=1)}

    def alert_activity(self, token, *, alert_ids=None):
        self.activity_calls.append(alert_ids)
        alerts = {} if self.revoked or self.live is None else {'a1': dict(self.live)}
        out = {'at': NOW, 'alerts': alerts, 'analyzing': self.analyzing, 'revoked_projects': self.revoked,
               'last_sync_at': NOW - timedelta(seconds=30), 'groups': None}
        if self.groups is not None and alert_ids is None:
            out.update(groups=[dict(g) for g in self.groups], content_projects=['p1'])
        return out

    def reanalyze_alert(self, token, alert_id):
        self.reanalyze_calls += 1
        self.live = {'analysis_status': 'PENDING', 'open': True, 'updated_at': ROW['updated_at'],
                     'job': {'state': 'QUEUED', 'running': False, 'next_attempt_at': NOW}}
        return {'queued': True, 'code': 'QUEUED', 'next_allowed_at': NOW}

    def hide_alert(self, token, alert_id, *, hidden):
        self.hide_calls.append((alert_id, hidden))


def _app(monkeypatch, backend):
    from streamlit.testing.v1 import AppTest

    from ui.views import common
    monkeypatch.setattr(common, 'get_backend', lambda: backend)

    def page():
        from ui.views import alerts
        alerts.render()
    at = AppTest.from_function(page, default_timeout=30).run()
    assert not at.exception, at.exception
    return at


def _text(at):
    parts = [m.value for m in at.markdown] + [c.value for c in at.caption] + [str(m.label) + str(m.value)
                                                                            for m in at.metric]
    parts += [x.value for x in at.success] + [x.value for x in at.warning]
    return unescape('\n'.join(parts))


def _cards(at):
    return [b.key for b in at.button if (b.key or '').startswith('tm_al_act_')]


def test_summary_keeps_three_group_counts_and_last_sync_without_technical_panel(monkeypatch):
    ready = {'status': 'READY', 'conclusion': 'NO_ACTION_NEEDED',
             'claim': {'conclusion': 'NO_ACTION_NEEDED', 'facts': {'title': 'x'}}}
    backend = LiveBackend(rows=[row('a1'), row('a2', analysis_status='READY', analysis=ready),
                                row('a3', analysis_status='FAILED')])
    at = _app(monkeypatch, backend)
    text = _text(at)
    assert {m.label: m.value for m in at.metric} == {'Cảnh báo đang mở': '3', 'Chưa phân tích': '2',
                                                      'Đã phân tích': '1'}
    assert 'Đồng bộ dữ liệu Plane gần nhất' in text
    for technical in ('Agent nền', 'Đồng bộ Plane', 'Phân tích tự động', 'Kế tiếp dự kiến', 'Đang hoạt động',
                      'từ dữ liệu nội bộ'):
        assert technical not in text
    assert 'Làm mới' not in [b.label for b in at.button]
    assert 'data-stale' in '\n'.join(m.value for m in at.markdown)      # tự cập nhật không làm mờ giao diện


def test_running_line_only_while_ai_actually_analyses(monkeypatch):
    queued = {'analysis_status': 'PENDING', 'open': True, 'updated_at': ROW['updated_at'],
              'job': {'state': 'QUEUED', 'running': False, 'next_attempt_at': NOW}}
    at = _app(monkeypatch, LiveBackend(queued))
    assert 'AI đang phân tích' not in _text(at)                         # chỉ chờ → không có dòng spinner
    running = {**queued, 'job': {'state': 'RUNNING', 'running': True}}
    at = _app(monkeypatch, LiveBackend(running, analyzing=[{'alert_id': 'a1', 'started_at': NOW}]))
    html = '\n'.join(m.value for m in at.markdown)
    assert 'AI đang phân tích: «Viết API thanh toán»' in unescape(html) and 'tm-al-spin' in html


def test_one_card_shows_every_risk_label_of_the_work_item(monkeypatch):
    at = _app(monkeypatch, LiveBackend())
    text = _text(at)
    assert _cards(at) == ['tm_al_act_a1']
    assert 'Hết hạn' in text and 'Chưa phân công' in text and 'Lâu không cập nhật' in text
    assert 'Người phụ trách: chưa có' in text and 'Cập nhật lần cuối' in text and text.count('Trạng thái: Đang') == 1


def test_list_updates_itself_new_and_closed_groups_without_reloading(monkeypatch):
    new = row('a2', subject_id='w2', title='Chưa có người phụ trách: Viết tài liệu', rule='P02', rules=['P02'],
              severity='MEDIUM')
    backend = LiveBackend(rows=[row('a1')], groups=[new])
    at = _app(monkeypatch, backend)
    assert _cards(at) == ['tm_al_act_a2'] and 'Viết tài liệu' in _text(at)   # a1 đã đóng, a2 mới phát sinh
    assert backend.list_calls == 1 and backend.activity_calls == [None]
    assert {m.label: m.value for m in at.metric}['Cảnh báo đang mở'] == '1'


def test_failed_analysis_shows_error_and_retry_on_the_card(monkeypatch):
    failed = {'analysis_status': 'FAILED', 'open': True, 'updated_at': ROW['updated_at'],
              'job': {'state': 'FAILED', 'running': False, 'safe_error_code': 'UNGROUNDED_CLAIM'}}
    backend = LiveBackend(failed)
    at = _app(monkeypatch, backend)
    assert 'không kiểm chứng được' in unescape('\n'.join(m.value for m in at.markdown))
    assert 'Phân tích lại' not in [b.label for b in at.button]
    at.button(key='tm_al_retry_a1').click().run()
    assert not at.exception and backend.reanalyze_calls == 1 and backend.list_calls == 1
    assert 'Đã xếp hàng phân tích lại' in _text(at)


def test_hidden_filter_and_unhide(monkeypatch):
    backend = LiveBackend(rows=[row('a1'), row('a2', subject_id='w2', hidden=True)])
    at = _app(monkeypatch, backend)
    assert _cards(at) == ['tm_al_act_a1']                               # mặc định: Đang hiển thị
    at.selectbox(key='tm_al_view').set_value('HIDDEN').run()
    assert _cards(at) == ['tm_al_act_a2'] and 'Đã ẩn' in _text(at)
    at.button(key='tm_al_unhide_a2').click().run()
    assert backend.hide_calls == [('a2', False)] and _cards(at) == []   # đã bỏ ẩn → không còn trong "Đã ẩn"
    at.selectbox(key='tm_al_view').set_value('ALL').run()
    assert sorted(_cards(at)) == ['tm_al_act_a1', 'tm_al_act_a2']
    assert 'không đóng rủi ro' in at.button(key='tm_al_hide_a1').help
    at.button(key='tm_al_hide_a1').click().run()
    assert backend.hide_calls[-1] == ('a1', True) and at.button(key='tm_al_unhide_a1').label == 'Bỏ ẩn'


def test_stats_and_rule_filter_count_groups(monkeypatch):
    backend = LiveBackend(rows=[row('a1'), row('a2', subject_id='w2', rule='P07', rules=['P07'], severity='LOW')])
    at = _app(monkeypatch, backend)
    at.selectbox(key='tm_al_rule').set_value('P02').run()
    assert _cards(at) == ['tm_al_act_a1']                               # nhóm có nhãn P02
    assert {m.label: m.value for m in at.metric}['Cảnh báo đang mở'] == '1'


def test_reanalyze_updates_the_card_itself_without_reloading_the_list(monkeypatch):
    backend = LiveBackend({'analysis_status': 'PENDING', 'open': True, 'updated_at': ROW['updated_at'], 'job': None})
    at = _app(monkeypatch, backend)
    next(b for b in at.button if b.label == 'Phân tích lại').click().run()
    assert not at.exception, at.exception
    text = _text(at)
    assert backend.reanalyze_calls == 1 and backend.list_calls == 1            # không tải lại danh sách (không Plane)
    assert ['a1'] in backend.activity_calls                                     # trạng thái của ĐÚNG thẻ này
    assert 'Đã xếp hàng phân tích lại' in text                                   # thông báo trên thẻ
    assert 'Chờ phân tích' in text


def test_newer_result_in_store_is_not_shown_and_triggers_live_permission_check(monkeypatch):
    backend = LiveBackend({'analysis_status': 'READY', 'open': True, 'updated_at': '2026-12-04T05:00:00+00:00',
                           'job': {'state': 'SUCCEEDED', 'running': False}})
    at = _app(monkeypatch, backend)
    text = _text(at)
    assert 'Đã phân tích xong' in text and 'kiểm tra lại quyền' in text
    act = next(b for b in at.button if b.label.startswith('Lập phương án'))
    assert act.disabled                                                          # chưa có nội dung hiện hành đã kiểm chứng
    at.run()
    assert backend.list_calls == 2                                               # lượt tự cập nhật kế tiếp kiểm quyền LIVE


PLAN = {'status': 'READY', 'conclusion': 'ACTION_PLAN',
        'claim': {'conclusion': 'ACTION_PLAN', 'work_item_id': 'w1', 'situation': 'Quá hạn do thiếu người.',
                  'recommended_option': 0,
                  'options': [{'title': 'Dời hạn và ưu tiên', 'steps': ['Thống nhất hạn mới'], 'evidence_refs': ['w1'],
                               'member_ids': [], 'proposal': {'operation': 'UPDATE_WORK_ITEM', 'work_item_id': 'w1',
                                                              'priority': 'urgent'}}]}}


def test_finished_analysis_appears_on_the_card_automatically(monkeypatch):
    """Store đã có kết quả READY (backend trả nội dung vì roster đồng bộ còn quyền) → thẻ tự hiện phương án và bật nút
    hành động, không cần tải lại, không gọi lại list_alerts."""
    backend = LiveBackend({'analysis_status': 'READY', 'open': True, 'updated_at': '2026-12-04T05:00:00+00:00',
                           'job': {'state': 'SUCCEEDED', 'running': False}, 'analysis': PLAN})
    at = _app(monkeypatch, backend)
    text = _text(at)
    assert 'Đã phân tích · Đã lập phương án xử lý' in text and 'Dời hạn và ưu tiên' in text
    act = next(b for b in at.button if b.label.startswith('Lập phương án'))
    assert not act.disabled and backend.list_calls == 1
    assert {m.label: m.value for m in at.metric}['Đã phân tích'] == '1'


def test_reanalyze_disabled_while_job_waiting_or_running(monkeypatch):
    for job in ({'state': 'QUEUED', 'running': False}, {'state': 'RUNNING', 'running': True}):
        backend = LiveBackend({'analysis_status': 'PENDING', 'open': True, 'updated_at': ROW['updated_at'], 'job': job})
        at = _app(monkeypatch, backend)
        assert next(b for b in at.button if b.label == 'Phân tích lại').disabled


def test_revoked_project_hides_cards_and_rechecks_permission_live(monkeypatch):
    backend = LiveBackend({}, revoked=['p1'])
    at = _app(monkeypatch, backend)
    text = _text(at)
    assert 'Quyền của bạn trên một số dự án đã thay đổi' in text and _cards(at) == []
    assert 'Phân tích lại' not in [b.label for b in at.button]
    at.run()
    assert backend.list_calls == 2                                               # kiểm lại quyền LIVE


def test_activity_failure_hides_data_until_permission_verified(monkeypatch):
    from shared.models import ErrorCode
    from ui.demo_backend import BackendError

    class Broken(LiveBackend):
        def alert_activity(self, token, *, alert_ids=None):
            raise BackendError(ErrorCode.UPSTREAM_ERROR, 'lỗi')
    backend = Broken()
    at = _app(monkeypatch, backend)
    assert 'Chưa kiểm tra được quyền truy cập' in _text(at) and _cards(at) == []
    at.run()
    assert backend.list_calls == 2


def test_permission_is_rechecked_live_periodically(monkeypatch):
    from ui.views import alerts
    monkeypatch.setattr(alerts, 'SCOPE_RECHECK_S', 0.0)
    backend = LiveBackend()
    at = _app(monkeypatch, backend)
    at.run()
    assert backend.list_calls == 2
