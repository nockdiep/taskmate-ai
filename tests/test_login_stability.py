"""Login stability fix (OFFLINE: Plane MOCK + REST v2 roster giả, không ghi Plane, không LLM).

1. Retry theo NGUYÊN NHÂN trong PlaneReadSnapshotBridge: INCOMPLETE tạm thời → COMPLETE; TIMEOUT → thành công; 429 tôn
   trọng Retry-After (chờ nếu còn ngân sách, không thì dừng và giữ nguyên nhân); 401/403 và dữ liệu thiếu kéo dài → không
   retry mù; INCOMPLETE không rõ nguyên nhân → không retry.
2. Nguyên nhân đi từ REST/MCP tới backend: thông điệp + details phân biệt 429 / 401 / 403 / timeout / dữ liệu thiếu.
3. Luồng đăng nhập: đọc trước dự án đã thấy thành viên, cấp phiên ngay khi có bằng chứng; Dashboard tải SAU và dùng lại
   roster vừa đọc; quyền từng dự án vẫn xác minh riêng.
4. Đăng nhập thất bại → hiển thị lỗi → thử lại thành công (backend và UI, không tải lại trang).
5. Đăng nhập khi worker nền đang đọc Plane; telemetry đo discovery/roster/profile join/overview.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timezone
from types import SimpleNamespace as NS

import httpx
import pytest

from plane import telemetry
from plane.read_failure import ReadFailure, from_status, parse_retry_after
from runtime.wiring import PlaneReadSnapshotBridge
from shared.contracts import ToolResult
from shared.models import ErrorCode, MemberSummary, PaginatedResult
from tests.agent_doubles import ScriptedLLM
from tests.test_workspace_multiproject import DEV, M4, OWNER_M, SBX
from tests.test_workspace_plane_roles import Env
from ui.demo_backend import BackendError

NOW = datetime.now(timezone.utc)


# ------------------------------------------------------------------ 1. retry theo nguyên nhân (bridge)


def _ok():
    m = MemberSummary(member_id=OWNER_M, project_id=SBX, display_name='o', status='active', role='project:admin', fetched_at=NOW,
                      eligible=True)
    page = PaginatedResult[MemberSummary](items=[m], complete=True, next_cursor=None, fetched_at=NOW)
    return ToolResult(tool_name='list_members', call_id='c', status='SUCCESS', data=page, read_complete=True,
                      observed_at=NOW)


def _incomplete(reason=None, code=None, retry_after=None):
    return ToolResult(tool_name='list_members', call_id='c', status='INCOMPLETE', data=None, read_complete=False,
                      error_code=ErrorCode.PAGINATION_INCOMPLETE, failure_reason=reason, cause_code=code,
                      retry_after_s=retry_after, observed_at=NOW)


def _error(code, retry_after=None):
    return ToolResult(tool_name='list_members', call_id='c', status='ERROR', read_complete=False, error_code=code,
                      failure_reason=code.value.lower(), cause_code=code, retry_after_s=retry_after, observed_at=NOW)


class Scripted:
    def __init__(self, *results):
        self.results = list(results)
        self.calls: list[float] = []

    def list_members(self, *, project_id, timeout_s, page_cursor=None):
        self.calls.append(timeout_s)
        return self.results.pop(0)


def _bridge(*results, timeout_s=10.0):
    plane = Scripted(*results)
    b = PlaneReadSnapshotBridge(plane, SBX, timeout_s=timeout_s)
    slept: list[float] = []
    b._sleep = slept.append
    return b, plane, slept


@pytest.mark.parametrize('first', [
    _incomplete('http_503', ErrorCode.UPSTREAM_ERROR),                   # roster REST 5xx
    _incomplete('timeout', ErrorCode.TIMEOUT),                           # roster REST timeout
    _incomplete('workspace_members_timeout', ErrorCode.TIMEOUT),         # MCP profile join chậm
    _incomplete('profile_missing', ErrorCode.PAGINATION_INCOMPLETE),     # hồ sơ workspace chưa khớp roster
    _error(ErrorCode.TIMEOUT),
])
def test_transient_failure_is_retried_once_and_completes(first):
    b, plane, _ = _bridge(first, _ok())
    page = b.list_members()
    assert page.complete and len(plane.calls) == 2 and b.failure() is None


def test_rate_limit_waits_for_retry_after_when_budget_allows():
    b, plane, slept = _bridge(_incomplete('http_429', ErrorCode.RATE_LIMITED, retry_after=2.0), _ok())
    assert b.list_members().complete
    assert slept == [2.0] and len(plane.calls) == 2


def test_rate_limit_with_retry_after_beyond_budget_stops_and_keeps_cause():
    b, plane, slept = _bridge(_incomplete('http_429', ErrorCode.RATE_LIMITED, retry_after=30.0))
    page = b.list_members()
    assert not page.complete and slept == [] and len(plane.calls) == 1             # không chờ, không retry mù
    f = b.failure()
    assert f.code == ErrorCode.RATE_LIMITED and f.retry_after_s == 30.0


@pytest.mark.parametrize('first, code', [
    (_incomplete('http_401', ErrorCode.AUTH_FAILED), ErrorCode.AUTH_FAILED),
    (_incomplete('http_403', ErrorCode.FORBIDDEN), ErrorCode.FORBIDDEN),
    (_incomplete('inconsistent_cursor', ErrorCode.PAGINATION_INCOMPLETE), ErrorCode.PAGINATION_INCOMPLETE),
    (_incomplete('profile_flags_missing', ErrorCode.PAGINATION_INCOMPLETE), ErrorCode.PAGINATION_INCOMPLETE),
    (_incomplete(), ErrorCode.PAGINATION_INCOMPLETE),                       # không rõ nguyên nhân
])
def test_auth_and_persistent_data_failures_are_not_retried(first, code):
    b, plane, _ = _bridge(first)
    assert not b.list_members().complete and len(plane.calls) == 1
    assert b.failure().code == code


def test_persistent_transient_failure_gives_up_after_one_retry_within_budget():
    b, plane, _ = _bridge(_incomplete('timeout', ErrorCode.TIMEOUT), _incomplete('timeout', ErrorCode.TIMEOUT))
    assert not b.list_members().complete and len(plane.calls) == 2
    assert b.failure().reason == 'timeout'


def test_shared_deadline_caps_each_read():
    plane = Scripted(_ok())
    b = PlaneReadSnapshotBridge(plane, SBX, timeout_s=10.0, deadline=time.monotonic() + 2.0)
    assert b.list_members().complete and plane.calls[0] <= 2.0 * 0.6 + 0.01        # phần còn lại của ngân sách chung


def test_retry_after_parsing_and_status_mapping():
    assert parse_retry_after('7') == 7.0 and parse_retry_after('9999') == 60.0 and parse_retry_after('x') is None
    assert parse_retry_after('Wed, 21 Oct 2015 07:28:00 GMT') == 0.0               # đã qua → 0
    assert from_status(429, {'Retry-After': '5'}) == ReadFailure('http_429', ErrorCode.RATE_LIMITED, 5.0)
    assert from_status(401, {}).code == ErrorCode.AUTH_FAILED and not from_status(401, {}).transient
    assert from_status(403, {}).code == ErrorCode.FORBIDDEN and from_status(502, {}).transient


# ------------------------------------------------------------------ 2–5. luồng đăng nhập (Env Plane giả)


class Faults:
    """Lỗi roster REST v2 theo kịch bản cho từng project: plan (dùng một lần) hoặc persist (kéo dài)."""

    def __init__(self):
        self.plan: dict[str, list] = {}
        self.persist: dict[str, httpx.Response] = {}


@pytest.fixture
def env(tmp_path, monkeypatch):
    import runtime.wiring as wiring
    from tests.test_workspace_plane_roles import PlaneState
    slept: list[float] = []
    monkeypatch.setattr(wiring, '_retry_sleep', lambda s: slept.append(s))            # Retry-After không chờ thật
    faults = Faults()
    real = PlaneState.handler

    def handler(self, request):
        pid = request.url.path.split('/')[-3]
        if pid in faults.persist:
            self.requests.append((pid, 'fault'))
            return faults.persist[pid]
        if faults.plan.get(pid):
            self.requests.append((pid, 'fault'))
            return faults.plan[pid].pop(0)
        return real(self, request)
    monkeypatch.setattr(PlaneState, 'handler', handler)
    e = Env(tmp_path, ScriptedLLM([]))
    e.faults = faults
    e.slept = slept
    yield e
    e.backend.close()


def _roster_pids(env):
    return [pid for pid, _ in env.state.requests]


def test_login_reads_the_project_where_member_was_seen_first_and_grants_immediately(env):
    b = env.backend
    assert OWNER_M in {m.member_id for m in b.list_login_members().members}
    env.state.requests.clear()
    token = b.login_member(OWNER_M)
    assert b.whoami_member(token).member_id == OWNER_M
    assert set(_roster_pids(env)) == {sorted({SBX, DEV})[0]} or len(set(_roster_pids(env))) == 1   # MỘT dự án
    tel = b.login_telemetry[-1]
    assert tel['stage'] == 'login' and tel['granted'] and tel['read'] == 1
    # Dashboard SAU đăng nhập: dùng lại roster vừa đọc, chỉ đọc dự án còn lại; quyền từng dự án vẫn xác minh
    read_at_login = set(_roster_pids(env))
    env.state.requests.clear()
    overview = b.workspace_overview_views(token)
    assert {e.project.project_id for e in overview.entries} == {SBX, DEV}
    assert not read_at_login & set(_roster_pids(env))
    assert b.login_telemetry[-1]['stage'] == 'overview' and b.login_telemetry[-1]['reused'] == 1
    # Handoff chỉ dùng MỘT lần: lần tải sau đọc lại đầy đủ
    env.state.requests.clear()
    b.workspace_overview_views(token)
    assert set(_roster_pids(env)) == {SBX, DEV}


def test_first_overview_completes_slow_live_roster_without_duplicate_reads(env, monkeypatch):
    import runtime.wiring as wiring

    b = env.backend
    b.list_login_members()
    env.state.requests.clear()
    token = b.login_member(OWNER_M)
    [remaining_project] = {SBX, DEV} - set(_roster_pids(env))
    read_members = env.read.list_members
    calls = []
    elapsed = 0.0
    monkeypatch.setattr(wiring, 'time', NS(monotonic=lambda: time.monotonic() + elapsed))

    def cold_roster(*, project_id, timeout_s, **kwargs):
        nonlocal elapsed
        calls.append(project_id)
        elapsed += min(timeout_s, 9.0)  # REST membership plus workspace profile lookup
        if timeout_s < 9.0:
            return _error(ErrorCode.TIMEOUT)
        return read_members(project_id=project_id, timeout_s=timeout_s, **kwargs)

    monkeypatch.setattr(env.read, 'list_members', cold_roster)
    overview = b.workspace_overview_views(token)
    assert not overview.unverified
    assert {entry.project.project_id for entry in overview.entries if entry.view.read_complete} == {SBX, DEV}
    assert calls == [remaining_project]


def test_transient_roster_incomplete_at_login_is_retried_and_succeeds(env):
    b = env.backend
    env.faults.plan[SBX] = [httpx.Response(503, headers={'Retry-After': '1'})]
    env.faults.plan[DEV] = [httpx.Response(503, headers={'Retry-After': '1'})]
    token = b.login_member(OWNER_M)
    assert b.whoami_member(token).member_id == OWNER_M
    assert 1.0 in env.slept                                                          # Retry-After được tôn trọng


def test_rate_limit_beyond_budget_reports_cause_and_retry_after(env):
    b = env.backend
    for pid in (SBX, DEV):
        env.faults.persist[pid] = httpx.Response(429, headers={'Retry-After': '45'})
    with pytest.raises(BackendError) as e:
        b.login_member(OWNER_M)
    err = e.value.error
    assert err.code == ErrorCode.PAGINATION_INCOMPLETE and '429' in err.safe_message and '45 giây' in err.safe_message
    assert err.details == {'cause': 'RATE_LIMITED', 'reason': 'http_429', 'retry_after_s': 45.0}
    assert env.slept == []                                                           # không chờ quá ngân sách


@pytest.mark.parametrize('status, cause, text', [(401, 'AUTH_FAILED', '401'), (403, 'FORBIDDEN', '403')])
def test_token_rejected_is_reported_and_not_retried(env, status, cause, text):
    b = env.backend
    for pid in (SBX, DEV):
        env.faults.persist[pid] = httpx.Response(status)
    with pytest.raises(BackendError) as e:
        b.login_member(OWNER_M)
    assert e.value.error.details['cause'] == cause and text in e.value.error.safe_message
    assert len(_roster_pids(env)) == 2                                               # mỗi dự án đúng một lần


def test_persistent_missing_data_fails_closed_with_reason_then_retry_succeeds(env):
    b = env.backend
    env.state.broken_roster.update({SBX, DEV})                                       # cursor mâu thuẫn kéo dài
    with pytest.raises(BackendError) as e:
        b.login_member(OWNER_M)
    assert 'chưa đầy đủ' in e.value.error.safe_message
    assert e.value.error.details['reason'] == 'inconsistent_cursor'
    env.state.broken_roster.clear()                                                  # Plane trở lại bình thường
    assert b.whoami_member(b.login_member(OWNER_M)).member_id == OWNER_M             # thử lại, không cần tải lại


def test_removed_member_is_still_denied_even_if_seen_in_the_display_list(env):
    b = env.backend
    assert M4 in {m.member_id for m in b.list_login_members().members}              # Project Admin của DEV
    del env.state.roles[DEV][M4]
    with pytest.raises(BackendError) as e:
        b.login_member(M4)
    assert e.value.error.code == ErrorCode.NOT_FOUND                                 # gợi ý không cấp quyền


def test_login_while_background_workers_read_plane(env):
    b = env.backend
    stop = threading.Event()
    reads = []

    def sync_worker():
        while not stop.is_set():
            reads.append(PlaneReadSnapshotBridge(env.read, SBX).list_members().complete)

    workers = [threading.Thread(target=sync_worker, name=f'SyncWorker-{i}', daemon=True) for i in range(2)]
    for w in workers:
        w.start()
    try:
        time.sleep(0.05)
        t0 = time.monotonic()
        token = b.login_member(OWNER_M)
        assert b.whoami_member(token).member_id == OWNER_M
    finally:
        stop.set()
        for w in workers:
            w.join(5)
    assert reads and all(reads)
    tel = b.login_telemetry[-1]
    stages = tel['plane']
    assert {'roster', 'roster_rest', 'mcp_profile_join', 'mcp_slot_wait'} <= set(stages)
    assert stages['roster']['other_threads'] >= 1                                    # thấy worker nền đọc song song
    assert tel['total_ms'] >= 0 and time.monotonic() - t0 < 30


def test_discovery_failure_message_carries_cause(tmp_path):
    from plane.workspace_discovery import CloudWorkspaceProjects
    from ui.agent_backend import PlaneRoleDirectory
    src = CloudWorkspaceProjects(workspace_slug='ws', api_key='k', transport=httpx.MockTransport(
        lambda req: httpx.Response(429, headers={'Retry-After': '20'})))
    d = PlaneRoleDirectory(src)
    assert d.project_ids() == frozenset()
    assert d.failure.code == ErrorCode.RATE_LIMITED and '429' in d.error
    assert d._scope_until - time.monotonic() > 15                                    # không gọi lại trước Retry-After


# ------------------------------------------------------------------ 4. UI: lỗi → hiển thị → thử lại (không tải lại trang)


def test_login_page_shows_cause_and_retry_succeeds_without_reload(env, monkeypatch):
    st_testing = pytest.importorskip('streamlit.testing.v1')
    from pathlib import Path

    from ui.agent_backend import AgentBackend
    from ui.views import common
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: env.backend))
    common.get_backend.clear()
    try:
        app = str(Path(__file__).resolve().parents[1] / 'ui' / 'app.py')
        at = st_testing.AppTest.from_file(app, default_timeout=60).run()
        next(s for s in at.selectbox if s.label == 'Thành viên').set_value(OWNER_M).run()
        for pid in (SBX, DEV):
            env.faults.persist[pid] = httpx.Response(429, headers={'Retry-After': '45'})
        next(x for x in at.button if x.label == 'Đăng nhập').click().run()
        assert not at.exception, at.exception
        errors = ' '.join(e.value for e in at.error)
        assert '429' in errors and '45 giây' in errors
        assert common.MEMBER_TOKEN_KEY not in at.session_state or not at.session_state[common.MEMBER_TOKEN_KEY]
        env.faults.persist.clear()
        next(x for x in at.button if x.label == 'Thử lại').click().run()             # cùng trang, không reload
        assert not at.exception, at.exception
        assert at.session_state[common.MEMBER_TOKEN_KEY]
    finally:
        common.get_backend.clear()


def test_telemetry_summary_counts_other_threads():
    telemetry.clear()
    t0 = time.monotonic()
    telemetry.record('roster', 12)

    def other():
        telemetry.record('roster', 30, ok=False)
    th = threading.Thread(target=other, name='SyncWorker')
    th.start()
    th.join()
    s = telemetry.summary(telemetry.since(t0), own=(threading.current_thread().name,))
    assert s['roster'] == {'n': 2, 'total_ms': 42, 'max_ms': 30, 'failed': 1, 'other_threads': 1}
    _ = NS
