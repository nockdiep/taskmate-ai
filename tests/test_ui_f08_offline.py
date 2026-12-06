"""Smoke through Streamlit's approval form with real F06/F07/F08 and a shared mock Plane."""
from __future__ import annotations

import os
import sys

import pytest

from executor import mock_ui
from executor.write_adapter import MockPlaneWriteAdapter
from shared.models import ActionStatus, ErrorCode
from tests.agent_doubles import ScriptedLLM
from ui import agent_backend
from ui.demo_backend import BackendError
from ui.tests.test_ui_agent_backend import ACTORS, APP, F05, F05_ROUTE, MEMBER, OTHER_PROJECT, P, TITLE, _body, _view
from ui.tests import review_helpers as rh
from ui.views import common, review

AppTest = pytest.importorskip('streamlit.testing.v1').AppTest


@pytest.mark.parametrize('executor_env', [None, 'PLANE_WRITE_TOKEN', 'TASKMATE_PROCESS_ROLE'])
def test_live_review_launcher_limits_scope_and_isolates_credentials(monkeypatch, executor_env):
    from streamlit.web import cli
    from ui import live_review

    monkeypatch.setattr(os, 'environ', os.environ.copy())
    monkeypatch.setattr(live_review, 'load_ui_dotenv', lambda: None)
    monkeypatch.setattr(sys, 'argv', ['live_review', '--project-id', P])
    monkeypatch.setenv('PLANE_API_BASE_URL', 'https://api.plane.so')
    monkeypatch.delenv('PLANE_API_HOST_URL', raising=False)
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'test')
    monkeypatch.setenv('PLANE_API_TOKEN', 'test-read')
    monkeypatch.setenv('TASKMATE_PLANE_PROJECT_IDS', f'{P},{OTHER_PROJECT}')
    monkeypatch.setenv('USE_MOCK_PLANE', 'true')
    for name in ('TASKMATE_UI_BACKEND', 'TASKMATE_PLANE_MODE', 'TASKMATE_UI_DATA_DIR', 'PLANE_MCP_SERVER_VERSION',
                 'PLANE_WRITE_TOKEN', 'TASKMATE_PROCESS_ROLE'):
        monkeypatch.delenv(name, raising=False)
    calls = []
    monkeypatch.setattr(cli, 'main', lambda *, args: calls.append(args))
    if executor_env:
        monkeypatch.setenv(executor_env, 'executor')
        with pytest.raises(SystemExit):
            live_review.main()
        assert not calls
        return
    live_review.main()
    assert os.environ['TASKMATE_PLANE_PROJECT_IDS'] == P
    assert os.environ['USE_MOCK_PLANE'] == 'true'
    assert (os.environ['TASKMATE_UI_BACKEND'], os.environ['TASKMATE_PLANE_MODE']) == ('agent', 'live')
    assert calls == [['run', APP, '--server.address=127.0.0.1']]


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.setenv('LLM_PROVIDER', 'anthropic')
    monkeypatch.setenv('LLM_MODEL', 'claude-sonnet-5-5')
    monkeypatch.setenv('GEMINI_API_KEY', '')
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path))
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setenv('USE_MOCK_PLANE', 'true')
    monkeypatch.setenv('TASKMATE_PLANE_MODE', 'mock')
    monkeypatch.setenv('TASKMATE_F03', 'off')
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    monkeypatch.setattr(agent_backend, 'UnavailableLLM', lambda: ScriptedLLM(list(F05_ROUTE), [F05]))
    monkeypatch.setattr(agent_backend, '_load_actors', lambda _: (ACTORS, {}))
    monkeypatch.setattr(agent_backend.AgentBackend, '_runtime_hook', mock_ui.mock_runtime_hook)
    planes = []

    def make_plane(*args, **kwargs):
        plane = MockPlaneWriteAdapter(*args, **kwargs)
        planes.append(plane)
        return plane

    monkeypatch.setattr(mock_ui, 'MockPlaneWriteAdapter', make_plane)
    common.get_backend.clear()
    yield planes
    if planes:
        common.get_backend().close()
    common.get_backend.clear()


def test_streamlit_approve_mock_write_readback_audit_and_replay(offline):
    app = AppTest.from_file(APP, default_timeout=30).run()
    assert not app.exception
    next(btn for btn in app.button if btn.label == 'Vào sandbox').click().run()
    token = app.session_state[common.TOKEN_KEY]
    backend = common.get_backend()
    chat = _view('chat', token)
    chat.chat_input[0].set_value(f'Tạo task "{TITLE}"').run()
    assert not chat.exception
    [group] = backend.get_review_view(token).groups
    action = group.actions[0].action
    assert action.status == ActionStatus.PENDING_REVIEW and group.actions[0].validation.passed
    assert backend.get_result_view(token).plane_writes == []
    [plane] = offline

    member = backend.login_sandbox(MEMBER, P)
    foreign = backend.login_sandbox('dev-owner', OTHER_PROJECT)
    for unauthorized, code in [(member, ErrorCode.FORBIDDEN), (foreign, ErrorCode.NOT_FOUND)]:
        with pytest.raises(BackendError) as err:
            backend.submit_review_decisions(unauthorized, _body(group))
        assert err.value.error.code == code
    assert plane.requests == []

    page = _view('review', token)
    # Form Phê duyệt gộp: không có quyết định chọn sẵn — phải tick xác nhận đã xem rồi mới bấm Phê duyệt.
    confirm = next(c for c in page.checkbox if c.label == review.BATCH_CONFIRM_LABEL)
    assert confirm.value is False
    rh.approve(page)
    assert not page.exception
    assert any('Đã tiếp nhận quyết định' in msg.value for msg in page.success)
    result = backend.get_result_view(token)
    [(aid, item)] = result.plane_writes
    av = result.find(aid)
    [approval] = av.approvals
    assert approval.consumed_at and approval.approval_id == av.execution.approval_id
    assert av.action.status == ActionStatus.SUCCESS and av.execution.readback.confirmed is True
    assert (aid, item.project_id, item.title, item.work_item_id) == (
        action.action_id, P, TITLE, av.execution.plane_work_item_id)
    assert any(TITLE in m.value for m in page.markdown)
    assert all(item.work_item_id not in m.value for m in page.markdown)
    from ui.tests.test_ui_page_plane_reads import _counting

    counter = _counting(backend)

    try:
        _, dash_result, _ = backend.dashboard_views(
            token,
            include_plane_writes=False,
        )

        assert counter.calls['get_work_item'] == 0
        assert dash_result.plane_writes == []
        assert dash_result.find(aid).action.status == ActionStatus.SUCCESS
        assert dash_result.trace_events == result.trace_events

        counter.calls.clear()

        full_result = backend.get_result_view(token)

        assert counter.calls['get_work_item'] >= 1
        assert full_result.plane_writes == result.plane_writes
        assert full_result.find(aid).action.status == ActionStatus.SUCCESS

    finally:
        backend.runtime.plane = counter.inner
    assert any('Đã thực hiện và xác minh thành công' in c.value and 'mô phỏng' in c.value for c in page.caption)
    trace = backend.get_trace_view(token, av.trace_id)
    assert trace.f07 and any(h['decision'] == 'APPROVE' for h in trace.hitl)
    [event] = trace.f08
    assert (event['result'], event['readback'], event['attempt_id']) == ('SUCCESS', 'CONFIRMED', av.execution.attempt_id)
    assert {e.event_type for e in result.audit_events if e.action_id == aid} >= {
        'APPROVAL_CONSUMED', 'EXECUTION_STARTED', 'EXECUTION_FINISHED'}
    trace_page = _view('trace', token)
    assert not trace_page.exception
    assert any('EXECUTION_FINISHED' in df.value.to_string() for df in trace_page.dataframe)
    assert not backend.get_result_view(foreign).audit_events and not backend.get_result_view(foreign).plane_writes

    again = backend.submit_review_decisions(token, _body(group, submission_id=approval.submission_id))
    assert again.status == 'ALREADY_PROCESSED'
    assert [r['step'] for r in plane.requests] == ['CREATE']
    assert len(backend.runtime.executor.store.list_executions(aid)) == 1


def test_owner_selects_assignee_and_only_new_revision_can_execute(offline, monkeypatch):
    backend = common.get_backend()
    token = backend.login_sandbox(ACTORS[0].actor_id, P)
    backend.send_chat(token, f'Tạo task "{TITLE}"')
    [group] = backend.get_review_view(token).groups
    original = group.actions[0].action
    member_id = ACTORS[1].plane_member_id
    assert not original.payload.assignee_ids
    [plane] = offline
    real_submit = backend.submit_review_decisions
    between = {}

    def after_edit_before_approve(tok, body):
        """Form gộp: bước 1 gửi EDIT, bước 2 gửi APPROVE. Kiểm tra trạng thái ĐÚNG giữa hai bước (như trước đây
        sau nút "Lưu bản sửa"): revision mới trong CÙNG review, APPROVE của revision cũ bị từ chối, chưa ghi Plane."""
        resp = real_submit(tok, body)
        if all(d.decision.value == 'EDIT' for d in body.decisions) and 'revised' not in between:
            [reopened] = backend.get_review_view(token).groups
            revised = reopened.actions[0].action
            # Ngữ nghĩa mới: EDIT áp ngay trong review hiện tại (không mở review mới); review vẫn PENDING.
            assert reopened.review.review_request_id == group.review.review_request_id
            assert reopened.review.status == 'PENDING' and \
                reopened.review.payload_hashes[original.action_id] == revised.payload_hash
            assert revised.action_id == original.action_id and revised.revision == original.revision + 1
            assert revised.hash_is_valid() and revised.payload_hash != original.payload_hash
            assert revised.payload.assignee_ids == [member_id] and revised.status == ActionStatus.PENDING_REVIEW
            stale = _body(group, review_request_id=reopened.review.review_request_id)
            response = real_submit(token, stale)
            assert response.action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
            assert not plane.requests
            between['revised'] = revised
        return resp
    monkeypatch.setattr(backend, 'submit_review_decisions', after_edit_before_approve)

    page = _view('review', token)
    select = next(s for s in page.selectbox if s.label == review.PICK_LABEL)
    assert select.key == rh.field_key(original, 'assignee') and select.value == review.NO_VALUE
    select.set_value(member_id)
    rh.approve(page)                                       # EDIT (revision mới) → đọc lại → APPROVE revision mới
    assert not page.exception
    revised = between['revised']                           # các assertion giữa hai bước đã chạy
    result = backend.get_result_view(token)
    av = result.find(revised.action_id)
    [approval] = [a for a in av.approvals if a.approval_id == av.execution.approval_id]
    assert approval.consumed_at and approval.reviewed_payload_hash == revised.payload_hash
    assert av.execution.revision == revised.revision and av.execution.readback.confirmed is True
    assert result.plane_writes[0][1].assignee_ids == [member_id]
    assert [r['step'] for r in plane.requests] == ['CREATE']


def test_inconclusive_write_never_shows_success_or_retries(offline):
    backend = common.get_backend()
    [plane] = offline
    plane.mode = 'unknown'
    plane.unknown_applied = False
    token = backend.login_sandbox(ACTORS[0].actor_id, P)
    backend.send_chat(token, f'Tạo task "{TITLE}"')
    [group] = backend.get_review_view(token).groups
    body = _body(group)
    assert backend.submit_review_decisions(token, body).status == 'ACCEPTED'
    result = backend.get_result_view(token)
    [av] = result.actions
    assert av.action.status == ActionStatus.UNKNOWN_RESULT and av.execution.readback.confirmed is not True
    assert result.plane_writes == []
    page = _view('result', token)
    assert not page.exception and not page.success
    assert backend.get_trace_view(token, av.trace_id).summary.f08_results == ['UNKNOWN_RESULT']
    assert backend.submit_review_decisions(token, body).status == 'ALREADY_PROCESSED'
    assert [r['step'] for r in plane.requests] == ['CREATE']


@pytest.mark.parametrize(('mode', 'use_mock'), [('live', 'true'), ('mock', 'false')])
def test_offline_wiring_refuses_live_before_connect(offline, monkeypatch, mode, use_mock):
    monkeypatch.setenv('TASKMATE_PLANE_MODE', mode)
    monkeypatch.setenv('USE_MOCK_PLANE', use_mock)
    monkeypatch.setenv('PLANE_API_BASE_URL', 'https://unused.invalid')
    with pytest.raises(ValueError, match='MOCK|offline'):
        agent_backend.AgentBackend.from_env()
    assert offline == []
