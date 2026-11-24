"""F06 chọn người phụ trách từ ứng viên F03 (SPEC v7.2 §5.4 bước 7, §6: "chọn ứng viên F03 hoặc thành viên hợp lệ khác").

RCA: backend đã hỗ trợ (EDIT assignee_ids → revision mới → F07 validate → review mới), nhưng UI chỉ có ô chọn trong
expander "Sửa đề xuất (EDIT)" (đóng sẵn, trộn mọi trường) tách khỏi danh sách ứng viên; form quyết định chỉ có
Duyệt/Từ chối. Các test khóa: bộ chọn riêng cạnh gợi ý F03, mặc định "chưa giao", gửi Plane member ID (không dùng tên),
chọn → revision mới phải duyệt lại, member không hợp lệ bị F07 chặn, F07 revalidate (đường F08) kiểm assignee.

Luồng THẬT: LangGraph + F03 thật (Plane MOCK, ranker offline xác định) + F07 + F06 SQLite. Không Anthropic/Plane WRITE.
"""
from __future__ import annotations

import pytest

from shared.models import ActionStatus
from ui.agent_backend import AgentBackend
from ui.tests.test_ui_agent_backend import OWNER, P, _view
from ui.tests.test_ui_f03_recommendation_view import _make, _roster_names

st_testing = pytest.importorskip('streamlit.testing.v1')
PICK_LABEL = 'Người phụ trách'
OUTSIDER = '00000000-0000-4000-8000-000000000099'


@pytest.fixture
def ui_backend(tmp_path, monkeypatch):
    from ui.views import common
    b = _make(tmp_path)
    tok = b.login_sandbox(OWNER, P)
    assert 'chờ phê duyệt' in b.send_chat(tok, 'Tạo task "Viết báo cáo kiểm thử UI"')
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: b))
    common.get_backend.clear()
    yield b, tok
    common.get_backend.clear()
    b.close()


def _pending(b, tok):
    [g] = [g for g in b.get_review_view(tok).groups if g.review.status == 'PENDING']
    [av] = g.actions
    return g, av


def _picker(page):
    return next((select for select in page.selectbox if select.label == PICK_LABEL), None)


def _edit(b, tok, assignee_ids, submission='s-edit'):
    g, av = _pending(b, tok)
    a = av.action
    edited = a.payload.model_copy(update={'assignee_ids': assignee_ids}).model_dump(mode='json')
    return a, b.submit_review_decisions(tok, {
        'review_request_id': g.review.review_request_id, 'submission_id': submission,
        'decisions': [{'action_id': a.action_id, 'decision': 'EDIT', 'revision': a.revision,
                       'reviewed_payload_hash': a.payload_hash, 'edited_payload': edited}]})


def _approve(b, tok, submission='s-approve'):
    g, av = _pending(b, tok)
    a = av.action
    resp = b.submit_review_decisions(tok, {
        'review_request_id': g.review.review_request_id, 'submission_id': submission,
        'decisions': [{'action_id': a.action_id, 'decision': 'APPROVE', 'revision': a.revision,
                       'reviewed_payload_hash': a.payload_hash}]})
    return a, g, resp


# ------------------------------------------------------------------ UI: chọn người trong form Sửa, mặc định chưa giao


def test_review_edit_form_offers_assignee_picker_defaulting_to_unassigned(ui_backend):
    b, tok = ui_backend
    _, av = _pending(b, tok)
    page = _view('review', tok)
    assert not page.exception
    assert _picker(page) is None
    next(btn for btn in page.button if btn.key.startswith(f'tm_edit_toggle_{av.action.action_id}_')).click().run()
    picker = _picker(page)
    assert picker is not None, 'RCA: form Sửa không có bộ chọn người phụ trách'
    cands = [c.member_id for c in av.recommendation.recommendation.candidates]
    assert picker.value == '__none__'                                    # không tự chọn top-1
    assert list(picker.options)[0] == '(chưa giao)'
    assert all(any(o.startswith(f'F03 #{i + 1}') for o in picker.options) for i in range(len(cands)))


def test_picking_a_candidate_submits_member_id_and_requires_new_approval(ui_backend):
    b, tok = ui_backend
    _, av = _pending(b, tok)
    top = av.recommendation.recommendation.candidates[0]
    page = _view('review', tok)
    next(btn for btn in page.button if btn.key.startswith(f'tm_edit_toggle_{av.action.action_id}_')).click().run()
    _picker(page).set_value(top.member_id)
    next(btn for btn in page.button if btn.label == 'Lưu & kiểm tra lại').click().run()
    assert not page.exception
    _, now = _pending(b, tok)
    a = now.action
    assert a.revision == 2 and a.status == ActionStatus.PENDING_REVIEW      # EDIT → phải duyệt lại
    assert a.payload.assignee_ids == [top.member_id]                         # Plane member ID thật, không phải tên
    assert now.assignee_names == [_roster_names()[top.member_id]]            # Full name hiển thị trước khi duyệt
    assert now.recommendation is not None                                    # gợi ý + bằng chứng còn nguyên
    again = _view('review', tok)
    next(btn for btn in again.button if btn.key.startswith(f'tm_edit_toggle_{a.action_id}_')).click().run()
    assert _picker(again).value == top.member_id                             # lựa chọn hiển thị trước khi duyệt


def test_keeping_unassigned_does_not_create_a_revision(ui_backend):
    b, tok = ui_backend
    _, before = _pending(b, tok)
    page = _view('review', tok)
    next(btn for btn in page.button if btn.key.startswith(f'tm_edit_toggle_{before.action.action_id}_')).click().run()
    assert _picker(page).value == '__none__'
    next(btn for btn in page.button if btn.label == 'Lưu & kiểm tra lại').click().run()
    assert not page.exception
    _, av = _pending(b, tok)
    assert av.action.revision == 1 and av.action.payload.assignee_ids is None


# ------------------------------------------------------------------ backend: member không hợp lệ, phê duyệt, F07 trước F08


def test_invalid_member_id_is_rejected_by_f07_and_never_approvable(ui_backend):
    b, tok = ui_backend
    a, resp = _edit(b, tok, [OUTSIDER])
    assert resp.status == 'ACCEPTED'                                         # F06 nhận quyết định…
    st = b._state(next(iter(b._threads)))
    after = next(x for x in st.draft_actions if x.action_id == a.action_id)
    assert after.status == ActionStatus.INVALIDATED                          # …nhưng F07 chặn bản sửa (fail closed)
    assert after.payload.assignee_ids == [OUTSIDER] and st.errors
    assert not [g for g in b.get_review_view(tok).groups if g.review.status == 'PENDING']


def test_approval_after_pick_binds_revision_hash_and_f07_revalidates_assignee(ui_backend):
    b, tok = ui_backend
    _, av = _pending(b, tok)
    pick = av.recommendation.recommendation.candidates[0].member_id
    _edit(b, tok, [pick])
    a2, g2, resp = _approve(b, tok)
    assert resp.status == 'ACCEPTED'
    done = b.get_result_view(tok).find(a2.action_id).action
    assert done.status == ActionStatus.APPROVED and done.payload.assignee_ids == [pick] and done.revision == 2
    [approval] = [x for x in b.runtime.review.approvals(g2.review.review_request_id) if x.action_id == a2.action_id]
    assert (approval.revision, approval.reviewed_payload_hash) == (2, a2.payload_hash)
    actor = b.whoami(tok)
    reviewer = b.runtime.reviewer(session_user_id=actor.actor_id, project_id=P, plane_member_id=actor.plane_member_id)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    ok = b.runtime.revalidator.revalidate_approved_action(done, approval, actor=reviewer, now=now)   # = revalidate_fn F08
    assert ok.passed, ok.errors
    forged = done.model_copy(update={'payload': done.payload.model_copy(update={'assignee_ids': [OUTSIDER]})})
    assert not b.runtime.revalidator.revalidate_approved_action(forged, approval, actor=reviewer, now=now).passed
