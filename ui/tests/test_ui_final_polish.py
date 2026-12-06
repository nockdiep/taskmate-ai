"""Hoàn thiện UI/UX cuối: KPI card tương tác, trạng thái dữ liệu Dashboard, phản hồi trợ lý dễ hiểu, trạng thái thực thi
theo dữ liệu thật và nhất quán giữa Phê duyệt / Chi tiết đề xuất. Chỉ lớp presentation — backend và core không đổi."""
from __future__ import annotations

import dataclasses
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip('streamlit', reason='Cần streamlit để test UI')

from streamlit.testing.v1 import AppTest  # noqa: E402

from shared.models import ActionStatus  # noqa: E402
from ui.views import common, dashboard  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / 'app.py')
TIMEOUT = 30
P, OWNER = 'proj-taskmate-demo', 'demo-user-an'


@pytest.fixture
def backend():
    common.get_backend.clear()
    b = common.get_backend()
    yield b
    common.get_backend.clear()


def _render_dashboard() -> None:
    from ui.views import dashboard as d
    d.render()


def _texts(at) -> str:
    return ' '.join(str(e.value) for e in [*at.markdown, *at.caption])


# ----------------------------------------------------------------------------- phản hồi trợ lý


def test_system_proposal_message_is_rewritten_without_technical_terms():
    raw = ('[Agent] Đã lập 2 đề xuất (F07 đạt), đang chờ phê duyệt: "A"; "B". Chưa có thay đổi nào trên Plane.')
    text, detail = common.agent_message(raw)
    assert '[Agent]' not in text and 'F07' not in text and detail is None
    assert '2 đề xuất' in text and 'kiểm tra an toàn' in text and 'Chưa có thay đổi nào trên Plane' in text


def test_stop_message_is_friendly_and_technical_detail_is_kept_not_hidden():
    raw = '[Agent] Dừng (LIMIT_REACHED · agent_time): hết ngân sách thời gian của Agent (120s/run, §3.2)'
    text, detail = common.agent_message(raw)
    assert 'LIMIT_REACHED' not in text and '§' not in text and 'chưa hoàn tất' in text
    assert detail == raw                                                    # nguyên văn vẫn xem được (chẩn đoán)


def test_agent_business_answer_is_kept_verbatim_only_prefix_removed():
    text, detail = common.agent_message('[Agent] Dự án có 17 công việc; 2 việc quá hạn.')
    assert text == 'Dự án có 17 công việc; 2 việc quá hạn.' and detail is None
    assert common.agent_message('Câu trả lời khác') == ('Câu trả lời khác', None)


# ----------------------------------------------------------------------------- trạng thái thực thi theo dữ liệu thật


def _views(backend):
    token = backend.login_sandbox(OWNER, P)
    return backend.get_result_view(token).actions


def _as(av, status, execution=None):
    action = av.action.model_copy(update={'status': status, 'batch_id': 'batch-x'})
    return dataclasses.replace(av, action=action, execution=execution, note='Đã duyệt. F08 chưa được nối (G07)')


def test_partial_batch_message_and_no_executing_claim_before_worker(backend):
    av = _views(backend)[0]
    approved, pending = _as(av, ActionStatus.APPROVED), _as(av, ActionStatus.PENDING_REVIEW)
    text, _ = common.action_state_text(approved, [approved, pending])
    assert text.startswith('Đã duyệt công việc này. Còn 1 công việc trong nhóm chưa được quyết định.')
    alone, _ = common.action_state_text(approved, [approved])
    assert alone.startswith('Đã duyệt — chờ hệ thống thực thi') and 'Đang thực thi' not in alone
    assert common.business_note(approved) is None                          # ghi chú G07 lỗi thời không hiển thị
    assert common.group_progress([approved, pending]) == {'total': 2, 'approved': 1, 'rejected': 0,
                                                         'undecided': 1, 'expired': 0}


def test_verified_only_with_confirmed_readback(backend):
    token = backend.login_sandbox(OWNER, P)
    group = next(g for g in backend.get_review_view(token).groups if g.pending_actions)
    av = group.pending_actions[0]
    a = av.action
    backend.submit_review_decisions(token, {
        'review_request_id': group.review.review_request_id, 'submission_id': 'sub-polish-1',
        'decisions': [{'action_id': a.action_id, 'decision': 'APPROVE', 'revision': a.revision,
                       'reviewed_payload_hash': a.payload_hash}]})
    done = backend.get_result_view(token).find(a.action_id)
    assert done.execution is not None and done.execution.readback is not None and done.execution.readback.confirmed
    assert common.action_state_text(done)[0] == 'Đã thực hiện và xác minh thành công.'
    no_rb = dataclasses.replace(done, execution=done.execution.model_copy(update={'readback': None}))
    text, tone = common.action_state_text(no_rb)
    assert 'xác minh thành công' not in text and tone == 'warn'           # không báo thành công khi chưa readback


def test_expired_rejected_and_pending_texts(backend):
    av = _views(backend)[0]
    assert common.action_state_text(_as(av, ActionStatus.EXPIRED))[0].startswith('Hết hạn')
    assert common.action_state_text(_as(av, ActionStatus.REJECTED))[0].startswith('Đã từ chối')
    assert common.action_state_text(_as(av, ActionStatus.PENDING_REVIEW))[0].startswith('Chờ phê duyệt')


# ----------------------------------------------------------------------------- Dashboard: trạng thái dữ liệu


def _wi(backend, **update):
    token = backend.login_sandbox(OWNER, P)
    return dataclasses.replace(backend.get_work_items_view(token), **update), token


def test_data_states_distinguish_partial_unavailable_empty(backend):
    wi, _ = _wi(backend)
    assert dashboard.data_state(wi) == 'COMPLETE'
    assert dashboard.data_state(dataclasses.replace(wi, read_complete=False)) == 'PARTIAL'
    assert dashboard.data_state(dataclasses.replace(wi, read_complete=False, items=[])) == 'UNAVAILABLE'
    assert dashboard.data_state(dataclasses.replace(wi, items=[])) == 'EMPTY'


def test_dashboard_unavailable_read_does_not_show_zero_as_fact(backend, monkeypatch):
    wi, token = _wi(backend, read_complete=False, items=[])
    monkeypatch.setattr(type(backend), 'get_work_items_view', lambda self, t: wi)
    at = AppTest.from_function(_render_dashboard, default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    at.run()
    assert not at.exception
    html = _texts(at)
    assert 'Chưa thể tải danh sách công việc' in html and 'không có nghĩa là dự án trống' in html
    assert 'tm-donut' not in html                                          # không vẽ biểu đồ rỗng
    assert '<div class="tm-kpi__value">0</div>' not in html.split('Chờ phê duyệt')[0]
    assert any(b.key == 'tm_dash_reload' for b in at.button)
    assert 'complete=false' not in html


def test_dashboard_partial_read_marks_numbers_as_incomplete_and_keeps_only_token(backend, monkeypatch):
    full, token = _wi(backend)
    part = dataclasses.replace(full, read_complete=False, items=full.items[:1], fetched_at=datetime.now(timezone.utc))
    monkeypatch.setattr(type(backend), 'get_work_items_view', lambda self, t: part)
    at = AppTest.from_function(_render_dashboard, default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    at.run()
    html = _texts(at)
    assert 'Chưa tải đầy đủ dữ liệu dự án' in html and 'có thể thiếu' in html
    assert {k for k in at.session_state if str(k).startswith('tm_') and not str(k).startswith('tm_dash_')} \
        == {common.TOKEN_KEY}                                               # không lưu dữ liệu dự án trong session


def test_dashboard_empty_project_says_so(backend, monkeypatch):
    wi, token = _wi(backend, items=[])
    monkeypatch.setattr(type(backend), 'get_work_items_view', lambda self, t: wi)
    at = AppTest.from_function(_render_dashboard, default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    at.run()
    assert 'Dự án chưa có công việc nào' in _texts(at)


# ----------------------------------------------------------------------------- KPI card tương tác


def _app(backend):
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    next(s for s in at.selectbox if s.label == 'Project').set_value(P)
    at.run()
    next(s for s in at.selectbox if s.label == 'Đăng nhập với vai trò').set_value(OWNER)
    next(b for b in at.button if b.label == 'Vào sandbox').click()
    return at.run()


def test_kpi_cards_are_the_click_targets_without_extra_link_buttons(backend):
    at = _app(backend)
    assert not at.exception
    labels = {b.label for b in at.button}
    for old in ('Xem công việc', 'Xem việc chưa giao', 'Xem đề xuất đang chờ', 'Xem việc quá hạn'):
        assert old not in labels                                            # nút điều hướng thừa đã bỏ
    keys = {b.key for b in at.button}
    assert {'tm_dash_work', 'tm_dash_review'} <= keys                       # nút thật (Tab/Enter) phủ toàn card
    from ui.views.theme import CSS
    assert 'st-key-tm_kpi_card_' in CSS and 'focus-visible' in CSS and ':hover .tm-kpi' in CSS


def test_kpi_navigation_does_not_call_agent_or_write(backend, monkeypatch):
    at = _app(backend)
    token = at.session_state[common.TOKEN_KEY]
    monkeypatch.setattr(type(backend), 'send_chat', lambda *a, **k: pytest.fail('điều hướng đã gọi Agent'))
    before = len(backend.get_result_view(token).plane_writes)
    at.button(key='tm_dash_review').click().run()
    assert not at.exception and at.query_params['scope'] in ('pending', ['pending'])
    assert [t.value for t in at.title] == ['Phê duyệt']
    assert len(backend.get_result_view(token).plane_writes) == before
