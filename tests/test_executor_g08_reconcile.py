"""WI-18 — Reconciliation + lỗi Plane (G08) + A16/A17 mở rộng. Offline: MOCK/transport giả, KHÔNG phải bằng chứng Gate.

Bao phủ:
- G08 WRITE: ma trận HTTP qua PlaneWriteAdapter THẬT + transport kịch bản (401/403/404/409/422/429 → FAILED dứt khoát;
  408/5xx/timeout/reset/2xx-thiếu-id → UNKNOWN → đối soát; chưa gửi → FAILED). Mọi ca: đúng 1 request, retryable=False.
- G08 READ trên đường F08: pre-check lỗi → BLOCKED (không ghi); read-back/đối soát lỗi → không bao giờ SUCCESS giả;
  mã lỗi gốc nằm trong chẩn đoán trace RECONCILED.
- A16: CREATE OK + ATTACH_CYCLE timeout sau khi gửi → đối soát, không CREATE lại.
- A17: ma trận lỗi ATTACH_CYCLE → PARTIAL_SUCCESS giữ Plane ID; quyết định A (đối soát lại PARTIAL đang
  NEEDS_MANUAL_CHECK; bước thiếu đi qua ProposedAction ATTACH_CYCLE mới); quyết định B (MCP cycle_id=null → dừng an
  toàn NEEDS_MANUAL_CHECK + FIELD_MISMATCH:[cycle_id]).
- Facade reconcile_execution (Contracts §7: action_id, revision, request_fingerprint).
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from executor import (
    ExecutorStore,
    MockPlaneWriteAdapter,
    PlaneWriteAdapter,
    compute_work_item_fingerprint,
    reconcile_attempt,
    reconcile_execution,
)
from executor.service import _reconcile_detail
from executor.store import StoreError, compute_request_fingerprint
from executor.write_adapter import RequestNotSentError
from plane.mcp_read_adapter import PlaneMCPReadAdapter
from shared.contracts import ToolResult
from shared.errors import default_retryable
from shared.models import (
    ActionStatus,
    AttachCyclePayload,
    CreateWorkItemPayload,
    ErrorCode,
    ExecutionAttemptStatus,
    UpdateWorkItemPayload,
)
from tests.test_executor_f08 import (
    CYCLE,
    ITEM,
    NOW,
    P,
    approve,
    assert_nothing_written,
    audit_types,
    create_requests,
    item_fp,
    items_titled,
    make_action,
    run,
    trace_phases,
)


@pytest.fixture
def store():
    s = ExecutorStore(':memory:')
    yield s
    s.close()


# ============================================================================ test doubles

class ScriptedTransport:
    """HttpTransport giả cho PlaneWriteAdapter THẬT. Mỗi phần tử kịch bản: (status, body) hoặc exception để ném."""

    def __init__(self, *script):
        self.script = list(script)
        self.calls: list[tuple[str, str]] = []

    def send(self, method, url, *, headers, body, timeout_s):
        self.calls.append((method, url))
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


def rest_writer(transport: ScriptedTransport) -> PlaneWriteAdapter:
    return PlaneWriteAdapter(token='tok', workspace_slug='ws', base_url='https://plane.invalid', transport=transport)


def _err(tool: str, code: ErrorCode | None, *, incomplete: bool = False) -> ToolResult:
    if incomplete:
        return ToolResult(tool_name=tool, call_id='e', status='INCOMPLETE', data=None, read_complete=False,
                          error_code=ErrorCode.PAGINATION_INCOMPLETE, observed_at=NOW)
    return ToolResult(tool_name=tool, call_id='e', status='ERROR', data=None, read_complete=False,
                      error_code=code, observed_at=NOW)


class ErrorReader:
    """PlaneReadAdapter mọi lời gọi trả cùng một lỗi (401/403/404/429/timeout/INCOMPLETE)."""

    def __init__(self, code: ErrorCode | None, *, incomplete: bool = False):
        self.code, self.incomplete = code, incomplete

    def get_work_item(self, **kw):
        return _err('get_work_item', self.code, incomplete=self.incomplete)

    def search_work_items(self, **kw):
        return _err('search_work_items', self.code, incomplete=self.incomplete)

    def list_members(self, **kw):
        return _err('list_members', self.code, incomplete=self.incomplete)


def first_real_then(w: MockPlaneWriteAdapter, later):
    """Factory: lần mở đầu (pre-check) đọc mock thật; các lần sau (read-back, đối soát) dùng `later`."""
    opened: list[int] = []

    def factory():
        opened.append(1)
        return w.read_adapter() if len(opened) == 1 else later
    return factory


class NullCycleReader:
    """Mô phỏng giới hạn G06 của MCP 0.1.5: detail luôn trả cycle_id=null dù item ĐÃ ở trong cycle."""

    def __init__(self, inner):
        self.inner = inner

    def get_work_item(self, **kw):
        res = self.inner.get_work_item(**kw)
        if res.status == 'SUCCESS' and res.data is not None:
            return res.model_copy(update={'data': res.data.model_copy(update={'cycle_id': None})})
        return res

    def search_work_items(self, **kw):
        return self.inner.search_work_items(**kw)

    def list_members(self, **kw):
        return self.inner.list_members(**kw)

    def close(self):
        self.inner.close()


class RenamingPartialAdapter(MockPlaneWriteAdapter):
    """Mode partial, rồi giả lập người khác đổi title ngay sau khi tạo → read-back phần đã ghi lệch."""

    def execute(self, **kw):
        result = super().execute(**kw)
        if result.plane_work_item_id:
            self.snapshot['issue_details'][result.plane_work_item_id]['name'] = 'renamed by someone else'
        return result


def reconciled_diagnostics(store, action_id) -> list[list[str]]:
    return [e.payload.get('diagnostic') for e in store.list_trace_events(action_id)
            if e.payload['phase'] == 'RECONCILED']


def write_requests(w: MockPlaneWriteAdapter, step: str) -> int:
    return len([r for r in w.requests if r['step'] == step])


# ============================================================================ G08 — WRITE: ma trận HTTP (adapter REST thật)

@pytest.mark.parametrize('status, code', [
    (401, ErrorCode.AUTH_FAILED), (403, ErrorCode.FORBIDDEN), (404, ErrorCode.NOT_FOUND),
    (409, ErrorCode.VALIDATION_FAILED), (422, ErrorCode.VALIDATION_FAILED), (429, ErrorCode.RATE_LIMITED),
])
def test_g08_write_definitive_refusal_is_failed_without_reconcile_or_retry(store, status, code):
    transport = ScriptedTransport((status, b'{"detail":"x"}'))
    plane = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title=f'G08 refuse {status}'))
    out = run(store, rest_writer(transport), action, approve(action), read_adapter=plane.read_adapter)

    ex = out.execution
    assert out.kind == 'EXECUTED' and ex.status == ExecutionAttemptStatus.FAILED and ex.error_code == code
    assert out.action_status == ActionStatus.FAILED and ex.readback is None and ex.plane_work_item_id is None
    assert out.write_result.retryable is False
    assert len(transport.calls) == 1 and transport.calls[0][0] == 'POST'
    assert trace_phases(store, action.action_id) == ['CLAIMED', 'FINISHED']  # dứt khoát: không đối soát
    assert audit_types(store, action.action_id)[-1] == 'EXECUTION_FINISHED'


@pytest.mark.parametrize('response', [
    (408, b''), (500, b''), (502, b''), (503, b''), (504, b''),
    (201, b'{}'),                      # 2xx nhưng thiếu id: item có thể đã tạo
    (201, b'not json'),
    TimeoutError('read timed out'), ConnectionResetError('reset after send'),
], ids=['408', '500', '502', '503', '504', '2xx-no-id', '2xx-not-json', 'timeout', 'reset'])
def test_g08_write_ambiguous_outcome_is_unknown_then_reconciled_never_retried(store, response):
    transport = ScriptedTransport(response)
    plane = MockPlaneWriteAdapter('success')  # "Plane" để đọc lại: item không có → không có bằng chứng
    action = make_action(CreateWorkItemPayload(title='G08 ambiguous'))
    out = run(store, rest_writer(transport), action, approve(action), read_adapter=plane.read_adapter)

    ex = out.execution
    assert ex.status == ExecutionAttemptStatus.UNKNOWN_RESULT and ex.error_code == ErrorCode.UNKNOWN_WRITE_RESULT
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'  # CREATE: vắng theo title ≠ chưa ghi (PR-1)
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    assert reconciled_diagnostics(store, action.action_id) == [['NO_CANDIDATE']]
    assert len(transport.calls) == 1 and out.write_result.retryable is False


def test_g08_write_request_not_sent_is_failed(store):
    transport = ScriptedTransport(RequestNotSentError('ConnectionRefusedError'))
    plane = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='G08 not sent'))
    out = run(store, rest_writer(transport), action, approve(action), read_adapter=plane.read_adapter)
    assert out.execution.status == ExecutionAttemptStatus.FAILED
    assert out.execution.error_code == ErrorCode.UPSTREAM_ERROR
    assert trace_phases(store, action.action_id) == ['CLAIMED', 'FINISHED']


def test_g08_update_5xx_with_unchanged_item_is_retry_allowed_with_diagnostic(store):
    plane = MockPlaneWriteAdapter('success')
    transport = ScriptedTransport((503, b''))
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='G08 upd'), fp=item_fp(plane))
    out = run(store, rest_writer(transport), action, approve(action), read_adapter=plane.read_adapter)
    assert out.reconciliation_status == 'RETRY_ALLOWED'
    assert reconciled_diagnostics(store, action.action_id) == [['UNCHANGED_SINCE_APPROVAL']]
    assert len(transport.calls) == 1 and transport.calls[0][0] == 'PATCH'


def test_g08_update_429_is_failed_and_reopens_new_revision_only(store):
    plane = MockPlaneWriteAdapter('success')
    transport = ScriptedTransport((429, b''))
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='G08 429'), fp=item_fp(plane))
    approval = approve(action)
    out = run(store, rest_writer(transport), action, approval, read_adapter=plane.read_adapter)
    assert out.execution.error_code == ErrorCode.RATE_LIMITED and out.action_status == ActionStatus.FAILED
    again = run(store, rest_writer(ScriptedTransport()), action, approval, read_adapter=plane.read_adapter)
    assert again.kind == 'DUPLICATE'  # cùng revision/approval: không bao giờ gửi lại
    assert len(transport.calls) == 1


# ============================================================================ G08 — READ trên đường F08

PRECHECK_CODES = [ErrorCode.AUTH_FAILED, ErrorCode.FORBIDDEN, ErrorCode.RATE_LIMITED, ErrorCode.TIMEOUT,
                  ErrorCode.UPSTREAM_ERROR]


@pytest.mark.parametrize('code', PRECHECK_CODES)
def test_g08_precheck_read_error_blocks_without_write(store, code):
    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='G08 pre'), fp=item_fp(w))
    approval = approve(action)
    out = run(store, w, action, approval, read_adapter=ErrorReader(code))
    assert out.kind == 'BLOCKED' and out.action_status == ActionStatus.APPROVED
    assert out.errors[0].code == code and out.errors[0].retryable == default_retryable(code)
    assert_nothing_written(store, w, action, approval)
    assert trace_phases(store, action.action_id) == ['PRECHECK_BLOCKED']


def test_g08_precheck_incomplete_read_blocks_without_write(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='G08 inc'), fp=item_fp(w))
    approval = approve(action)
    out = run(store, w, action, approval, read_adapter=ErrorReader(None, incomplete=True))
    assert out.kind == 'BLOCKED' and out.errors[0].code == ErrorCode.PAGINATION_INCOMPLETE
    assert_nothing_written(store, w, action, approval)


def test_g08_precheck_not_found_invalidates(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='G08 404'), fp=item_fp(w))
    approval = approve(action)
    out = run(store, w, action, approval, read_adapter=ErrorReader(ErrorCode.NOT_FOUND))
    assert out.kind == 'INVALIDATED' and out.action_status == ActionStatus.INVALIDATED
    assert_nothing_written(store, w, action, approval)


@pytest.mark.parametrize('status, code', [(401, ErrorCode.AUTH_FAILED), (403, ErrorCode.FORBIDDEN),
                                          (429, ErrorCode.RATE_LIMITED), (504, ErrorCode.TIMEOUT)])
def test_g08_mcp_error_text_through_real_read_adapter_blocks_precheck(store, status, code):
    """Text lỗi kiểu axios của Plane MCP ('status code NNN', is_error=false như bằng chứng 404 thật) → mã chuẩn hóa
    → F08 BLOCKED, không ghi."""

    class _Block:
        def __init__(self, text):
            self.text = text

    class _Res:
        def __init__(self, text):
            self.content, self.is_error = [_Block(text)], False

    class Session:
        async def call_tool(self, name, arguments=None):
            return _Res(f'Request failed: Request failed with status code {status}')

    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='G08 mcp'), fp=item_fp(w))
    approval = approve(action)
    out = run(store, w, action, approval,
              read_adapter=lambda: PlaneMCPReadAdapter(Session(), allowed_project_ids={P}))
    assert out.kind == 'BLOCKED' and out.errors[0].code == code
    assert_nothing_written(store, w, action, approval)


@pytest.mark.parametrize('code', [ErrorCode.AUTH_FAILED, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND,
                                  ErrorCode.RATE_LIMITED, ErrorCode.TIMEOUT])
def test_g08_readback_error_after_successful_write_is_never_false_success(store, code):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title=f'G08 rb {code.value}'))
    out = run(store, w, action, approve(action), read_adapter=first_real_then(w, ErrorReader(code)))
    ex = out.execution
    assert ex.status == ExecutionAttemptStatus.UNKNOWN_RESULT and out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    assert ex.readback.confirmed is None and ex.plane_work_item_id is not None  # giữ Plane ID, không tạo lại
    assert [(s.step, s.status) for s in ex.steps] == [('CREATE', 'SUCCESS'), ('READBACK', 'UNKNOWN')]
    assert reconciled_diagnostics(store, action.action_id) == [[f'READ_ERROR:{code.value}']]
    assert len(create_requests(w)) == 1


def test_g08_readback_incomplete_after_write_needs_manual_check(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='G08 rb inc'))
    out = run(store, w, action, approve(action), read_adapter=first_real_then(w, ErrorReader(None, incomplete=True)))
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert reconciled_diagnostics(store, action.action_id) == [['READ_INCOMPLETE']]


def test_g08_reconcile_read_exception_is_recorded_as_diagnostic(store):
    class Boom:
        def get_work_item(self, **kw):
            raise RuntimeError('transport exploded')

    w = MockPlaneWriteAdapter('unknown', unknown_applied=True)
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='G08 boom'), fp=item_fp(w))
    out = run(store, w, action, approve(action), read_adapter=first_real_then(w, Boom()))
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert reconciled_diagnostics(store, action.action_id) == [['RECONCILE_EXCEPTION:RuntimeError']]


def test_reconcile_diagnostic_ambiguous_candidates():
    w = MockPlaneWriteAdapter('success')
    payload = CreateWorkItemPayload(title='WI18 dup')
    action = make_action(payload)
    for _ in range(2):  # hai item cùng external_id: không chọn bừa
        w.execute(project_id=P, payload=payload, timeout_s=5, external_ref=f'{action.action_id}:1')
    rb, diag = _reconcile_detail(action, read_adapter=w.read_adapter, started_at=NOW - timedelta(minutes=1),
                                 plane_work_item_id=None, write_steps=(), timeout_s=5,
                                 fingerprint_fn=compute_work_item_fingerprint, clock=None,
                                 clock_skew=timedelta(minutes=5))
    assert rb.reconciliation_status == 'NEEDS_MANUAL_CHECK' and diag == ['AMBIGUOUS_CANDIDATES']


# ============================================================================ A16 — CREATE OK, ATTACH_CYCLE timeout sau khi gửi

@pytest.mark.parametrize('applied, status, diag, confirmed', [
    (True, 'SUCCESS', ['MATCHED'], True),
    (False, 'NEEDS_MANUAL_CHECK', ['FIELD_MISMATCH:[cycle_id]'], False),
])
def test_a16_create_ok_attach_cycle_unknown_reconciles_without_recreate(store, applied, status, diag, confirmed):
    w = MockPlaneWriteAdapter('unknown', unknown_step='ATTACH_CYCLE', unknown_applied=applied)
    action = make_action(CreateWorkItemPayload(title=f'A16 attach {applied}', cycle_id=CYCLE))
    out = run(store, w, action, approve(action))
    ex = out.execution
    assert [(s.step, s.status) for s in ex.steps] == [('CREATE', 'SUCCESS'), ('ATTACH_CYCLE', 'UNKNOWN')]
    assert ex.status == ExecutionAttemptStatus.UNKNOWN_RESULT
    assert out.reconciliation_status == status and out.action_status == ActionStatus(status)
    assert ex.readback.confirmed is confirmed
    [created] = items_titled(w, f'A16 attach {applied}')
    assert ex.plane_work_item_id == created['id']
    assert reconciled_diagnostics(store, action.action_id) == [diag]
    assert write_requests(w, 'CREATE') == 1 and write_requests(w, 'ATTACH_CYCLE') == 1


def test_mock_unknown_step_validated():
    with pytest.raises(ValueError):
        MockPlaneWriteAdapter('unknown', unknown_step='UPDATE')  # type: ignore[arg-type]


# ============================================================================ A17 — ma trận lỗi ATTACH_CYCLE

@pytest.mark.parametrize('code', [ErrorCode.AUTH_FAILED, ErrorCode.FORBIDDEN, ErrorCode.NOT_FOUND,
                                  ErrorCode.RATE_LIMITED, ErrorCode.TIMEOUT, ErrorCode.VALIDATION_FAILED])
def test_a17_attach_cycle_failure_matrix_is_partial_success_keeping_plane_id(store, code):
    w = MockPlaneWriteAdapter('partial', partial_error_code=code)
    action = make_action(CreateWorkItemPayload(title=f'A17 {code.value}', cycle_id=CYCLE))
    approval = approve(action)
    out = run(store, w, action, approval)
    ex = out.execution
    assert ex.status == ExecutionAttemptStatus.PARTIAL_SUCCESS and ex.error_code == code
    assert out.action_status == ActionStatus.PARTIAL_SUCCESS and out.write_result.retryable is False
    [created] = items_titled(w, f'A17 {code.value}')
    assert ex.plane_work_item_id == created['id'] and created['cycle_id'] is None
    assert ex.readback.confirmed is True
    assert run(store, w, action, approval).kind == 'DUPLICATE'
    assert write_requests(w, 'CREATE') == 1


def test_a17_rest_create_201_then_attach_403_never_recreates(store):
    transport = ScriptedTransport((201, json.dumps({'id': 'wi-rest-1'}).encode()), (403, b''))
    plane = MockPlaneWriteAdapter('success')  # item REST không có ở đây → read-back không xác nhận được
    action = make_action(CreateWorkItemPayload(title='A17 rest', cycle_id=CYCLE))
    out = run(store, rest_writer(transport), action, approve(action), read_adapter=plane.read_adapter)
    ex = out.execution
    assert ex.status == ExecutionAttemptStatus.PARTIAL_SUCCESS and ex.error_code == ErrorCode.FORBIDDEN
    assert ex.plane_work_item_id == 'wi-rest-1'
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK  # read-back phần đã ghi không xác nhận được
    assert reconciled_diagnostics(store, action.action_id) == [['READ_ERROR:NOT_FOUND']]
    assert [m for m, _ in transport.calls] == ['POST', 'POST']
    assert transport.calls[0][1].endswith('/issues/') and transport.calls[1][1].endswith('/cycle-issues/')


# ---------------------------------------------------------------- quyết định A: đối soát lại PARTIAL đang NEEDS_MANUAL_CHECK

def _partial_needing_check(store):
    w = RenamingPartialAdapter('partial')
    action = make_action(CreateWorkItemPayload(title='A17 fixme', cycle_id=CYCLE))
    out = run(store, w, action, approve(action))
    assert out.execution.status == ExecutionAttemptStatus.PARTIAL_SUCCESS
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    assert reconciled_diagnostics(store, action.action_id) == [['FIELD_MISMATCH:[title]']]
    return w, action, out


def test_decision_a_partial_rereconcile_after_manual_fix_is_success(store):
    w, action, out = _partial_needing_check(store)
    wid = out.execution.plane_work_item_id
    detail = w.snapshot['issue_details'][wid]
    detail['name'], detail['cycle_id'] = 'A17 fixme', CYCLE  # người vận hành sửa title + gắn cycle thủ công
    requests_before = w.requests

    ex = reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)
    assert ex.status == ExecutionAttemptStatus.PARTIAL_SUCCESS  # lịch sử thật của attempt giữ nguyên
    assert ex.readback.reconciliation_status == 'SUCCESS' and ex.readback.confirmed is True
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert reconciled_diagnostics(store, action.action_id)[-1] == ['MATCHED']
    assert trace_phases(store, action.action_id)[-2:] == ['RECONCILING', 'RECONCILED']
    assert w.requests == requests_before  # đối soát CHỈ đọc
    with pytest.raises(StoreError):  # đã SUCCESS → không đối soát lại
        reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)


def test_decision_a_partial_rereconcile_without_cycle_stays_manual_check(store):
    w, action, out = _partial_needing_check(store)
    w.snapshot['issue_details'][out.execution.plane_work_item_id]['name'] = 'A17 fixme'  # chỉ sửa title
    ex = reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)
    assert ex.readback.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert store.get_action(action.action_id, 1).status == ActionStatus.NEEDS_MANUAL_CHECK
    assert reconciled_diagnostics(store, action.action_id)[-1] == ['FIELD_MISMATCH:[cycle_id]']
    assert write_requests(w, 'CREATE') == 1


def test_decision_a_confirmed_partial_success_is_not_reconcilable(store):
    w = MockPlaneWriteAdapter('partial')
    action = make_action(CreateWorkItemPayload(title='A17 confirmed', cycle_id=CYCLE))
    out = run(store, w, action, approve(action))
    phases = trace_phases(store, action.action_id)
    with pytest.raises(StoreError):
        reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)
    assert store.get_action(action.action_id, 1).status == ActionStatus.PARTIAL_SUCCESS
    assert trace_phases(store, action.action_id) == phases  # không mở vòng, không trace


def test_decision_a_missing_step_goes_through_new_attach_cycle_action(store):
    """Bước thiếu = ProposedAction ATTACH_CYCLE MỚI (action_id riêng, approval riêng qua F07/F06) trên plane_work_item_id
    đã lưu. Action CREATE gốc không bao giờ được thực thi lại."""
    w = MockPlaneWriteAdapter('partial')
    create = make_action(CreateWorkItemPayload(title='A17 followup', cycle_id=CYCLE))
    create_approval = approve(create)
    first = run(store, w, create, create_approval)
    wid = first.execution.plane_work_item_id
    assert first.action_status == ActionStatus.PARTIAL_SUCCESS

    w2 = MockPlaneWriteAdapter('success', snapshot=w.snapshot)  # cùng trạng thái "Plane"
    attach = make_action(AttachCyclePayload(work_item_id=wid, cycle_id=CYCLE), fp=item_fp(w2, wid))
    second = run(store, w2, attach, approve(attach))
    assert second.kind == 'EXECUTED' and second.action_status == ActionStatus.SUCCESS
    assert second.execution.plane_work_item_id == wid
    assert w2.snapshot['issue_details'][wid]['cycle_id'] == CYCLE
    assert [r['step'] for r in w2.requests] == ['ATTACH_CYCLE']

    assert run(store, w2, create, create_approval).kind == 'DUPLICATE'
    assert store.get_action(create.action_id, 1).status == ActionStatus.PARTIAL_SUCCESS
    assert write_requests(w, 'CREATE') == 1 and write_requests(w2, 'CREATE') == 0


# ---------------------------------------------------------------- quyết định B: MCP cycle_id=null → dừng an toàn

def test_decision_b_mcp_null_cycle_readback_stops_at_manual_check(store):
    w = MockPlaneWriteAdapter('success')
    reader = lambda: NullCycleReader(w.read_adapter())  # noqa: E731
    with _nullctx(reader) as r:  # fingerprint theo CÙNG đường đọc mà F07 dùng
        fp = compute_work_item_fingerprint(r.get_work_item(project_id=P, work_item_id=ITEM, timeout_s=5).data)
    action = make_action(AttachCyclePayload(work_item_id=ITEM, cycle_id=CYCLE), fp=fp)
    out = run(store, w, action, approve(action), read_adapter=reader)

    assert w.snapshot['issue_details'][ITEM]['cycle_id'] == CYCLE  # Plane ĐÃ gắn cycle
    assert out.execution.status == ExecutionAttemptStatus.UNKNOWN_RESULT
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'  # không tuyên bố SUCCESS khi đường đọc không chứng minh
    assert reconciled_diagnostics(store, action.action_id) == [['FIELD_MISMATCH:[cycle_id]']]
    assert write_requests(w, 'ATTACH_CYCLE') == 1  # không gửi lại


class _nullctx:
    def __init__(self, factory):
        self.reader = factory()

    def __enter__(self):
        return self.reader

    def __exit__(self, *exc):
        self.reader.close()


# ============================================================================ facade reconcile_execution (Contracts §7)

def _unknown_create_with_cycle(store):
    w = MockPlaneWriteAdapter('unknown', unknown_applied=True)
    action = make_action(CreateWorkItemPayload(title='WI18 facade', cycle_id=CYCLE))
    approval = approve(action)
    out = run(store, w, action, approval)
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    return w, action, approval, out


def test_reconcile_execution_with_matching_fingerprint_delegates(store):
    w, action, approval, out = _unknown_create_with_cycle(store)
    fp = store.get_claim(action.action_id, 1)['request_fingerprint']
    assert fp == compute_request_fingerprint(action, approval.approval_id)
    w.snapshot['issue_details'][out.execution.plane_work_item_id]['cycle_id'] = CYCLE
    ex = reconcile_execution(store, action_id=action.action_id, revision=1, request_fingerprint=fp,
                             read_adapter=w.read_adapter)
    assert ex.readback.reconciliation_status == 'SUCCESS'
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert len(create_requests(w)) == 1


@pytest.mark.parametrize('bad', ['0' * 64, ''])
def test_reconcile_execution_rejects_mismatched_fingerprint_without_side_effects(store, bad):
    w, action, _, _ = _unknown_create_with_cycle(store)
    events = len(store.list_trace_events(action.action_id))
    with pytest.raises(StoreError) as err:
        reconcile_execution(store, action_id=action.action_id, revision=1, request_fingerprint=bad,
                            read_adapter=w.read_adapter)
    assert err.value.code == ErrorCode.VALIDATION_FAILED
    assert len(store.list_trace_events(action.action_id)) == events
    assert store.get_action(action.action_id, 1).status == ActionStatus.NEEDS_MANUAL_CHECK


def test_reconcile_execution_unknown_claim_is_not_found(store):
    w = MockPlaneWriteAdapter('success')
    with pytest.raises(StoreError) as err:
        reconcile_execution(store, action_id='no-such', revision=1, request_fingerprint='x' * 64,
                            read_adapter=w.read_adapter)
    assert err.value.code == ErrorCode.NOT_FOUND
