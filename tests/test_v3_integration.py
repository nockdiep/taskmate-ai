"""V3.2 tích hợp runtime/UI backend theo cờ (Plane MOCK, không LLM thật, không ghi Plane)."""
from __future__ import annotations

import pytest

from ui.agent_backend import AgentBackend

FLAGS = ('TASKMATE_CACHE_ENABLED', 'TASKMATE_SYNC_ENABLED', 'TASKMATE_PROACTIVE_ENABLED', 'TASKMATE_PLANNING_ENABLED',
         'TASKMATE_HTTP_POOL_ENABLED')


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    for f in FLAGS:
        monkeypatch.delenv(f, raising=False)
    for k in ('LLM_API_KEY', 'GEMINI_API_KEY', 'LLM_PROVIDER', 'LLM_MODEL', 'TASKMATE_WORKSPACE_MODE',
              'TASKMATE_PLANE_MODE', 'TASKMATE_UI_ACTORS_FILE'):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path / 'ui'))
    monkeypatch.setenv('TASKMATE_F03', 'off')
    return monkeypatch


def _login(b):
    opt = b.list_login_options()[0]
    return b.login_sandbox(opt.actors[0][0], opt.project.project_id), opt.project.project_id


def test_flags_off_runtime_is_v2(clean_env):
    b = AgentBackend.from_env()
    try:
        assert b.v3 is not None and not b.v3.any_enabled and b.v3.gateway is None
        assert 'analysis_plane' not in b.runtime.wiring and b.runtime.wiring['planning'] == 'OFF'
        assert b.runtime.runner.deps.plane is b.runtime.plane
        assert not b.alerts_enabled
    finally:
        b.close()


def test_flags_on_agent_reads_cache_but_f07_stays_fresh(clean_env):
    for f in ('TASKMATE_CACHE_ENABLED', 'TASKMATE_PROACTIVE_ENABLED', 'TASKMATE_PLANNING_ENABLED'):
        clean_env.setenv(f, '1')
    b = AgentBackend.from_env()
    try:
        v3 = b.v3
        assert v3.gateway is not None and b.runtime.runner.deps.plane is v3.gateway        # Agent/F03 → gateway
        assert b.runtime.revalidator is not None
        assert getattr(b.runtime.revalidator, 'plane', b.runtime.plane) is not v3.gateway  # F07 revalidate fresh
        assert b.runtime.runner.deps.limits.planning_enabled is True
        info = b.wiring_info()
        assert info['v3_cache'] == 'ON' and info['v3_proactive'] == 'ON' and info['planning'].startswith('ON')
        token, pid = _login(b)
        before = b.get_work_items_view(token)                                             # chưa snapshot → live
        assert not str(before.provenance).startswith('local_snapshot')
        out = v3.sync_service.sync_project(pid)
        assert out.status == 'PUBLISHED'
        from datetime import datetime, timedelta, timezone

        mock_now = datetime(2026, 11, 19, tzinfo=timezone.utc)
        clean_env.setattr(v3.gateway, '_now', lambda: mock_now)
        after = b.get_work_items_view(token)
        assert str(after.provenance).startswith('local_snapshot') and after.read_complete
        assert {i.work_item_id for i in after.items} == {i.work_item_id for i in before.items}
        # search/cycles/labels/states qua snapshot cache; list_members CỐ Ý lấy từ roster LIVE đã đọc khi kiểm quyền
        # (_work_items_view(roster=snap)) — tên/người giao được luôn theo quyền hiện hành, không thêm lời gọi.
        assert v3.gateway.stats['hit'] >= 4
        assert after.members == before.members and after.assignable_members == before.assignable_members

        clean_env.setattr(
            v3.gateway, '_now',
            lambda: mock_now + timedelta(seconds=601)
        )
        stale = b.get_work_items_view(token)
        assert not str(stale.provenance).startswith('local_snapshot')
        assert stale.read_complete
        assert v3.gateway.stats['stale'] >= 4
        assert v3.proactive.metrics['detect_runs'] == 1                                   # publish → detector
        assert b.alerts_enabled
    finally:
        b.close()


def test_interactive_gate_marks_chat_busy(clean_env):
    clean_env.setenv('TASKMATE_SYNC_ENABLED', '1')
    b = AgentBackend.from_env()
    try:
        seen = []
        orig = b.runtime.runner.start_turn.__wrapped__ if hasattr(b.runtime.runner.start_turn, '__wrapped__') else None
        assert orig is None
        gate = b._gate
        with gate:
            seen.append(gate.busy())
        seen.append(gate.busy())
        assert seen == [True, False]
        assert b.v3.sync_service.interactive_busy == gate.busy
    finally:
        b.close()


def test_alerts_page_renders_when_enabled(clean_env, tmp_path):
    from streamlit.testing.v1 import AppTest

    from proactive.detectors import Finding
    from ui.views import common

    clean_env.setenv('TASKMATE_PROACTIVE_ENABLED', '1')
    clean_env.setenv(common.BACKEND_ENV, 'agent')
    holder = {}
    b = AgentBackend.from_env()
    holder['b'] = b
    try:
        b.v3.alerts.upsert_findings(b.v3.workspace, 'p-x', 'g1',
                                    [Finding('P02', 'w1', 'MEDIUM', 'Chưa có người phụ trách: X', {'a': 1}, ('w1',), 'f')],
                                    __import__('datetime').datetime.now(__import__('datetime').timezone.utc))
        b.list_alerts = lambda token, **kw: {'alerts': b.v3.alerts.list_alerts(b.v3.workspace, ['p-x'], 'm'),
                                             'projects': {'p-x': 'Dự án X'}}
        clean_env.setattr(AgentBackend, 'from_env', classmethod(lambda cls: holder['b']))
        common.get_backend.clear()

        clean_env.setattr(
            b,
            'alert_activity',
            lambda token, **kwargs: {}
        )

        def page():
            import streamlit as st
            from ui.views import alerts, common

            st.session_state[common.MEMBER_TOKEN_KEY] = 'test-member-token'
            alerts.render()
        at = AppTest.from_function(page, default_timeout=30).run()
        assert not at.exception
        text = '\n'.join(m.value for m in at.markdown)

        html = '\n'.join(
            str(getattr(m, 'value', ''))
            for m in at.get('html')
        )

        assert 'Chưa phân công' in text + html
        assert '**X**' in text
        assert {btn.label for btn in at.button} >= {'Tạo đề xuất phân công', 'Phân tích lại', 'Đã đọc', 'Ẩn'}
    finally:
        common.get_backend.clear()
        b.close()


def test_ui_page_reads_make_background_sync_yield(clean_env):
    clean_env.setenv('TASKMATE_CACHE_ENABLED', '1')
    clean_env.setenv('TASKMATE_SYNC_ENABLED', '1')
    b = AgentBackend.from_env()
    try:
        token, _ = _login(b)
        seen = []
        original = b._work_items_view

        def during(*a, **kw):                      # đang dựng trang Work Items cho người dùng
            seen.append(b._gate.busy())
            seen.append([o.error_code for o in b.v3.sync_service.run_cycle()])
            return original(*a, **kw)
        b._work_items_view = during
        b.get_work_items_view(token)
        assert seen[0] is True
        assert seen[1] in ([], ['INTERACTIVE_BUSY'] * len(seen[1]))     # không bắt đầu chu kỳ sync mới
        assert b._gate.busy() is False                                    # xong trang → nền được chạy tiếp
    finally:
        b.close()


def test_alert_listing_reuses_recent_verified_scope_but_actions_reverify_live():
    from types import SimpleNamespace as NS

    from ui.agent_backend import AgentBackend
    calls = []
    fake = NS(alerts_enabled=True, VERIFIED_SCOPE_TTL_S=60.0, _member=lambda tok: NS(member_id='m1'),
              list_my_projects=lambda tok: calls.append(tok) or NS(projects=[NS(project_id='p1', name='Dự án 1')]))
    fake._remember_scope = lambda mid, scope: AgentBackend._remember_scope(fake, mid, scope)
    rec, scope = AgentBackend._alert_scope(fake, 't', for_view=True)            # chưa có phạm vi đã kiểm → đọc live
    assert scope == {'p1': 'Dự án 1'} and calls == ['t']
    fake._remember_scope('m1', scope)                                            # như sau đăng nhập / tổng quan
    assert AgentBackend._alert_scope(fake, 't', for_view=True)[1] == scope and calls == ['t']   # xem: không đọc lại
    AgentBackend._alert_scope(fake, 't')                                         # thao tác: luôn kiểm live
    assert calls == ['t', 't']
    fake._verified_scopes['m1'] = (fake._verified_scopes['m1'][0] - 61, scope)   # quá TTL → đọc live lại
    AgentBackend._alert_scope(fake, 't', for_view=True)
    assert calls == ['t', 't', 't']
