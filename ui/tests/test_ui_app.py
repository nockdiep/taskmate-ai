"""Test Streamlit app + views bằng streamlit.testing (AppTest), không cần trình duyệt.

Backend là `st.cache_resource` dùng chung trong process, nên AppTest (chạy script trong cùng process)
và test cùng thấy MỘT DemoBackend; mỗi test xóa cache để có sandbox sạch.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('streamlit', reason='Cần streamlit (pip install -r ui/requirements.txt) để test UI')

import streamlit as st  # noqa: E402
from streamlit.testing.v1 import AppTest  # noqa: E402

from shared.models import (  # noqa: E402
    ActionStatus,
    Priority,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
)
from ui.demo_backend import BackendError  # noqa: E402
from ui.views import common, layout, reports  # noqa: E402
from ui.views.ui_kit import esc as ui_esc  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / 'app.py')
P, MKT = 'proj-taskmate-demo', 'proj-marketing-demo'
OWNER, MEMBER = 'demo-user-an', 'demo-user-binh'
TIMEOUT = 30
DASHBOARD_TITLE = 'Tổng quan dự án'
PAGE_KEYS = {'dashboard', 'chat', 'review', 'work_items', 'reports', 'trace', 'settings', 'proposal', 'project', 'history'}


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
    """Đăng nhập chỉ chọn tài khoản; dự án khác dự án mặc định → đổi bằng bộ chọn ở header."""
    assert not any(s.label == 'Project' for s in at.selectbox)          # màn hình đăng nhập không chọn dự án
    _select(at, 'Đăng nhập với vai trò', actor_id)
    next(b for b in at.button if b.label == 'Vào sandbox').click()
    at.run()
    if common.get_backend().whoami(at.session_state[common.TOKEN_KEY]).project_id != project_id:
        # Bộ chọn dự án ở sidebar: chọn dự án khác từ Tổng quan → đổi phiên rồi mở trang chi tiết dự án.
        next(s for s in at.selectbox if s.key == common.PROJECT_SELECTOR_KEY).set_value(project_id).run()
    return at


def _app() -> AppTest:
    return AppTest.from_file(APP, default_timeout=TIMEOUT).run()


def _render_view(name: str) -> None:
    import importlib
    importlib.import_module(f'ui.views.{name}').render()


def _render_report_cleanup_probe() -> None:
    import streamlit as st
    from types import SimpleNamespace

    from ui.views import reports

    actor = SimpleNamespace(project_id='report-project', actor_id='report-owner')
    if st.session_state.get('tm_report_cleanup_probe_started'):
        reports._cleanup_draft_widgets(actor)
    else:
        reports._clear_draft(actor)
        st.session_state['tm_report_cleanup_probe_started'] = True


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
    # UI giữ token opaque và trạng thái chọn project; actor vẫn do backend tra từ token.
    assert common.TOKEN_KEY in _ui_keys(at)
    assert at.session_state[common.PROJECT_SELECTOR_KEY] == '__all__'       # Tổng quan = tất cả dự án
    token = at.session_state[common.TOKEN_KEY]
    assert MEMBER not in token and P not in token
    assert backend.whoami(token).actor_id == MEMBER
    name = backend.whoami(token).display_name
    assert any(ui_esc(name) in m for m in _texts(at.markdown))           # tài khoản ở góc phải


def test_chat_input_returns_mock_reply(backend):
    at = _view('chat', _login(_app(), MEMBER).session_state[common.TOKEN_KEY])
    at.chat_input[0].set_value('Tình hình?').run()
    assert not at.exception
    # Nội dung chat được escape Markdown (hiển thị y nguyên chữ) → so với dạng đã escape.
    assert any('đang chờ duyệt' in m for m in _texts(at.markdown))
    assert not any('[Agent mock]' in m or 'PENDING_REVIEW' in m for m in _texts(at.markdown))


def test_reports_page_refuses_to_present_mock_data_as_a_live_report(backend):
    token = backend.login_sandbox(MEMBER, P)
    at = _view('reports', token)
    assert not at.exception
    assert _texts(at.title) == ['Báo cáo & Biên bản']
    assert any('khởi chạy Agent UI live' in text for text in _texts(at.info))


def test_report_draft_widget_state_is_cleared_on_the_next_rerun():
    actor = SimpleNamespace(project_id='report-project', actor_id='report-owner')
    draft_key = reports._draft_key(actor)
    widget_key = f'{draft_key}_draft-1_body'
    at = AppTest.from_function(_render_report_cleanup_probe, default_timeout=TIMEOUT)
    at.session_state[draft_key] = 'draft'
    at.session_state[widget_key] = 'meeting content'

    at.run()
    assert not at.exception
    assert widget_key in at.session_state

    at.run()
    assert not at.exception
    assert widget_key not in at.session_state


# ------------------------------------------------------------------ review / result

def test_review_member_sees_pending_and_cannot_decide(backend):
    token = backend.login_sandbox(MEMBER, P)
    at = _view('review', token)
    assert not at.exception
    assert any('Cần quyền' in text and 'bạn không có quyền này' in text
               for text in [*_texts(at.caption), *_texts(at.markdown)])
    restricted = next(av for av in backend.get_review_view(token).actions if not av.can_decide)
    assert not any(b.key.startswith(f'tm_approve_{restricted.action.action_id}_') for b in at.button)
    assert backend.get_review_view(at.session_state[common.TOKEN_KEY]).actions[0].action.status \
        == ActionStatus.PENDING_REVIEW


def test_review_owner_approves_then_executor_mock_runs(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    submit = next(b for b in at.button if b.key == 'tm_approve_act-demo-0001_1')
    assert not submit.disabled
    submit.click().run()
    assert not at.exception
    assert any('ACCEPTED' in s for s in _texts(at.success))
    av = backend.get_result_view(token).find('act-demo-0001')
    assert av.action.status == ActionStatus.SUCCESS and av.approvals[0].actor_id == OWNER
    assert av.execution.readback.confirmed is True

    res = _view('result', token)
    assert not res.exception
    assert any('Executor MOCK' in s and 'Không phải Plane thật' in s for s in _texts(res.success))
    assert any(m.label == 'SUCCESS' for m in res.metric)


def test_spoof_button_is_rejected_by_backend(backend):
    token = backend.login_sandbox(MEMBER, P)
    av = backend.get_review_view(token).actions[0]
    request = {
        'review_request_id': backend.get_review_view(token).review.review_request_id,
        'submission_id': 'forged-actor-test',
        'actor_id': OWNER,
        'decisions': [{'action_id': av.action.action_id, 'decision': 'APPROVE',
                       'revision': av.action.revision, 'reviewed_payload_hash': av.action.payload_hash}],
    }
    with pytest.raises(BackendError):
        backend.submit_review_decisions(token, request)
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
    assert not rv.exception
    assert any('Không còn đề xuất nào chờ duyệt' in m for m in _texts(rv.markdown))
    assert any(b.label == 'Mở AI Workspace' for b in rv.button)


def test_header_project_selector_switches_within_actor_memberships(backend):
    at = _login(_app(), MEMBER)
    old_token = at.session_state[common.TOKEN_KEY]
    projects = backend.list_accessible_projects(old_token)
    target = next(project.project_id for project in projects if project.project_id != P)

    next(select for select in at.selectbox if select.key == common.PROJECT_SELECTOR_KEY).set_value(target).run()
    assert not at.exception
    new_token = at.session_state[common.TOKEN_KEY]
    assert backend.whoami(new_token).project_id == target
    with pytest.raises(BackendError):
        backend.whoami(old_token)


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
    joined = ' '.join(_texts(at.markdown))
    assert 'Kiểm tra hợp lệ' in joined and 'Chưa có gì được ghi vào Plane' in joined
    assert not any('[Agent mock]' in m or 'PENDING_REVIEW' in m for m in _texts(at.markdown))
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


def test_unassigned_proposal_shows_f03_top3(backend):
    token = backend.login_sandbox(MEMBER, P)
    backend.send_chat(token, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    rv = _view('review', token)
    assert not rv.exception
    assert any('Phù hợp cao' in m for m in _texts(rv.markdown))
    assert any('tm-cand-list' in m for m in _texts(rv.markdown))


def test_batch_approve_button_only_approves_allowed_actions(backend):
    token = backend.login_sandbox(MEMBER, P)
    at = _view('review', token)
    _batch_confirm(at).check().run()
    next(b for b in at.button if b.label == 'Duyệt 1 mục đã chọn').click().run()
    assert not at.exception
    res = backend.get_result_view(token)
    assert res.find('act-demo-0002').action.status == ActionStatus.SUCCESS
    assert res.find('act-demo-0003').action.status == ActionStatus.PENDING_REVIEW   # cần Owner, vẫn chờ


def test_review_redesign_keeps_approval_guidance_and_batch_actions(backend):
    at = _view('review', backend.login_sandbox(OWNER, P))
    assert not at.exception
    assert _texts(at.title) == ['Phê duyệt']
    assert [option.split(' (')[0] for option in at.radio(key='tm_review_filter').options] == [
        'Chờ duyệt', 'Đã xử lý'
    ]
    text = ' '.join([*_texts(at.markdown), *_texts(at.caption)])
    assert 'AI chỉ đề xuất' in text and 'kiểm tra lại' in text and 'Trace & Audit' in text
    assert {'Lô đề xuất', 'Trước khi duyệt'} <= set(_texts(at.subheader))
    assert 'F06 — duyệt / từ chối / sửa từng action' not in text
    assert next(b for b in at.button if b.key == 'tm_review_approve_selected').disabled


def test_batch_reject_selected_actions_uses_backend(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    at.checkbox(key='tm_review_selected_act-demo-0001').check()
    at.checkbox(key='tm_review_selected_act-demo-0002').check()
    at.run()
    reject = next(b for b in at.button if b.key == 'tm_review_reject_selected')
    assert not reject.disabled
    reject.click().run()
    assert not at.exception
    result = backend.get_result_view(token)
    assert result.find('act-demo-0001').action.status == ActionStatus.REJECTED
    assert result.find('act-demo-0002').action.status == ActionStatus.REJECTED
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


def _batch_confirm(at: AppTest):
    return next(c for c in at.checkbox if c.label == 'Chọn tất cả')


def _batch_button(at: AppTest):
    return next(b for b in at.button if b.key == 'tm_review_approve_selected')


def test_batch_approve_refuses_revision_changed_after_user_viewed(backend):
    """Regression P2-1 (Codex, ce41033): phiên A xem lô, phiên B sửa act-demo-0002 → rev 2; A bấm
    duyệt theo lô — nội dung mới không được áp dụng trước khi người dùng xem lại."""
    a_tok = backend.login_sandbox(OWNER, P)
    b_tok = backend.login_sandbox(OWNER, P)
    at = _view('review', a_tok)
    _batch_confirm(at).check().run()
    _edit_in_other_session(backend, b_tok, 'act-demo-0002', priority=Priority.MEDIUM)
    _batch_button(at).click().run()
    assert not at.exception
    assert any('đã thay đổi' in e for e in _texts(at.error))
    res = backend.get_result_view(a_tok)
    a2 = res.find('act-demo-0002')
    assert a2.action.status == ActionStatus.PENDING_REVIEW and a2.action.revision == 2
    assert [x.decision for x in a2.approvals] == [ReviewDecision.EDIT]           # chỉ có EDIT của B
    assert all(res.find(x).action.status == ActionStatus.PENDING_REVIEW               # không gửi phần nào của lô
               for x in backend._state[P].reviews['rr-demo-0002'].action_ids)
    assert backend._state[P].svc.store.write_calls == []
    # Bản mới đã được render; quyết định tiếp theo chỉ áp dụng revision 2 đang hiển thị.
    _batch_button(at).click().run()
    assert not at.exception
    a2 = backend.get_result_view(a_tok).find('act-demo-0002')
    assert a2.action.status == ActionStatus.SUCCESS
    assert [(x.decision, x.revision) for x in a2.approvals][-1] == (ReviewDecision.APPROVE, 2)


def test_single_approve_not_applied_to_revision_changed_after_user_viewed(backend):
    """Không cho duyệt ngay khi nội dung thay đổi giữa lần xem trước và lần gửi."""
    a_tok = backend.login_sandbox(OWNER, P)
    b_tok = backend.login_sandbox(OWNER, P)
    at = _view('review', a_tok)
    _edit_in_other_session(backend, b_tok, 'act-demo-0001', priority=Priority.MEDIUM)
    at.run()
    assert not at.exception
    submit = next(b for b in at.button if b.key.startswith('tm_approve_act-demo-0001_'))
    assert submit.disabled
    assert any('Nội dung đề xuất đã thay đổi' in m for m in _texts(at.warning))
    a1 = backend.get_result_view(a_tok).find('act-demo-0001')
    assert a1.action.status == ActionStatus.PENDING_REVIEW and a1.action.revision == 2
    assert all(x.decision != ReviewDecision.APPROVE for x in a1.approvals)
    assert backend._state[P].svc.store.write_calls == []


def test_edit_form_creates_new_revision(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    next(b for b in at.button if b.key == 'tm_edit_toggle_act-demo-0001_1').click().run()
    at.selectbox(key='tm_review_edit_act-demo-0001_1_priority').set_value('medium')
    next(b for b in at.button if b.label == 'Lưu & kiểm tra lại').click().run()
    assert not at.exception
    a = backend.get_review_view(token).find('act-demo-0001').action
    assert a.revision == 2 and a.payload.priority.value == 'medium' and a.status == ActionStatus.PENDING_REVIEW


def test_batch_submit_widget_changes_with_displayed_payload(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    _edit_in_other_session(backend, token, 'act-demo-0003', description='Nội dung mới')
    at.run()
    assert not at.exception
    assert any('Nội dung đề xuất đã thay đổi' in m for m in _texts(at.warning))


# ------------------------------------------------------------------ Trace Viewer + dữ liệu MiniShop

MS = 'proj-minishop'


def test_login_defaults_to_minishop_demo_project(backend):
    at = _app()
    next(b for b in at.button if b.label == 'Vào sandbox').click().run()     # tài khoản mặc định
    assert backend.whoami(at.session_state[common.TOKEN_KEY]).project_id == MS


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


def test_dashboard_open_other_project_switches_session_and_shows_detail(backend):
    at = _login(_app(), MEMBER)                                 # MEMBER thuộc cả P và MKT
    old_token = at.session_state[common.TOKEN_KEY]
    next(b for b in at.button if b.key == f'tm_proj_open_{MKT.replace("-", "-")}').click().run()
    assert not at.exception
    new_token = at.session_state[common.TOKEN_KEY]
    assert backend.whoami(new_token).project_id == MKT
    with pytest.raises(BackendError):
        backend.whoami(old_token)
    assert any('Marketing Demo Sandbox' in t.value for t in at.title)    # đang ở trang chi tiết dự án
