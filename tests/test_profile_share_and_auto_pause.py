"""(1) Dùng chung hồ sơ workspace (MCP get_workspace_members) trong một lượt xử lý; (2) tắt phân tích tự động không
chạy job tự động tồn đọng; (3) lưu chẩn đoán (answer_limitations, nguyên nhân LLM_UNAVAILABLE, log file). OFFLINE —
số đo Plane thật nằm trong báo cáo (scratchpad/ab_profile.py), không suy ra từ test này.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace as NS
from uuid import UUID

import httpx
import pytest

from plane import mcp_read_adapter as mcp
from plane.project_membership import CloudProjectMembership
from proactive.detectors import Finding
from proactive.service import AgentAnalyzer, ProactiveService
from proactive.store import AlertStore
from tests.test_plane_read_adapter import FakeSession
from tests.test_v3_wi032_adaptive_p06 import T0, FakeSync, mem, wi

P, Q, A, B, C, ROW = [str(UUID(int=n)) for n in range(1, 7)]


def _roster(members_by_project):
    def handle(request):
        pid = request.url.path.split('/')[-3]
        rows = [{'member_id': m, 'id': ROW, 'role': 'contributor'} for m in members_by_project[pid]]
        return httpx.Response(200, json={'data': rows, 'has_more': False, 'next_cursor': None})
    return CloudProjectMembership(workspace_slug='unit-team', api_key='unit-read',
                                  transport=httpx.MockTransport(handle))


def _profiles(*ids, active=True):
    return [{'id': i, 'display_name': i, 'is_active': active, 'is_bot': False, 'role': 15} for i in ids]


def _calls(session):
    return [c for c in session.calls if (c[0] if isinstance(c, tuple) else c) == 'get_workspace_members']


# ------------------------------------------------------------------ 1. dùng chung hồ sơ workspace


def test_profiles_shared_within_window_and_roster_still_read_fresh():
    roster = {P: [A, B], Q: [B, C]}
    session = FakeSession({'get_workspace_members': {'results': _profiles(A, B, C), 'total_count': 3}})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P, Q], project_member_source=_roster(roster)) as ad:
        r1 = ad.list_members(project_id=P, timeout_s=3)
        r2 = ad.list_members(project_id=Q, timeout_s=3)
        roster[P] = [A]                                       # roster đổi: lần đọc sau thấy NGAY (không cache roster)
        r3 = ad.list_members(project_id=P, timeout_s=3)
    assert r1.status == r2.status == r3.status == 'SUCCESS'
    assert len(_calls(session)) == 1                          # một lời gọi MCP cho cả lượt
    assert {m.member_id for m in r3.data.items} == {A}


def test_member_missing_from_shared_profiles_forces_a_fresh_profile_read():
    roster = {P: [A], Q: [C]}
    session = FakeSession({'get_workspace_members': _profiles(A)})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P, Q], project_member_source=_roster(roster)) as ad:
        assert ad.list_members(project_id=P, timeout_s=3).status == 'SUCCESS'
        session.responses['get_workspace_members'] = _profiles(A, C)     # thành viên mới trên workspace
        res = ad.list_members(project_id=Q, timeout_s=3)
    assert res.status == 'SUCCESS' and len(_calls(session)) == 2          # không báo profile_missing vì dữ liệu cũ


def test_active_bot_flags_still_checked_on_shared_profiles():
    session = FakeSession({'get_workspace_members': {'results': _profiles(A, B, active=False), 'total_count': 2}})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P, Q],
                                 project_member_source=_roster({P: [A], Q: [B]})) as ad:
        ad.list_members(project_id=P, timeout_s=3)
        res = ad.list_members(project_id=Q, timeout_s=3)
    assert len(_calls(session)) == 1
    assert res.status == 'SUCCESS' and all(m.status != 'active' or not m.eligible for m in res.data.items)


def test_failed_profile_read_is_never_shared_and_window_expires(monkeypatch):
    session = FakeSession({'get_workspace_members': ConnectionError('offline')})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P],
                                 project_member_source=_roster({P: [A]})) as ad:
        assert ad.list_members(project_id=P, timeout_s=3).status == 'INCOMPLETE'
        session.responses['get_workspace_members'] = _profiles(A)
        assert ad.list_members(project_id=P, timeout_s=3).status == 'SUCCESS'       # lỗi không bị dùng lại
        ad._profiles = ad._profiles._replace(started=ad._profiles.started - ad._profile_share_s - 1)
        assert ad.list_members(project_id=P, timeout_s=3).status == 'SUCCESS'
    assert len(_calls(session)) == 3


def test_share_can_be_disabled(monkeypatch):
    monkeypatch.setenv('TASKMATE_PROFILE_SHARE_S', '0')
    session = FakeSession({'get_workspace_members': _profiles(A)})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P],
                                 project_member_source=_roster({P: [A]})) as ad:
        ad.list_members(project_id=P, timeout_s=3)
        ad.list_members(project_id=P, timeout_s=3)
    assert len(_calls(session)) == 2


def test_partial_workspace_is_only_reusable_for_verified_project_members():
    rows = [dict(r, role_slug='owner') for r in _profiles(A, B)]
    session = FakeSession({'get_workspace_members': rows})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P, Q],
                                 project_member_source=_roster({P: [A], Q: [C]})) as ad:
        assert ad.list_members(project_id=P, timeout_s=3).status == 'SUCCESS'
        assert ad.workspace_member_roles_for(member_ids={A}, timeout_s=3).data == {A: 'owner'}
        assert len(_calls(session)) == 1
        session.responses['get_workspace_members'] = _profiles(B)
        assert ad.workspace_member_roles(timeout_s=3).status == 'INCOMPLETE'
        assert ad.list_members(project_id=Q, timeout_s=3).status == 'INCOMPLETE'
        session.responses['get_workspace_members'] = _profiles(C)
        assert ad.list_members(project_id=Q, timeout_s=3).status == 'SUCCESS'
        assert len(_calls(session)) == 4


def test_write_check_reloads_profiles_inside_share_window():
    session = FakeSession({'get_workspace_members': [dict(_profiles(A)[0], role_slug='owner')]})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P], project_member_source=_roster({P: [A]})) as ad:
        assert ad.list_members(project_id=P, timeout_s=3).read_complete
        session.responses['get_workspace_members'] = [dict(_profiles(A)[0], role_slug='member')]
        with ad.fresh_profile_scope():
            assert ad.list_members(project_id=P, timeout_s=3).read_complete
            assert ad.workspace_member_roles_for(member_ids={A}, timeout_s=3).data == {A: 'member'}
        assert len(_calls(session)) == 2


@pytest.mark.parametrize('short_owner', [True, False])
def test_overlapping_project_reads_keep_individual_deadlines(short_owner):
    entered = threading.Event()
    release = threading.Event()

    class SlowSession(FakeSession):
        async def call_tool(self, name, arguments=None):
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.005)
            return await super().call_tool(name, arguments)

    session = SlowSession({'get_workspace_members': _profiles(A, B)})
    with mcp.PlaneMCPReadAdapter(session, allowed_project_ids=[P, Q],
                                 project_member_source=_roster({P: [A], Q: [B]})) as ad, ThreadPoolExecutor(2) as pool:
        first = pool.submit(ad.list_members, project_id=P, timeout_s=0.4 if short_owner else 4)
        assert entered.wait(2)
        second = pool.submit(ad.list_members, project_id=Q, timeout_s=4 if short_owner else 0.15)
        short, long = (first, second) if short_owner else (second, first)
        try:
            assert short.result(2).error_code.value == 'TIMEOUT'
        finally:
            release.set()
        result = long.result(3)
        assert result.read_complete and {m.member_id for m in result.data.items} == ({B} if short_owner else {A})


# ------------------------------------------------------------------ 2. tắt tự động: không chạy job tự động tồn đọng


def _overdue_items():
    return [wi(1, assignee_ids=['m1'], due_date=(T0 - timedelta(days=2)).date().isoformat())]


class Env:
    def __init__(self, tmp_path):
        self.path = tmp_path / 'alerts.sqlite3'
        self.sync = FakeSync()
        self.t = T0
        self.calls = []
        self.open(auto=True)

    def open(self, *, auto):
        self.alerts = AlertStore(self.path, auto_analyze=auto)
        self.svc = ProactiveService(self.alerts, self.sync, workspace='ws', now=lambda: self.t,
                                    analyzer=self._analyze)

    def reopen(self, *, auto):
        self.alerts.close()
        self.open(auto=auto)

    def _analyze(self, alert):
        self.calls.append(alert['alert_id'])
        claim = {'conclusion': 'INSUFFICIENT_EVIDENCE', 'reason': 'AGENT_ABSTAINED'}
        return {'status': 'READY', 'conclusion': claim['conclusion'], 'claim': claim}

    def publish(self, gen, items):
        self.sync.publish(gen, items, [mem(1), mem(2), mem(3)])
        return self.svc.on_snapshot_published('p1', gen)

    def p01(self):
        return [a for a in self.alerts.list_alerts('ws', ['p1'], 'u') if a['rule'] == 'P01'][0]


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.alerts.close()


def test_legacy_auto_job_is_paused_when_auto_off_and_resumes_when_on(env):
    env.publish('g1', _overdue_items())                    # tự động bật: job tự động được tạo
    aid = env.p01()['alert_id']
    [job] = env.alerts.jobs(aid)
    assert job['state'] == 'QUEUED' and job['manual'] == 0
    env.reopen(auto=False)                                 # khởi động lại với TASKMATE_PROACTIVE_AUTO_ANALYZE=0
    assert env.svc.run_jobs() == [] and env.calls == []    # job tồn đọng KHÔNG chạy
    assert [j['state'] for j in env.alerts.jobs(aid)] == ['QUEUED']   # không xóa
    env.reopen(auto=True)                                  # bật lại → chạy tiếp như cũ
    env.svc.run_jobs()
    assert env.calls == [aid] and env.alerts.jobs(aid)[0]['state'] == 'SUCCEEDED'


def test_user_request_promotes_paused_job_without_creating_or_deleting_rows(env):
    env.publish('g1', _overdue_items())
    aid = env.p01()['alert_id']
    env.reopen(auto=False)
    ok, code, _ = env.alerts.request_reanalysis(aid, env.t)
    assert ok and code == 'QUEUED'
    [job] = env.alerts.jobs(aid)                            # cùng dòng job
    assert job['manual'] == 1
    env.svc.run_jobs()
    assert env.calls == [aid]


def test_backend_hides_paused_auto_job_so_card_offers_manual_request(env):
    from ui.agent_backend import AgentBackend
    env.publish('g1', _overdue_items())
    env.reopen(auto=False)
    a = env.p01()
    fake = NS(v3=NS(alerts=env.alerts))
    assert AgentBackend._alert_job(fake, a, env.t) is None
    env.alerts.request_reanalysis(a['alert_id'], env.t)
    assert AgentBackend._alert_job(fake, a, env.t)['state'] == 'QUEUED'


def test_alert_created_while_auto_off_remains_manual_after_restart(env):
    env.reopen(auto=False)
    env.publish('g1', _overdue_items())
    aid = env.p01()['alert_id']
    assert env.alerts.jobs(aid) == [] and env.p01()['analysis_status'] == 'PENDING'
    env.reopen(auto=True)
    env.publish('g2', _overdue_items())
    assert env.alerts.jobs(aid) == [] and env.p01()['analysis_status'] == 'PENDING'
    assert env.svc.run_jobs() == []
    assert env.alerts.request_reanalysis(aid, env.t)[:2] == (True, 'QUEUED')
    env.svc.run_jobs()
    assert env.calls == [aid]


def test_unchanged_analysed_alert_is_not_requeued(env):
    env.publish('g1', _overdue_items())
    env.svc.run_jobs()
    aid = env.p01()['alert_id']
    env.publish('g2', _overdue_items())
    assert [j['state'] for j in env.alerts.jobs(aid)] == ['SUCCEEDED']   # hành vi cũ giữ nguyên


def test_requeue_keeps_the_manual_flag(env):
    env.publish('g1', _overdue_items())
    aid = env.p01()['alert_id']
    env.reopen(auto=False)
    env.alerts.request_reanalysis(aid, env.t)
    job = env.alerts.claim_job(env.t)
    assert env.alerts.requeue_job(job, env.t)
    assert env.alerts.jobs(aid)[0]['manual'] == 1


# ------------------------------------------------------------------ 3. chẩn đoán


def test_failed_job_stores_llm_failure_category_and_limitations(env):
    env.publish('g1', _overdue_items())
    aid = env.p01()['alert_id']
    failure = {'status': 'FAILED', 'stop_reason': 'LLM_UNAVAILABLE', 'trace_id': 't1',
               'llm_failure': {'provider_error': 'TIMEOUT', 'http_status': None, 'attempts': 2, 'elapsed_ms': 30016}}
    env.svc.analyzer = lambda a: failure
    env.svc.run_jobs()
    [job] = env.alerts.jobs(aid)
    detail = json.loads(job['last_failure_json'])
    assert detail['llm_failure']['provider_error'] == 'TIMEOUT' and detail['stop_reason'] == 'LLM_UNAVAILABLE'


def test_analyzer_result_carries_answer_limitations_and_llm_failure():
    err = NS(code=NS(value='LLM_UNAVAILABLE'), details={'provider_error': 'RATE_LIMIT', 'http_status': 429,
                                                       'attempts': 2, 'elapsed_ms': 900})
    state = NS(observations=[], stop_reason=NS(value='LLM_UNAVAILABLE'), limit_kind=None, answer_text='',
               trace_id='t', answer_limitations=[], errors=[err])
    res = AgentAnalyzer(lambda: None)._result({'rule': 'P01', 'subject_id': 'w1', 'project_id': 'p1'}, state)
    assert res['status'] == 'FAILED' and res['llm_failure'] == {'provider_error': 'RATE_LIMIT', 'http_status': 429,
                                                                'attempts': 2, 'elapsed_ms': 900}
    state2 = NS(observations=[], stop_reason=NS(value='ANSWER_READ_ONLY'), limit_kind=None,
                answer_text='Còn lần đọc chưa xác minh', trace_id='t', answer_basis='BACKEND_UNVERIFIED_READ',
                answer_limitations=[{'tool': 'work_item_due_status', 'reason': 'NO_FULL_PROJECT_SEARCH'}],
                errors=[], answer_recommendation_id=None, plan_version=0, replan_count=0, tool_calls=[],
                observed_records={}, run_id='r')
    res2 = AgentAnalyzer(lambda: None)._result({'rule': 'P01', 'subject_id': 'w1', 'project_id': 'p1',
                                                'alert_id': 'a', 'evidence': {}}, state2)
    assert res2['answer_limitations'] == [{'tool': 'work_item_due_status', 'reason': 'NO_FULL_PROJECT_SEARCH'}]


def test_diagnostic_log_file_records_plane_read_failures(tmp_path):
    from ui.agent_backend import configure_diagnostic_log
    path = configure_diagnostic_log(tmp_path)
    try:
        logging.getLogger('runtime.wiring').warning('plane read list_members retry once after TIMEOUT')
        logging.getLogger('agent.graph').warning('llm unavailable stage=route provider_error=TIMEOUT')
        for h in logging.getLogger('plane').handlers:
            h.flush()
        text = path.read_text(encoding='utf-8')
        assert 'retry once after TIMEOUT' in text and 'provider_error=TIMEOUT' in text
        assert configure_diagnostic_log(tmp_path) == path
        assert sum(1 for h in logging.getLogger('agent').handlers if getattr(h, 'baseFilename', '') == str(path)) == 1
    finally:
        from ui import agent_backend
        for key in list(agent_backend._DIAG_HANDLERS):
            h = agent_backend._DIAG_HANDLERS.pop(key)
            for name in agent_backend.DIAGNOSTIC_LOGGERS:
                logging.getLogger(name).removeHandler(h)
            h.close()
