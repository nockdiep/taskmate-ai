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
from executor.write_adapter import readback_mismatches
from executor.store import ClaimRejectedError, ReconcileRound, StoreError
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
    ReadbackResult,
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
            approval_id: str | None = None, permissions: list[str] | None = None) -> Approval:
    decided_at = decided_at or NOW - timedelta(minutes=1)
    snap = PermissionSnapshot(actor_id=actor, project_id=P, required_approval_role='MEMBER',
                              permissions=permissions if permissions is not None else ['write'],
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


def fake_f07_revalidate(a: ProposedAction, p: Approval) -> ValidationResult:
    """Test double cho F07 production revalidation (backend tin cậy đã bind actor session/review/snapshot)."""
    return ValidationResult(action_id=a.action_id, revision=a.revision, passed=True, checked_at=NOW)


def f06_persist(store, action: ProposedAction, approval: Approval) -> None:
    """Fake trusted F06 backend: ghi action + approval vào trusted store (như F06 sau khi xác thực quyết định).
    Bản đã có thì giữ nguyên — object caller gửi sau đó chỉ được F08 so khớp, không ghi đè."""
    if store.get_action(action.action_id, action.revision) is None:
        store.save_action(action)
    if store.get_approval(approval.approval_id) is None:
        store.save_approval(approval)


def run(store, w, action, approval, *, persist: bool = True, **kw):
    if 'read_adapter' not in kw:
        kw['read_adapter'] = w.read_adapter
    kw.setdefault('revalidate_fn', fake_f07_revalidate)
    if persist:
        f06_persist(store, action, approval)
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


# ---------------------------------------------------------------- L-1: trusted store + F07 bắt buộc (fail-closed)

def _assert_no_write_no_persist(store, w, action, approval):
    assert w.requests == []
    assert store.get_claim(action.action_id, action.revision) is None
    assert store.list_executions(action.action_id) == []
    assert 'APPROVAL_CONSUMED' not in audit_types(store, action.action_id)


def test_l1_forged_approval_for_unknown_action_is_rejected_and_never_persisted(store):
    """Caller tự dựng action (status APPROVED) + Approval (decision APPROVE, allowed=True) chưa qua F06 → chặn."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='L1 forged'))
    forged = approve(action, approval_id='apv-forged')
    out = run(store, w, action, forged, persist=False)
    assert out.kind == 'REJECTED' and out.errors[0].code == ErrorCode.APPROVAL_INVALID
    assert out.errors[0].policy_rule_id == 'F07-APPROVAL-001'
    assert store.get_action(action.action_id, 1) is None and store.get_approval('apv-forged') is None
    _assert_no_write_no_persist(store, w, action, forged)


def test_l1_missing_persisted_approval_is_rejected(store):
    """Action đã được F06 lưu nhưng approval_id caller đưa chưa có trong trusted store → chặn, không tự lưu."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='L1 missing approval'))
    store.save_action(action)
    approval = approve(action)
    out = run(store, w, action, approval, persist=False)
    assert out.kind == 'REJECTED' and out.errors[0].code == ErrorCode.APPROVAL_INVALID
    assert store.get_approval(approval.approval_id) is None
    assert store.get_action(action.action_id, 1).status == ActionStatus.APPROVED  # không đổi gì
    _assert_no_write_no_persist(store, w, action, approval)


def test_l1_forged_approval_with_id_of_persisted_approval_is_rejected(store):
    """Caller dùng approval_id thật nhưng sửa nội dung (vd. actor/role/review khác) → lệch bản đã lưu → chặn."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='L1 tampered approval'))
    real = approve(action)
    f06_persist(store, action, real)
    forged = approve(action, actor=ASSIGNEE, plane_role='admin')  # cùng approval_id, khác actor/role
    forged = forged.model_copy(update={'review_request_id': 'rr-other'})
    out = run(store, w, action, forged, persist=False)
    assert out.kind == 'REJECTED' and out.errors[0].code == ErrorCode.APPROVAL_INVALID
    _assert_no_write_no_persist(store, w, action, real)
    assert store.get_approval(real.approval_id).actor_id == ACTOR


def test_l1_caller_cannot_upgrade_status_of_persisted_action(store):
    """Caller gửi status=APPROVED cho action F06 lưu ở PENDING_REVIEW → F08 dùng status đã lưu → chặn."""
    w = MockPlaneWriteAdapter('success')
    pending = make_action(CreateWorkItemPayload(title='L1 pending'), status=ActionStatus.PENDING_REVIEW)
    approval = approve(pending)
    store.save_action(pending)
    store.save_approval(approval)
    claimed_approved = pending.model_copy(update={'status': ActionStatus.APPROVED})
    out = run(store, w, claimed_approved, approval, persist=False)
    assert out.kind == 'REJECTED'
    assert store.get_action(pending.action_id, 1).status == ActionStatus.PENDING_REVIEW
    _assert_no_write_no_persist(store, w, pending, approval)


@pytest.mark.parametrize('revalidate', [None, 'baseline', 'not-callable'])
def test_l1_missing_f07_revalidation_is_rejected_before_any_read_or_write(store, revalidate):
    from executor import baseline_approval_checks
    fn = {None: None, 'baseline': baseline_approval_checks, 'not-callable': 'yes'}[revalidate]
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title=f'L1 no f07 {revalidate}'))
    approval = approve(action)
    f06_persist(store, action, approval)

    def no_reads():
        raise AssertionError('không được đọc Plane khi thiếu F07')

    out = execute_approved_action(action, approval, store=store, write_adapter=w, read_adapter=no_reads,
                                  revalidate_fn=fn)
    assert out.kind == 'REJECTED' and out.errors[0].code == ErrorCode.APPROVAL_INVALID
    assert store.get_action(action.action_id, 1).status == ActionStatus.APPROVED
    assert store.get_approval(approval.approval_id).consumed_at is None
    _assert_no_write_no_persist(store, w, action, approval)


def _raise(a, p):
    raise RuntimeError('F07 backend down')


@pytest.mark.parametrize('bad_f07', [
    _raise,
    lambda a, p: {'passed': True},                                                          # sai kiểu: dict tự khai
    lambda a, p: ValidationResult(action_id='act-other', revision=a.revision, passed=True, checked_at=NOW),
    lambda a, p: ValidationResult(action_id=a.action_id, revision=a.revision + 1, passed=True, checked_at=NOW),
], ids=['raises', 'not-validation-result', 'other-action', 'other-revision'])
def test_l1_invalid_f07_result_fails_closed(store, bad_f07):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='L1 bad f07'))
    approval = approve(action)
    out = run(store, w, action, approval, revalidate_fn=bad_f07)
    assert out.kind == 'REJECTED'
    assert store.get_action(action.action_id, 1).status == ActionStatus.APPROVED  # lỗi nối dây: không đổi trạng thái
    assert trace_phases(store, action.action_id) == ['REVALIDATION_ERROR']
    _assert_no_write_no_persist(store, w, action, approval)


def test_l1_valid_persisted_approval_and_trusted_f07_executes(store):
    """Đường hợp lệ: F06 lưu action + approval, F07 (fake tin cậy) pass → ghi đúng 1 lần, approval được consume.
    F07 nhận đúng bản ĐÃ LƯU."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='L1 valid'))
    approval = approve(action)
    f06_persist(store, action, approval)
    seen = []

    def trusted_f07(a, p):
        seen.append((a.status, p.consumed_at, p.approval_id))
        return fake_f07_revalidate(a, p)

    out = run(store, w, action, approval, persist=False, revalidate_fn=trusted_f07)
    assert out.kind == 'EXECUTED' and out.action_status == ActionStatus.SUCCESS
    assert seen == [(ActionStatus.APPROVED, None, approval.approval_id)]
    assert len(create_requests(w)) == 1
    assert store.get_approval(approval.approval_id).consumed_at is not None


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
    with ExecutorStore(db) as setup:
        f06_persist(setup, action, approval)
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
                                              read_adapter=w.read_adapter, revalidate_fn=fake_f07_revalidate)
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


_EXECUTOR_MODULE = re.compile(r'^executor(\.|$)')
_EXECUTOR_SOURCE_IMPORT = re.compile(r'\b(import|from)\s+executor\b')
_DYNAMIC_IMPORT_NAMES = {'importlib', '__import__', 'import_module', 'find_spec', 'spec_from_file_location',
                         'runpy', 'run_module', 'run_path', 'pkgutil', 'exec', 'eval', 'compile'}
_DYNAMIC_IMPORT_MODULES = {'importlib', 'runpy', 'pkgutil', 'builtins'}


def _uses_dynamic_import(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id in _DYNAMIC_IMPORT_NAMES:
            return True
        if isinstance(node, ast.Attribute) and (
                node.attr in _DYNAMIC_IMPORT_NAMES
                or node.attr == 'modules' and isinstance(node.value, ast.Name) and node.value.id == 'sys'):
            return True
        if isinstance(node, ast.Import) and any(a.name.split('.')[0] in _DYNAMIC_IMPORT_MODULES for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and (node.module or '').split('.')[0] in _DYNAMIC_IMPORT_MODULES:
            return True
    return False


def _g07_offenders(tree: ast.AST, rel: str) -> list[str]:
    """Import tĩnh executor/ luôn bị cấm. Chuỗi 'executor…' chỉ được phép làm nhãn domain (vd channel='executor')
    trong module KHÔNG dùng cơ chế import động; nếu module có importlib/__import__/runpy/sys.modules/exec…,
    mọi chuỗi như vậy bị coi là import động tiềm năng (kể cả truyền gián tiếp qua biến/tuple)."""
    offenders = []
    dynamic = _uses_dynamic_import(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            offenders += [f'{rel}: import {a.name}' for a in node.names if _EXECUTOR_MODULE.match(a.name)]
        elif isinstance(node, ast.ImportFrom) and node.module and _EXECUTOR_MODULE.match(node.module):
            offenders.append(f'{rel}: from {node.module} import ...')
        elif (dynamic and isinstance(node, ast.Constant) and isinstance(node.value, str)
              and (_EXECUTOR_MODULE.match(node.value) or _EXECUTOR_SOURCE_IMPORT.search(node.value))):
            offenders.append(f'{rel}: dynamic import string {node.value!r}')
    return offenders


def test_g07_static_no_module_outside_executor_imports_executor():
    offenders = []
    for rel, py in _non_executor_sources():
        offenders += _g07_offenders(ast.parse(py.read_text(encoding='utf-8')), str(rel))
    assert offenders == []


@pytest.mark.parametrize('src', [
    'import executor',
    'import executor.service as s',
    'from executor import execute_approved_action',
    'from executor.write_adapter import X',
    'import importlib\nimportlib.import_module("executor.service")',
    'import importlib\nimportlib.import_module(name="executor")',
    '__import__("executor")',
    'import builtins\nbuiltins.__import__("executor.store")',
    'import importlib\nfor m, n in (("agent", ()), ("executor", ())): importlib.import_module(m)',
    'from importlib import import_module as im\nim("executor")',
    'import importlib.util\nimportlib.util.find_spec("executor.service")',
    'import runpy\nrunpy.run_module("executor.service")',
    'import sys\nsys.modules.get("executor.write_adapter")',
    'exec("import executor")',
], ids=lambda s: s.splitlines()[-1][:48])
def test_g07_scanner_flags_executor_imports(src):
    assert _g07_offenders(ast.parse(src), 'x.py')


@pytest.mark.parametrize('src', [
    "from typing import Literal\nChannel = Literal['chat', 'executor']",
    "def f(c):\n    return c == 'executor'",
    "_input('executor', 'MEM-01')",
], ids=['literal', 'compare', 'call-label'])
def test_g07_scanner_allows_domain_labels_without_dynamic_import(src):
    assert _g07_offenders(ast.parse(src), 'x.py') == []


def test_g07_eval_runner_agent_policy_adapter_never_loads_executor():
    """Hồi quy: runner từng import_module('executor') khi resolve adapter agent_policy."""
    code = ('import sys\nfrom evals import runner\nrunner._resolve_adapter("agent_policy")\n'
            "print(sorted(m for m in sys.modules if m == 'executor' or m.startswith('executor.')))\n")
    proc = subprocess.run([sys.executable, '-c', code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == '[]'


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


def test_membership_uses_plane_member_id_from_trusted_snapshot(store):
    """Approval.actor_id là ID tài khoản TaskMate; F08 tra membership bằng 'plane_member:<id>' do F06 ghi."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='account id differs'))
    approval = approve(action, actor='u-taskmate-account', permissions=['write', f'plane_member:{ACTOR}'])
    assert run(store, w, action, approval).kind == 'EXECUTED'


@pytest.mark.parametrize('actor,permissions', [
    (ACTOR, ['write', f'plane_member:{NON_MEMBER}']),                       # actor_id hợp lệ không vượt snapshot
    (ACTOR, ['write', f'plane_member:{ACTOR}', f'plane_member:{NON_MEMBER}']),  # mơ hồ → fail-closed
    (ACTOR, ['write', 'plane_member:']),                                     # rỗng → fail-closed
    ('u-taskmate-account', ['write']),                                       # không có mapping → không phải member
], ids=['snapshot-member-not-in-plane', 'ambiguous', 'empty', 'no-mapping'])
def test_membership_identity_mismatch_invalidates(store, actor, permissions):
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='identity'))
    approval = approve(action, actor=actor, permissions=permissions)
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
    """Phòng thủ nhiều lớp: revalidate_fn cắm sai (luôn pass) thì baseline nội bộ chặn, và claim_execution
    (lớp cuối, gọi trực tiếp) vẫn chặn."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='a14 bypass'))
    approval = approve(action, **kw)
    always_pass = lambda a, p: ValidationResult(action_id=a.action_id, revision=a.revision, passed=True,
                                                checked_at=NOW)
    f06_persist(store, action, approval)
    # lớp cuối: claim trực tiếp khi action còn APPROVED → chính kiểm tra approval của store chặn
    with pytest.raises(ClaimRejectedError):
        store.claim_execution(action_id=action.action_id, revision=1, approval_id=approval.approval_id,
                              ctx=TraceContext(trace_id='t', run_id='r'))
    assert store.get_action(action.action_id, 1).status == ActionStatus.APPROVED
    out = run(store, w, action, approval, revalidate_fn=always_pass)
    assert out.kind == 'REJECTED' and out.errors[0].code in (ErrorCode.APPROVAL_INVALID, ErrorCode.FORBIDDEN)
    assert_nothing_written(store, w, action, approval)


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


def test_a16_create_timeout_not_found_needs_manual_check_never_blind_retry(store):
    """PR-1: không thấy item theo title KHÔNG chứng minh CREATE chưa xảy ra → NEEDS_MANUAL_CHECK (trước đây
    RETRY_ALLOWED)."""
    w = MockPlaneWriteAdapter('unknown', unknown_applied=False)
    action = make_action(CreateWorkItemPayload(title='A16 not applied'))
    approval = approve(action)
    out = run(store, w, action, approval)
    _assert_reconciled(store, out, 'NEEDS_MANUAL_CHECK')
    assert out.execution.readback.confirmed is None
    assert items_titled(w, 'A16 not applied') == []
    # không mở lại revision cũ: chạy lại cùng approval → DUPLICATE, không gửi CREATE lần 2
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
    out = run(store, writer, action, approve(action), read_adapter=plane_state.read_adapter)
    _assert_reconciled(store, out, 'NEEDS_MANUAL_CHECK')  # PR-1: CREATE không bao giờ RETRY_ALLOWED theo title
    assert len(transport.calls) == 1 and transport.calls[0][0] == 'POST'
    assert out.write_result.retryable is False


def test_a16_adapter_exception_after_claim_is_treated_as_unknown(store):
    w = MockPlaneWriteAdapter('success')
    writer = RaisingWriteAdapter()
    action = make_action(CreateWorkItemPayload(title='A16 raise'))
    out = run(store, writer, action, approve(action), read_adapter=w.read_adapter)
    _assert_reconciled(store, out, 'NEEDS_MANUAL_CHECK')  # PR-1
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


# ============================================================================ WI-14 review — hồi quy

class _ProxyReader:
    """Read adapter đọc snapshot MỚI NHẤT của mock mỗi lần gọi; hook tùy chọn cho get_work_item."""

    def __init__(self, w: MockPlaneWriteAdapter, on_get=None):
        self.w, self.on_get = w, on_get

    def get_work_item(self, **kw):
        if self.on_get is not None:
            return self.on_get(**kw)
        return self.w.read_adapter().get_work_item(**kw)

    def search_work_items(self, **kw):
        return self.w.read_adapter().search_work_items(**kw)

    def list_members(self, **kw):
        return self.w.read_adapter().list_members(**kw)


def test_r1_guard_of_racing_request_never_overrides_success(store):
    """R1: request B đang pre-write guard thì request A claim + ghi xong → item "đổi" vì chính lần ghi của A.
    B không được đè action SUCCESS thành INVALIDATED."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='R1 race'), fp=item_fp(w))
    approval = approve(action)
    store.save_action(action)
    store.save_approval(approval)
    first: dict = {}

    def on_get(**kw):
        if not first:
            first['a'] = run(store, w, action, approval)
        return w.read_adapter().get_work_item(**kw)

    out_b = run(store, w, action, approval, read_adapter=_ProxyReader(w, on_get))
    assert first['a'].kind == 'EXECUTED' and first['a'].execution.status == ExecutionAttemptStatus.SUCCESS
    assert out_b.kind == 'DUPLICATE'
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert [e.status for e in store.list_executions(action.action_id)] == [ExecutionAttemptStatus.SUCCESS]
    assert len([r for r in w.requests if r['step'] == 'UPDATE']) == 1


def test_r2_readback_exception_after_write_keeps_plane_id_and_never_stuck_executing(store):
    """R2: CREATE đã thành công, read-back NÉM lỗi → không mất plane_work_item_id, attempt không kẹt EXECUTING,
    đối soát được và không tạo lại."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='R2 readback raises'))

    def boom(**kw):
        raise ConnectionError('MCP transport closed')

    out = run(store, w, action, approve(action), read_adapter=_ProxyReader(w, boom))
    [created] = items_titled(w, 'R2 readback raises')
    ex = out.execution
    assert out.kind == 'EXECUTED'
    assert ex.status == ExecutionAttemptStatus.UNKNOWN_RESULT and ex.plane_work_item_id == created['id']
    assert ('READBACK', 'UNKNOWN') in [(s.step, s.status) for s in ex.steps]
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK  # đối soát cũng ném → không kẹt RECONCILING
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'

    again = reconcile_attempt(store, ex.attempt_id, read_adapter=w.read_adapter)
    assert again.readback.reconciliation_status == 'SUCCESS' and again.plane_work_item_id == created['id']
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert len(create_requests(w)) == 1


def test_r3_invalidation_marks_approval_invalidated_at(store):
    """R3 (D20): pre-write guard INVALIDATED → approvals.invalidated_at được đặt, approval không consume."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='R3 stale'), fp='0' * 64)
    approval = approve(action)
    out = run(store, w, action, approval)
    assert out.kind == 'INVALIDATED' and out.action_status == ActionStatus.INVALIDATED
    stored = store.get_approval(approval.approval_id)
    assert stored.invalidated_at is not None and stored.consumed_at is None
    assert_nothing_written(store, w, action, approval)


def test_r3_invalidate_if_unclaimed_never_touches_claimed_revision(store):
    action = make_action(CreateWorkItemPayload(title='R3 claimed'))
    approval = approve(action)
    store.save_action(action)
    store.save_approval(approval)
    store.claim_execution(action_id=action.action_id, revision=1, approval_id=approval.approval_id,
                          ctx=TraceContext(trace_id='t', run_id='r'))
    assert store.invalidate_if_unclaimed(action.action_id, 1, ActionStatus.INVALIDATED) is None
    assert store.get_action(action.action_id, 1).status == ActionStatus.EXECUTING
    with pytest.raises(ValueError):
        store.invalidate_if_unclaimed(action.action_id, 1, ActionStatus.SUCCESS)


@pytest.mark.parametrize('mode, first_status', [('success', ActionStatus.SUCCESS),
                                                ('partial', ActionStatus.PARTIAL_SUCCESS)])
def test_r4_other_revision_of_executed_action_is_blocked(store, mode, first_status):
    """R4 (SPEC §8 action_id là khóa nghiệp vụ): rev1 đã ghi → rev2 cùng action_id KHÔNG được ghi lần nữa."""
    w = MockPlaneWriteAdapter(mode)
    kw = {'cycle_id': CYCLE} if mode == 'partial' else {}
    rev1 = make_action(CreateWorkItemPayload(title='R4 rev1', **kw), action_id=f'act-r4-{mode}')
    rev2 = make_action(CreateWorkItemPayload(title='R4 rev2', **kw), action_id=rev1.action_id, revision=2)
    assert run(store, w, rev1, approve(rev1)).action_status == first_status
    approval2 = approve(rev2)
    out = run(store, w, rev2, approval2)
    assert out.kind == 'DUPLICATE' and out.errors[0].code == ErrorCode.APPROVAL_INVALID
    assert len(create_requests(w)) == 1
    assert store.get_claim(rev1.action_id, 2) is None
    assert store.get_approval(approval2.approval_id).consumed_at is None


def test_r4_new_revision_allowed_after_retry_allowed(store):
    """R4: RETRY_ALLOWED (đối soát chứng minh chưa ghi — UPDATE: fingerprint không đổi) → revision mới + approval
    mới được thực thi. (CREATE không còn đạt RETRY_ALLOWED theo title — PR-1.)"""
    w = MockPlaneWriteAdapter('unknown', unknown_applied=False)
    fp = item_fp(w)
    rev1 = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='R4 retry'), action_id='act-r4-retry', fp=fp)
    assert run(store, w, rev1, approve(rev1)).action_status == ActionStatus.RETRY_ALLOWED
    w2 = MockPlaneWriteAdapter('success', snapshot=w.snapshot)
    rev2 = make_action(UpdateWorkItemPayload(work_item_id=ITEM, title='R4 retry'), action_id=rev1.action_id,
                       revision=2, fp=fp)
    out = run(store, w2, rev2, approve(rev2))
    assert out.kind == 'EXECUTED' and out.action_status == ActionStatus.SUCCESS
    assert w2.snapshot['issue_details'][ITEM]['name'] == 'R4 retry'


def test_r4_concurrent_revisions_of_same_action_write_once(tmp_path):
    """R4: rev1 và rev2 cùng action_id cùng APPROVED, claim đồng thời trên file SQLite → đúng MỘT claim."""
    db = tmp_path / 'revs.db'
    revs = [make_action(CreateWorkItemPayload(title=f'R4 conc {r}'), action_id='act-r4-conc', revision=r)
            for r in (1, 2)]
    apvs = [approve(a) for a in revs]
    with ExecutorStore(db) as setup:
        for a, p in zip(revs, apvs):
            setup.save_action(a)
            setup.save_approval(p)
    barrier = threading.Barrier(2)
    results: list[str] = []
    lock = threading.Lock()

    def worker(i):
        with ExecutorStore(db, busy_timeout_s=30) as s:
            barrier.wait(timeout=60)
            try:
                s.claim_execution(action_id='act-r4-conc', revision=i + 1, approval_id=apvs[i].approval_id,
                                  ctx=TraceContext(trace_id=f't{i}', run_id=f'r{i}'))
                r = 'claimed'
            except DuplicateExecutionError:
                r = 'duplicate'
            with lock:
                results.append(r)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert sorted(results) == ['claimed', 'duplicate']


def test_r5_readback_of_a_different_object_is_not_confirmed(store):
    """R5: read-back phải xác minh ĐÚNG object vừa tạo; object khác id (dù nội dung giống) → không SUCCESS."""
    w = MockPlaneWriteAdapter('success')
    action = make_action(CreateWorkItemPayload(title='R5 wrong object'))

    def other_object(**kw):
        res = w.read_adapter().get_work_item(**kw)
        return res.model_copy(update={'data': res.data.model_copy(update={'work_item_id': ITEM})})

    out = run(store, w, action, approve(action), read_adapter=_ProxyReader(w, other_object))
    assert out.execution.status == ExecutionAttemptStatus.UNKNOWN_RESULT
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    assert len(create_requests(w)) == 1


# ---------------------------------------------------------------- R6: lỗi trace khi đối soát không làm kẹt RECONCILING

def _fail_trace(monkeypatch, phase: str):
    """Trace store ném OSError cho đúng sự kiện `phase` ('reconciling' | 'reconciled')."""
    orig = ExecutorStore._insert_trace

    def bad(db, event):
        if f':{phase}' in event.event_id:
            raise OSError('trace store unavailable')
        return orig(db, event)

    monkeypatch.setattr(ExecutorStore, '_insert_trace', staticmethod(bad))


def _unknown_attempt(store, w, prior: ActionStatus):
    """CREATE đã ghi thật, read-back + đối soát đầu lỗi đọc → attempt UNKNOWN_RESULT, action NEEDS_MANUAL_CHECK;
    prior=UNKNOWN_RESULT mô phỏng process chết giữa finish_execution và đối soát."""
    action = make_action(CreateWorkItemPayload(title=f'R6 {prior.value}'))

    def boom(**kw):
        raise ConnectionError('read down')

    out = run(store, w, action, approve(action), read_adapter=_ProxyReader(w, boom))
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    if prior != ActionStatus.NEEDS_MANUAL_CHECK:
        store.set_action_status(action.action_id, 1, prior)
    return action, out.execution.attempt_id


@pytest.mark.parametrize('prior', [ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.UNKNOWN_RESULT])
@pytest.mark.parametrize('phase', ['reconciling', 'reconciled'])
def test_r6_trace_failure_during_reconcile_never_leaves_reconciling(store, monkeypatch, phase, prior):
    w = MockPlaneWriteAdapter('success')
    action, attempt_id = _unknown_attempt(store, w, prior)
    before_exec = store.get_execution(attempt_id)
    traces_before = len(store.list_trace_events(action.action_id))
    audits_before = audit_types(store, action.action_id)
    requests_before = list(w.requests)

    _fail_trace(monkeypatch, phase)
    with pytest.raises(OSError):
        reconcile_attempt(store, attempt_id, read_adapter=w.read_adapter)
    monkeypatch.undo()

    # không kẹt RECONCILING, không SUCCESS giả; attempt/audit/trace nhất quán (transaction lỗi đã rollback)
    assert store.get_action(action.action_id, 1).status == prior
    assert store.get_execution(attempt_id) == before_exec
    assert audit_types(store, action.action_id) == audits_before
    new_phases = trace_phases(store, action.action_id)[traces_before:]
    # 'reconciling' lỗi → transaction begin rollback, không trace; 'reconciled' lỗi → chỉ còn trace RECONCILING
    # (append-only, ghi nhận lần bắt đầu), KHÔNG có RECONCILED/audit cho kết quả chưa ghi được
    assert new_phases == ([] if phase == 'reconciling' else ['RECONCILING'])
    assert w.requests == requests_before  # không có Plane WRITE mới

    # vẫn đối soát lại được, và đối soát hợp lệ vẫn hoạt động
    ex = reconcile_attempt(store, attempt_id, read_adapter=w.read_adapter)
    [created] = items_titled(w, f'R6 {prior.value}')
    assert ex.readback.reconciliation_status == 'SUCCESS' and ex.readback.confirmed is True
    assert ex.plane_work_item_id == created['id'] and ex.status == ExecutionAttemptStatus.UNKNOWN_RESULT
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert audit_types(store, action.action_id)[-1] == 'RECONCILED'
    assert trace_phases(store, action.action_id)[-2:] == ['RECONCILING', 'RECONCILED']
    assert len(create_requests(w)) == 1


def test_r6_trace_failure_in_auto_reconcile_keeps_honest_unknown_result(store, monkeypatch):
    """execute_approved_action: ghi xong (UNKNOWN) rồi đối soát tự động gặp lỗi trace → outcome EXECUTED với
    UNKNOWN_RESULT thật (không ném mất kết quả, không SUCCESS giả); đối soát lại sau đó thành công."""
    w = MockPlaneWriteAdapter('unknown', unknown_applied=True)
    action = make_action(CreateWorkItemPayload(title='R6 auto'))
    _fail_trace(monkeypatch, 'reconciling')
    out = run(store, w, action, approve(action))
    monkeypatch.undo()
    assert out.kind == 'EXECUTED'
    assert out.execution.status == ExecutionAttemptStatus.UNKNOWN_RESULT and out.reconciliation_status is None
    assert out.action_status == ActionStatus.UNKNOWN_RESULT
    assert len(create_requests(w)) == 1

    ex = reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)
    assert ex.readback.reconciliation_status == 'SUCCESS'
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert len(create_requests(w)) == 1


def test_r6_restore_status_is_conditional(store):
    action = make_action(CreateWorkItemPayload(title='R6 restore'))
    store.save_action(action)
    rnd = ReconcileRound(action.action_id, 1, 1, 'rr-forged', 'att-x')
    assert store._restore_status_if(action.action_id, 1, expected=ActionStatus.RECONCILING,
                                   restore_to=ActionStatus.UNKNOWN_RESULT, round=rnd) is False
    assert store.get_action(action.action_id, 1).status == ActionStatus.APPROVED


# ---------------------------------------------------------------- R7: hai worker đối soát cùng attempt (CAS)

def _two_stores(tmp_path):
    db = tmp_path / 'recon-race.db'
    return ExecutorStore(db, busy_timeout_s=30), ExecutorStore(db, busy_timeout_s=30)


def _snapshot(store, action, attempt_id):
    return (store.get_action(action.action_id, 1).status, store.get_execution(attempt_id),
            [(a.event_type, a.result) for a in store.list_audit_events(action.action_id)],
            [e.event_id for e in store.list_trace_events(action.action_id)
             if e.payload.get('phase') == 'RECONCILED'])


def _mismatch(w):
    def read(**kw):
        res = w.read_adapter().get_work_item(**kw)
        return res.model_copy(update={'data': res.data.model_copy(update={'work_item_id': ITEM})})
    return read


@pytest.mark.parametrize('loser_read', ['connection-error', 'success', 'mismatch'])
def test_r7_stale_reconciliation_never_overwrites_committed_success(tmp_path, loser_read):
    """A bắt đầu và đang ĐỌC Plane; B (connection khác) đối soát xong, commit SUCCESS; A đọc xong (lỗi / thành công /
    sai object) → A không ghi đè gì và trả đúng trạng thái đã lưu."""
    sa, sb = _two_stores(tmp_path)
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(sa, w, ActionStatus.NEEDS_MANUAL_CHECK)
    writes_before = list(w.requests)
    winner: dict = {}

    def a_read(**kw):
        winner['exec'] = reconcile_attempt(sb, att, read_adapter=w.read_adapter)  # B chạy trọn trong lúc A đọc
        winner['state'] = _snapshot(sb, action, att)
        if loser_read == 'connection-error':
            raise ConnectionError('A read lost')
        if loser_read == 'mismatch':
            return _mismatch(w)(**kw)
        return w.read_adapter().get_work_item(**kw)

    got = reconcile_attempt(sa, att, read_adapter=_ProxyReader(w, a_read))

    assert winner['exec'].readback.reconciliation_status == 'SUCCESS'
    after = _snapshot(sa, action, att)
    assert after == winner['state']                       # attempt, action, audit, trace của bên thắng nguyên vẹn
    assert after[0] == ActionStatus.SUCCESS
    assert got == sa.get_execution(att) == winner['exec']  # bên thua trả đúng persisted state
    assert got.readback.reconciliation_status == 'SUCCESS'
    assert w.requests == writes_before and len(create_requests(w)) == 1
    sa.close(), sb.close()


def test_r7_loser_with_success_evidence_reports_persisted_manual_check_and_can_retry(tmp_path):
    """Đảo vai: B đọc sai object → commit NEEDS_MANUAL_CHECK trước; A (đọc đúng) thua race → KHÔNG tự báo SUCCESS,
    trả NEEDS_MANUAL_CHECK đã lưu. Retry READ-only sau đó vẫn đạt SUCCESS."""
    sa, sb = _two_stores(tmp_path)
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(sa, w, ActionStatus.UNKNOWN_RESULT)

    def a_read(**kw):
        reconcile_attempt(sb, att, read_adapter=_ProxyReader(w, _mismatch(w)))
        return w.read_adapter().get_work_item(**kw)

    got = reconcile_attempt(sa, att, read_adapter=_ProxyReader(w, a_read))
    assert got.readback.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert sa.get_action(action.action_id, 1).status == ActionStatus.NEEDS_MANUAL_CHECK
    assert [e.result for e in sa.list_audit_events(action.action_id)
            if e.event_type == 'RECONCILED'][-1] == 'NEEDS_MANUAL_CHECK'

    retry = reconcile_attempt(sa, att, read_adapter=w.read_adapter)
    assert retry.readback.reconciliation_status == 'SUCCESS'
    assert sa.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert len(create_requests(w)) == 1
    sa.close(), sb.close()


@pytest.mark.parametrize('who_fails', ['late-worker', 'loser'])
def test_r7_trace_exception_in_one_worker_keeps_consistent_state(tmp_path, monkeypatch, who_fails):
    """Một worker gặp OSError khi ghi trace RECONCILED:
    - late-worker: B vào sau (A đã đặt RECONCILING), ghi trace lỗi → B rollback và KHÔNG hoàn trạng thái của A;
      A sau đó ghi SUCCESS bình thường.
    - loser: B commit SUCCESS, rồi trace của A bị cài lỗi → A thua CAS trước khi ghi trace: không lỗi, không ghi đè."""
    sa, sb = _two_stores(tmp_path)
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(sa, w, ActionStatus.NEEDS_MANUAL_CHECK)
    orig = ExecutorStore._insert_trace
    armed = {'on': False}

    def flaky(db, event):
        if armed['on'] and ':reconciled:' in event.event_id:
            armed['on'] = False
            raise OSError('trace store unavailable')
        return orig(db, event)

    monkeypatch.setattr(ExecutorStore, '_insert_trace', staticmethod(flaky))
    b_error: list = []

    def a_read(**kw):
        if who_fails == 'late-worker':
            armed['on'] = True
            with pytest.raises(OSError):
                reconcile_attempt(sb, att, read_adapter=w.read_adapter)
            b_error.append('raised')
            assert sb.get_action(action.action_id, 1).status == ActionStatus.RECONCILING  # A vẫn đang đối soát
        else:
            reconcile_attempt(sb, att, read_adapter=w.read_adapter)
            armed['on'] = True
        return w.read_adapter().get_work_item(**kw)

    got = reconcile_attempt(sa, att, read_adapter=_ProxyReader(w, a_read))
    monkeypatch.undo()
    assert got.readback.reconciliation_status == 'SUCCESS'
    assert sa.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert got == sa.get_execution(att)
    succ = [e for e in sa.list_audit_events(action.action_id) if e.event_type == 'RECONCILED' and e.result == 'SUCCESS']
    assert len(succ) == 1
    assert b_error == (['raised'] if who_fails == 'late-worker' else [])
    assert len(create_requests(w)) == 1
    sa.close(), sb.close()


def test_r7_threads_two_connections_controlled_interleaving(tmp_path):
    """Hai thread thật, hai connection SQLite; thứ tự ép bằng Event (không sleep): A vào bước đọc → B đối soát xong
    SUCCESS → A đọc lỗi. Kết quả cuối vẫn SUCCESS, A trả persisted state."""
    sa, sb = _two_stores(tmp_path)
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(sa, w, ActionStatus.NEEDS_MANUAL_CHECK)
    a_reading, b_done = threading.Event(), threading.Event()
    result: dict = {}

    def a_read(**kw):
        a_reading.set()
        assert b_done.wait(60)
        raise ConnectionError('A read lost')

    def worker_a():
        try:
            result['a'] = reconcile_attempt(sa, att, read_adapter=_ProxyReader(w, a_read))
        except BaseException as exc:  # noqa: BLE001
            result['a_err'] = exc

    t = threading.Thread(target=worker_a)
    t.start()
    assert a_reading.wait(60)
    result['b'] = reconcile_attempt(sb, att, read_adapter=w.read_adapter)
    b_done.set()
    t.join(60)
    assert 'a_err' not in result
    assert result['b'].readback.reconciliation_status == 'SUCCESS'
    assert result['a'] == sa.get_execution(att) == result['b']
    assert sa.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert len(create_requests(w)) == 1
    sa.close(), sb.close()


def test_r7_record_reconciliation_cas_is_enforced_in_store(store):
    """Gọi thẳng store: action không ở expect_action_status → không ghi gì, trả Execution đã lưu."""
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(store, w, ActionStatus.NEEDS_MANUAL_CHECK)
    ctx = TraceContext(trace_id='t', run_id='r')
    _, _, rnd = store._begin_reconciliation(att, ctx=ctx)
    store.set_action_status(action.action_id, 1, ActionStatus.NEEDS_MANUAL_CHECK)  # bên khác đã kết luận
    before = _snapshot(store, action, att)
    rb = ReadbackResult(confirmed=None, checked_at=NOW, reconciliation_status='RETRY_ALLOWED')
    got = store._record_reconciliation(att, readback=rb, ctx=ctx, expect_action_status=ActionStatus.RECONCILING,
                                      round=rnd)
    assert got == store.get_execution(att)
    assert _snapshot(store, action, att) == before
    with pytest.raises(ValueError):  # RECONCILING bắt buộc có token
        store.record_reconciliation(att, readback=rb, ctx=ctx, expect_action_status=ActionStatus.RECONCILING)


# ---------------------------------------------------------------- R8: ABA giữa các vòng đối soát (fencing token)

def _reconciled_audits(store, action):
    return [e.result for e in store.list_audit_events(action.action_id) if e.event_type == 'RECONCILED']


def _aba(tmp_path, monkeypatch, a_result: str, c_result: str, *, a_trace_fails: bool = False):
    """Ba connection SQLite, thứ tự ép bằng Event (không sleep):
    A (vòng cũ) bắt đầu, đọc xong → [B cùng vòng kết thúc vòng bằng NEEDS_MANUAL_CHECK] → [C mở vòng MỚI, đang đọc]
    → A cố ghi kết quả vòng cũ → C ghi kết quả của mình."""
    db = tmp_path / 'aba.db'
    sa, sb, sc = (ExecutorStore(db, busy_timeout_s=30) for _ in range(3))
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(sa, w, ActionStatus.NEEDS_MANUAL_CHECK)
    audits_before = _reconciled_audits(sa, action)
    c_reading, a_done = threading.Event(), threading.Event()
    out: dict = {}
    orig = ExecutorStore._insert_trace
    armed = {'on': False}

    def flaky(db_, event):  # chỉ connection của A (worker vòng cũ) gặp lỗi trace
        if armed['on'] and db_ is sa._conn and ':reconciled:' in event.event_id:
            armed['on'] = False
            raise OSError('trace store unavailable')
        return orig(db_, event)

    monkeypatch.setattr(ExecutorStore, '_insert_trace', staticmethod(flaky))

    def read_as(kind, **kw):
        if kind == 'success':
            return w.read_adapter().get_work_item(**kw)
        raise ConnectionError('read lost')

    def c_read(**kw):
        c_reading.set()
        assert a_done.wait(60)
        return read_as(c_result, **kw)

    def worker_c():
        try:
            out['c'] = reconcile_attempt(sc, att, read_adapter=_ProxyReader(w, c_read))
        except BaseException as exc:  # noqa: BLE001
            out['c_err'] = exc

    tc = threading.Thread(target=worker_c)

    def a_read(**kw):
        res = read_as('success', **kw) if a_result == 'success' else None   # A đã tính xong read-back
        out['b'] = reconcile_attempt(sb, att, read_adapter=_ProxyReader(w, lambda **k: read_as('error', **k)))
        tc.start()
        assert c_reading.wait(60)                                           # C đã mở vòng mới và đang đọc
        armed['on'] = a_trace_fails
        if res is None:
            raise ConnectionError('A read lost')
        return res

    try:
        out['a'] = reconcile_attempt(sa, att, read_adapter=_ProxyReader(w, a_read))
    except BaseException as exc:  # noqa: BLE001
        out['a_err'] = exc
    a_done.set()
    tc.join(60)
    monkeypatch.undo()
    return sa, sb, sc, w, action, att, audits_before, out


@pytest.mark.parametrize('a_result, c_result, a_trace_fails', [
    ('success', 'error', False),     # probe A: A cũ SUCCESS, vòng mới NEEDS_MANUAL_CHECK
    ('error', 'success', False),     # probe B: A cũ NEEDS_MANUAL_CHECK, vòng mới SUCCESS
    ('success', 'success', True),    # probe C: A cũ lỗi trace rồi cố hoàn trạng thái của vòng mới
    ('error', 'error', True),
], ids=['old-success-new-manual', 'old-manual-new-success', 'old-trace-fail-new-success', 'old-trace-fail-new-manual'])
def test_r8_old_round_worker_is_fenced_from_new_round(tmp_path, monkeypatch, a_result, c_result, a_trace_fails):
    sa, sb, sc, w, action, att, audits_before, out = _aba(tmp_path, monkeypatch, a_result, c_result,
                                                          a_trace_fails=a_trace_fails)
    expect_c = 'SUCCESS' if c_result == 'success' else 'NEEDS_MANUAL_CHECK'
    assert 'c_err' not in out
    assert out['b'].readback.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    # vòng mới (C) commit được kết quả CỦA MÌNH, caller C nhận đúng persisted state
    assert out['c'].readback.reconciliation_status == expect_c
    assert out['c'] == sa.get_execution(att)
    assert sa.get_action(action.action_id, 1).status == ActionStatus(expect_c)
    # A (vòng cũ) không ghi gì: chỉ có RECONCILED của B và C
    assert _reconciled_audits(sa, action) == audits_before + ['NEEDS_MANUAL_CHECK', expect_c]
    reconciled_traces = [e for e in sa.list_trace_events(action.action_id) if e.payload.get('phase') == 'RECONCILED']
    assert len(reconciled_traces) == len(audits_before) + 2
    # A không tự báo kết quả cũ là kết quả đã commit
    if 'a' in out:
        assert out['a'].readback.reconciliation_status == 'NEEDS_MANUAL_CHECK'  # persisted lúc A trả về (của B)
    else:
        assert isinstance(out['a_err'], OSError)
    assert len(create_requests(w)) == 1
    for s in (sa, sb, sc):
        s.close()


def _rounds(store, action):
    with store._lock:
        rows = store._conn.execute('SELECT generation, round_id FROM reconciliation_rounds WHERE action_id=?'
                                   ' ORDER BY generation', (action.action_id,)).fetchall()
    return [(r['generation'], r['round_id']) for r in rows]


def test_r8_same_round_workers_share_token_and_compete_by_cas(tmp_path):
    """Worker vào khi action đã RECONCILING THAM GIA vòng hiện tại (cùng token); bên commit trước thắng bằng CAS."""
    sa, sb = _two_stores(tmp_path)
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(sa, w, ActionStatus.NEEDS_MANUAL_CHECK)
    ctx = TraceContext(trace_id='t', run_id='r')
    _, _, ra = sa._begin_reconciliation(att, ctx=ctx)
    _, before_b, rb_ = sb._begin_reconciliation(att, ctx=ctx)
    assert ra == rb_ and before_b.status == ActionStatus.RECONCILING
    ok = ReadbackResult(confirmed=True, checked_at=NOW, reconciliation_status='SUCCESS')
    manual = ReadbackResult(confirmed=None, checked_at=NOW, reconciliation_status='NEEDS_MANUAL_CHECK')
    won = sb._record_reconciliation(att, readback=ok, ctx=ctx, expect_action_status=ActionStatus.RECONCILING, round=rb_)
    lost = sa._record_reconciliation(att, readback=manual, ctx=ctx, expect_action_status=ActionStatus.RECONCILING,
                                    round=ra)
    assert won.readback.reconciliation_status == 'SUCCESS' and lost == won == sa.get_execution(att)
    assert sa.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    sa.close(), sb.close()


def test_r8_token_never_reused_across_rounds_and_forged_token_is_fenced(store):
    """NEEDS_MANUAL_CHECK → RECONCILING nhiều lần: mỗi lần một generation mới, round_id khác; token cũ/giả bị fence."""
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(store, w, ActionStatus.NEEDS_MANUAL_CHECK)
    ctx = TraceContext(trace_id='t', run_id='r')
    manual = ReadbackResult(confirmed=None, checked_at=NOW, reconciliation_status='NEEDS_MANUAL_CHECK')
    tokens = []
    for _ in range(3):
        _, _, rnd = store._begin_reconciliation(att, ctx=ctx)
        tokens.append(rnd)
        store._record_reconciliation(att, readback=manual, ctx=ctx, expect_action_status=ActionStatus.RECONCILING,
                                    round=rnd)
    gens = [t.generation for t in tokens]
    assert gens == sorted(set(gens)) and len({t.round_id for t in tokens}) == 3
    assert [g for g, _ in _rounds(store, action)][-3:] == gens

    _, _, current = store._begin_reconciliation(att, ctx=ctx)
    before = _snapshot(store, action, att)
    ok = ReadbackResult(confirmed=True, checked_at=NOW, reconciliation_status='SUCCESS')
    forged = [tokens[-1],                                                            # token vòng cũ
              ReconcileRound(current.action_id, 1, current.generation, 'rr-forged', att),  # đúng generation, sai id
              ReconcileRound(current.action_id, 1, current.generation + 1, 'rr-future', att)]
    for bad in forged:
        got = store._record_reconciliation(att, readback=ok, ctx=ctx, expect_action_status=ActionStatus.RECONCILING,
                                          round=bad)
        assert got == store.get_execution(att)
        assert store._restore_status_if(action.action_id, 1, expected=ActionStatus.RECONCILING,
                                       restore_to=ActionStatus.NEEDS_MANUAL_CHECK, round=bad) is False
        assert _snapshot(store, action, att) == before
    assert store.get_action(action.action_id, 1).status == ActionStatus.RECONCILING
    with pytest.raises(Exception, match='append-only'):  # bảng round append-only (trigger)
        with store.transaction() as db:
            db.execute('DELETE FROM reconciliation_rounds')


def test_r8_begin_rollback_issues_no_token(store, monkeypatch):
    """Trace RECONCILING lỗi → transaction mở vòng rollback: không có round mới, trạng thái không đổi."""
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(store, w, ActionStatus.NEEDS_MANUAL_CHECK)
    rounds_before = _rounds(store, action)
    _fail_trace(monkeypatch, 'reconciling')
    with pytest.raises(OSError):
        reconcile_attempt(store, att, read_adapter=w.read_adapter)
    monkeypatch.undo()
    assert _rounds(store, action) == rounds_before
    assert store.get_action(action.action_id, 1).status == ActionStatus.NEEDS_MANUAL_CHECK


def test_r8_retry_after_crash_joins_current_round_and_commits(store):
    """Worker mở vòng rồi chết (không record) → action RECONCILING. reconcile_attempt sau đó tham gia ĐÚNG vòng hiện
    tại và commit được; không mở vòng mới, không ghi Plane."""
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(store, w, ActionStatus.NEEDS_MANUAL_CHECK)
    _, _, crashed = store._begin_reconciliation(att, ctx=TraceContext(trace_id='t', run_id='crashed'))
    assert store.get_action(action.action_id, 1).status == ActionStatus.RECONCILING

    ex = reconcile_attempt(store, att, read_adapter=w.read_adapter)
    assert ex.readback.reconciliation_status == 'SUCCESS'
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert _rounds(store, action)[-1] == (crashed.generation, crashed.round_id)
    assert len(create_requests(w)) == 1


def test_r8_migrates_v1_database_without_losing_data(tmp_path):
    """DB v1 (chưa có reconciliation_rounds), action đang RECONCILING dở → mở lại bằng code mới: bảng được tạo,
    schema_version = 2, dữ liệu cũ nguyên vẹn, đối soát chạy được với vòng generation 1."""
    from executor.store import DB_SCHEMA_VERSION
    db = tmp_path / 'legacy.db'
    w = MockPlaneWriteAdapter('success')
    with ExecutorStore(db) as s:
        action, att = _unknown_attempt(s, w, ActionStatus.NEEDS_MANUAL_CHECK)
        s.set_action_status(action.action_id, 1, ActionStatus.RECONCILING)  # crash giữa vòng dưới code v1
        with s._lock:  # hạ về đúng hình dạng v1
            s._conn.executescript("DROP TABLE reconciliation_rounds;"
                                  " UPDATE schema_meta SET value='1' WHERE key='db_schema_version';")
        legacy = (s.get_execution(att), [a.audit_id for a in s.list_audit_events(action.action_id)],
                  [e.event_id for e in s.list_trace_events(action.action_id)])

    with ExecutorStore(db) as s:
        with s._lock:
            tables = {r[0] for r in s._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            version = s._conn.execute("SELECT value FROM schema_meta WHERE key='db_schema_version'").fetchone()[0]
        assert 'reconciliation_rounds' in tables and version == str(DB_SCHEMA_VERSION) == '2'
        assert (s.get_execution(att), [a.audit_id for a in s.list_audit_events(action.action_id)]) == legacy[:2]
        assert [e.event_id for e in s.list_trace_events(action.action_id)] == legacy[2]
        assert s.get_action(action.action_id, 1).status == ActionStatus.RECONCILING

        ex = reconcile_attempt(s, att, read_adapter=w.read_adapter)
        assert ex.readback.reconciliation_status == 'SUCCESS'
        assert [g for g, _ in _rounds(s, action)] == [1]
    with ExecutorStore(db) as s:  # mở lại lần nữa: idempotent, không hạ version
        with s._lock:
            assert s._conn.execute("SELECT value FROM schema_meta WHERE key='db_schema_version'").fetchone()[0] == '2'
    assert len(create_requests(w)) == 1


# ---------------------------------------------------------------- R9: gắn read-back với vòng (ranh giới bảo đảm)
# Phạm vi bảo đảm:
#   SERVICE (ranh giới được hỗ trợ — reconcile_attempt): GUARANTEED — token cấp trước lần đọc duy nhất, read-back chỉ từ
#     lần đọc đó, commit đúng token đó; không nhận token/read-back từ caller.
#   STORE công khai: không có API mở vòng / commit kết quả vòng; record_reconciliation từ chối expect RECONCILING.
#   STORE nội bộ (_begin/_record/_restore): NOT GUARANTEED về nguồn gốc read-back — chỉ fence token; caller là code
#     backend tin cậy của executor (test bên dưới ghi nhận rõ giới hạn này).

def test_r9_public_store_api_cannot_commit_round_results(store):
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(store, w, ActionStatus.NEEDS_MANUAL_CHECK)
    before = _snapshot(store, action, att)
    for name in ('begin_reconciliation', 'restore_status_if'):
        assert not hasattr(store, name)
    ok = ReadbackResult(confirmed=True, checked_at=NOW, reconciliation_status='SUCCESS')
    with pytest.raises(ValueError, match='reconcile_attempt'):
        store.record_reconciliation(att, readback=ok, ctx=TraceContext(trace_id='t', run_id='r'),
                                    expect_action_status=ActionStatus.RECONCILING)
    assert _snapshot(store, action, att) == before
    import executor
    assert 'ReconcileRound' not in executor.store.__all__ and not hasattr(executor, 'ReconcileRound')


def test_r9_supported_worker_path_takes_no_token_or_readback_from_caller():
    import inspect
    params = set(inspect.signature(reconcile_attempt).parameters)
    assert not params & {'round', 'rnd', 'token', 'readback', 'rb', 'generation'}


def test_r9_codex_probe_through_service_old_success_is_never_committed_with_new_token(tmp_path):
    """Kịch bản Codex qua ranh giới được hỗ trợ: A đọc SUCCESS ở gen N rồi bị bỏ lại; B kết thúc vòng bằng
    NEEDS_MANUAL_CHECK; C mở gen N+1. Cách DUY NHẤT để A có token mới là gọi lại reconcile_attempt — lời gọi đó ĐỌC LẠI
    Plane dưới token mới (giờ lỗi) → commit NEEDS_MANUAL_CHECK, KHÔNG phải SUCCESS cũ; không có audit SUCCESS giả."""
    sa, sb, sc = (ExecutorStore(tmp_path / 'r9.db', busy_timeout_s=30) for _ in range(3))
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(sa, w, ActionStatus.NEEDS_MANUAL_CHECK)
    audits_before = _reconciled_audits(sa, action)
    gens_at_read: list[int] = []

    def down(**kw):
        raise ConnectionError('Plane down')

    def a_first(**kw):
        stale = w.read_adapter().get_work_item(**kw)           # A có read-back SUCCESS của vòng cũ
        reconcile_attempt(sb, att, read_adapter=_ProxyReader(w, down))      # B: vòng cũ kết thúc NEEDS_MANUAL
        sc._begin_reconciliation(att, ctx=TraceContext(trace_id='c', run_id='c'))  # C mở vòng mới (rồi chết)
        return stale

    first = reconcile_attempt(sa, att, read_adapter=_ProxyReader(w, a_first))
    assert first.readback.reconciliation_status == 'NEEDS_MANUAL_CHECK'     # A bị fence, trả persisted của B
    assert sa.get_action(action.action_id, 1).status == ActionStatus.RECONCILING  # vòng của C đang mở

    def a_again(**kw):
        gens_at_read.append(_rounds(sa, action)[-1][0])
        return down(**kw)

    again = reconcile_attempt(sa, att, read_adapter=_ProxyReader(w, a_again))   # A tham gia vòng C, đọc LẠI
    assert again.readback.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert sa.get_action(action.action_id, 1).status == ActionStatus.NEEDS_MANUAL_CHECK
    assert _reconciled_audits(sa, action) == audits_before + ['NEEDS_MANUAL_CHECK', 'NEEDS_MANUAL_CHECK']
    last = [e for e in sa.list_trace_events(action.action_id) if e.payload.get('phase') == 'RECONCILED'][-1]
    assert gens_at_read == [last.payload['round_generation']]               # commit đúng vòng của lần đọc
    assert len(create_requests(w)) == 1
    for s in (sa, sb, sc):
        s.close()


def test_r9_every_service_commit_is_bound_to_a_read_made_under_that_round(store):
    """Qua nhiều vòng: mỗi RECONCILED do reconcile_attempt ghi mang round_generation == vòng hiện hành TẠI lúc đọc."""
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(store, w, ActionStatus.NEEDS_MANUAL_CHECK)
    seen: list[int] = []

    def reader(kind):
        def read(**kw):
            assert store.get_action(action.action_id, 1).status == ActionStatus.RECONCILING
            seen.append(_rounds(store, action)[-1][0])
            if kind == 'down':
                raise ConnectionError('down')
            return w.read_adapter().get_work_item(**kw)
        return read

    n_before = len([e for e in store.list_trace_events(action.action_id) if e.payload.get('phase') == 'RECONCILED'])
    for kind in ('down', 'down', 'ok'):
        reconcile_attempt(store, att, read_adapter=_ProxyReader(w, reader(kind)))
    committed = [e.payload['round_generation'] for e in store.list_trace_events(action.action_id)
                 if e.payload.get('phase') == 'RECONCILED'][n_before:]
    assert committed == seen and len(set(seen)) == 3
    assert store.get_action(action.action_id, 1).status == ActionStatus.SUCCESS
    assert len(create_requests(w)) == 1


def test_r9_trusted_backend_assumption_internal_primitive_cannot_prove_provenance(store):
    """GIỚI HẠN ĐÃ BIẾT (không phải bảo đảm): primitive NỘI BỘ chỉ fence token — nếu code backend tự ghép read-back cũ với
    token mới hợp lệ (đúng probe Codex ở tầng store), store không thể phân biệt. Ranh giới được hỗ trợ là
    reconcile_attempt (các test R9 ở trên). Test này khóa giả định để thay đổi sau này phải xem lại có chủ đích."""
    w = MockPlaneWriteAdapter('success')
    action, att = _unknown_attempt(store, w, ActionStatus.NEEDS_MANUAL_CHECK)
    ctx = TraceContext(trace_id='t', run_id='r')
    _, _, old = store._begin_reconciliation(att, ctx=ctx)
    stale = ReadbackResult(confirmed=True, checked_at=NOW, reconciliation_status='SUCCESS')   # đọc ở vòng `old`
    store._record_reconciliation(att, readback=ReadbackResult(confirmed=None, checked_at=NOW,
                                 reconciliation_status='NEEDS_MANUAL_CHECK'), ctx=ctx,
                                 expect_action_status=ActionStatus.RECONCILING, round=old)
    _, _, new = store._begin_reconciliation(att, ctx=ctx)
    assert new.generation == old.generation + 1
    got = store._record_reconciliation(att, readback=stale, ctx=ctx, expect_action_status=ActionStatus.RECONCILING,
                                       round=new)
    assert got.readback.reconciliation_status == 'SUCCESS'  # được chấp nhận: trách nhiệm của caller nội bộ tin cậy


# ============================================================================ PR review findings

# ---------------------------------------------------------------- PR-1 (P1): CREATE timeout + đổi title → không retry

class RenameAfterCreateAdapter(MockPlaneWriteAdapter):
    """CREATE đã áp dụng trên Plane nhưng client timeout; rồi có người đổi title trước khi đối soát."""

    def execute(self, **kw):
        result = super().execute(**kw)
        for d in self.snapshot['issue_details'].values():
            if d.get('external_id') == kw.get('external_ref'):
                d['name'] = d['name'] + ' (renamed)'
        for rows in self.snapshot['project_issues'].values():
            for r in _rows(rows):
                if r['id'] in {i for i, d in self.snapshot['issue_details'].items()
                               if d.get('external_id') == kw.get('external_ref')}:
                    r['name'] = r['name'] + ' (renamed)'
        return result


def _items_with_ref(w, ref):
    return [d for d in w.snapshot['issue_details'].values() if d.get('external_id') == ref]


def test_pr1_create_timeout_created_then_renamed_never_retry_allowed(store):
    w = RenameAfterCreateAdapter('unknown', unknown_applied=True)
    rev1 = make_action(CreateWorkItemPayload(title='PR1 create'), action_id='act-pr1')
    out = run(store, w, rev1, approve(rev1))
    assert len(_items_with_ref(w, 'act-pr1:1')) == 1          # Plane ĐÃ tạo item
    assert out.execution.status == ExecutionAttemptStatus.UNKNOWN_RESULT
    assert out.reconciliation_status == 'NEEDS_MANUAL_CHECK'  # không thấy title ≠ chưa tạo
    assert out.action_status == ActionStatus.NEEDS_MANUAL_CHECK
    # retry bằng revision mới bị chặn (rev1 không RETRY_ALLOWED) → không có CREATE thứ hai
    rev2 = make_action(CreateWorkItemPayload(title='PR1 create'), action_id='act-pr1', revision=2)
    again = run(store, w, rev2, approve(rev2))
    assert again.kind == 'DUPLICATE'
    assert len(create_requests(w)) == 1 and len(_items_with_ref(w, 'act-pr1:1')) == 1
    # đối soát lại (chỉ đọc) vẫn không đổi kết luận, không ghi
    ex = reconcile_attempt(store, out.execution.attempt_id, read_adapter=w.read_adapter)
    assert ex.readback.reconciliation_status == 'NEEDS_MANUAL_CHECK' and len(create_requests(w)) == 1


def test_pr1_create_absence_by_title_is_never_proof_of_no_write():
    w = MockPlaneWriteAdapter('success')
    rb = reconcile_unknown(make_action(CreateWorkItemPayload(title='PR1 never created')), read_adapter=w.read_adapter,
                           started_at=NOW - timedelta(minutes=1))
    assert rb.reconciliation_status == 'NEEDS_MANUAL_CHECK' and rb.confirmed is None


# ---------------------------------------------------------------- PR-2 (P2): UPDATE description khớp chính xác

def _detail(description):
    with MockPlaneWriteAdapter('success').read_adapter() as r:
        d = r.get_work_item(project_id=P, work_item_id=ITEM, timeout_s=5).data
    return d.model_copy(update={'description': description})


AC_TEXT = 'Acceptance criteria\nđiều kiện cũ'


@pytest.mark.parametrize('observed, ok', [
    ('new', True),                                   # khớp chính xác, không có AC
    (f'new\n\n{AC_TEXT}', True),                     # description mới + AC cũ được giữ
    ('newer old content', False),                    # tiền tố trùng nhưng UPDATE chưa áp dụng
    (f'newer\n\n{AC_TEXT}', False),                  # tiền tố trùng + AC
    ('old content', False),
    (None, False),
], ids=['exact', 'exact+ac', 'prefix-collision', 'prefix-collision+ac', 'unchanged', 'empty'])
def test_pr2_description_only_update_requires_exact_description(observed, ok):
    payload = UpdateWorkItemPayload(work_item_id=ITEM, description='new')
    assert (readback_mismatches(_detail(observed), payload) == []) is ok


@pytest.mark.parametrize('observed, ok', [
    ('mô tả cũ\n\nAcceptance criteria\na', True),
    ('Acceptance criteria\na', True),
    ('mô tả\n\nAcceptance criteria\nx\n\nAcceptance criteria\na', False),  # hai khối AC
    ('mô tả\n\nAcceptance criteria\nba', False),
], ids=['desc+ac', 'ac-only', 'double-ac', 'suffix-collision'])
def test_pr2_ac_only_update_requires_exact_ac_block(observed, ok):
    payload = UpdateWorkItemPayload(work_item_id=ITEM, acceptance_criteria=['a'])
    assert (readback_mismatches(_detail(observed), payload) == []) is ok


@pytest.mark.parametrize('applied, status', [(False, 'RETRY_ALLOWED'), (True, 'SUCCESS')])
def test_pr2_update_description_timeout_prefix_collision_is_not_false_success(store, applied, status):
    """Plane đang có 'newer old content'; UPDATE description='new' timeout. Chưa áp dụng → KHÔNG SUCCESS
    (fingerprint không đổi → RETRY_ALLOWED); đã áp dụng → SUCCESS."""
    w = MockPlaneWriteAdapter('unknown', unknown_applied=applied)
    d = w.snapshot['issue_details'][ITEM]
    d['description_stripped'], d['description_html'] = 'newer old content', '<p>newer old content</p>'
    action = make_action(UpdateWorkItemPayload(work_item_id=ITEM, description='new'), fp=item_fp(w))
    out = run(store, w, action, approve(action))
    _assert_reconciled(store, out, status)
    assert len([r for r in w.requests if r['step'] == 'UPDATE']) == 1


# ---------------------------------------------------------------- PR-3 (P2): expiry kiểm tra SAU khi giành lock

def test_pr3_approval_expiry_is_checked_after_acquiring_sqlite_lock(tmp_path):
    """Connection khác giữ write lock; trong lúc claim chờ BEGIN IMMEDIATE, approval hết hạn. Claim phải dùng thời
    điểm SAU khi có lock → từ chối, không claim/consume/audit."""
    import sqlite3
    db = tmp_path / 'expiry.db'
    expires = NOW + timedelta(hours=1)
    action = make_action(CreateWorkItemPayload(title='PR3 expiry'))
    approval = approve(action, expires_at=expires)
    with ExecutorStore(db) as setup:
        f06_persist(setup, action, approval)
    clock = {'now': expires - timedelta(seconds=1)}
    store = ExecutorStore(db, busy_timeout_s=30, clock=lambda: clock['now'])
    holder = sqlite3.connect(str(db), isolation_level=None, timeout=30)
    holder.execute('BEGIN IMMEDIATE')                       # connection khác giữ write lock
    waiting = threading.Event()
    orig_tx = store.transaction

    def tx():
        waiting.set()                                       # sắp chờ lock
        return orig_tx()

    store.transaction = tx
    result: dict = {}

    def worker():
        try:
            result['claim'] = store.claim_execution(action_id=action.action_id, revision=1,
                                                    approval_id=approval.approval_id,
                                                    ctx=TraceContext(trace_id='t', run_id='r'))
        except BaseException as exc:  # noqa: BLE001
            result['err'] = exc

    t = threading.Thread(target=worker)
    t.start()
    assert waiting.wait(60)
    clock['now'] = expires + timedelta(seconds=1)           # approval hết hạn trong lúc chờ lock
    holder.execute('COMMIT')
    holder.close()
    t.join(60)
    assert isinstance(result.get('err'), ClaimRejectedError) and 'hết hạn' in str(result['err'])
    del store.transaction
    assert store.get_claim(action.action_id, 1) is None
    assert store.get_approval(approval.approval_id).consumed_at is None
    assert store.list_executions(action.action_id) == []
    assert 'APPROVAL_CONSUMED' not in audit_types(store, action.action_id)
    store.close()


def test_create_after_reopening_mock_snapshot_preserves_both_items():
    first = MockPlaneWriteAdapter()
    before = first.execute(project_id=P, payload=CreateWorkItemPayload(title='first'), timeout_s=5)
    reopened = MockPlaneWriteAdapter(snapshot=first.snapshot)
    after = reopened.execute(project_id=P, payload=CreateWorkItemPayload(title='second'), timeout_s=5)
    assert before.plane_work_item_id != after.plane_work_item_id
    with reopened.read_adapter() as reader:
        for item, title in [(before, 'first'), (after, 'second')]:
            result = reader.get_work_item(project_id=P, work_item_id=item.plane_work_item_id, timeout_s=5)
            assert result.data.title == title


@pytest.mark.parametrize('source,ref', [('taskmate', 'other:1'), ('other', 'act:1'), (None, None)])
@pytest.mark.parametrize('saved_candidate', [False, True])
def test_unknown_create_refuses_unrelated_or_unidentified_match(source, ref, saved_candidate):
    writer = MockPlaneWriteAdapter()
    action = make_action(CreateWorkItemPayload(title='identical content'), action_id='act')
    created = writer.execute(project_id=P, payload=action.payload, timeout_s=5, external_ref=ref)
    writer.snapshot['issue_details'][created.plane_work_item_id]['external_source'] = source
    rb = reconcile_unknown(action, read_adapter=writer.read_adapter, started_at=NOW,
                           plane_work_item_id=created.plane_work_item_id if saved_candidate else None)
    assert rb.reconciliation_status == 'NEEDS_MANUAL_CHECK'
    assert rb.plane_work_item_id is None and rb.confirmed is None


def test_recover_claim_after_worker_exit_reconciles_without_resending(tmp_path):
    path = tmp_path / 'worker.db'
    store = ExecutorStore(path)
    writer = MockPlaneWriteAdapter()
    action = make_action(CreateWorkItemPayload(title='applied before crash'))
    approval = approve(action)
    f06_persist(store, action, approval)
    claim = store.claim_execution(action_id=action.action_id, revision=1, approval_id=approval.approval_id,
                                  ctx=TraceContext(trace_id='t', run_id='r'))
    written = writer.execute(project_id=P, payload=action.payload, external_ref=f'{action.action_id}:1', timeout_s=5)
    store.close()

    restarted = ExecutorStore(path)
    try:
        with pytest.raises(StoreError):
            reconcile_attempt(restarted, claim.attempt_id, read_adapter=writer.read_adapter)
        assert restarted.get_execution(claim.attempt_id).status == ExecutionAttemptStatus.EXECUTING
        ex = reconcile_attempt(restarted, claim.attempt_id, worker_confirmed_stopped=True,
                               read_adapter=writer.read_adapter)
        assert ex.status == ExecutionAttemptStatus.UNKNOWN_RESULT
        assert ex.readback.reconciliation_status == 'SUCCESS'
        assert ex.plane_work_item_id == written.plane_work_item_id
        assert run(restarted, writer, action, approval).kind == 'DUPLICATE'
        assert len(writer.requests) == 1
    finally:
        restarted.close()


def test_update_skips_patch_when_description_get_exhausts_deadline(monkeypatch):
    import json
    from types import SimpleNamespace

    now = 0.0
    methods = []

    class Transport:
        def send(self, method, url, **kwargs):
            nonlocal now
            methods.append(method)
            now += kwargs['timeout_s']
            return 200, json.dumps({'id': ITEM, 'description_html': '<p>old</p>'}).encode()

    monkeypatch.setattr('executor.write_adapter.time', SimpleNamespace(monotonic=lambda: now))
    writer = PlaneWriteAdapter(token='test', workspace_slug='ws', base_url='https://plane.invalid',
                               transport=Transport())
    result = writer.execute(project_id=P, payload=UpdateWorkItemPayload(work_item_id=ITEM, description='new'),
                            timeout_s=1)
    assert methods == ['GET']
    assert result.status == ExecutionAttemptStatus.FAILED
    assert result.steps[0].error_code == ErrorCode.TIMEOUT


def test_external_identity_preserves_preexisting_approval_fingerprints():
    from shared.hashing import canonical_json, sha256_hex

    with MockPlaneWriteAdapter().read_adapter() as reader:
        item = reader.get_work_item(project_id=P, work_item_id=ITEM, timeout_s=5).data
    # Trường bổ sung sau D19 (external_*, state_group) không thuộc fingerprint → approval cũ vẫn hợp lệ.
    previous = item.model_dump(mode='json', exclude={'external_source', 'external_id', 'provenance', 'state_group',
                                                     'assignees_known'})   # V3 WI-01
    for field in ('assignee_ids', 'label_ids'):
        previous[field] = sorted(previous[field])
    identified = item.model_copy(update={'external_source': 'taskmate', 'external_id': 'act:1'})
    assert compute_work_item_fingerprint(identified) == sha256_hex(canonical_json(previous))
