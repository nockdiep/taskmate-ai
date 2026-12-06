"""WI-03.3 — trang Cảnh báo: tách detector / phân tích AI, trạng thái theo backend, chỉ hiển thị claim đã kiểm chứng."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from ui.views import alerts as view

NOW = datetime(2026, 12, 3, 3, 0, tzinfo=timezone.utc)
EVIL = '<img src=x onerror=alert(1)>**đậm**'

STAFFING = {
    'status': 'READY', 'conclusion': 'STAFFING_RECOMMENDATION', 'answer': 'văn bản backend',
    'evidence_refs': ['wi-103', 'rec-1', 'wi-102'], 'tools': ['get_work_item', 'recommend_assignees'],
    'claim': {'conclusion': 'STAFFING_RECOMMENDATION', 'work_item_id': 'wi-103', 'recommendation_id': 'rec-1',
              'member_ids': ['mem-linh'], 'f03_data_complete': False, 'f03_limitations': ['thiếu lịch sử'],
              'facts': {'work_item_id': 'wi-103', 'title': EVIL, 'state_group': 'backlog', 'assignee_ids': []},
              'candidates': [{'member_id': 'mem-linh', 'display_name': 'Lê Thùy Linh', 'rank': 1,
                              'fit_level': 'HIGH', 'evidence': ['wi-102']}]},
}
ABSTAIN = {'status': 'READY', 'conclusion': 'INSUFFICIENT_EVIDENCE', 'evidence_refs': [], 'tools': [],
           'claim': {'conclusion': 'INSUFFICIENT_EVIDENCE', 'reason': 'RECOMMENDATION_NOT_VERIFIABLE',
                     'requested_conclusion': 'OTHER_RECOMMENDATION'}}


def alert(aid='a1', **kw):
    base = {'alert_id': aid, 'project_id': 'p1', 'project_name': 'Dự án Web', 'rule': 'P02', 'severity': 'MEDIUM',
            'title': f'Chưa có người phụ trách: {EVIL}', 'subject_id': 'wi-103', 'fingerprint': 'fp',
            'evidence': {'evidence': {'assignee_ids': []}}, 'analysis_status': 'PENDING', 'analysis': None,
            'snapshot_as_of': NOW, 'read_at': None, 'analysis_job': None}
    return {**base, **kw}


def job(state, *, running=False, code=None, at=NOW + timedelta(minutes=30)):
    return {'state': state, 'running': running, 'next_attempt_at': at, 'attempts': 1, 'safe_error_code': code}


# ------------------------------------------------------------------ analysis_state: trạng thái từ backend


@pytest.mark.parametrize('row, key, label', [
    (alert(analysis_status='READY', analysis=STAFFING), 'READY', 'Đã phân tích · Gợi ý nhân sự (đã kiểm chứng)'),
    (alert(analysis_status='READY', analysis=ABSTAIN), 'ABSTAIN', 'Đã phân tích · Chưa đủ bằng chứng'),
    (alert(analysis_status='STALE', analysis=STAFFING, analysis_job=job('QUEUED')), 'PENDING', 'Chờ phân tích'),
    (alert(analysis_status='STALE', analysis=STAFFING), 'STALE', 'Dữ liệu đã thay đổi'),
    (alert(analysis_status='PENDING', analysis_job=job('RUNNING', running=True)), 'RUNNING', 'Đang phân tích'),
    (alert(analysis_status='PENDING', analysis_job=job('QUEUED')), 'PENDING', 'Chờ phân tích'),
    (alert(analysis_status='PENDING', analysis_job=job('RUNNING', running=False)), 'PENDING', 'Chờ phân tích'),
    (alert(analysis_status='FAILED', analysis=STAFFING, analysis_job=job('FAILED', code='UNGROUNDED_CLAIM')),
     'FAILED', 'Phân tích thất bại'),
    (alert(analysis_status='SKIPPED', analysis={'status': 'SKIPPED', 'reason': 'BACKGROUND_AGENT_DISABLED'}),
     'SKIPPED', 'Chưa phân tích bằng AI'),
])
def test_analysis_state_follows_backend(row, key, label):
    s = view.analysis_state(row)
    assert (s['key'], s['label']) == (key, label)


def test_abstain_is_not_success_and_shows_backend_reason():
    s = view.analysis_state(alert(analysis_status='READY', analysis=ABSTAIN))
    assert s['tone'] != 'green' and 'chưa kiểm chứng được' in s['note']


def test_stale_reports_requeue_from_job_not_guess():
    queued = view.analysis_state(alert(analysis_status='STALE', analysis=STAFFING, analysis_job=job('QUEUED')))
    running = view.analysis_state(alert(analysis_status='STALE', analysis_job=job('RUNNING', running=True)))
    none = view.analysis_state(alert(analysis_status='STALE', analysis=STAFFING))
    assert queued['label'] == 'Chờ phân tích' and 'Sớm nhất' in queued['note'] and '03/12/2026' in queued['note']
    assert running['label'] == 'Đang phân tích' and 'không còn hiện hành' in running['note']
    assert 'Chưa có lịch phân tích lại' in none['note']


def test_failed_reason_only_from_backend_code():
    known = view.analysis_state(alert(analysis_status='FAILED', analysis_job=job('FAILED', code='UNGROUNDED_CLAIM')))
    odd = view.analysis_state(alert(analysis_status='FAILED', analysis_job=job('FAILED', code='<b>X_Y</b>')))
    bare = view.analysis_state(alert(analysis_status='FAILED'))
    assert 'không kiểm chứng được' in known['note']
    assert '<b>' not in odd['note'] and '<b>X_Y</b>' in unescape(odd['note'])   # mã lạ: nguyên văn, đã escape
    assert bare['note'] == ''                                         # không có mã → không tự dựng lý do


@pytest.mark.parametrize('row', [
    {'alert_id': 'old', 'project_id': 'p1', 'rule': 'P02', 'severity': 'LOW', 'title': 't', 'subject_id': 'w',
     'analysis_status': 'READY', 'analysis': {'status': 'READY', 'answer': 'wi-103 giao cho mem-x', 'tools': []}},
    alert(analysis_status='READY', analysis={'status': 'READY', 'conclusion': 'STAFFING_RECOMMENDATION'}),
    alert(analysis_status='READY', analysis=None),
])
def test_legacy_ready_without_verified_claim_not_shown_as_recommendation(row):
    s = view.analysis_state(row)
    assert s['key'] == 'READY_LEGACY' and s['tone'] == 'gray'


def test_claim_html_escapes_plane_and_f03_data():
    html = view.claim_html({**STAFFING, 'claim': {**STAFFING['claim'], 'candidates': [
        {**STAFFING['claim']['candidates'][0], 'display_name': EVIL}]}})
    assert '<img' not in html and '**' not in html
    # Ứng viên hiển thị bằng TÊN (đã escape) thay vì UUID; bằng chứng F03 và giới hạn dữ liệu vẫn hiện.
    assert '&#60;img' in html and 'mem-linh' not in html
    assert 'wi-102' in html and 'thiếu lịch sử' in html


# ------------------------------------------------------------------ render trang (AppTest, backend giả)


class FakeBackend:
    alerts_enabled = True

    def __init__(self, rows):
        self.rows = rows

    def list_alerts(self, token, **kw):
        return {'alerts': self.rows, 'projects': {'p1': 'Dự án Web'}}


def _render(monkeypatch, rows):
    from streamlit.testing.v1 import AppTest

    from ui.views import common
    monkeypatch.setattr(common, 'get_backend', lambda: FakeBackend(rows))

    def page():
        from ui.views import alerts
        alerts.render()
    at = AppTest.from_function(page, default_timeout=30).run()
    assert not at.exception
    raw = '\n'.join([m.value for m in at.markdown] + [c.value for c in at.caption])
    assert not re.search(r'(?<!\\)<img', raw)      # dữ liệu Plane/F03 không thành thẻ HTML thật (\< = đã escape)
    return at, unescape(raw)                       # so nội dung hiển thị; thẻ thô đã kiểm trên chuỗi gốc


def test_page_ready_shows_verified_staffing_and_detector_separately(monkeypatch):
    at, text = _render(monkeypatch, [alert(analysis_status='READY', analysis=STAFFING)])
    # Bố cục mới: tình trạng (detector) tách khỏi phân tích AI; khuyến nghị đã kiểm chứng + nút hành động theo loại.
    assert 'Tình trạng thực tế và nguyên nhân cảnh báo' in text and 'Phân tích AI' in text
    assert 'Gợi ý nhân sự (đã kiểm chứng)' in text and 'Lê Thùy Linh' in text and 'Người duyệt quyết định' in text
    act = at.button(key='tm_al_act_a1')
    assert act.label == 'Tạo đề xuất phân công' and not act.disabled
    assert 'văn bản backend' not in text                            # không dùng văn bản tự do làm nội dung


def test_page_stale_and_failed_hide_previous_recommendation(monkeypatch):
    rows = [alert('s', analysis_status='STALE', analysis=STAFFING, analysis_job=job('QUEUED')),
            alert('f', analysis_status='FAILED', analysis=STAFFING, analysis_job=job('FAILED', code='LEASE_EXPIRED'))]
    at, text = _render(monkeypatch, rows)
    assert 'Dữ liệu đã thay đổi' in text and 'không còn hiện hành' in text
    assert 'Phân tích thất bại' in text and 'quá thời gian' in text
    assert 'Lê Thùy Linh' not in text                                 # kết quả cũ không hiển thị như hiện hành
    assert at.button(key='tm_al_act_s').disabled and at.button(key='tm_al_act_f').disabled


def test_page_abstain_and_legacy_rows(monkeypatch):
    legacy = {'alert_id': 'old', 'project_id': 'p1', 'rule': 'P02', 'severity': 'LOW', 'title': 'Cũ',
              'subject_id': 'w9', 'analysis_status': 'READY',
              'analysis': {'status': 'READY', 'answer': 'giao cho mem-x ngay', 'tools': []}}
    at, text = _render(monkeypatch, [alert(analysis_status='READY', analysis=ABSTAIN), legacy])
    assert 'Chưa đủ bằng chứng' in text and 'Khuyến nghị khác' in text
    assert 'Đã phân tích (định dạng cũ)' in text and 'mem-x' not in text
    assert at.button(key='tm_al_act_old').disabled                   # chưa có khuyến nghị kiểm chứng → không lập
    for aid in ('a1', 'old'):                                         # vẫn có Phân tích lại / Đã đọc / Ẩn
        assert {at.button(key=f'tm_al_{k}_{aid}').label for k in ('re', 'read', 'hide')} == {
            'Phân tích lại', 'Đã đọc', 'Ẩn'}


def test_backend_alert_job_reads_current_fingerprint_job(tmp_path):
    from types import SimpleNamespace as NS

    from proactive.detectors import Finding
    from proactive.store import AlertStore
    from ui.agent_backend import AgentBackend
    store = AlertStore(tmp_path / 'a.sqlite3')
    try:
        f = Finding('P07', 'w1', 'LOW', 't', {}, ('w1',), 'fp1')
        store.upsert_findings('ws', 'p1', 'g1', [f], NOW)
        a = store.list_alerts('ws', ['p1'], 'm')[0]
        fake = NS(v3=NS(alerts=store))
        assert AgentBackend._alert_job(fake, a, NOW)['state'] == 'QUEUED'
        store.claim_job(NOW, lease_s=60)
        assert AgentBackend._alert_job(fake, a, NOW)['running'] is True
        assert AgentBackend._alert_job(fake, a, NOW + timedelta(seconds=61))['running'] is False   # lease hết hạn
        assert AgentBackend._alert_job(fake, {**a, 'fingerprint': 'khac'}, NOW) is None             # job fp cũ
    finally:
        store.close()


# ------------------------------------------------------------------ tải một lần, lọc tại chỗ, tên thay UUID


class CountingBackend(FakeBackend):
    def __init__(self, rows, projects):
        super().__init__(rows)
        self.projects = projects
        self.calls = 0
        self.scopes = []
        self.live_groups = None

    def list_alerts(self, token, **kw):
        self.calls += 1
        self.scopes.append(kw.get('project_id'))
        return {'alerts': self.rows, 'projects': self.projects}

    def alert_activity(self, token, *, alert_ids=None):
        return self.live_groups or {}


def _app(monkeypatch, backend):
    from streamlit.testing.v1 import AppTest

    from ui.views import common
    monkeypatch.setattr(common, 'get_backend', lambda: backend)

    def page():
        from ui.views import alerts
        alerts.render()
    return AppTest.from_function(page, default_timeout=30).run()


def test_sidebar_scope_controls_cards_stats_and_live_updates(monkeypatch):
    from types import SimpleNamespace

    from streamlit.testing.v1 import AppTest

    from ui.views import common

    rows = [alert(alert_id='a1', project_id='p1', rule='P01', snapshot_as_of=NOW + timedelta(hours=1)),
            alert(alert_id='a2', project_id='p2', rule='P07', snapshot_as_of=NOW),
            alert(alert_id='a3', project_id='p2', rule='P01', snapshot_as_of=NOW)]
    backend = CountingBackend(rows, {'p1': 'Dự án Web', 'p2': 'MiniShop'})
    backend.whoami = lambda token: SimpleNamespace(project_id=token, project_name=backend.projects[token])
    monkeypatch.setattr(common, 'get_backend', lambda: backend)

    def page():
        import streamlit as st
        from ui.views import alerts, common

        def switch():
            common.clear_ui_session()
            if selected := st.session_state['test_sidebar_scope']:
                st.session_state[common.TOKEN_KEY] = selected

        st.sidebar.selectbox('Dự án', ['', 'p2'], key='test_sidebar_scope', on_change=switch)
        alerts.render()

    at = AppTest.from_function(page, default_timeout=30).run()

    def check(*ids):
        assert not at.exception, at.exception
        assert {b.key for b in at.button if (b.key or '').startswith('tm_al_act_')} == {
            f'tm_al_act_{alert_id}' for alert_id in ids
        }
        assert at.metric[0].value == str(len(ids))

    check('a1', 'a2', 'a3')
    at.sidebar.selectbox[0].set_value('p2').run()
    check('a2', 'a3')
    assert f'Đồng bộ dữ liệu Plane gần nhất: {view._tz_time(NOW)}' in [c.value for c in at.caption]
    at.selectbox(key='tm_al_rule').set_value('P01').run()
    check('a3')
    backend.live_groups = {'groups': rows + [alert(alert_id='a4', project_id='p2', rule='P01')],
                           'content_projects': ['p1', 'p2'],
                           'analyzing': [{'alert_id': 'a1', 'project_id': 'p1', 'title': 'Outside scope'}]}
    at.run()
    check('a3', 'a4')
    assert not any('Outside scope' in m.value for m in at.markdown)
    at.sidebar.selectbox[0].set_value('').run()
    check('a1', 'a3', 'a4')
    assert backend.scopes == [None, 'p2', None]
    assert 'tm_al_refresh' not in [b.key for b in at.button]   # không còn nút Làm mới: trang tự cập nhật


def test_member_names_replace_uuids_on_card(monkeypatch):
    row = alert(alert_id='a1', subject_id='11111111-aaaa', rule='P03',
                evidence={'evidence': {'assignee_ids': ['22222222-bbbb']}},
                member_names={'11111111-aaaa': 'Nguyễn Văn A', '22222222-bbbb': 'Trần Thị B'})
    at = _app(monkeypatch, CountingBackend([row], {'p1': 'Dự án Web'}))
    text = '\n'.join([m.value for m in at.markdown] + [c.value for c in at.caption])
    assert 'Trần Thị B' in text
    assert '11111111-aaaa' not in text and '22222222-bbbb' not in text


def test_empty_scope_and_no_alerts_render_a_message_not_blank(monkeypatch):
    at = _app(monkeypatch, CountingBackend([], {}))
    assert not at.exception and 'Chưa xác minh được dự án' in '\n'.join(m.value for m in at.markdown)
    at = _app(monkeypatch, CountingBackend([], {'p1': 'Dự án Web'}))
    assert 'Không có cảnh báo' in '\n'.join(m.value for m in at.markdown)
