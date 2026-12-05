"""Trang Cảnh báo — trạng thái hoạt động thực tế (Sync / Agent nền), số cảnh báo theo trạng thái phân tích, tự cập
nhật từ store nội bộ (không Plane / LLM), "Phân tích lại" cập nhật ngay trên thẻ. OFFLINE.
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from proactive.detectors import Finding
from proactive.store import AlertStore
from sync.store import SyncStore
from tests.agent_doubles import ScriptedLLM

NOW = datetime.now(timezone.utc)


# ------------------------------------------------------------------ backend.alert_activity (store nội bộ)


class AliveThread:
    def is_alive(self):
        return True


@pytest.fixture
def env(tmp_path):
    from tests.test_workspace_plane_roles import Env
    e = Env(tmp_path, ScriptedLLM([]))
    alerts = AlertStore(tmp_path / 'alerts.sqlite3')
    sync = SyncStore(tmp_path / 'sync.sqlite3')
    e.backend.v3 = NS(alerts=alerts, workspace='ws', sync_store=sync, gateway=None,
                      sync_worker=NS(_thread=AliveThread(), tick_s=15.0),
                      sync_service=NS(poll_s=300.0, full_reconcile_s=900.0),
                      proactive_worker=NS(_thread=AliveThread(), tick_s=20.0),
                      proactive=NS(analyzer=object(), metrics={'jobs_done': 3, 'jobs_failed': 1, 'deferred_busy': 0}))
    yield e
    e.backend.v3 = None
    alerts.close()
    sync.close()
    e.backend.close()


def _findings(n):
    return [Finding('P02', f'w{i}', 'MEDIUM', f'Chưa có người phụ trách: Việc {i}', {}, (f'w{i}',), f'fp{i}')
            for i in range(n)]


def test_activity_counts_real_store_states_only_for_served_alerts_and_reads_no_plane(env):
    from tests.test_workspace_multiproject import OWNER_M, SBX
    b = env.backend
    store = env.backend.v3.alerts
    store.upsert_findings('ws', SBX, 'g1', _findings(4), NOW - timedelta(days=2))
    store.upsert_findings('ws', 'other-project', 'g1', _findings(1), NOW - timedelta(days=2))   # ngoài phạm vi
    mt = b.login_member(OWNER_M)
    served = b.list_alerts(mt)['alerts']
    ids = sorted(a['alert_id'] for a in served)
    assert len(ids) == 4
    # trạng thái THẬT trong store: 1 READY, 1 FAILED, 1 đang chạy (lease), 1 chờ
    done = store.claim_job(NOW)
    store.complete_job(done, {'status': 'READY', 'claim': {'conclusion': 'NO_ACTION_NEEDED'}}, NOW)
    bad = store.claim_job(NOW)
    store.fail_job(bad, 'LLM_UNAVAILABLE', NOW)
    store.fail_job({**store.claim_job(NOW + timedelta(minutes=2)), }, 'LLM_UNAVAILABLE', NOW + timedelta(minutes=2))
    running = store.claim_job(NOW, lease_s=600)
    env.state.requests.clear()
    act = b.alert_activity(mt)
    assert env.state.requests == []                                  # không đọc Plane
    assert set(act['alerts']) == set(ids)                            # chỉ cảnh báo đã trả cho member
    c = act['counts']
    assert c['analyzed'] == 1 and c['running'] == 1 and c['failed'] + c['queued'] + c['unscheduled'] == 2
    assert [r['alert_id'] for r in act['agent']['analyzing']] == [running['alert_id']]
    assert act['agent']['running'] and act['agent']['auto_analyze'] and act['agent']['llm_configured']
    assert b.alert_activity(mt, alert_ids=['khong-thuoc-pham-vi'])['alerts'] == {}


def test_sync_activity_uses_runtime_heads_and_cycle_settings(env):
    from tests.test_workspace_multiproject import OWNER_M, SBX
    b = env.backend
    mt = b.login_member(OWNER_M)
    b.list_alerts(mt)
    last = NOW - timedelta(minutes=2)
    full = NOW - timedelta(minutes=14)
    conn = sqlite3.connect(env.backend.v3.sync_store.path)
    conn.execute('INSERT INTO sync_heads (workspace, project_id, active_generation_id, last_success_at, '
                 'last_attempt_at, last_full_at, failures, next_attempt_at, last_error_code) VALUES (?,?,?,?,?,?,?,?,?)',
                 ('ws', SBX, 'g1', last.isoformat(), last.isoformat(), full.isoformat(), 0, None, None))
    conn.commit()
    conn.close()
    sync = b.alert_activity(mt)['sync']
    head = sync['projects'][SBX]
    assert sync['running'] and head['last_success_at'] == last
    assert head['next_expected_at'] == full + timedelta(seconds=900)          # FULL tới hạn trước FAST (+300s)
    env.backend.v3.sync_worker = NS(_thread=None, tick_s=15.0)                # worker dừng → không dự kiến lần kế
    assert b.alert_activity(mt)['sync']['projects'][SBX]['next_expected_at'] is None


# ------------------------------------------------------------------ trang (AppTest, backend giả: giá trị từ backend)


ROW = {'alert_id': 'a1', 'project_id': 'p1', 'rule': 'P01', 'subject_id': 'w1', 'severity': 'HIGH',
       'title': 'Quá hạn: Viết API thanh toán', 'fingerprint': 'fp', 'status': 'OPEN', 'analysis_status': 'PENDING',
       'analysis': None, 'analysis_job': None, 'evidence': {'evidence': {'due_date': '2026-11-30', 'days': -4}},
       'project_name': 'Dự án Web', 'member_names': {}, 'snapshot_as_of': NOW, 'read_at': None,
       'updated_at': '2026-12-04T00:00:00+00:00'}


class LiveBackend:
    alerts_enabled = True

    def __init__(self, live):
        self.live = live
        self.list_calls = 0
        self.activity_calls: list = []
        self.reanalyze_calls = 0

    def list_alerts(self, token, **kw):
        self.list_calls += 1
        return {'alerts': [dict(ROW)], 'projects': {'p1': 'Dự án Web'}}

    def alert_activity(self, token, *, alert_ids=None):
        self.activity_calls.append(alert_ids)
        return {'at': NOW, 'alerts': {'a1': dict(self.live)},
                'counts': {'queued': 2, 'running': 1, 'analyzed': 5, 'failed': 1, 'unscheduled': 3},
                'sync': {'enabled': True, 'running': True, 'tick_s': 15,
                         'projects': {'p1': {'last_success_at': NOW - timedelta(minutes=1),
                                             'next_expected_at': NOW + timedelta(minutes=4),
                                             'in_progress_since': None, 'failures': 0, 'last_error_code': None}}},
                'agent': {'enabled': True, 'running': True, 'auto_analyze': False, 'llm_configured': True,
                          'analyzing': [{'alert_id': 'a1', 'started_at': NOW}], 'analyzing_outside_scope': 0}}

    def reanalyze_alert(self, token, alert_id):
        self.reanalyze_calls += 1
        self.live = {'analysis_status': 'PENDING', 'open': True, 'updated_at': ROW['updated_at'],
                     'job': {'state': 'QUEUED', 'running': False, 'next_attempt_at': NOW}}
        return {'queued': True, 'code': 'QUEUED', 'next_allowed_at': NOW}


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
    from html import unescape
    return unescape('\n'.join(parts))


def test_panel_shows_real_worker_state_sync_times_counts_and_item_being_analysed(monkeypatch):
    running = {'analysis_status': 'PENDING', 'open': True, 'updated_at': ROW['updated_at'],
               'job': {'state': 'RUNNING', 'running': True}}
    backend = LiveBackend(running)
    at = _app(monkeypatch, backend)
    text = _text(at)
    assert 'Đồng bộ Plane' in text and 'Agent nền' in text and 'Đang hoạt động' in text
    assert 'Lần gần nhất' in text and 'Kế tiếp dự kiến' in text
    assert 'Phân tích tự động TẮT' in text
    assert 'Đang phân tích: «Viết API thanh toán»' in text                       # tên công việc đang được phân tích
    metrics = {m.label: m.value for m in at.metric}
    assert metrics == {'Chờ phân tích': '2', 'Đang phân tích': '1', 'Đã phân tích': '5', 'Phân tích thất bại': '1'}
    assert '3 cảnh báo chưa được xếp lịch' in text
    assert 'Hết hạn' in text and 'Hạn chót' not in text                         # nhãn P01 mới
    assert backend.list_calls == 1 and backend.activity_calls == [None]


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


def test_newer_result_in_store_is_not_shown_as_current_content(monkeypatch):
    backend = LiveBackend({'analysis_status': 'READY', 'open': True, 'updated_at': '2026-12-04T05:00:00+00:00',
                           'job': {'state': 'SUCCEEDED', 'running': False}})
    at = _app(monkeypatch, backend)
    text = _text(at)
    assert 'Đã phân tích xong' in text and 'bấm Làm mới' in text
    act = next(b for b in at.button if b.label.startswith('Lập phương án'))
    assert act.disabled                                                          # chưa có nội dung hiện hành đã kiểm chứng


def test_refresh_button_explains_what_it_does(monkeypatch):
    at = _app(monkeypatch, LiveBackend({'analysis_status': 'PENDING', 'open': True, 'job': None}))
    btn = next(b for b in at.button if b.label == 'Làm mới')
    assert 'KIỂM TRA LẠI quyền dự án trên Plane' in btn.help and 'không gọi AI' in btn.help


PLAN = {'status': 'READY', 'conclusion': 'ACTION_PLAN',
        'claim': {'conclusion': 'ACTION_PLAN', 'work_item_id': 'w1', 'situation': 'Quá hạn do thiếu người.',
                  'recommended_option': 0,
                  'options': [{'title': 'Dời hạn và ưu tiên', 'steps': ['Thống nhất hạn mới'], 'evidence_refs': ['w1'],
                               'member_ids': [], 'proposal': {'operation': 'UPDATE_WORK_ITEM', 'work_item_id': 'w1',
                                                              'priority': 'urgent'}}]}}


def test_finished_analysis_appears_on_the_card_automatically(monkeypatch):
    """Store đã có kết quả READY (backend trả nội dung vì roster đồng bộ còn quyền) → thẻ tự hiện phương án và bật nút
    hành động, không cần Làm mới, không gọi lại list_alerts."""
    backend = LiveBackend({'analysis_status': 'READY', 'open': True, 'updated_at': '2026-12-04T05:00:00+00:00',
                           'job': {'state': 'SUCCEEDED', 'running': False}, 'analysis': PLAN})
    at = _app(monkeypatch, backend)
    text = _text(at)
    assert 'Đã phân tích · Đã lập phương án xử lý' in text and 'Dời hạn và ưu tiên' in text
    act = next(b for b in at.button if b.label.startswith('Lập phương án'))
    assert not act.disabled and backend.list_calls == 1


def test_reanalyze_disabled_while_job_waiting_or_running(monkeypatch):
    for job in ({'state': 'QUEUED', 'running': False}, {'state': 'RUNNING', 'running': True}):
        backend = LiveBackend({'analysis_status': 'PENDING', 'open': True, 'updated_at': ROW['updated_at'], 'job': job})
        at = _app(monkeypatch, backend)
        assert next(b for b in at.button if b.label == 'Phân tích lại').disabled


def test_revoked_project_hides_card_content(monkeypatch):
    class Revoked(LiveBackend):
        def alert_activity(self, token, *, alert_ids=None):
            act = super().alert_activity(token, alert_ids=alert_ids)
            return {**act, 'alerts': {}, 'revoked_projects': ['p1']}
    at = _app(monkeypatch, Revoked({}))
    text = _text(at)
    assert 'Quyền của bạn trên dự án này đã thay đổi' in text and 'Phân tích lại' not in [b.label for b in at.button]
