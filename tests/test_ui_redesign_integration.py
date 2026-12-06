"""Tích hợp UI redesign trên baseline (OFFLINE: Plane MOCK, ScriptedLLM, F06/F07 thật, AppTest — không phải Live).

Kiểm: sidebar + bộ chọn dự án theo Phase 1B, Tổng quan workspace (chỉ đọc, đúng quyền, cache cô lập, không đổi
project context, không ghi), helper chỉ đọc pending_review_count, hiển thị F03 thống nhất, không có chức năng ngoài phạm
vi, giữ nguyên typography.
"""
from __future__ import annotations

import time
import tomllib
from pathlib import Path

import pytest

from shared.models import ActionStatus, ApproverRole
from tests.agent_doubles import ScriptedLLM
from tests.test_workspace_multiproject import (CHU, DEV, M1, M3, OWNER_M, SBX, TITLE_DEV, TITLE_SBX, Env, _approve,
                                               _propose, write_directory, ACTORS)
from ui.agent_backend import AgentBackend
from ui.demo_backend import BackendError

st_testing = pytest.importorskip('streamlit.testing.v1')
APP = str(Path(__file__).resolve().parents[1] / 'ui' / 'app.py')
EXPECTED_PAGES = {'dashboard', 'chat', 'review', 'work_items', 'personnel', 'trace', 'settings', 'proposal', 'history'}
UNSUPPORTED_BUTTONS = {'Hoàn tác', 'Duyệt & tạo', 'Đổi dự án'}


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(SBX), *_propose(DEV)], [{'title': TITLE_SBX, 'project_text': 'Sandbox'},
                                                                      {'title': TITLE_DEV}]))
    yield e
    e.backend.close()


@pytest.fixture
def ws_ui(env, monkeypatch):
    from ui.views import common
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: env.backend))
    common.get_backend.clear()
    yield env
    common.get_backend.clear()


def _texts(elements):
    return [getattr(e, 'value', None) or getattr(e, 'label', '') or '' for e in elements]


def _all_text(at) -> str:
    parts = [*_texts(at.markdown), *_texts(at.caption), *_texts(at.sidebar.markdown), *_texts(at.title),
             *[b.label for b in at.button], *[b.label for b in at.sidebar.button], *_texts(at.info), *_texts(at.error)]
    return ' '.join(str(p) for p in parts)


def _login_and_open(at, member_id, project_id):
    from ui.views import common
    next(s for s in at.selectbox if s.label == 'Thành viên').set_value(member_id).run()
    next(b for b in at.button if b.label == 'Đăng nhập').click()
    at.run()
    next(s for s in at.sidebar.selectbox if s.label == 'Dự án').set_value(project_id).run()   # bộ chọn sidebar
    assert not at.exception, at.exception
    return at.session_state[common.TOKEN_KEY]


# --------------------------------------------------------------------------- sidebar / bộ chọn dự án


def test_sidebar_project_selector_lists_only_allowed_projects_and_switch_keeps_session(ws_ui):
    from ui.views import common
    b = ws_ui.backend
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    sbx_token = _login_and_open(at, OWNER_M, SBX)
    selector = next(s for s in at.sidebar.selectbox if s.label == 'Dự án')
    assert set(selector.options) == {'Tất cả dự án', 'Sandbox', 'Development'}   # đúng dự án của owner
    assert selector.value == SBX
    b.send_chat(sbx_token, f'Tạo task "{TITLE_SBX}"')
    selector.set_value(DEV).run()
    assert not at.exception
    dev_token = at.session_state[common.TOKEN_KEY]
    assert b.whoami(dev_token).project_id == DEV and dev_token != sbx_token
    next(s for s in at.sidebar.selectbox if s.label == 'Dự án').set_value(SBX).run()
    assert at.session_state[common.TOKEN_KEY] == sbx_token               # quay lại đúng phiên cũ
    assert [m['role'] for m in b.get_chat(sbx_token)] == ['USER', 'ASSISTANT']
    registered = set(at.session_state[common.PAGES_KEY])
    assert registered <= EXPECTED_PAGES                                  # menu chỉ có trang đã hỗ trợ
    buttons = {x.label for x in [*at.button, *at.sidebar.button]}
    assert not buttons & UNSUPPORTED_BUTTONS


def test_member_with_single_project_sees_only_that_project(ws_ui):
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    _login_and_open(at, M1, SBX)
    assert next(s for s in at.sidebar.selectbox if s.label == 'Dự án').options == ['Tất cả dự án', 'Sandbox']


# --------------------------------------------------------------------------- Tổng quan workspace


def _overview_page() -> None:
    from ui.views import overview
    overview.render()


def _overview(env, member_token, project_token):
    """Dashboard ở phạm vi 'Tất cả dự án': chỉ có token member trong trình duyệt (project_token chỉ để đối chiếu
    rằng phiên dự án phía server không bị đổi)."""
    from ui.views import common
    at = st_testing.AppTest.from_function(_overview_page, default_timeout=30)
    at.session_state[common.MEMBER_TOKEN_KEY] = member_token
    return at.run()


def test_overview_reads_only_allowed_projects_without_changing_context_or_writing(ws_ui, monkeypatch):
    b = ws_ui.backend
    m = b.login_member(OWNER_M)
    tok = b.select_project(m, SBX)
    calls = []
    real = b.workspace_overview_views
    monkeypatch.setattr(b, 'workspace_overview_views', lambda t: calls.append(t) or real(t))
    at = _overview(ws_ui, m, tok)
    assert not at.exception, at.exception
    text = _all_text(at)
    assert 'Sandbox' in text and 'Development' in text and 'Chuyen de' not in text
    assert b.whoami(tok).project_id == SBX                            # không đổi project context
    assert ws_ui.plane.requests == []                                 # không ghi
    assert len(calls) == 1
    at.run()                                                          # rerun trong TTL → dùng cache
    assert len(calls) == 1
    next(x for x in at.button if x.key == 'tmw_ov_refresh').click().run()
    assert len(calls) == 2                                            # Làm mới thủ công


def test_dashboard_refreshes_cached_work_items_only_after_generation_is_published(ws_ui, tmp_path, monkeypatch):
    from dataclasses import replace
    from datetime import datetime, timezone

    from streamlit.testing.v1.local_script_runner import LocalScriptRunner
    from runtime.v3 import V3Services
    from sync.read_adapter import CachedPlaneRead
    from sync.store import SyncStore
    from ui.views import common

    b = ws_ui.backend
    token = b.login_member(OWNER_M)
    initial = b.workspace_overview_views(token)
    [item, *_] = next(e.view.items for e in initial.entries if e.project.project_id == SBX)
    new_item = item.model_copy(update={'work_item_id': 'new-dashboard-item', 'title': 'New Dashboard Work Item'})
    now = datetime.now(timezone.utc)
    store = SyncStore(tmp_path / 'dashboard.sqlite3')
    monkeypatch.setattr(b, 'v3', V3Services(workspace='ws', gateway=CachedPlaneRead(b.runtime.plane, store, workspace='ws')))
    try:
        first = store.begin('ws', SBX, 'FULL', now)
        store.stage('ws', SBX, first, 'WORK_ITEM', [(item.work_item_id, item.model_dump_json())], now)
        store.publish('ws', SBX, first, now, page_count=1, full=True)
        at = _overview(ws_ui, token, None)

        def displayed():
            data = at.session_state[common.OVERVIEW_CACHE_KEY]['data']
            return data.generations[SBX], [i.work_item_id for e in data.entries if e.project.project_id == SBX
                                           for i in e.view.items]

        second = store.begin('ws', SBX, 'FULL', now)
        store.stage('ws', SBX, second, 'WORK_ITEM', [(i.work_item_id, i.model_dump_json()) for i in (item, new_item)], now)
        at.run()
        assert not at.exception and displayed() == (first, [item.work_item_id])

        store.publish('ws', SBX, second, now, page_count=1, full=True)
        # Trigger the scheduled Dashboard fragment the same way a connected browser does.
        fragment_id, = at._fragment_storage._fragments
        request_rerun = LocalScriptRunner.request_rerun

        def tick(runner, request):
            runner._requests.on_scriptrunner_ready()
            return request_rerun(runner, replace(request, fragment_id_queue=[fragment_id]))

        with monkeypatch.context() as patch:
            patch.setattr(LocalScriptRunner, 'request_rerun', tick)
            at.run()
        generation, ids = displayed()
        assert not at.exception and generation == second and set(ids) == {item.work_item_id, new_item.work_item_id}
    finally:
        store.close()


def test_overview_entries_respect_phase1b_access_and_never_create_sessions(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    before = len(b._sessions._by_digest)
    data = b.workspace_overview_views(m)
    assert sorted(e.project.project_id for e in data.entries) == sorted([SBX, DEV])
    assert all(e.view.actor.project_id == e.project.project_id for e in data.entries)
    assert all(i.project_id == e.project.project_id for e in data.entries for i in e.view.items)
    assert len(b._sessions._by_digest) == before                      # không tạo phiên project
    # member_3: có trong roster SBX nhưng không có vai trò; có vai trò DEV nhưng không trong roster → không có gì
    assert b.workspace_overview_views(b.login_member(M3)).entries == []
    # member_4: CHU đọc roster thiếu → unverified, không đọc Work Item
    d4 = b.workspace_overview_views(b.login_member('1c994749-4378-4c19-90ba-259c13c2a0ce'))
    assert d4.entries == [] and [p.project_id for p in d4.unverified] == [CHU]
    with pytest.raises(BackendError):
        b.workspace_overview_views('forged')


def test_overview_cache_is_isolated_per_login_and_drops_revoked_projects(ws_ui):
    from ui.views import common
    b = ws_ui.backend
    m_owner = b.login_member(OWNER_M)
    tok = b.select_project(m_owner, SBX)
    at = _overview(ws_ui, m_owner, tok)
    assert 'Development' in _all_text(at)
    # Người khác đăng nhập trên cùng phiên trình duyệt → khóa cache khác → đọc lại theo quyền của người đó.
    m1 = b.login_member(M1)
    at.session_state[common.MEMBER_TOKEN_KEY] = m1
    at.run()
    assert 'Development' not in _all_text(at)
    # Mất quyền DEV: lần đọc sau (hết TTL / Làm mới) thay thế TOÀN BỘ dữ liệu, không giữ số liệu cũ của DEV.
    at.session_state[common.MEMBER_TOKEN_KEY] = m_owner
    at.run()
    assert 'Development' in _all_text(at)
    write_directory(ws_ui.dir_path, [a for a in ACTORS if a['project_id'] != DEV])
    next(x for x in at.button if x.key == 'tmw_ov_refresh').click().run()
    assert 'Development' not in _all_text(at)


def test_overview_partial_read_is_marked_not_zero(env, monkeypatch):
    from ui.project_overview import build_overview
    import dataclasses
    b = env.backend
    data = b.workspace_overview_views(b.login_member(OWNER_M))
    view = next(e.view for e in data.entries if e.project.project_id == SBX)
    partial = build_overview(dataclasses.replace(view, read_complete=False))
    assert partial.data_state == 'PARTIAL' and partial.progress is None
    empty_unread = build_overview(dataclasses.replace(view, read_complete=False, items=[]))
    assert empty_unread.data_state == 'UNAVAILABLE'


# --------------------------------------------------------------------------- helper chỉ đọc


def test_pending_review_count_is_read_only_and_tracks_decisions(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    assert b.pending_review_count(tok) == 0
    b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    assert b.pending_review_count(tok) == 1
    [group] = b.get_review_view(tok).groups
    a = group.actions[0].action
    edited = a.payload.model_copy(update={'assignee_ids': [M1]}).model_dump(mode='json')
    body = {'review_request_id': group.review.review_request_id, 'submission_id': 'e', 'decisions': [
        {'action_id': a.action_id, 'decision': 'EDIT', 'revision': a.revision,
         'reviewed_payload_hash': a.payload_hash, 'edited_payload': edited}]}
    assert b.submit_review_decisions(tok, body).status == 'ACCEPTED'
    assert b.pending_review_count(tok) == 1                            # EDIT không phải quyết định duyệt
    _approve(b, tok)
    assert b.pending_review_count(tok) == 0
    assert env.plane.requests == []                                    # helper/approve trong UI không ghi Plane
    assert b.get_result_view(tok).actions[0].action.status == ActionStatus.APPROVED


# --------------------------------------------------------------------------- F03 thống nhất


def test_f03_candidate_body_is_sectioned_bulleted_and_faithful():
    from ui.views import common
    cand = {'rank': 1, 'display_name': 'An', 'fit_level': 'HIGH', 'rationale': 'Đã làm API <b>x</b>',
            'related_experience': ['Sửa lỗi đăng nhập'], 'evidence_work_item_ids': ['MS-1', 'MS-2'],
            'skill_evidence_refs': ['skill-1'], 'gaps': ['Chưa có mobile'], 'limitations': ['Thiếu lịch nghỉ'],
            'workload_snapshot': {'open_count': 3, 'overdue_count': 1, 'due_soon_count': 0}}
    full = common.f03_candidate_body_html(cand, show_ids=True)
    for section in ('Lý do đề xuất', 'Bằng chứng Work Item', 'Skill Profile', 'Khối lượng việc', 'Cần cân nhắc'):
        assert section in full
    assert full.count('<li>') == 9 and 'MS-1, MS-2' in full and 'skill-1' in full
    assert '&#60;b&#62;' in full and '<b>x</b>' not in full               # escape dữ liệu không tin cậy
    assert '%' not in full
    chat = common.f03_candidate_body_html(cand, show_ids=False)
    assert 'MS-1' not in chat and 'skill-1' not in chat and '2 Work Item làm bằng chứng' in chat
    assert common.f03_fit_label('HIGH') == 'Phù hợp cao' and common.f03_fit_label('ODD') == 'ODD'


# --------------------------------------------------------------------------- typography / phạm vi


def test_redesign_css_keeps_baseline_typography():
    from ui.components.theme import theme_css
    from ui.views import theme as base
    css = theme_css()
    assert '@import' not in css and '--tm-font' not in css
    assert 'font-family' not in css.replace("font-family: 'Material Symbols Rounded' !important", '')
    for rule in ('.stApp {', 'h1 {', 'h2 {', 'h3 {', 'h4 {', '.stApp label p'):
        assert rule not in css                                          # không ghi đè chữ toàn cục
    assert base.FONT_STACK == "'Be Vietnam Pro', 'Inter', sans-serif"
    config_path = Path(base.__file__).resolve().parents[1] / '.streamlit' / 'config.toml'
    theme = tomllib.loads(config_path.read_text(encoding='utf-8'))['theme']
    assert theme['font'].startswith('Be Vietnam Pro:')
    assert theme['headingFont'].startswith('Be Vietnam Pro:')
    assert theme['baseFontSize'] == 14


def test_chat_has_no_decision_buttons(ws_ui):
    at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
    tok = _login_and_open(at, OWNER_M, SBX)
    ws_ui.backend.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    from ui.views import common

    def page():
        from ui.views import chat
        chat.render()
    view = st_testing.AppTest.from_function(page, default_timeout=30)
    view.session_state[common.TOKEN_KEY] = tok
    view.session_state[common.MEMBER_TOKEN_KEY] = at.session_state[common.MEMBER_TOKEN_KEY]
    view.run()
    assert not view.exception
    labels = {b.label for b in view.button}
    assert not labels & {'Duyệt', 'Phê duyệt', 'Từ chối', 'Duyệt & tạo', 'Hoàn tác', 'Sửa'}


# --------------------------------------------------------------------------- thẻ thống kê ↔ bộ lọc Work Items


def test_every_dashboard_card_filter_matches_its_count_on_the_same_snapshot(env):
    """Tổng / hoàn thành / đang thực hiện / đã hủy / quá hạn / chưa bắt đầu / Backlog: số trên thẻ (build_overview) =
    số Work Item mà Work Items hiển thị với cùng scope (scope_matches), trên CÙNG một bản đọc."""
    import dataclasses
    from datetime import timedelta

    from ui.project_overview import GROUPS, build_overview, business_today, scope_matches
    b = env.backend
    data = b.workspace_overview_views(b.login_member(OWNER_M))
    view = next(e.view for e in data.entries if e.project.project_id == SBX)
    today = business_today()
    base = view.items[0]
    pattern = [('completed', -3), ('started', -1), ('started', 5), ('cancelled', -2), ('unstarted', -4),
               ('unstarted', None), ('backlog', -1), ('backlog', 2), (None, -5)]
    items = [base.model_copy(update={'work_item_id': f'{base.work_item_id[:-2]}{i:02d}', 'state_group': g,
                                     'due_date': today + timedelta(days=d) if d is not None else None})
             for i, (g, d) in enumerate(pattern)]
    view = dataclasses.replace(view, items=items, done_states_known=False, done_state_ids=frozenset())
    o = build_overview(view, today=today)
    expected = {'all': o.total, 'overdue': o.overdue, **{g: o.counts[g] for g in GROUPS}}
    for scope, count in expected.items():
        assert sum(scope_matches(w, scope, view, today) for w in view.items) == count, scope
    assert expected == {'all': 9, 'overdue': 3, 'completed': 1, 'started': 2, 'cancelled': 1, 'unstarted': 2,
                        'backlog': 2}
