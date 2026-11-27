"""P0 regression: bấm "Chọn người phụ trách" bị hiểu là đã phê duyệt.

RCA (đã kiểm tra bằng AppTest + Chrome headless qua CDP, backend offline): luồng dữ liệu ĐÚNG — chọn người chỉ gửi MỘT
quyết định EDIT (revision mới, vẫn PENDING_REVIEW), không có Approval APPROVE, không có Execution. Lỗi nằm ở hiển thị:
sau đợt chỉnh UI/UX, `_render_last_response` báo "Đã tiếp nhận quyết định." (st.success) cho MỌI phản hồi ACCEPTED, kể cả
EDIT — đúng câu xác nhận khi bấm Duyệt. Bản trước đợt chỉnh in trạng thái từng action (→ PENDING_REVIEW) nên không nhầm.

Các test khóa: chọn/đổi người không gửi gì; bấm "Chọn người phụ trách" / "Lưu bản sửa" chỉ gửi EDIT và KHÔNG báo
"đã tiếp nhận quyết định"; chỉ Duyệt + Gửi quyết định mới tạo APPROVE; rerun/refresh không gửi lại.
Luồng THẬT: LangGraph + F03 (ranker offline) + F07 + F06 SQLite, Plane MOCK. Không Anthropic, không Plane WRITE.
"""
from __future__ import annotations

import pytest

from shared.models import ActionStatus
from ui.agent_backend import AgentBackend
from ui.tests.test_ui_agent_backend import OWNER, P, _view
from ui.tests.test_ui_f03_recommendation_view import _make

st_testing = pytest.importorskip('streamlit.testing.v1')
PICK_LABEL = 'Người phụ trách'
PICK_BUTTON = 'Chọn người phụ trách'
DECISION_ACK = 'Đã tiếp nhận quyết định.'


@pytest.fixture
def ui(tmp_path, monkeypatch):
    from ui.views import common
    b = _make(tmp_path)
    tok = b.login_sandbox(OWNER, P)
    assert 'chờ phê duyệt' in b.send_chat(tok, 'Tạo task "Viết báo cáo kiểm thử UI"')
    sent = []
    real = b.submit_review_decisions

    def counted(token, body):
        sent.append(body)
        return real(token, body)
    monkeypatch.setattr(b, 'submit_review_decisions', counted)
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: b))
    common.get_backend.clear()
    yield b, tok, sent
    common.get_backend.clear()
    b.close()


def _av(b, tok):
    [g] = [g for g in b.get_review_view(tok).groups if g.review.status == 'PENDING']
    [av] = g.actions
    return av


def _approves(b) -> list:
    out = []
    for _, st in b._project_threads(P):
        if st.review_request_id:
            out += [x for x in b.runtime.review.approvals(st.review_request_id) if x.decision.value == 'APPROVE']
    return out


def _decisions(sent) -> list[str]:
    return [d.decision.value for body in sent for d in body.decisions]


def _no_approval_effects(b, tok):
    av = _av(b, tok)
    assert av.action.status == ActionStatus.PENDING_REVIEW
    assert av.execution is None
    assert _approves(b) == []
    assert b.get_result_view(tok).plane_writes == []


def _pick(page, b, tok, rank=0):
    av = _av(b, tok)
    member = av.recommendation.recommendation.candidates[rank].member_id
    page.radio(key=f'tm_pick_value_{av.action.action_id}_{av.action.revision}').set_value(member)
    form = f'tm_pick_{av.action.action_id}_{av.action.revision}'
    next(x for x in page.button if x.proto.form_id == form and x.label == PICK_BUTTON).click().run()
    assert not page.exception
    return member


def test_changing_picker_selection_sends_nothing(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    av = _av(b, tok)
    radio = page.radio(key=f'tm_pick_value_{av.action.action_id}_{av.action.revision}')
    for c in [*av.recommendation.recommendation.candidates, *av.recommendation.recommendation.candidates[:1]]:
        radio.set_value(c.member_id)
        page.run()                                           # mỗi thao tác trên UI = một lần rerun
        assert not page.exception
    assert sent == []
    _no_approval_effects(b, tok)


def test_pick_button_sends_only_edit_and_is_not_acknowledged_as_a_decision(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    member = _pick(page, b, tok)
    assert _decisions(sent) == ['EDIT']
    _no_approval_effects(b, tok)
    assert _av(b, tok).action.payload.assignee_ids == [member]
    # RCA: banner xanh "Đã tiếp nhận quyết định." (câu xác nhận Duyệt) không được hiện cho thao tác chọn người.
    assert all(DECISION_ACK not in m.value for m in page.success)
    assert not page.success
    assert any('chưa được duyệt' in m.value for m in page.info)


def test_picking_repeatedly_never_approves(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    _pick(page, b, tok, 0)
    _pick(page, b, tok, 1)
    _pick(page, b, tok, 2)
    assert _decisions(sent) == ['EDIT', 'EDIT', 'EDIT']
    assert _av(b, tok).action.revision == 4
    _no_approval_effects(b, tok)
    assert not page.success


def test_save_edit_sends_only_edit_and_is_not_acknowledged_as_a_decision(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    a = _av(b, tok).action
    k = f'tm_edit_{a.action_id}_{a.revision}'
    page.text_input(key=f'{k}_title').set_value(a.payload.title + ' (sửa)')
    page.selectbox(key=f'{k}_prio').set_value('high')
    next(x for x in page.button if x.proto.form_id == f'{k}_form').click().run()
    assert not page.exception
    assert _decisions(sent) == ['EDIT']
    _no_approval_effects(b, tok)
    assert not page.success
    assert any('chưa được duyệt' in m.value for m in page.info)


def test_rerun_after_pick_does_not_resubmit(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    _pick(page, b, tok)
    for _ in range(3):
        page.run()
        assert not page.exception
    assert _decisions(sent) == ['EDIT']
    fresh = _view('review', tok)                             # phiên mới (refresh trình duyệt)
    assert not fresh.exception
    assert _decisions(sent) == ['EDIT']
    _no_approval_effects(b, tok)


def test_only_explicit_approve_creates_one_approval(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    _pick(page, b, tok)
    av = _av(b, tok)
    a = av.action
    radio = page.radio(key=f'tm_decision_{a.action_id}_{a.revision}')
    assert radio.value is None                               # không chọn sẵn Duyệt
    form = f'tm_decide_{a.action_id}_{a.revision}'
    next(x for x in page.button if x.proto.form_id == form).click().run()   # bấm gửi khi chưa chọn → không gửi
    assert _decisions(sent) == ['EDIT'] and _approves(b) == []
    page.radio(key=f'tm_decision_{a.action_id}_{a.revision}').set_value(page.radio(
        key=f'tm_decision_{a.action_id}_{a.revision}').options[0])
    next(x for x in page.button if x.proto.form_id == form).click().run()
    assert not page.exception
    assert _decisions(sent) == ['EDIT', 'APPROVE']
    [approval] = _approves(b)
    assert (approval.action_id, approval.revision, approval.reviewed_payload_hash) == \
        (a.action_id, a.revision, a.payload_hash)
    assert DECISION_ACK in [m.value for m in page.success]
    page.run()
    _view('review', tok)
    assert _decisions(sent) == ['EDIT', 'APPROVE'] and len(_approves(b)) == 1


def test_pick_save_and_decision_buttons_live_in_separate_forms(ui):
    b, tok, _ = ui
    page = _view('review', tok)
    a = _av(b, tok).action
    forms = {x.label: x.proto.form_id for x in page.button if x.proto.form_id}
    assert forms[PICK_BUTTON] == f'tm_pick_{a.action_id}_{a.revision}'
    assert forms['Gửi quyết định'] == f'tm_decide_{a.action_id}_{a.revision}'
    assert forms['Lưu bản sửa (EDIT)'] == f'tm_edit_{a.action_id}_{a.revision}_form'
    assert forms['Lưu Cycle'] == f'tm_cycle_{a.action_id}_{a.revision}'
    assert len(set(forms.values())) == 4
    pick = next(x for x in page.button if x.label == PICK_BUTTON)
    assert pick.proto.type != 'primary'                      # chỉ nút gửi quyết định là nút chính
