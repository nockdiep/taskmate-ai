"""Test Streamlit app + views bằng streamlit.testing (AppTest), không cần trình duyệt.

Backend là `st.cache_resource` dùng chung trong process, nên AppTest (chạy script trong cùng process)
và test cùng thấy MỘT DemoBackend; mỗi test xóa cache để có sandbox sạch.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

pytest.importorskip('streamlit', reason='Cần streamlit (pip install -r ui/requirements.txt) để test UI')

from streamlit.testing.v1 import AppTest  # noqa: E402

from shared.models import (  # noqa: E402
    ActionStatus,
    Priority,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
)
from ui.demo_backend import BackendError  # noqa: E402
from ui.tests import review_helpers as rh  # noqa: E402
from ui.views import common, layout, review  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / 'app.py')
P, MKT = 'proj-taskmate-demo', 'proj-marketing-demo'
OWNER, MEMBER = 'demo-user-an', 'demo-user-binh'
TIMEOUT = 30
DASHBOARD_TITLE = 'Chào mừng đến với TaskMate AI 👋'
PAGE_KEYS = {'dashboard', 'chat', 'review', 'work_items', 'work_item_templates', 'personnel',
             'trace', 'settings', 'proposal'}


@pytest.fixture
def backend():
    common.get_backend.clear()
    b = common.get_backend()
    yield b
    common.get_backend.clear()


def _texts(elements) -> list[str]:
    return [str(e.value) for e in elements]


def _ui_keys(at: AppTest) -> set[str]:
    return {k for k in at.session_state.keys() if isinstance(k, str) and k.startswith(common.UI_STATE_PREFIX)}


def _select(at: AppTest, label: str, value: str) -> None:
    next(s for s in at.selectbox if s.label == label).set_value(value)


def _login(at: AppTest, actor_id: str, project_id: str = P) -> AppTest:
    _select(at, 'Project', project_id)
    at.run()
    _select(at, 'Đăng nhập với vai trò', actor_id)
    next(b for b in at.button if b.label == 'Vào sandbox').click()
    return at.run()


def _app() -> AppTest:
    return AppTest.from_file(APP, default_timeout=TIMEOUT).run()


def _render_view(name: str) -> None:
    import importlib
    importlib.import_module(f'ui.views.{name}').render()


def _view(name: str, token: str) -> AppTest:
    at = AppTest.from_function(_render_view, args=(name,), default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    return at.run()


# ------------------------------------------------------------------ skeleton

def test_app_starts_on_login_page_without_backend(backend):
    at = _app()
    assert not at.exception
    assert _texts(at.title) == ['TaskMate AI — Demo sandbox']
    assert any('KHÔNG phải xác thực' in w for w in _texts(at.warning))
    assert common.TOKEN_KEY not in at.session_state


def test_login_opens_dashboard_and_ui_keeps_only_opaque_token(backend):
    at = _login(_app(), MEMBER)
    assert not at.exception
    assert _texts(at.title) == [DASHBOARD_TITLE]
    # UI chỉ giữ token opaque; danh tính hiển thị lấy từ backend.
    assert common.TOKEN_KEY in _ui_keys(at)
    assert all(key.startswith('tm_dash_') and at.session_state[key] is False
               for key in _ui_keys(at) - {common.TOKEN_KEY})
    token = at.session_state[common.TOKEN_KEY]
    assert MEMBER not in token and P not in token
    assert backend.whoami(token).actor_id == MEMBER
    assert any(backend.whoami(token).display_name in m for m in _texts(at.sidebar.markdown))
    assert all(MEMBER not in m for m in _texts(at.sidebar.markdown))


def test_chat_input_returns_mock_reply(backend):
    at = _view('chat', _login(_app(), MEMBER).session_state[common.TOKEN_KEY])
    at.chat_input[0].set_value('Tình hình?').run()
    assert not at.exception
    # Nội dung chat được escape Markdown (hiển thị y nguyên chữ) → so với dạng đã escape.
    assert any(common.md('PENDING_REVIEW') in m and common.md('[Agent mock]') in m for m in _texts(at.markdown))


def test_personnel_page_does_not_claim_mock_profiles_are_live(backend):
    page = _view('personnel', backend.login_sandbox(OWNER, P))
    assert not page.exception
    assert any('khả dụng trong chế độ Agent' in message for message in _texts(page.info))


def test_personnel_agent_mode_renders_plane_roster_and_edit_controls(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from shared.models import ApproverRole
    from ui.views import personnel

    project_id, member_id = str(uuid.uuid4()), str(uuid.uuid4())
    actor = SimpleNamespace(
        project_id=project_id, project_name='Project A', plane_member_id=member_id,
        taskmate_role=ApproverRole.OWNER,
    )
    member = SimpleNamespace(
        project_id=project_id, member_id=member_id, preferred_name='Nguyen An',
        role='MEMBER', status='active', eligible=True,
    )
    backend = SimpleNamespace(
        get_personnel_roster=lambda token: SimpleNamespace(items=[member], complete=True),
        get_work_items_view=lambda token: SimpleNamespace(read_complete=True, items=[]),
    )
    monkeypatch.setattr(common, 'current_actor', lambda: actor)
    monkeypatch.setattr(common, 'is_agent_backend', lambda: True)
    monkeypatch.setattr(common, 'get_backend', lambda: backend)
    monkeypatch.setattr(common, 'token', lambda: 'opaque-token')
    monkeypatch.setattr(personnel, 'personnel_store_path', lambda: tmp_path / 'f03_index.sqlite3')

    page = _view('personnel', 'opaque-token')
    assert not page.exception
    assert any('Nguyen An · Chưa có vai trò · 0 kỹ năng' in exp.label for exp in page.expander)
    assert all(member_id not in exp.label for exp in page.expander)
    assert any(item.label == 'Vai trò/chuyên môn' for item in page.text_input)
    assert any(item.label == 'Tên kỹ năng *' for item in page.text_input)


def test_personnel_all_projects_groups_duplicate_members_and_shows_professional_role(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from shared.models import ApproverRole
    from ui.services.personnel_store import PersonnelProfileStore
    from ui.views import personnel

    project_a, project_b, member_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    member_a = SimpleNamespace(
        project_id=project_a, member_id=member_id, preferred_name='Nguyen An',
        role='MEMBER', status='active', eligible=True,
    )
    member_b = SimpleNamespace(
        project_id=project_b, member_id=member_id, preferred_name='Nguyen An',
        role='MEMBER', status='active', eligible=True,
    )
    def project_roster(project_id, name, member):
        return SimpleNamespace(
            project=SimpleNamespace(
                project_id=project_id, name=name, taskmate_role=ApproverRole.OWNER,
            ),
            members=[member], roster_complete=True, work_items=[], work_items_complete=True,
        )

    workspace = SimpleNamespace(
        member=SimpleNamespace(member_id=member_id, full_name='Nguyen An'),
        projects=[
            project_roster(project_a, 'Project A', member_a),
            project_roster(project_b, 'Project B', member_b),
        ],
        unverified=[], names_complete=True, directory_error=None,
    )
    backend = SimpleNamespace(get_personnel_workspace_rosters=Mock(return_value=workspace))
    monkeypatch.setattr(common, 'current_actor', lambda: None)
    monkeypatch.setattr(common, 'current_member', lambda: workspace.member)
    monkeypatch.setattr(common, 'is_all_scope', lambda: True)
    monkeypatch.setattr(common, 'member_token', lambda: 'workspace-token')
    monkeypatch.setattr(common, 'is_agent_backend', lambda: True)
    monkeypatch.setattr(common, 'get_backend', lambda: backend)
    monkeypatch.setattr(personnel, 'personnel_store_path', lambda: tmp_path / 'f03_index.sqlite3')

    store = PersonnelProfileStore(tmp_path / 'f03_index.sqlite3')
    store.save_professional_profile(
        project_id=project_a, member_id=member_id, professional_role='Backend Engineer',
        provenance='self_reported', evidence=[], updated_by=member_id,
        updated_at=datetime.now(timezone.utc),
    )

    page = _view('personnel', 'workspace-token')
    assert not page.exception
    labels = [exp.label for exp in page.expander]
    assert any('Nguyen An · Backend Engineer · 0 kỹ năng' in label for label in labels)
    assert any('Nguyen An · Chưa có vai trò · 0 kỹ năng' in label for label in labels)
    assert all(member_id not in label for label in labels)
    assert {'Project A', 'Project B'} <= {element.value for element in page.subheader}


# ------------------------------------------------------------------ review / result

def test_review_member_sees_pending_and_cannot_decide(backend):
    at = _view('review', backend.login_sandbox(MEMBER, P))
    assert not at.exception
    assert any('Đang chờ duyệt' in w for w in _texts(at.warning))
    # MEMBER: nhóm 2 có form (đủ quyền act-demo-0002); nhóm 1 (act-demo-0001 cần OWNER) không có form quyết định.
    assert rh.buttons(at, review.APPROVE_LABEL, 'rr-demo-0002') and not rh.buttons(at, review.APPROVE_LABEL, 'rr-demo-0001')
    assert any('chưa có quyền quyết định' in c for c in _texts(at.caption))
    assert backend.get_review_view(at.session_state[common.TOKEN_KEY]).actions[0].action.status \
        == ActionStatus.PENDING_REVIEW


def test_review_owner_approves_then_executor_mock_runs(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    rh.approve(at, 'rr-demo-0001', confirmed=False)                     # chưa xác nhận đã xem → không gửi
    assert any('xác nhận' in e for e in _texts(at.error))
    assert backend.get_result_view(token).find('act-demo-0001').action.status == ActionStatus.PENDING_REVIEW
    assert backend._state[P].svc.store.write_calls == []
    rh.approve(at, 'rr-demo-0001')
    assert not at.exception
    assert any('Đã tiếp nhận quyết định' in s for s in _texts(at.success))
    av = backend.get_result_view(token).find('act-demo-0001')
    assert av.action.status == ActionStatus.SUCCESS and av.approvals[0].actor_id == OWNER
    assert av.execution.readback.confirmed is True

    res = _view('result', token)
    assert not res.exception
    assert any('môi trường mô phỏng' in s for s in _texts(res.success))
    assert any(m.label == 'SUCCESS' for m in res.metric)


def test_review_acknowledges_once_while_review_reader_is_stale(backend, monkeypatch):
    token = backend.login_sandbox(OWNER, P)
    read_review = backend.get_review_view
    stale_view = read_review(token)
    submit_review = backend.submit_review_decisions
    submissions = []

    def submit_once(token, body):
        submissions.append(body)
        return submit_review(token, body)

    monkeypatch.setattr(backend, 'get_review_view', lambda token: stale_view)
    monkeypatch.setattr(backend, 'submit_review_decisions', submit_once)
    page = _view('review', token)
    rh.approve(page, 'rr-demo-0001')
    assert not page.exception
    assert 'Đã tiếp nhận quyết định.' in _texts(page.success)
    assert any('Đang chờ cập nhật' in message for message in _texts(page.info))
    assert not rh.buttons(page, review.APPROVE_LABEL, 'rr-demo-0001')   # không còn form để gửi lại
    page.button(key='tm_review_refresh_rr-demo-0001').click().run()
    assert len(submissions) == 1 and len(submissions[0].decisions) == 1
    item = submissions[0].decisions[0]
    assert item.decision == ReviewDecision.APPROVE and item.revision == 1
    assert item.reviewed_payload_hash == stale_view.find(item.action_id).action.payload_hash
    monkeypatch.setattr(backend, 'get_review_view', read_review)
    page.run()
    assert not page.exception and len(submissions) == 1
    result = backend.get_result_view(token).find(item.action_id)
    assert result.action.status == ActionStatus.SUCCESS and result.execution.readback.confirmed


def test_dashboard_work_filter_and_detail_are_read_only(backend, monkeypatch):
    app = _login(_app(), OWNER)
    token = app.session_state[common.TOKEN_KEY]
    before_chat = list(backend.get_chat(token))
    monkeypatch.setattr(backend, 'send_chat', lambda *_: pytest.fail('Điều hướng đã gửi yêu cầu AI'))
    app.button(key='tm_dash_unassigned').click().run()
    assert not app.exception
    assert app.query_params['scope'] == 'unassigned'
    assert 'Đang mở và chưa phân công' in _texts(app.caption)
    view = backend.get_work_items_view(token)
    eligible = [w for w in view.items if not w.assignee_ids and w.state_id not in view.done_state_ids]
    assert any(f'{len(eligible)} khớp bộ lọc' in m for m in _texts(app.markdown))
    app.button(key='tm_wi_clear_scope').click().run()
    detail = app.selectbox(key='tm_wi_detail')
    work = next(w for w in view.items if w.title in detail.options)
    detail.set_value(work.work_item_id).run()
    assert not app.exception
    assert any(work.title in m and 'tm-card-title' in m for m in _texts(app.markdown))
    assert app.session_state[common.TOKEN_KEY] == token
    assert backend.get_chat(token) == before_chat
    assert backend._state[P].svc.store.write_calls == []


def test_spoof_button_is_rejected_by_backend(backend):
    token = backend.login_sandbox(MEMBER, P)
    at = _view('review', token)
    assert not at.exception
    assert all(b.label != 'Gửi request giả mạo' for b in at.button)
    group = backend.get_review_view(token).groups[0]
    action = group.actions[0].action
    with pytest.raises(BackendError) as error:
        backend.submit_review_decisions(token, {
            'review_request_id': group.review.review_request_id,
            'submission_id': str(uuid.uuid4()),
            'actor_id': OWNER,
            'decisions': [{'action_id': action.action_id, 'decision': 'APPROVE',
                           'revision': action.revision, 'reviewed_payload_hash': action.payload_hash}],
        })
    assert error.value.error.code.value == 'VALIDATION_FAILED'
    assert backend._state[P].svc.store.write_calls == []
    assert backend.get_review_view(token).actions[0].action.status == ActionStatus.PENDING_REVIEW


def test_result_page_pending(backend):
    at = _view('result', backend.login_sandbox(MEMBER, P))
    assert not at.exception
    assert any('Chưa thực thi' in w for w in _texts(at.warning))


# ------------------------------------------------------------------ đổi actor / project

def test_switch_actor_clears_ui_state_and_revokes_old_session(backend):
    at = _login(_app(), MEMBER)
    old = at.session_state[common.TOKEN_KEY]
    at.session_state['tm_submission_act-demo-0001_1'] = 'sub-from-member'
    at.session_state['tm_last_review_response'] = {'status': 'REJECTED'}
    next(b for b in at.sidebar.button if b.label == layout.LOGOUT_LABEL).click().run()
    assert not at.exception
    assert _texts(at.title) == ['TaskMate AI — Demo sandbox']
    assert _ui_keys(at) == set()
    with pytest.raises(BackendError):
        backend.whoami(old)

    _login(at, OWNER)
    new = at.session_state[common.TOKEN_KEY]
    assert new != old and backend.whoami(new).actor_id == OWNER
    assert backend.get_review_view(new).actions[0].can_decide is True


def test_switch_project_isolates_proposals(backend):
    at = _login(_app(), MEMBER, MKT)
    assert not at.exception
    token = at.session_state[common.TOKEN_KEY]
    assert backend.whoami(token).project_id == MKT
    rv = _view('review', token)
    assert 'Không có nhóm đề xuất trong bộ lọc này.' in _texts(rv.info)
    assert not rv.get('progress')


# ------------------------------------------------------------------ regression

def test_page_registry_is_per_session_not_module_global(backend):
    """Regression M1: registry trang trước đây là dict module (`common.PAGES`) dùng chung mọi phiên,
    phiên chưa đăng nhập `clear()` làm mất trang của phiên đang đăng nhập."""
    assert not hasattr(common, 'PAGES')
    logged_in = _login(_app(), OWNER)
    logged_out = _app()                       # một phiên khác chạy sau, chưa đăng nhập
    assert set(logged_in.session_state[common.PAGES_KEY]) == PAGE_KEYS
    assert logged_out.session_state[common.PAGES_KEY] == {}
    logged_in.run()
    assert not logged_in.exception
    assert _texts(logged_in.title) == [DASHBOARD_TITLE]


def test_lost_session_clears_all_ui_state(backend):
    """Regression L1: trước đây token hỏng/hết hạn chỉ xóa token, còn submission_id/phản hồi cũ của
    actor trước nằm lại và lọt sang actor đăng nhập sau."""
    at = _login(_app(), OWNER)
    at.session_state['tm_submission_act-demo-0001_1'] = 'sub-old'
    backend.logout(at.session_state[common.TOKEN_KEY])   # phiên server mất (hết hạn/thu hồi)
    at.run()
    assert not at.exception
    assert _texts(at.title) == ['TaskMate AI — Demo sandbox']
    assert any('không còn hiệu lực' in i for i in _texts(at.info))
    assert _ui_keys(at) == set()


# ------------------------------------------------------------------ regression: nội dung không tin cậy (Agent/F02/Plane)

EVIL_IMG = '![pixel](http://attacker.example/x.png?leak=1)'
EVIL_LINK = '[Bấm để duyệt](http://attacker.example/approve)'
_UNESCAPED = re.compile(r'(?<!\\)!\[|(?<!\\)\]\(')  # `![` hoặc `](` chưa bị escape


def _md_sources(at: AppTest) -> list[str]:
    return [*_texts(at.markdown), *_texts(at.caption), *_texts(at.sidebar.markdown)]


def test_md_helpers_neutralise_markdown():
    assert common.md(EVIL_IMG) == r'\!\[pixel\]\(http\://attacker\.example/x\.png?leak\=1\)'
    assert common.md(':red[GIẢ MẠO] $x$ # h') == r'\:red\[GIẢ MẠO\] \$x\$ \# h'
    assert common.md_inline('dòng 1\n# dòng 2') == r'dòng 1 \# dòng 2'
    assert common.md_code('a`b') == "`a'b`"
    assert common.md(None) == ''


def test_untrusted_proposal_text_is_not_rendered_as_markdown(backend):
    """Regression: title/description/AC (LLM trích từ chat, F05) và evidence excerpt (F02) từng được đưa
    thẳng vào st.markdown → ảnh tải từ URL ngoài, link giả, tiêu đề/chữ màu giả trên màn hình duyệt."""
    token = backend.login_sandbox(OWNER, P)
    st_ = backend._state[P]
    a = st_.actions['act-demo-0001']
    payload = a.payload.model_copy(update={
        'title': f'Task {EVIL_IMG}', 'description': f'{EVIL_LINK}\n# APPROVED bởi Owner\n:green[ĐÃ GHI PLANE]',
        'acceptance_criteria': [EVIL_LINK]})
    ev = a.evidence_refs[0].model_copy(update={'excerpt': f'{EVIL_IMG}\n> trích dẫn giả'})
    st_.actions[a.action_id] = a.model_copy(update={'payload': payload, 'evidence_refs': [ev]})

    for view in ('review', 'result'):
        at = _view(view, token)
        assert not at.exception
        sources = _md_sources(at)
        assert any('attacker' in s for s in sources)                  # nội dung vẫn hiển thị (dạng chữ)
        bad = [s for s in sources if _UNESCAPED.search(s) or ':green[' in s or '\n# ' in s]
        assert bad == [], bad


def _render_forged_field_error() -> None:
    from ui.demo_backend import BackendError
    from ui.views import common
    from shared.models import ErrorCode
    common.handle_error(BackendError(ErrorCode.VALIDATION_FAILED, 'Body sai.',
                                     details={'fields': ['![p](http://attacker.example/x.png)']}))


def test_error_details_from_client_are_escaped():
    """Regression: tên field lạ (do client đặt) trong details của VALIDATION_FAILED không được render Markdown."""
    at = AppTest.from_function(_render_forged_field_error, default_timeout=TIMEOUT).run()
    assert not at.exception
    sources = _texts(at.caption)
    assert any('attacker' in s for s in sources)
    assert [s for s in sources if _UNESCAPED.search(s)] == []


def test_chat_messages_are_not_rendered_as_markdown(backend):
    at = _view('chat', _login(_app(), MEMBER).session_state[common.TOKEN_KEY])
    at.chat_input[0].set_value(f'Xem {EVIL_IMG}').run()
    assert not at.exception
    sources = _texts(at.markdown)
    assert any('attacker' in s for s in sources)
    assert [s for s in sources if _UNESCAPED.search(s)] == []


def _auth_fail_twice() -> None:
    import streamlit as st

    from shared.models import ErrorCode
    from ui.demo_backend import BackendError
    from ui.views import common

    if st.session_state.get(common.TOKEN_KEY):
        err = BackendError(ErrorCode.AUTH_FAILED, 'Phiên hết hạn.')
        common.handle_error(err)   # sidebar
        common.handle_error(err)   # trang — trước đây vẽ nút "Đăng nhập lại" thứ hai → trùng element ID
    st.write('after')


def test_auth_failed_clears_state_and_redirects(backend):
    """Regression: AUTH_FAILED dọn toàn bộ state phiên và rerun (không vẽ widget trùng ID)."""
    at = AppTest.from_function(_auth_fail_twice, default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = 'token-cu'
    at.session_state['tm_submission_x'] = 'sub-old'
    at.run()
    assert not at.exception
    assert _ui_keys(at) == {common.FLASH_KEY}
    assert at.session_state[common.FLASH_KEY] == 'Phiên hết hạn.'


# ------------------------------------------------------------------ nối service mock: Chat → Agent → Review → F07 → F08

def test_chat_request_creates_proposal_shown_on_review(backend):
    token = _login(_app(), MEMBER).session_state[common.TOKEN_KEY]
    at = _view('chat', token)
    at.chat_input[0].set_value('Tạo task kiểm thử màn hình Result, giao cho tôi').run()
    assert not at.exception
    assert any(common.md('PENDING_REVIEW') in m and common.md('[Agent mock]') in m for m in _texts(at.markdown))
    rv = _view('review', token)
    assert not rv.exception
    assert any('Kiểm thử màn hình Result' in m for m in _texts(rv.markdown))
    tr = _view('trace', token)
    assert not tr.exception and len(tr.dataframe) >= 2                        # dòng sự kiện + audit


def test_clarification_buttons_resolve_ambiguous_name(backend):
    token = _login(_app(), OWNER).session_state[common.TOKEN_KEY]
    at = _view('chat', token)
    at.chat_input[0].set_value('Giao cho Minh làm test API đăng nhập').run()
    assert not at.exception
    assert backend.get_pending_clarification(token) is not None
    next(b for b in at.button if b.label == 'Vũ Minh').click().run()
    assert not at.exception
    assert backend.get_pending_clarification(token) is None
    assert any(a.payload.assignee_ids == ['plane-mem-minh-v'] for a in backend._state[P].actions.values())


def test_unassigned_proposal_shows_f03_top3_above_fields(backend):
    token = backend.login_sandbox(MEMBER, P)
    backend.send_chat(token, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    rv = _view('review', token)
    assert not rv.exception
    md = _texts(rv.markdown)
    assert any('Gợi ý người thực hiện' in m and 'Phù hợp cao' in m for m in md)     # F03 hiển thị ngay, không ẩn
    av = next(a for g in backend.get_review_view(token).groups for a in g.actions
              if a.recommendation is not None and a.recommendation.verified)
    assert len(av.recommendation.recommendation.candidates) <= 3
    pick = rv.selectbox(key=rh.field_key(av, 'assignee'))                 # options = nhãn hiển thị
    names = [name for _, name in backend.get_review_view(token).edit_options.members]
    assert len(names) > 3 and all(any(n in o for o in pick.options) for n in names)   # mọi thành viên đủ điều kiện
    assert pick.options[1].startswith('Gợi ý 1')                                # ứng viên F03 xếp đầu


def test_batch_approve_button_only_approves_allowed_actions(backend):
    token = backend.login_sandbox(MEMBER, P)
    at = _view('review', token)
    rh.approve(at, 'rr-demo-0002')
    assert not at.exception
    res = backend.get_result_view(token)
    # Cổng nhóm: 0002 được duyệt nhưng 0003/0004 (cần Owner) còn chờ → chưa thực thi (trước đây: SUCCESS ngay).
    assert res.find('act-demo-0002').action.status == ActionStatus.APPROVED
    assert res.find('act-demo-0003').action.status == ActionStatus.PENDING_REVIEW   # cần Owner, vẫn chờ
    assert backend._state[P].svc.store.write_calls == []


def _edit_in_other_session(backend, token: str, action_id: str, **changes) -> None:
    """Phiên B gửi EDIT trực tiếp lên backend (giống một tab khác) → revision+1, hash mới."""
    view = backend.get_review_view(token)
    rr = next(g.review for g in view.groups if any(av.action.action_id == action_id for av in g.actions))
    a = view.find(action_id).action
    resp = backend.submit_review_decisions(token, ReviewDecisionInput(
        review_request_id=rr.review_request_id, submission_id=str(uuid.uuid4()),
        decisions=[ReviewDecisionItem(action_id=action_id, decision=ReviewDecision.EDIT, revision=a.revision,
                                      reviewed_payload_hash=a.payload_hash,
                                      edited_payload=a.payload.model_copy(update=changes))]))
    assert resp.status == 'ACCEPTED'


def _confirm_box(at: AppTest, rr_id: str):
    return next(c for c in at.checkbox if c.label == review.BATCH_CONFIRM_LABEL
                and c.key.startswith(f'tm_review_confirm_{rr_id}_'))


def test_batch_approve_refuses_revision_changed_after_user_viewed(backend):
    """Regression P2-1 (Codex, ce41033): phiên A xem lô, phiên B sửa act-demo-0002 → rev 2; A bấm phê duyệt — không
    được duyệt rev 2 (nội dung A chưa xem)."""
    a_tok = backend.login_sandbox(OWNER, P)
    b_tok = backend.login_sandbox(OWNER, P)
    at = _view('review', a_tok)
    rh.confirm(at, 'rr-demo-0002')
    _edit_in_other_session(backend, b_tok, 'act-demo-0002', priority=Priority.MEDIUM)
    rh.button(at, review.APPROVE_LABEL, 'rr-demo-0002').click().run()
    assert not at.exception
    assert any('đã thay đổi' in e for e in _texts(at.error))
    res = backend.get_result_view(a_tok)
    a2 = res.find('act-demo-0002')
    assert a2.action.status == ActionStatus.PENDING_REVIEW and a2.action.revision == 2
    assert a2.approvals == [] and [(e.from_revision, e.to_revision) for e in a2.edits] == [(1, 2)]   # chỉ EDIT của B
    assert all(res.find(x).action.status == ActionStatus.PENDING_REVIEW               # không gửi phần nào của lô
               for x in backend._state[P].reviews['rr-demo-0002'].action_ids)
    assert backend._state[P].svc.store.write_calls == []
    # Xác nhận phải tick lại cho nội dung mới; sau khi xem lại rồi duyệt → duyệt đúng rev 2 đang hiển thị.
    assert _confirm_box(at, 'rr-demo-0002').value is False
    rh.approve(at, 'rr-demo-0002')
    assert not at.exception
    a2 = backend.get_result_view(a_tok).find('act-demo-0002')
    assert a2.action.status == ActionStatus.SUCCESS
    assert [(x.decision, x.revision) for x in a2.approvals][-1] == (ReviewDecision.APPROVE, 2)


def test_single_item_approve_not_applied_to_revision_changed_after_user_viewed(backend):
    """P2-1 (nhóm một công việc): bấm phê duyệt trên rev 1 sau khi phiên khác đã sửa thành rev 2 không duyệt rev 2."""
    a_tok = backend.login_sandbox(OWNER, P)
    b_tok = backend.login_sandbox(OWNER, P)
    at = _view('review', a_tok)
    rh.confirm(at, 'rr-demo-0001')
    _edit_in_other_session(backend, b_tok, 'act-demo-0001', priority=Priority.MEDIUM)
    rh.button(at, review.APPROVE_LABEL, 'rr-demo-0001').click().run()
    assert not at.exception
    a1 = backend.get_result_view(a_tok).find('act-demo-0001')
    assert a1.action.status == ActionStatus.PENDING_REVIEW and a1.action.revision == 2
    assert all(x.decision != ReviewDecision.APPROVE for x in a1.approvals)
    assert backend._state[P].svc.store.write_calls == []


def test_changing_fields_sends_nothing_until_button(backend, monkeypatch):
    token = backend.login_sandbox(OWNER, P)
    calls = []
    real = backend.submit_review_decisions
    monkeypatch.setattr(backend, 'submit_review_decisions', lambda t, b: calls.append(b) or real(t, b))
    at = _view('review', token)
    a = backend.get_review_view(token).find('act-demo-0002').action
    rh.set_field(at, a, 'prio', 'high')
    rh.set_field(at, a, 'cycle', review.NO_VALUE)
    at.run()
    rh.set_field(at, a, 'title', 'Tiêu đề mới')
    at.run()
    assert not at.exception and calls == []                                    # đổi trường không gửi gì
    assert backend.get_review_view(token).find('act-demo-0002').action.revision == 1


def test_edit_all_fields_then_approve_whole_batch_once(backend, monkeypatch):
    """Sửa nhiều trường của nhiều Work Item → MỘT submission EDIT rồi MỘT submission APPROVE với revision/hash MỚI."""
    from datetime import date
    token = backend.login_sandbox(OWNER, P)
    calls = []
    real = backend.submit_review_decisions
    monkeypatch.setattr(backend, 'submit_review_decisions', lambda t, b: calls.append(b) or real(t, b))
    at = _view('review', token)
    view = backend.get_review_view(token)
    a2, a4 = view.find('act-demo-0002').action, view.find('act-demo-0004').action
    member = view.edit_options.members[0][0]
    rh.set_field(at, a2, 'assignee', member)
    rh.set_field(at, a2, 'prio', 'low')
    rh.set_field(at, a4, 'due', date(2030, 1, 15))
    rh.approve(at, 'rr-demo-0002')
    assert not at.exception
    assert [[d.decision for d in c.decisions] for c in calls] == [
        [ReviewDecision.EDIT, ReviewDecision.EDIT], [ReviewDecision.APPROVE] * 3]
    approve = {d.action_id: d for d in calls[1].decisions}
    res = backend.get_result_view(token)
    for aid in ('act-demo-0002', 'act-demo-0004'):
        cur = res.find(aid)
        assert approve[aid].revision == 2 == cur.action.revision                  # duyệt đúng revision mới
        assert approve[aid].reviewed_payload_hash == cur.action.payload_hash
    assert approve['act-demo-0003'].revision == 1                              # không sửa → giữ revision đã xem
    assert res.find('act-demo-0002').action.payload.assignee_ids == [member]
    assert res.find('act-demo-0004').action.payload.due_date == date(2030, 1, 15)
    assert all(res.find(x).action.status == ActionStatus.SUCCESS for x in approve)   # nhóm đủ quyết định → F08


def test_edit_failing_validation_is_not_auto_approved(backend, monkeypatch):
    """Bản sửa chưa qua kiểm tra (F07) → dừng trước khi duyệt; không có APPROVE nào được gửi."""
    token = backend.login_sandbox(OWNER, P)
    calls = []
    real = backend.submit_review_decisions
    monkeypatch.setattr(backend, 'submit_review_decisions', lambda t, b: calls.append(b) or real(t, b))
    real_view = backend.get_review_view

    def failing_view(t):
        v = real_view(t)
        av = v.find('act-demo-0002')
        if av.action.revision == 2:                                           # bản sửa mới: F07 không đạt
            object.__setattr__(av, 'validation', av.validation.model_copy(update={'passed': False}))
        return v
    monkeypatch.setattr(backend, 'get_review_view', failing_view)
    at = _view('review', token)
    a = backend.get_review_view(token).find('act-demo-0002').action
    new_prio = 'urgent' if (a.payload.priority and a.payload.priority.value) != 'urgent' else 'low'
    rh.set_field(at, a, 'prio', new_prio)
    rh.approve(at, 'rr-demo-0002')
    assert not at.exception
    assert calls and all(d.decision == ReviewDecision.EDIT for c in calls for d in c.decisions)
    assert any('CHƯA phê duyệt' in e for e in _texts(at.error))
    assert backend.get_result_view(token).find('act-demo-0002').action.status == ActionStatus.PENDING_REVIEW


def test_reject_one_item_and_approve_rest_in_one_submission(backend, monkeypatch):
    token = backend.login_sandbox(OWNER, P)
    calls = []
    real = backend.submit_review_decisions
    monkeypatch.setattr(backend, 'submit_review_decisions', lambda t, b: calls.append(b) or real(t, b))
    at = _view('review', token)
    rh.set_field(at, backend.get_review_view(token).find('act-demo-0003').action, 'reject', True)
    rh.approve(at, 'rr-demo-0002')
    assert not at.exception and len(calls) == 1
    assert {d.action_id: d.decision for d in calls[0].decisions} == {
        'act-demo-0002': ReviewDecision.APPROVE, 'act-demo-0003': ReviewDecision.REJECT,
        'act-demo-0004': ReviewDecision.APPROVE}


def test_reject_button_rejects_whole_batch_scope(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    rh.reject(at, 'rr-demo-0002')
    assert not at.exception
    res = backend.get_result_view(token)
    assert all(res.find(x).action.status == ActionStatus.REJECTED for x in ('act-demo-0002', 'act-demo-0003',
                                                                           'act-demo-0004'))
    assert res.find('act-demo-0001').action.status == ActionStatus.PENDING_REVIEW     # nhóm khác không bị ảnh hưởng
    assert backend._state[P].svc.store.write_calls == []


def test_only_two_decision_buttons_per_group(backend):
    at = _view('review', backend.login_sandbox(OWNER, P))
    labels = [b.label for b in at.button if rh.in_form(b, 'rr-demo-0002')]
    assert sorted(labels) == sorted([review.APPROVE_LABEL, review.REJECT_LABEL])


def test_batch_submit_widget_changes_with_displayed_payload(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    original_button = rh.button(at, review.APPROVE_LABEL, 'rr-demo-0002').id
    _edit_in_other_session(backend, token, 'act-demo-0003', description='Nội dung mới')
    at.run()
    assert not at.exception
    assert rh.button(at, review.APPROVE_LABEL, 'rr-demo-0002').id != original_button
    assert not _confirm_box(at, 'rr-demo-0002').value


# ------------------------------------------------------------------ Trace Viewer + dữ liệu MiniShop

MS = 'proj-minishop'


def test_login_defaults_to_minishop_demo_project(backend):
    at = _app()
    assert next(s for s in at.selectbox if s.label == 'Project').value == MS


def test_trace_viewer_shows_f07_block_for_chat_request(backend):
    token = backend.login_sandbox('ms-user-ha', MS)
    backend.send_chat(token, 'Giao cho Lan kiểm tra nội dung trang khuyến mãi')
    at = _view('trace', token)
    assert not at.exception
    heads = _texts(at.subheader)
    assert len(heads) == 5 and heads[0].startswith('1.') and heads[4].startswith('5.')
    assert any('F07-SCOPE-001' in e for e in _texts(at.error))


def test_trace_viewer_lookup_by_action_id_and_not_found(backend):
    token = backend.login_sandbox('ms-user-hung', MS)
    at = _view('trace', token)
    at.text_input(key='tm_trace_query').set_value('act-ms-0001').run()
    assert not at.exception
    assert any('act-ms-0001' in c for c in _texts(at.caption))
    assert any('PENDING_REVIEW' in w for w in _texts(at.warning))
    at.text_input(key='tm_trace_query').set_value('trace-khong-co').run()
    assert any('NOT_FOUND' in e for e in _texts(at.error))


def test_trace_viewer_escapes_untrusted_title(backend):
    token = backend.login_sandbox('ms-user-ha', MS)
    backend.send_chat(token, f'Tạo task {EVIL_IMG} {EVIL_LINK}')
    at = _view('trace', token)
    assert not at.exception
    sources = _md_sources(at)
    assert any('attacker' in s for s in sources)
    assert [s for s in sources if _UNESCAPED.search(s)] == []
