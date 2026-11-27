"""Test Streamlit app + views bằng streamlit.testing (AppTest), không cần trình duyệt.

Backend là `st.cache_resource` dùng chung trong process, nên AppTest (chạy script trong cùng process)
và test cùng thấy MỘT DemoBackend; mỗi test xóa cache để có sandbox sạch.
"""
from __future__ import annotations

import re
import uuid
from pathlib import Path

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
from ui.views import common, layout  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / 'app.py')
P, MKT = 'proj-taskmate-demo', 'proj-marketing-demo'
OWNER, MEMBER = 'demo-user-an', 'demo-user-binh'
TIMEOUT = 30
DASHBOARD_TITLE = 'Chào mừng đến với TaskMate AI 👋'
PAGE_KEYS = {'dashboard', 'chat', 'review', 'work_items', 'trace', 'settings', 'proposal'}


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


# ------------------------------------------------------------------ review / result

def test_review_member_sees_pending_and_cannot_decide(backend):
    at = _view('review', backend.login_sandbox(MEMBER, P))
    assert not at.exception
    assert any('Đang chờ duyệt' in w for w in _texts(at.warning))
    submit = [b for b in at.button if b.label == 'Gửi quyết định']
    assert not next(b for b in submit if 'act-demo-0002' in b.key).disabled
    assert next(b for b in submit if 'act-demo-0001' in b.key).disabled
    assert backend.get_review_view(at.session_state[common.TOKEN_KEY]).actions[0].action.status \
        == ActionStatus.PENDING_REVIEW


def test_review_owner_approves_then_executor_mock_runs(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    submit = next(b for b in at.button if b.label == 'Gửi quyết định')     # form đầu tiên = act-demo-0001
    assert not submit.disabled
    submit.click().run()
    assert backend.get_result_view(token).find('act-demo-0001').action.status == ActionStatus.PENDING_REVIEW
    assert backend._state[P].svc.store.write_calls == []
    submit = next(b for b in at.button if b.label == 'Gửi quyết định')
    decision = at.radio(key='tm_decision_act-demo-0001_1')
    assert decision.value is None
    decision.set_value(decision.options[0])
    submit.click().run()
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
    decision = page.radio(key='tm_decision_act-demo-0001_1')
    assert decision.value is None
    decision.set_value(decision.options[0])
    next(b for b in page.button if b.label == 'Gửi quyết định').click().run()
    assert not page.exception
    assert 'Đã tiếp nhận quyết định.' in _texts(page.success)
    assert any('Đang chờ cập nhật' in message for message in _texts(page.info))
    assert all(r.key != 'tm_decision_act-demo-0001_1' for r in page.radio)
    page.button(key='tm_review_refresh_act-demo-0001').click().run()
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


def test_unassigned_proposal_shows_f03_top3(backend):
    token = backend.login_sandbox(MEMBER, P)
    backend.send_chat(token, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    rv = _view('review', token)
    assert not rv.exception
    assert any('Phù hợp cao' in m for m in _texts(rv.markdown))
    assert any(e.label.startswith(common.F03_EXPANDER_PREFIX) for e in rv.expander)


def test_batch_approve_button_only_approves_allowed_actions(backend):
    token = backend.login_sandbox(MEMBER, P)
    at = _view('review', token)
    _batch_confirm(at).check()
    next(b for b in at.button if b.label == '✅ Duyệt tất cả (1)').click().run()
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


def _batch_confirm(at: AppTest):
    return next(c for c in at.checkbox if c.label == 'Tôi đã xem nội dung từng action')


def _batch_button(at: AppTest):
    return next(b for b in at.button if b.label.startswith('✅ Duyệt tất cả'))


def test_batch_approve_refuses_revision_changed_after_user_viewed(backend):
    """Regression P2-1 (Codex, ce41033): phiên A xem lô, phiên B sửa act-demo-0002 → rev 2; A bấm
    "Duyệt tất cả" trước đây gửi APPROVE cho rev 2 (lấy lại view mới khi submit) — duyệt nội dung chưa xem."""
    a_tok = backend.login_sandbox(OWNER, P)
    b_tok = backend.login_sandbox(OWNER, P)
    at = _view('review', a_tok)
    _batch_confirm(at).check()
    _edit_in_other_session(backend, b_tok, 'act-demo-0002', priority=Priority.MEDIUM)
    _batch_button(at).click().run()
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
    assert _batch_confirm(at).value is False
    _batch_confirm(at).check()
    _batch_button(at).click().run()
    assert not at.exception
    a2 = backend.get_result_view(a_tok).find('act-demo-0002')
    assert a2.action.status == ActionStatus.SUCCESS
    assert [(x.decision, x.revision) for x in a2.approvals][-1] == (ReviewDecision.APPROVE, 2)


def test_single_approve_not_applied_to_revision_changed_after_user_viewed(backend):
    """P2-1 (duyệt đơn lẻ): form gắn khóa action_id+revision — bấm "Gửi quyết định" trên rev 1 sau khi phiên
    khác đã sửa thành rev 2 không được duyệt rev 2."""
    a_tok = backend.login_sandbox(OWNER, P)
    b_tok = backend.login_sandbox(OWNER, P)
    at = _view('review', a_tok)
    submit = next(b for b in at.button if b.label == 'Gửi quyết định')     # act-demo-0001 rev 1
    decision = at.radio(key='tm_decision_act-demo-0001_1')
    assert decision.value is None
    decision.set_value(decision.options[0])
    _edit_in_other_session(backend, b_tok, 'act-demo-0001', priority=Priority.MEDIUM)
    submit.click().run()
    assert not at.exception
    a1 = backend.get_result_view(a_tok).find('act-demo-0001')
    assert a1.action.status == ActionStatus.PENDING_REVIEW and a1.action.revision == 2
    assert all(x.decision != ReviewDecision.APPROVE for x in a1.approvals)
    assert backend._state[P].svc.store.write_calls == []


def test_edit_form_creates_new_revision(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    at.selectbox(key='tm_edit_act-demo-0001_1_prio').set_value('medium')
    next(b for b in at.button if b.label == 'Lưu bản sửa (EDIT)').click().run()   # form sửa đầu tiên = act-demo-0001
    assert not at.exception
    a = backend.get_review_view(token).find('act-demo-0001').action
    assert a.revision == 2 and a.payload.priority.value == 'medium' and a.status == ActionStatus.PENDING_REVIEW


def test_batch_submit_widget_changes_with_displayed_payload(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    original_button = _batch_button(at).id
    _edit_in_other_session(backend, token, 'act-demo-0003', description='Nội dung mới')
    at.run()
    assert not at.exception
    assert _batch_button(at).id != original_button
    assert not _batch_confirm(at).value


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
