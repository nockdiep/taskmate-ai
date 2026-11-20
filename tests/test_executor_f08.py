"""WI-14 (F08 Executor) — G05, idempotency/concurrency, G07, A13, A14, A16, A17.

Chạy hoàn toàn offline trên MockPlaneWriteAdapter + PlaneMockAdapter (snapshot tổng hợp). Mock KHÔNG phải bằng
chứng Gate cho Plane thật; các test này chứng minh logic F08 (thứ tự claim → ghi → read-back → đối soát).
DB: ':memory:' hoặc file SQLite trong tmp_path — không để lại file trong repo.
"""
from __future__ import annotations

import ast
import asyncio
import re
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from executor import (
    DuplicateExecutionError,
    ExecutorStore,
    MockPlaneWriteAdapter,
    PlaneWriteAdapter,
    TraceContext,
    compute_work_item_fingerprint,
    execute_approved_action,
    reconcile_attempt,
    reconcile_unknown,
)
from executor.store import ClaimRejectedError, StoreError
from plane import READ_TOOL_ALLOWLIST, AllowlistedSession, PlaneMCPReadAdapter, ToolNotAllowedError
from plane.mock_adapter import load_fixture
from shared.hashing import compute_payload_hash
from shared.models import (
    ActionStatus,
    Approval,
    AssignPayload,
    CreateWorkItemPayload,
    ErrorCode,
    EventType,
    ExecutionAttemptStatus,
    PermissionSnapshot,
    ProposedAction,
    ReviewDecision,
    UpdateWorkItemPayload,
    ValidationResult,
)

ROOT = Path(__file__).resolve().parents[1]

def _rows(raw):
    return list(raw) if isinstance(raw, list) else list(raw.get('results', []))


# ID lấy theo VAI TRÒ từ snapshot mock lúc chạy — file test không chứa UUID literal nào.
_SNAP = load_fixture()
P = next(p['id'] for p in _SNAP['projects'] if p['identifier'] == 'SBX')        # project SBX
CYCLE = _rows(_SNAP['cycles'][P])[0]['id']
ITEM = next(r['id'] for r in _rows(_SNAP['project_issues'][P]) if r['id'] in _SNAP['issue_details'])
_WS = {m['id']: m for m in _SNAP['workspace_members']}
_PROJECT_MEMBERS = _SNAP['project_members'][P]
_ELIGIBLE = [m for m in _PROJECT_MEMBERS if _WS[m].get('is_active') is True and _WS[m].get('is_bot') is False]
ACTOR = next(m for m in _ELIGIBLE if _WS[m].get('role') == 15)                # member active, role "member"
ASSIGNEE = next(m for m in _ELIGIBLE if m != ACTOR)
BOT = next(m for m in _PROJECT_MEMBERS if _WS[m].get('is_bot') is True)         # thuộc project nhưng là bot
NON_MEMBER = next(m for m, w in _WS.items()                                    # workspace member, không thuộc project
                  if m not in _PROJECT_MEMBERS and w.get('is_active') is True and w.get('is_bot') is False)
NOW = datetime.now(timezone.utc)

_seq = iter(range(1, 1_000_000))


# ============================================================================ helpers

def make_action(payload, *, revision: int = 1, fp: str | None = None, action_id: str | None = None,
                status: ActionStatus = ActionStatus.APPROVED) -> ProposedAction:
    action_id = action_id or f'act-{next(_seq)}'
    h = compute_payload_hash(action_id=action_id, project_id=P, operation=payload.operation, revision=revision,
                             payload=payload)
    return ProposedAction(action_id=action_id, project_id=P, source_feature='F05', operation=payload.operation,
                          payload=payload, read_complete=True, assignment_resolution='UNASSIGNED', revision=revision,
                          payload_hash=h, status=status, created_at=NOW, before_state_fingerprint=fp)


def approve(action: ProposedAction, *, decision: ReviewDecision = ReviewDecision.APPROVE, actor: str = ACTOR,
            allowed: bool = True, plane_role: str | None = None, decided_at: datetime | None = None,
            expires_at: datetime | None = None, reviewed_hash: str | None = None,
            approval_id: str | None = None) -> Approval:
    decided_at = decided_at or NOW - timedelta(minutes=1)
    snap = PermissionSnapshot(actor_id=actor, project_id=P, required_approval_role='MEMBER', permissions=['write'],
                              allowed=allowed, checked_at=decided_at, policy_version='v1', plane_role=plane_role)
    return Approval(approval_id=approval_id or f'apv-{action.action_id}-r{action.revision}', review_request_id='rr-1',
                    submission_id='sub-1', action_id=action.action_id, project_id=P, operation=action.operation,
                    actor_id=actor, decision=decision, revision=action.revision,
                    reviewed_payload_hash=reviewed_hash or action.payload_hash, decided_at=decided_at,
                    expires_at=expires_at or decided_at + timedelta(hours=24), permission_snapshot=snap)


def item_fp(w: MockPlaneWriteAdapter, work_item_id: str = ITEM) -> str:
    with w.read_adapter() as reader:
        res = reader.get_work_item(project_id=P, work_item_id=work_item_id, timeout_s=5)
    assert res.status == 'SUCCESS', res
    return compute_work_item_fingerprint(res.data)


def run(store, w, action, approval, **kw):
    if 'read_adapter' not in kw:
        kw['read_adapter'] = w.read_adapter
    return execute_approved_action(action, approval, store=store, write_adapter=w, **kw)


def create_requests(w: MockPlaneWriteAdapter) -> list[dict]:
    return [r for r in w.requests if r['step'] == 'CREATE']


def items_titled(w: MockPlaneWriteAdapter, title: str) -> list[dict]:
    return [d for d in w.snapshot['issue_details'].values() if d.get('name') == title]


def audit_types(store, action_id):
    return [e.event_type for e in store.list_audit_events(action_id)]


def trace_phases(store, action_id):
    return [e.payload['phase'] for e in store.list_trace_events(action_id)]


def assert_nothing_written(store, w, action, approval):
    assert w.requests == []
    assert store.get_claim(action.action_id, action.revision) is None
    assert store.list_executions(action.action_id) == []
    stored = store.get_approval(approval.approval_id)
    assert stored is None or stored.consumed_at is None
    assert 'APPROVAL_CONSUMED' not in audit_types(store, action.action_id)


class MutatingWriteAdapter(MockPlaneWriteAdapter):
    """Ghi như mock rồi giả lập người khác sửa item ngay sau đó (read-back sẽ lệch)."""

    def execute(self, **kw):
        result = super().execute(**kw)
        if result.plane_work_item_id:
            self.snapshot['issue_details'][result.plane_work_item_id]['name'] = 'edited by someone else'
        return result


class RaisingWriteAdapter:
    def __init__(self):
        self.calls = 0

    def execute(self, **kw):
        self.calls += 1
        raise RuntimeError('connection reset after send')


class TimeoutTransport:
    """HttpTransport giả cho PlaneWriteAdapter thật: request đã gửi rồi mới timeout / 504."""

    def __init__(self, behaviour: str):
        self.behaviour = behaviour
        self.calls: list[tuple[str, str]] = []

    def send(self, method, url, *, headers, body, timeout_s):
        self.calls.append((method, url))
        if self.behaviour == 'timeout':
            raise TimeoutError('read timed out')
        return 504, b''


@pytest.fixture
def store():
    s = ExecutorStore(':memory:')
    yield s
    s.close()


# ============================================================================ G05 — happy path

def test_g05_create_happy_path_readback_trace_audit(store):
    w = MockPlaneWriteAdapter('success')
    payload = CreateWorkItemPayload(title='G05 happy path', cycle_id=CYCLE, assignee_ids=[ASSIGNEE])
    action = make_action(payload)
    approval = approve(action)

    out = run(store, w, action, approval)

    assert out.kind == 'EXECUTED'
    assert out.action_status == ActionStatus.SUCCESS
    ex = out.execution
    assert ex.status == ExecutionAttemptStatus.SUCCESS and ex.error_code is None and ex.finished_at is not None
    assert [(s.step, s.status) for s in ex.steps] == [('CREATE', 'SUCCESS'), ('ATTACH_CYCLE', 'SUCCESS'),
                                                      ('READBACK', 'SUCCESS')]
    assert ex.readback.confirmed is True
    assert ex.readback.plane_work_item_id == ex.plane_work_item_id
    assert ex.readback.observed_fingerprint is not None
    assert out.reconciliation_status is None
    detail = w.snapshot['issue_details'][ex.plane_work_item_id]
    assert detail['cycle_id'] == CYCLE and detail['external_id'] == f'{action.action_id}:1'
    assert len(create_requests(w)) == 1

    assert store.get_approval(approval.approval_id).consumed_at is not None
    events = store.list_trace_events(action.action_id)
    assert events and all(e.event_type == EventType.F08_EXECUTION for e in events)
    assert trace_phases(store, action.action_id) == ['CLAIMED', 'FINISHED']
    assert audit_types(store, action.action_id) == ['APPROVAL_CONSUMED', 'EXECUTION_STARTED', 'EXECUTION_FINISHED']
    finished = store.list_audit_events(action.action_id)[-1]
    assert finished.result == 'SUCCESS' and finished.after_fingerprint == ex.readback.observed_fingerprint


def test_g05_trace_context_propagates(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='trace ctx'))
    ctx = TraceContext(trace_id='trace-x', run_id='run-x', actor_ref='user:u1', thread_id='th-1')
    run(store, w, action, approve(action), ctx=ctx)
    events = store.list_trace_events(action.action_id)
    assert {(e.trace_id, e.run_id, e.thread_id, e.actor_ref) for e in events} == {('trace-x', 'run-x', 'th-1', 'user:u1')}
    assert {a.actor_ref for a in store.list_audit_events(action.action_id)} == {'user:u1'}


def test_g05_readback_mode_does_not_duplicate_readback_step(store):
    w = MockPlaneWriteAdapter('read-back')
    action = make_action(CreateWorkItemPayload(title='readback mode', cycle_id=CYCLE))
    out = run(store, w, action, approve(action))
    assert out.execution.status == ExecutionAttemptStatus.SUCCESS
    assert [s.step for s in out.execution.steps].count('READBACK') == 1
    assert out.execution.readback.confirmed is True


@pytest.mark.parametrize('make_payload', [
    lambda: UpdateWorkItemPayload(work_item_id=ITEM, title='Tiêu đề mới', priority='high'),
    lambda: AssignPayload(work_item_id=ITEM, assignee_ids=[ASSIGNEE]),
], ids=['update', 'assign'])
def test_g05_update_and_assign_success(store, make_payload):
    w = MockPlaneWriteAdapter('success')
    action = make_action(make_payload(), fp=item_fp(w))
    out = run(store, w, action, approve(action))
    assert out.kind == 'EXECUTED' and out.action_status == ActionStatus.SUCCESS
    assert out.execution.readback.confirmed is True
    assert out.execution.plane_work_item_id == ITEM


def test_auto_persists_in_memory_objects_and_accepts_prestored(store):
    w = MockPlaneWriteAdapter('success')
    a1 = make_action(CreateWorkItemPayload(title='from memory'))
    assert store.get_action(a1.action_id, 1) is None
    assert run(store, w, a1, approve(a1)).kind == 'EXECUTED'
    assert store.get_action(a1.action_id, 1) is not None

    a2 = make_action(CreateWorkItemPayload(title='prestored'))
    ap2 = approve(a2)
    store.save_action(a2)
    store.save_approval(ap2)
    assert run(store, w, a2, ap2).kind == 'EXECUTED'


def test_pluggable_revalidate_fn_is_used(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='custom revalidate'))
    seen = []

    def f07(a, p):
        seen.append((a.action_id, p.approval_id))
        from shared.models import ContractError
        return ValidationResult(action_id=a.action_id, revision=a.revision, passed=False,
                                policy_rule_ids=['F07-SCOPE-001'],
                                errors=[ContractError(code=ErrorCode.SCOPE_VIOLATION, safe_message='x',
                                                      policy_rule_id='F07-SCOPE-001', retryable=False)],
                                checked_at=NOW)

    out = run(store, w, action, approve(action), revalidate_fn=f07)
    assert seen == [(action.action_id, f'apv-{action.action_id}-r1')]
    assert out.kind == 'REJECTED' and out.validation.policy_rule_ids == ['F07-SCOPE-001']
    assert w.requests == []


def test_readback_mismatch_after_successful_write_needs_manual_check(store):
    """Plane báo ghi OK nhưng đọc lại lệch → UNKNOWN_RESULT → đối soát; item có thật nên KHÔNG BAO GIỜ RETRY."""
    w = MutatingWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='mismatch'))
    out = run(store, w, action, approve(action))
    assert out.execution.status == ExecutionAttemptStatus.UNKNOWN_RESULT
    assert out.execution.error_code == ErrorCode.UNKNOWN_WRITE_RESULT
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    assert len(create_requests(w)) == 1


# ============================================================================ idempotency & concurrency

def test_store_unique_claim_blocks_second_claim(store):
    action = make_action(CreateWorkItemPayload(title='claim twice'))
    approval = approve(action)
    store.save_action(action)
    store.save_approval(approval)
    ctx = TraceContext(trace_id='t', run_id='r')
    store.claim_execution(action_id=action.action_id, revision=1, approval_id=approval.approval_id, ctx=ctx)
    with pytest.raises(DuplicateExecutionError):
        store.claim_execution(action_id=action.action_id, revision=1, approval_id=approval.approval_id, ctx=ctx)
    assert len(store.list_executions(action.action_id)) == 1


def test_execute_same_revision_twice_writes_once(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='twice'))
    approval = approve(action)
    first = run(store, w, action, approval)
    second = run(store, w, action, approval)
    assert first.kind == 'EXECUTED'
    assert second.kind == 'DUPLICATE' and second.errors[0].code == ErrorCode.APPROVAL_INVALID
    assert len(w.requests) == 1 and len(items_titled(w, 'twice')) == 1


@pytest.mark.parametrize('trial', range(5))
def test_concurrent_store_open_on_fresh_sqlite_file(tmp_path, trial):
    """Hồi quy: nhiều process mở CÙNG một file DB mới → đổi WAL đồng thời không được ném 'database is locked'."""
    db = tmp_path / f'fresh-{trial}.db'
    n = 8
    barrier = threading.Barrier(n)
    errors: list[str] = []

    def worker():
        try:
            barrier.wait(timeout=30)
            ExecutorStore(db, busy_timeout_s=30).close()
        except Exception as exc:  # noqa: BLE001
            errors.append(repr(exc))

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert errors == []


def test_concurrent_claims_on_sqlite_file(tmp_path):
    db = tmp_path / 'claims.db'
    action = make_action(CreateWorkItemPayload(title='race claim'))
    approval = approve(action)
    with ExecutorStore(db) as setup:
        setup.save_action(action)
        setup.save_approval(approval)
    n = 10
    barrier = threading.Barrier(n)
    results: list[str] = []
    lock = threading.Lock()

    def worker(i):
        with ExecutorStore(db, busy_timeout_s=30) as s:
            barrier.wait(timeout=60)
            try:
                s.claim_execution(action_id=action.action_id, revision=1, approval_id=approval.approval_id,
                                  ctx=TraceContext(trace_id=f't{i}', run_id=f'r{i}'))
                r = 'claimed'
            except DuplicateExecutionError:
                r = 'duplicate'
            with lock:
                results.append(r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(results) == ['claimed'] + ['duplicate'] * (n - 1)
    with ExecutorStore(db) as check:
        assert len(check.list_executions(action.action_id)) == 1
        assert audit_types(check, action.action_id).count('APPROVAL_CONSUMED') == 1


def test_concurrent_execute_on_sqlite_file_writes_once(tmp_path):
    db = tmp_path / 'f08.db'
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='race execute'))
    approval = approve(action)
    n = 6
    barrier = threading.Barrier(n)
    kinds: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker():
        try:
            with ExecutorStore(db, busy_timeout_s=30) as s:
                barrier.wait(timeout=60)
                out = execute_approved_action(action, approval, store=s, write_adapter=w,
                                              read_adapter=w.read_adapter)
            with lock:
                kinds.append(out.kind)
        except BaseException as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert errors == []
    assert sorted(kinds) == ['DUPLICATE'] * (n - 1) + ['EXECUTED']
    assert len(create_requests(w)) == 1 and len(items_titled(w, 'race execute')) == 1
    with ExecutorStore(db) as check:
        assert len(check.list_executions(action.action_id)) == 1
        assert check.get_action(action.action_id, 1).status == ActionStatus.SUCCESS


# ============================================================================ G07 — cô lập WRITE

def _non_executor_sources():
    for py in sorted(ROOT.rglob('*.py')):
        rel = py.relative_to(ROOT)
        if rel.parts[0] in {'executor', 'tests'} or any(p.startswith('.') or p in {'venv', '.venv'} for p in rel.parts):
            continue
        yield rel, py


def test_g07_static_no_module_outside_executor_imports_executor():
    dynamic = re.compile(r'^executor(\.|$)')
    offenders = []
    for rel, py in _non_executor_sources():
        tree = ast.parse(py.read_text(encoding='utf-8'))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                offenders += [f'{rel}: import {a.name}' for a in node.names if dynamic.match(a.name)]
            elif isinstance(node, ast.ImportFrom) and node.module and dynamic.match(node.module):
                offenders.append(f'{rel}: from {node.module} import ...')
            elif isinstance(node, ast.Constant) and isinstance(node.value, str) and dynamic.match(node.value):
                offenders.append(f'{rel}: dynamic import string {node.value!r}')
    assert offenders == []


def test_g07_runtime_importing_every_non_executor_module_never_loads_executor():
    modules = []
    for rel, _ in _non_executor_sources():
        parts = list(rel.with_suffix('').parts)
        if parts[-1] == '__init__':
            parts = parts[:-1]
        if parts:
            modules.append('.'.join(parts))
    assert 'plane.mcp_read_adapter' in modules and 'shared.models' in modules
    code = ('import importlib, sys\n'
            f'for m in {modules!r}: importlib.import_module(m)\n'
            "print(sorted(m for m in sys.modules if m == 'executor' or m.startswith('executor.')))\n")
    proc = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '[]'


WRITE_TOOL_NAMES = ['create_issue', 'update_issue', 'delete_issue', 'add_issues_to_cycle', 'create_work_item',
                    'update_work_item', 'assign_issue', 'transfer_cycle_issues', 'create_cycle']


def test_g07_read_allowlist_contains_no_write_tool():
    write_like = re.compile(r'^(create|update|delete|add|remove|assign|transfer|patch|archive)_')
    assert not [t for t in READ_TOOL_ALLOWLIST if write_like.match(t)]


@pytest.mark.parametrize('tool', WRITE_TOOL_NAMES)
def test_g07_runtime_allowlisted_session_blocks_write_tools(tool):
    reached = []

    class RawSession:
        async def call_tool(self, name, arguments=None):
            reached.append(name)
            return None

    session = AllowlistedSession(RawSession())
    with pytest.raises(ToolNotAllowedError):
        asyncio.run(session.call_tool(tool, {'project_id': P}))
    assert reached == []


def test_g07_read_adapter_exposes_no_write_entrypoint():
    w = MockPlaneWriteAdapter('success')
    with w.read_adapter() as reader:
        for name in ('execute', 'create_work_item', 'update_work_item', 'assign', 'attach_cycle', '_send_create',
                     'write', 'call_tool'):
            assert not hasattr(PlaneMCPReadAdapter, name)
            assert not hasattr(reader, name)
        # transport bên trong cũng chỉ là AllowlistedSession → tool ghi bị chặn trước khi chạm session giả
        with pytest.raises(ToolNotAllowedError):
            asyncio.run(reader._transport.call_tool('create_issue', {}))
        assert all(name in READ_TOOL_ALLOWLIST for name, _ in reader.calls)


def test_g07_write_credentials_require_executor_role(monkeypatch):
    from executor.credentials import WriteCredentialError

    monkeypatch.setenv('PLANE_WRITE_TOKEN', 'sekret-write-value')
    monkeypatch.setenv('PLANE_WORKSPACE_SLUG', 'ws')
    monkeypatch.setenv('PLANE_API_BASE_URL', 'https://plane.invalid')
    for role in (None, 'agent', 'ui'):
        if role is None:
            monkeypatch.delenv('TASKMATE_PROCESS_ROLE', raising=False)
        else:
            monkeypatch.setenv('TASKMATE_PROCESS_ROLE', role)
        with pytest.raises(WriteCredentialError):
            PlaneWriteAdapter.from_env()
    monkeypatch.setenv('TASKMATE_PROCESS_ROLE', 'executor')
    adapter = PlaneWriteAdapter.from_env(transport=TimeoutTransport('timeout'))
    assert 'sekret-write-value' not in repr(adapter)


# ============================================================================ A13 — sửa sau duyệt / dữ liệu-quyền đổi

def test_a13_payload_edited_after_approval_without_rehash(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='original'))
    approval = approve(action)
    store.save_action(action)
    store.save_approval(approval)
    tampered = action.model_copy(update={'payload': CreateWorkItemPayload(title='tampered')})
    assert not tampered.hash_is_valid()

    out = run(store, w, tampered, approval)
    assert out.kind == 'REJECTED' and out.errors[0].code == ErrorCode.VALIDATION_FAILED
    assert store.get_action(action.action_id, 1).status == ActionStatus.INVALIDATED
    assert_nothing_written(store, w, action, approval)


def test_a13_payload_edited_and_rehashed_same_revision(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='original'))
    approval = approve(action)
    store.save_action(action)
    store.save_approval(approval)
    tampered = make_action(CreateWorkItemPayload(title='tampered'), action_id=action.action_id)
    assert tampered.payload_hash != action.payload_hash

    out = run(store, w, tampered, approval)
    assert out.kind == 'REJECTED'
    assert store.get_action(action.action_id, 1).status == ActionStatus.INVALIDATED
    assert_nothing_written(store, w, action, approval)


def test_a13_new_revision_with_old_revision_approval(store):
    w = MockPlaneWriteAdapter('success')
    rev1 = make_action(CreateWorkItemPayload(title='rev1'))
    approval = approve(rev1)
    store.save_action(rev1)
    store.save_approval(approval)
    rev2 = make_action(CreateWorkItemPayload(title='rev2 edited'), action_id=rev1.action_id, revision=2)

    out = run(store, w, rev2, approval)
    assert out.kind == 'REJECTED' and not out.validation.passed
    assert 'F07-APPROVAL-001' in out.validation.policy_rule_ids
    assert store.get_action(rev1.action_id, 2).status == ActionStatus.INVALIDATED
    assert_nothing_written(store, w, rev2, approval)
    assert store.get_approval(approval.approval_id).consumed_at is None


def test_a13_approval_hash_does_not_match_action(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='hash mismatch'))
    approval = approve(action, reviewed_hash='a' * 64)
    out = run(store, w, action, approval)
    assert out.kind == 'REJECTED'
    assert store.get_action(action.action_id, 1).status == ActionStatus.INVALIDATED
    assert_nothing_written(store, w, action, approval)


def test_a13_missing_before_state_fingerprint_invalidates(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='no fp'), fp=None)
    approval = approve(action)
    out = run(store, w, action, approval)
    assert out.kind == 'INVALIDATED' and out.action_status == ActionStatus.INVALIDATED
    assert out.errors[0].policy_rule_id == 'F07-STALE-001'
    assert trace_phases(store, action.action_id) == ['PRECHECK_INVALIDATED']
    assert_nothing_written(store, w, action, approval)


def _edit_item(w):
    w.snapshot['issue_details'][ITEM]['name'] = 'sửa trên Plane sau khi duyệt'
    w.snapshot['issue_details'][ITEM]['updated_at'] = '2099-01-01T00:00:00Z'


def _delete_item(w):
    w.snapshot['issue_details'].pop(ITEM)
    listing = w.snapshot['project_issues'][P]
    listing['results'] = [r for r in listing['results'] if r['id'] != ITEM]
    listing['count'] = listing['total_count'] = len(listing['results'])


def _remove_approver(w):
    w.snapshot['project_members'][P].remove(ACTOR)


@pytest.mark.parametrize('change, rule', [
    (_edit_item, 'F07-STALE-001'),
    (_delete_item, 'F07-STALE-001'),
    (_remove_approver, 'F07-ROLE-001'),
], ids=['item-edited', 'item-deleted', 'approver-removed'])
def test_a13_plane_changed_before_write_invalidates(store, change, rule):
    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='mới'), fp=item_fp(w))
    approval = approve(action)
    change(w)
    out = run(store, w, action, approval)
    assert out.kind == 'INVALIDATED' and out.action_status == ActionStatus.INVALIDATED
    assert out.errors[0].policy_rule_id == rule
    assert_nothing_written(store, w, action, approval)


@pytest.mark.parametrize('build', [
    lambda: (make_action(CreateWorkItemPayload(title='t')), {'actor': NON_MEMBER}),
    lambda: (make_action(CreateWorkItemPayload(title='t')), {'plane_role': 'admin'}),
    lambda: (make_action(CreateWorkItemPayload(title='t', assignee_ids=[BOT])), {}),
    lambda: (make_action(CreateWorkItemPayload(title='t', assignee_ids=[NON_MEMBER])), {}),
], ids=['approver-not-member', 'approver-role-changed', 'assignee-bot', 'assignee-not-member'])
def test_a13_permission_or_membership_changed_invalidates(store, build):
    w = MockPlaneWriteAdapter('success')
    action, kw = build()
    approval = approve(action, **kw)
    out = run(store, w, action, approval)
    assert out.kind == 'INVALIDATED' and out.action_status == ActionStatus.INVALIDATED
    assert_nothing_written(store, w, action, approval)


def test_precheck_read_failure_blocks_without_state_change(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='blocked'))
    approval = approve(action)
    out = run(store, w, action, approval, read_adapter=lambda: w.read_adapter(project_member_source=None))
    assert out.kind == 'BLOCKED' and out.action_status == ActionStatus.APPROVED
    assert out.errors[0].code == ErrorCode.PAGINATION_INCOMPLETE
    assert_nothing_written(store, w, action, approval)
    # đọc được lại → thực thi bình thường (approval chưa bị consume)
    assert run(store, w, action, approval).kind == 'EXECUTED'


# ============================================================================ A14 — REJECT / không có quyền / hết hạn

A14_CASES = [
    ({'decision': ReviewDecision.REJECT}, ActionStatus.INVALIDATED),
    ({'allowed': False}, ActionStatus.INVALIDATED),
    ({'decided_at': NOW - timedelta(days=2), 'expires_at': NOW - timedelta(days=1)}, ActionStatus.EXPIRED),
]
A14_IDS = ['reject', 'permission-denied', 'expired']


@pytest.mark.parametrize('kw, status', A14_CASES, ids=A14_IDS)
def test_a14_invalid_approval_blocks_write(store, kw, status):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='a14'))
    approval = approve(action, **kw)
    out = run(store, w, action, approval)
    assert out.kind == 'REJECTED' and not out.validation.passed
    assert out.action_status == status
    assert trace_phases(store, action.action_id) == ['REVALIDATION_FAILED']
    assert_nothing_written(store, w, action, approval)


@pytest.mark.parametrize('kw, _status', A14_CASES, ids=A14_IDS)
def test_a14_store_claim_rejects_even_if_revalidate_is_bypassed(store, kw, _status):
    """Phòng thủ nhiều lớp: revalidate_fn cắm sai (luôn pass) thì claim_execution vẫn chặn."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='a14 bypass'))
    approval = approve(action, **kw)
    always_pass = lambda a, p: ValidationResult(action_id=a.action_id, revision=a.revision, passed=True,
                                                checked_at=NOW)
    out = run(store, w, action, approval, revalidate_fn=always_pass)
    assert out.kind == 'REJECTED' and out.errors[0].code == ErrorCode.APPROVAL_INVALID
    assert_nothing_written(store, w, action, approval)
    with pytest.raises(ClaimRejectedError):
        store.claim_execution(action_id=action.action_id, revision=1, approval_id=approval.approval_id,
                              ctx=TraceContext(trace_id='t', run_id='r'))


# ============================================================================ A16 — timeout → đối soát, không blind retry

def _assert_reconciled(store, out, status):
    ex = out.execution
    assert ex.status == ExecutionAttemptStatus.UNKNOWN_RESULT and ex.error_code == ErrorCode.UNKNOWN_WRITE_RESULT
    assert ex.readback.reconciliation_status == status
    assert out.action_status == ActionStatus(status)
    assert trace_phases(store, out.action_id) == ['CLAIMED', 'FINISHED', 'RECONCILING', 'RECONCILED']
    assert audit_types(store, out.action_id) == ['APPROVAL_CONSUMED', 'EXECUTION_STARTED', 'EXECUTION_FINISHED',
                                                 'RECONCILED']


def test_a16_create_timeout_item_was_created_reconciles_success(store):
    w = MockPlaneWriteAdapter('unknown', unknown_applied=True)
    action = make_action(CreateWorkItemPayload(title='A16 applied', priority='high'))
    out = run(store, w, action, approve(action))
    _assert_reconciled(store, out, 'SUCCESS')
    [created] = items_titled(w, 'A16 applied')
    assert out.execution.plane_work_item_id == created['id']
    assert out.execution.readback.confirmed is True
    assert len(create_requests(w)) == 1


def test_a16_create_timeout_not_created_retry_allowed_but_never_blind_retry(store):
    w = MockPlaneWriteAdapter('unknown', unknown_applied=False)
    action = make_action(CreateWorkItemPayload(title='A16 not applied'))
    approval = approve(action)
    out = run(store, w, action, approval)
    _assert_reconciled(store, out, 'RETRY_ALLOWED')
    assert out.execution.readback.confirmed is False
    assert items_titled(w, 'A16 not applied') == []
    # RETRY_ALLOWED không mở lại revision cũ: chạy lại cùng approval → DUPLICATE, không gửi CREATE lần 2
    again = run(store, w, action, approval)
    assert again.kind == 'DUPLICATE'
    assert len(create_requests(w)) == 1


def test_a16_create_with_cycle_timeout_item_exists_without_cycle_needs_manual_check(store):
    w = MockPlaneWriteAdapter('unknown', unknown_applied=True)
    action = make_action(CreateWorkItemPayload(title='A16 cycle', cycle_id=CYCLE))
    out = run(store, w, action, approve(action))
    _assert_reconciled(store, out, 'NEEDS_MANUAL_CHECK')
    [created] = items_titled(w, 'A16 cycle')
    assert out.execution.plane_work_item_id == created['id']  # giữ id để người xử lý, không tạo lại
    assert len(create_requests(w)) == 1


def test_a16_reconcile_read_failure_needs_manual_check(store):
    w = MockPlaneWriteAdapter('unknown', unknown_applied=True)
    opened = []

    def reader_factory():  # lần 1 (pre-check) đọc được, các lần sau (đối soát) timeout
        opened.append(1)
        return w.read_adapter('success' if len(opened) == 1 else 'timeout')

    action = make_action(CreateWorkItemPayload(title='A16 read fail'))
    out = run(store, w, action, approve(action), read_adapter=reader_factory)
    _assert_reconciled(store, out, 'NEEDS_MANUAL_CHECK')
    assert out.execution.readback.confirmed is None
    assert len(create_requests(w)) == 1


@pytest.mark.parametrize('applied, status', [(True, 'SUCCESS'), (False, 'RETRY_ALLOWED')])
def test_a16_update_timeout_reconciles_by_fingerprint(store, applied, status):
    w = MockPlaneWriteAdapter('unknown', unknown_applied=applied)
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='A16 update'), fp=item_fp(w))
    out = run(store, w, action, approve(action))
    _assert_reconciled(store, out, status)
    assert len([r for r in w.requests if r['step'] == 'UPDATE']) == 1


@pytest.mark.parametrize('behaviour', ['timeout', 'http-504'])
def test_a16_real_rest_adapter_timeout_after_send_is_unknown_and_sent_once(store, behaviour):
    transport = TimeoutTransport(behaviour)
    writer = PlaneWriteAdapter(token='tok', workspace_slug='ws', base_url='https://plane.invalid',
                               transport=transport)
    plane_state = MockPlaneWriteAdapter('success')  # chỉ dùng làm "Plane" để đọc lại (item chưa được tạo)
    action = make_action(CreateWorkItemPayload(title='A16 rest'))
    out = execute_approved_action(action, approve(action), store=store, write_adapter=writer,
                                  read_adapter=plane_state.read_adapter)
    _assert_reconciled(store, out, 'RETRY_ALLOWED')
    assert len(transport.calls) == 1 and transport.calls[0][0] == 'POST'
    assert out.write_result.retryable is False


def test_a16_adapter_exception_after_claim_is_treated_as_unknown(store):
    w = MockPlaneWriteAdapter('success')
    writer = RaisingWriteAdapter()
    action = make_action(CreateWorkItemPayload(title='A16 raise'))
    out = run(store, writer, action, approve(action), read_adapter=w.read_adapter)
    _assert_reconciled(store, out, 'RETRY_ALLOWED')
    assert writer.calls == 1


def test_a16_reconcile_unknown_ambiguous_candidates_needs_manual_check():
    w = MockPlaneWriteAdapter('success')
    payload = CreateWorkItemPayload(title='A16 dup title')
    for _ in range(2):
        w.execute(project_id=P, payload=payload, timeout_s=5)
    rb = reconcile_unknown(make_action(payload), read_adapter=w.read_adapter, started_at=NOW - timedelta(minutes=1))
    assert rb.reconciliation_status == 'NEEDS_MANUAL_CHECK' and rb.confirmed is None


def test_a16_reconcile_attempt_rerun_after_manual_fix(store):
    w = MockPlaneWriteAdapter('unknown', unknown_applied=True)
    action = make_action(CreateWorkItemPayload(title='A16 rerun', cycle_id=CYCLE))
    out = run(store, w, action, approve(action))
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    wid = out.execution.plane_work_item_id
    w.snapshot['issue_details'][wid]['cycle_id'] = CYCLE  # người vận hành gắn cycle thủ công

    ex = reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)
    assert ex.readback.reconciliation_status == 'SUCCESS'
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert audit_types(store, action.action_id).count('RECONCILED') == 2
    assert len(create_requests(w)) == 1
    with pytest.raises(StoreError):  # đã SUCCESS → không đối soát lại
        reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)


def test_reconcile_attempt_refuses_non_unknown_attempt(store):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='not unknown'))
    out = run(store, w, action, approve(action))
    with pytest.raises(StoreError):
        reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)


# ============================================================================ A17 — CREATE ok, ATTACH_CYCLE lỗi (D18)

def test_a17_partial_success_keeps_work_item_and_never_recreates(store):
    w = MockPlaneWriteAdapter('partial')
    action = make_action(CreateWorkItemPayload(title='A17 partial', cycle_id=CYCLE))
    approval = approve(action)
    out = run(store, w, action, approval)

    ex = out.execution
    assert out.kind == 'EXECUTED' and out.action_status == ActionStatus.PARTIAL_SUCCESS
    assert ex.status == ExecutionAttemptStatus.PARTIAL_SUCCESS
    assert ex.error_code == ErrorCode.VALIDATION_FAILED
    assert [(s.step, s.status) for s in ex.steps] == [('CREATE', 'SUCCESS'), ('ATTACH_CYCLE', 'FAILED'),
                                                      ('READBACK', 'SUCCESS')]
    [created] = items_titled(w, 'A17 partial')
    assert ex.plane_work_item_id == created['id'] and created['cycle_id'] is None
    assert ex.readback.confirmed is True and ex.readback.plane_work_item_id == created['id']
    assert out.reconciliation_status is None
    assert audit_types(store, action.action_id)[-1] == 'EXECUTION_FINISHED'
    assert store.list_audit_events(action.action_id)[-1].result == 'PARTIAL_SUCCESS'

    again = run(store, w, action, approval)
    assert again.kind == 'DUPLICATE'
    assert len(create_requests(w)) == 1 and len(items_titled(w, 'A17 partial')) == 1


def test_a17_partial_success_with_readback_mismatch_needs_manual_check(store):
    w = MutatingWriteAdapter('partial')
    action = make_action(CreateWorkItemPayload(title='A17 edited', cycle_id=CYCLE))
    out = run(store, w, action, approve(action))
    assert out.execution.status == ExecutionAttemptStatus.PARTIAL_SUCCESS  # lịch sử thật của attempt giữ nguyên
    assert out.execution.plane_work_item_id is not None
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    assert len(create_requests(w)) == 1
