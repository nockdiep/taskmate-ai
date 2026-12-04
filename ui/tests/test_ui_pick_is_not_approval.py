"""P0 regression: bấm "Chọn người phụ trách" bị hiểu là đã phê duyệt.

RCA (đã kiểm tra bằng AppTest + Chrome headless qua CDP, backend offline): luồng dữ liệu ĐÚNG — chọn người chỉ gửi MỘT
quyết định EDIT (revision mới, vẫn PENDING_REVIEW), không có Approval APPROVE, không có Execution. Lỗi nằm ở hiển thị:
sau đợt chỉnh UI/UX, `_render_last_response` báo "Đã tiếp nhận quyết định." (st.success) cho MỌI phản hồi ACCEPTED, kể cả
EDIT — đúng câu xác nhận khi bấm Duyệt. Bản trước đợt chỉnh in trạng thái từng action (→ PENDING_REVIEW) nên không nhầm.

Form Phê duyệt gộp (một form/nhóm): chọn/đổi người phụ trách hay các trường khác KHÔNG gửi gì; chỉ nút
"Phê duyệt & Ghi Plane" (kèm xác nhận đã xem) mới gửi: EDIT (lưu thay đổi) → đọc lại → APPROVE đúng revision/hash MỚI.
Bản sửa không đạt kiểm tra → chỉ có EDIT, không APPROVE; rerun/refresh không gửi lại.
Luồng THẬT: LangGraph + F03 (ranker offline) + F07 + F06 SQLite, Plane MOCK. Không Anthropic, không Plane WRITE.
"""
from __future__ import annotations

import pytest

from shared.models import ActionStatus
from ui.agent_backend import AgentBackend
from ui.tests.test_ui_agent_backend import OWNER, P, _view
from ui.tests import review_helpers as rh
from ui.tests.test_ui_f03_recommendation_view import _make
from ui.views import review

st_testing = pytest.importorskip('streamlit.testing.v1')
PICK_LABEL = 'Người phụ trách'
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
    """Chọn ứng viên F03 trong dropdown người phụ trách (chưa bấm nút nào)."""
    av = _av(b, tok)
    member = av.recommendation.recommendation.candidates[rank].member_id
    rh.set_field(page, av.action, 'assignee', member)
    return member


def test_changing_picker_selection_sends_nothing(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    av = _av(b, tok)
    for c in [*av.recommendation.recommendation.candidates, *av.recommendation.recommendation.candidates[:1]]:
        rh.set_field(page, av.action, 'assignee', c.member_id)
        rh.set_field(page, av.action, 'prio', 'high')
        page.run()                                           # mỗi thao tác trên UI = một lần rerun
        assert not page.exception
    assert sent == []
    _no_approval_effects(b, tok)


def test_pick_without_confirm_sends_nothing(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    _pick(page, b, tok)
    rh.approve(page, confirmed=False)
    assert not page.exception and sent == []
    _no_approval_effects(b, tok)
    assert not page.success


def test_pick_then_approve_creates_one_approval_on_new_revision(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    before = _av(b, tok).action
    member = _pick(page, b, tok)
    rh.approve(page)
    assert not page.exception
    assert _decisions(sent) == ['EDIT', 'APPROVE']           # lưu thay đổi rồi mới duyệt, không có thứ tự khác
    a = b.get_review_view(tok).find(before.action_id).action  # nhóm một việc đã đủ quyết định → không còn PENDING
    assert a.revision == before.revision + 1 and a.payload.assignee_ids == [member]
    [approval] = _approves(b)
    assert (approval.action_id, approval.revision, approval.reviewed_payload_hash) == \
        (a.action_id, a.revision, a.payload_hash)          # duyệt ĐÚNG revision/hash mới, không phải bản đã xem
    assert DECISION_ACK in [m.value for m in page.success]


def test_rerun_after_approve_does_not_resubmit(ui):
    b, tok, sent = ui
    page = _view('review', tok)
    _pick(page, b, tok)
    rh.approve(page)
    for _ in range(3):
        page.run()
        assert not page.exception
    fresh = _view('review', tok)                             # phiên mới (refresh trình duyệt)
    assert not fresh.exception
    assert _decisions(sent) == ['EDIT', 'APPROVE'] and len(_approves(b)) == 1


def test_validation_failure_after_edit_is_not_auto_approved(ui, monkeypatch):
    b, tok, sent = ui
    real_view = b.get_review_view
    first_rev = _av(b, tok).action.revision

    def failing(token):
        v = real_view(token)
        for g in v.groups:
            for av in g.actions:
                if av.action.revision > first_rev and av.validation is not None:
                    object.__setattr__(av, 'validation', av.validation.model_copy(update={'passed': False}))
        return v
    monkeypatch.setattr(b, 'get_review_view', failing)
    page = _view('review', tok)
    _pick(page, b, tok)
    rh.approve(page)
    assert not page.exception
    assert _decisions(sent) == ['EDIT']                      # đã lưu bản sửa nhưng KHÔNG gửi APPROVE
    assert any('CHƯA phê duyệt' in m.value for m in page.error)
    _no_approval_effects(b, tok)


def test_single_form_with_one_approve_and_one_reject(ui):
    b, tok, _ = ui
    page = _view('review', tok)
    in_form = [x for x in page.button if rh.in_form(x)]
    assert sorted(x.label for x in in_form) == sorted([review.APPROVE_LABEL, review.REJECT_LABEL])
    assert len({x.proto.form_id for x in in_form}) == 1
    assert next(x for x in in_form if x.label == review.APPROVE_LABEL).proto.type == 'primary'
    assert not any(x.label in ('Chọn người phụ trách', 'Lưu Cycle', 'Gửi quyết định') for x in page.button)
