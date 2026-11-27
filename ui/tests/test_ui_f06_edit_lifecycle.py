"""F06 lifecycle ở tầng UI: demo backend đồng bộ ngữ nghĩa với Agent backend, và trang Phê duyệt / Chi tiết đề xuất
hiển thị đúng dữ liệu backend sau EDIT (revision mới, tiến độ nhóm, sửa sau duyệt, lịch sử chỉnh sửa).

Agent: LangGraph + F07 + F06 SQLite thật, ScriptedLLM, Plane MOCK. Demo: service MOCK của nhánh UI. Không Plane WRITE.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from shared.models import ActionStatus, ErrorCode, ReviewDecisionInput, ReviewDecisionItem
from ui.agent_backend import AgentBackend
from ui.demo_backend import BackendError, DemoBackend
from ui.tests.test_ui_unified_chat import F02_LLM, F02_ROUTE, OWNER as AGENT_OWNER, P as AGENT_P, make_backend, meeting_text
from tests.agent_doubles import ScriptedLLM

st_testing = pytest.importorskip('streamlit.testing.v1')

P, OWNER = 'proj-taskmate-demo', 'demo-user-an'
BATCH = ['act-demo-0002', 'act-demo-0003', 'act-demo-0004']


# ----------------------------------------------------------------------------- demo backend: cùng ngữ nghĩa Agent


def _submit(b, tok, decisions):
    view = b.get_review_view(tok)
    rr = next(g.review for g in view.groups if any(av.action.action_id == decisions[0][0] for av in g.actions))
    items = []
    for aid, kind, changes in decisions:
        a = view.find(aid).action
        extra = {'edited_payload': a.payload.model_copy(update=changes)} if kind == 'EDIT' else {}
        items.append(ReviewDecisionItem(action_id=aid, decision=kind, revision=a.revision,
                                        reviewed_payload_hash=a.payload_hash, **extra))
    return b.submit_review_decisions(tok, ReviewDecisionInput(review_request_id=rr.review_request_id,
                                                              submission_id=str(uuid.uuid4()), decisions=items))


@pytest.fixture
def demo():
    b = DemoBackend.from_fixture()
    return b, b.login_sandbox(OWNER, P)


def test_demo_edit_does_not_complete_group_and_only_approved_execute(demo):
    b, t = demo
    store = b._state[P].svc.store
    rr_before = b._state[P].reviews['rr-demo-0002']
    _submit(b, t, [('act-demo-0002', 'APPROVE', None)])
    r = _submit(b, t, [('act-demo-0003', 'EDIT', {'title': 'Bản đã sửa'})])
    assert r.resume_status == 'WAITING' and r.action_results[0].decision_status == 'PENDING_REVIEW'
    assert b._state[P].reviews['rr-demo-0002'].expires_at == rr_before.expires_at          # không kéo dài hạn
    r = _submit(b, t, [('act-demo-0004', 'REJECT', None)])
    assert r.resume_status == 'WAITING' and store.write_calls == []                         # 0003 sửa chưa quyết định
    v = b.get_review_view(t)
    assert v.find('act-demo-0002').action.status == ActionStatus.APPROVED and v.find('act-demo-0002').execution is None
    a3 = v.find('act-demo-0003')
    assert a3.action.revision == 2 and a3.can_decide and a3.approvals == [] and len(a3.edits) == 1
    r = _submit(b, t, [('act-demo-0003', 'APPROVE', None)])
    assert r.resume_status == 'RESUMED'
    res = b.get_result_view(t)
    assert {i: res.find(i).action.status for i in BATCH} == {
        'act-demo-0002': ActionStatus.SUCCESS, 'act-demo-0003': ActionStatus.SUCCESS,
        'act-demo-0004': ActionStatus.REJECTED}
    assert store.work_items[res.find('act-demo-0003').execution.plane_work_item_id].title == 'Bản đã sửa'
    assert res.find('act-demo-0003').execution.revision == 2


def test_demo_edit_after_approve_invalidates_only_that_approval(demo):
    b, t = demo
    _submit(b, t, [('act-demo-0002', 'APPROVE', None), ('act-demo-0003', 'APPROVE', None)])
    v = b.get_review_view(t)
    assert v.find('act-demo-0002').can_edit and not v.find('act-demo-0002').can_decide
    r = _submit(b, t, [('act-demo-0002', 'EDIT', {'title': 'Sửa sau duyệt'})])
    assert r.action_results[0].decision_status == 'PENDING_REVIEW'
    v = b.get_review_view(t)
    a2 = v.find('act-demo-0002')
    assert a2.action.status == ActionStatus.PENDING_REVIEW and a2.action.revision == 2 and a2.can_decide
    assert a2.approvals[0].invalidated_at is not None and a2.edits[0].invalidated_approval
    assert v.find('act-demo-0003').approvals[0].invalidated_at is None                    # action khác giữ nguyên
    assert v.find('act-demo-0003').action.status == ActionStatus.APPROVED
    stale = ReviewDecisionItem(action_id='act-demo-0002', decision='APPROVE', revision=1,
                               reviewed_payload_hash=a2.approvals[0].reviewed_payload_hash)
    resp = b.submit_review_decisions(t, ReviewDecisionInput(review_request_id='rr-demo-0002',
                                                            submission_id='stale', decisions=[stale]))
    assert resp.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    assert b._state[P].svc.store.write_calls == []


def test_demo_rejected_action_cannot_be_edited(demo):
    b, t = demo
    _submit(b, t, [('act-demo-0002', 'REJECT', None)])
    r = _submit(b, t, [('act-demo-0002', 'EDIT', {'title': 'x'})])
    assert r.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID


def test_demo_expired_group_executes_nothing(demo):
    b, t = demo
    _submit(b, t, [('act-demo-0002', 'APPROVE', None)])
    st = b._state[P]
    rr = st.reviews['rr-demo-0002']
    st.reviews['rr-demo-0002'] = rr.model_copy(update={'expires_at': rr.issued_at - timedelta(seconds=1)})
    v = b.get_review_view(t)
    assert v.find('act-demo-0002').action.status == ActionStatus.EXPIRED and st.svc.store.write_calls == []
    with pytest.raises(BackendError):
        _submit(b, t, [('act-demo-0003', 'APPROVE', None)])
    assert st.svc.store.write_calls == []


# ----------------------------------------------------------------------------- Agent backend + trang Streamlit


@pytest.fixture
def agent(tmp_path, monkeypatch):
    from ui.views import common
    b = make_backend(tmp_path / 'ui', ScriptedLLM(list(F02_ROUTE), f02=[{'items': F02_LLM['items'][:2]}]))
    tok = b.login_sandbox(AGENT_OWNER, AGENT_P)
    b.send_chat(tok, meeting_text())
    calls = []
    real = b.submit_review_decisions

    def counted(token, body):
        calls.append(body)
        return real(token, body)
    monkeypatch.setattr(b, 'submit_review_decisions', counted)
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: b))
    common.get_backend.clear()
    yield b, tok, calls
    common.get_backend.clear()
    b.close()


def _render(name):
    import importlib
    importlib.import_module(f'ui.views.{name}').render()


def _page(name, tok, **qp):
    from ui.views import common
    at = st_testing.AppTest.from_function(_render, args=(name,), default_timeout=30)
    at.session_state[common.TOKEN_KEY] = tok
    for k, v in qp.items():
        at.query_params[k] = v
    return at.run()


def _group(b, tok):
    [g] = b.get_review_view(tok).groups
    return g


def _approve_in_page(page, a):
    from ui.views import review
    key = f'tm_decision_{a.action_id}_{a.revision}'
    page.radio(key=key).set_value(page.radio(key=key).options[0])
    next(x for x in page.button if x.proto.form_id == f'tm_decide_{a.action_id}_{a.revision}'
         and x.label == review.SUBMIT_LABEL).click().run()
    assert not page.exception


def _edit_title_in_page(page, a, title):
    k = f'tm_edit_{a.action_id}_{a.revision}'
    page.text_input(key=f'{k}_title').set_value(title)
    next(x for x in page.button if x.proto.form_id == f'{k}_form').click().run()
    assert not page.exception


def test_agent_page_a_approved_b_edited_shows_new_revision_and_waits(agent):
    b, tok, calls = agent
    g = _group(b, tok)
    first, second = [av.action for av in g.actions]
    page = _page('review', tok)
    _approve_in_page(page, first)
    _edit_title_in_page(page, second, 'Tài liệu đã chỉnh sửa')
    assert [d.decision.value for c in calls for d in c.decisions] == ['APPROVE', 'EDIT']
    assert not page.success and any('chưa được duyệt' in m.value for m in page.info)
    g = _group(b, tok)
    assert g.review.status == 'PENDING'
    views = {av.action.action_id: av for av in g.actions}
    assert views[first.action_id].action.status == ActionStatus.APPROVED and views[first.action_id].execution is None
    new = views[second.action_id]
    assert (new.action.revision, new.action.payload.title) == (2, 'Tài liệu đã chỉnh sửa')
    assert new.action.payload_hash == g.review.payload_hashes[second.action_id] and new.can_decide
    assert new.validation is not None and new.validation.passed and new.validation.revision == 2
    assert [(e.from_revision, e.to_revision) for e in new.edits] == [(1, 2)]
    # Trang hiển thị đúng bản mới: form quyết định gắn rev 2, tiến độ nhóm 1/2.
    page.run()
    assert page.get('progress')[0].proto.text == '1/2 công việc đã có quyết định'
    assert any(r.key == f'tm_decision_{second.action_id}_2' for r in page.radio)
    assert not any(r.key == f'tm_decision_{second.action_id}_1' for r in page.radio)
    assert any('Tài liệu đã chỉnh sửa' in str(m.value) for m in page.markdown)
    # Chi tiết đề xuất: lịch sử có dòng chỉnh sửa (không phải approval).
    detail = _page('proposal', tok, action=second.action_id)
    assert not detail.exception
    assert any('phiên bản 1 → 2' in str(m.value) for m in detail.markdown)
    # Refresh / điều hướng không gửi lại.
    page.run()
    _page('review', tok)
    assert len(calls) == 2
    # Duyệt đúng bản mới → nhóm hoàn tất.
    page = _page('review', tok)
    _approve_in_page(page, new.action)
    assert [d.decision.value for c in calls for d in c.decisions] == ['APPROVE', 'EDIT', 'APPROVE']
    done = _group(b, tok)
    assert done.review.status == 'COMPLETED' and done.review.payload_hashes[second.action_id] == new.action.payload_hash
    res = b.get_result_view(tok)
    assert res.find(first.action_id).action.status == ActionStatus.APPROVED          # F08 không nối trong process UI
    assert res.find(second.action_id).action.status == ActionStatus.APPROVED
    assert res.find(second.action_id).action.revision == 2
    assert res.plane_writes == []


def test_agent_page_edit_after_approve_invalidates_and_reopens_decision(agent):
    b, tok, calls = agent
    g = _group(b, tok)
    first, _second = [av.action for av in g.actions]
    page = _page('review', tok)
    _approve_in_page(page, first)
    av = next(x for x in _group(b, tok).actions if x.action.action_id == first.action_id)
    assert av.can_edit and not av.can_decide
    page.run()
    assert any('hủy phê duyệt hiện tại' in c.value for c in page.caption)
    _edit_title_in_page(page, first, 'Sửa sau khi duyệt')
    av = next(x for x in _group(b, tok).actions if x.action.action_id == first.action_id)
    assert av.action.status == ActionStatus.PENDING_REVIEW and av.action.revision == 2 and av.can_decide
    old = [x for x in av.approvals if x.decision.value == 'APPROVE']
    assert len(old) == 1 and old[0].invalidated_at is not None and av.edits[0].invalidated_approval
    page.run()
    assert page.get('progress')[0].proto.text == '0/2 công việc đã có quyết định'
    assert any(r.key == f'tm_decision_{first.action_id}_2' for r in page.radio)
