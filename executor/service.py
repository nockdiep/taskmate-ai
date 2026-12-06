"""WI-14 (F08) — Executor service: revalidate → pre-write guard → claim → WRITE → read-back → reconcile → audit.

Điểm vào:
- `execute_approved_action(action, approval, ...)`  thực thi MỘT revision đã được duyệt, đúng một lần.
- `reconcile_unknown(action, ...)`                 đối soát một lần ghi không rõ kết quả bằng read-back (thuần đọc).
- `reconcile_attempt(store, attempt_id, ...)`      chạy lại đối soát cho attempt UNKNOWN_RESULT (sau crash / kiểm lại),
                                                   hoặc PARTIAL_SUCCESS đang NEEDS_MANUAL_CHECK (WI-18, D18).
- `reconcile_execution(store, action_id=, revision=, request_fingerprint=, ...)`  facade Contracts §7 (WI-18).

G08 (WI-18): mọi kết luận đối soát kèm chẩn đoán an toàn trong trace RECONCILED (vd. 'READ_ERROR:RATE_LIMITED',
'FIELD_MISMATCH:[cycle_id]'). Giới hạn đã biết (G06, ngoài phạm vi WI-18): MCP 0.1.5 đọc `cycle_id = null` cho item
đã ở trong cycle → ATTACH_CYCLE / CREATE kèm cycle trên Plane thật dừng an toàn ở NEEDS_MANUAL_CHECK.

Quy tắc an toàn (SPEC §6.1, §7.2, §8, §9; Contracts §7; D20, D25) — fail-closed (L-1):
1. Dependency contract với F06: F06 backend (nguồn Approval đáng tin) PHẢI lưu action (status APPROVED) và Approval
   vào trusted store bằng `ExecutorStore.save_action` / `save_approval` TRƯỚC khi gọi F08, từ chính process backend.
   F08 chỉ ĐỌC store: action/approval chưa có → REJECTED; object caller đưa vào chỉ dùng để tra cứu và so khớp,
   lệch bản đã lưu → REJECTED (A13 → INVALIDATED). Mọi bước sau dùng bản ĐÃ LƯU.
2. Dependency contract với F07: `revalidate_fn` BẮT BUỘC = F07 production revalidation, đã bind actor từ server
   session, review và snapshot Plane đọc lại do backend cung cấp, vd.
   `revalidate_fn=lambda a, p: revalidate_approved_action(a, p, actor_ctx, snapshot, now=..., required_role=...,
   review_expires_at=..., requester_member_id=...)`. Thiếu, ném lỗi, hoặc trả kết quả sai dạng/sai action → REJECTED,
   không đổi trạng thái, không ghi. F08 không nhận actor/role/review_id/ValidationResult do caller tự khai.
   `baseline_approval_checks` luôn chạy trước F07 (phòng thủ nhiều lớp), KHÔNG thay được F07.
   Baseline hoặc F07 trả passed=False → revision đã lưu đang APPROVED chuyển INVALIDATED (hết hạn → EXPIRED);
   chưa claim, không ghi gì.
3. Pre-write guard qua `PlaneReadAdapter` (CHỈ đọc), chạy TRƯỚC claim:
   - dữ liệu/quyền ĐÃ ĐỔI chắc chắn → action INVALIDATED, dừng (approval không bị consume).
   - KHÔNG đọc được (timeout/INCOMPLETE/...) → BLOCKED: không ghi, không đổi trạng thái, có thể chạy lại sau.
4. `claim_execution` khóa (action_id, revision) + consume approval trong MỘT transaction, rồi mới gọi API ghi.
5. Không bao giờ retry ghi. CREATE thành công + ATTACH_CYCLE lỗi → PARTIAL_SUCCESS, giữ plane_work_item_id, KHÔNG
   tạo lại item. UNKNOWN_WRITE_RESULT → UNKNOWN_RESULT → RECONCILING → reconcile_unknown → record_reconciliation.
6. RETRY_ALLOWED chỉ khi read-back CHỨNG MINH chưa có gì được ghi VÀ không step ghi nào báo SUCCESS. Retry vẫn cần
   revision + approval mới (store không mở lại claim cũ).

Trace/audit: store ghi f08.execution + APPROVAL_CONSUMED/EXECUTION_STARTED (claim), EXECUTION_FINISHED (finish),
RECONCILED (record_reconciliation). Service ghi thêm f08.execution cho các pha REVALIDATION_FAILED, PRECHECK_BLOCKED,
PRECHECK_INVALIDATED, RECONCILING.
"""
from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator, Literal, Protocol, Union, runtime_checkable

from executor.store import (
    ClaimRejectedError,
    DuplicateExecutionError,
    ExecutorStore,
    StoreError,
    TraceContext,
)
from executor.write_adapter import EXTERNAL_SOURCE, WritePayload, WriteResult, derive_status, readback_mismatches
from shared.contracts import ToolResult
from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.hashing import canonical_json, sha256_hex
from shared.models import (
    ActionStatus,
    Approval,
    AssignPayload,
    AttachCyclePayload,
    ContractError,
    CreateWorkItemPayload,
    ErrorCode,
    EventEnvelope,
    EventType,
    Execution,
    ExecutionAttemptStatus,
    ExecutionStep,
    MemberSummary,
    PaginatedResult,
    ProposedAction,
    ReadbackResult,
    ReviewDecision,
    UpdateWorkItemPayload,
    ValidationResult,
    WorkItemDetail,
    WorkItemSummary,
)

logger = logging.getLogger(__name__)

ReconciliationStatus = Literal['SUCCESS', 'RETRY_ALLOWED', 'NEEDS_MANUAL_CHECK']
OutcomeKind = Literal['EXECUTED', 'REJECTED', 'DUPLICATE', 'INVALIDATED', 'BLOCKED']

DEFAULT_WRITE_TIMEOUT_S = 30.0
DEFAULT_READ_TIMEOUT_S = 15.0
DEFAULT_CLOCK_SKEW = timedelta(minutes=5)
SERVICE_PROVENANCE = 'f08-service'


# ============================================================================ ports

@runtime_checkable
class PlaneReadAdapter(Protocol):
    """Phần PlaneReadPort mà F08 cần. PlaneMCPReadAdapter / PlaneMockAdapter hiện thực sẵn."""

    def get_work_item(self, *, project_id: str, work_item_id: str,
                      timeout_s: float) -> ToolResult[WorkItemDetail]: ...

    def search_work_items(self, *, project_id: str, query: str | None = None, page_cursor: str | None = None,
                          timeout_s: float) -> ToolResult[PaginatedResult[WorkItemSummary]]: ...

    def list_members(self, *, project_id: str, page_cursor: str | None = None,
                     timeout_s: float) -> ToolResult[PaginatedResult[MemberSummary]]: ...


class WriteAdapter(Protocol):
    def execute(self, *, project_id: str, payload: WritePayload, timeout_s: float,
                external_ref: str | None = None) -> WriteResult: ...


ReadAdapterSource = Union[PlaneReadAdapter, Callable[[], PlaneReadAdapter]]
"""Adapter (caller tự đóng) hoặc factory trả adapter MỚI mỗi lần đọc (service đóng sau khi dùng).
Dùng factory khi adapter chụp trạng thái lúc tạo, vd. `MockPlaneWriteAdapter.read_adapter`."""

RevalidateFn = Callable[[ProposedAction, Approval], ValidationResult]
FingerprintFn = Callable[[WorkItemSummary], str]
Clock = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_trace_context(*, actor_ref: str | None = None, thread_id: str | None = None) -> TraceContext:
    kwargs: dict[str, Any] = {'trace_id': f'trace-{uuid.uuid4().hex}', 'run_id': f'f08-{uuid.uuid4().hex}',
                              'thread_id': thread_id}
    if actor_ref:
        kwargs['actor_ref'] = actor_ref
    return TraceContext(**kwargs)


@contextmanager
def _open_reader(source: ReadAdapterSource) -> Iterator[PlaneReadAdapter]:
    if hasattr(source, 'get_work_item'):
        yield source  # type: ignore[misc]
        return
    reader = source()  # type: ignore[operator]
    try:
        yield reader
    finally:
        close = getattr(reader, 'close', None)
        if callable(close):
            close()


# ============================================================================ fingerprint

def compute_work_item_fingerprint(item: WorkItemSummary) -> str:
    """SHA-256(JCS) trạng thái nghiệp vụ của work item (trừ provenance và định danh đối soát CREATE; id list đã sắp xếp).

    Gồm updated_at: mọi thay đổi trên Plane (kể cả trường payload không đụng tới) đều làm fingerprint đổi.
    F07 PHẢI tính before_state_fingerprint bằng CÙNG hàm (hoặc truyền `fingerprint_fn` tương ứng vào F08)."""
    doc = item.model_dump(mode='json', include={
        'work_item_id', 'project_id', 'title', 'description', 'assignee_ids',
        'state_id', 'cycle_id', 'label_ids', 'priority', 'due_date',
        'created_at', 'updated_at',
    })
    doc['assignee_ids'] = sorted(doc.get('assignee_ids') or [])
    doc['label_ids'] = sorted(doc.get('label_ids') or [])
    return sha256_hex(canonical_json(doc))


# ============================================================================ revalidate (F07 mặc định)

def _rule_error(rule: PolicyRuleId, message: str) -> ContractError:
    code = RULE_ERROR_CODE[rule]
    return ContractError(code=code, safe_message=message, policy_rule_id=rule.value,
                         retryable=default_retryable(code, is_write=True))


def baseline_approval_checks(action: ProposedAction, approval: Approval, *,
                             now: datetime | None = None) -> ValidationResult:
    """Kiểm tra tính nhất quán tối thiểu của approval ĐÃ LƯU (phòng thủ nhiều lớp, luôn chạy trong F08).

    KHÔNG phải security gate thay F07: không kiểm tra actor server session, required role, review_request hay quyền
    Plane hiện tại. `execute_approved_action` bắt buộc thêm `revalidate_fn` = F07 production revalidation và từ chối
    nếu caller truyền chính hàm này làm revalidate_fn."""
    now = now or _utcnow()
    A = PolicyRuleId.APPROVAL_001
    errors: list[ContractError] = []
    if action.status != ActionStatus.APPROVED:
        errors.append(_rule_error(A, f'action không ở trạng thái APPROVED ({action.status.value})'))
    if not action.hash_is_valid():
        errors.append(_rule_error(A, 'payload_hash của action không khớp nội dung'))
    if approval.decision != ReviewDecision.APPROVE:
        errors.append(_rule_error(A, 'approval không phải APPROVE'))
    if (approval.action_id, approval.revision) != (action.action_id, action.revision):
        errors.append(_rule_error(A, 'approval không thuộc action/revision này'))
    if approval.project_id != action.project_id or approval.operation != action.operation:
        errors.append(_rule_error(A, 'approval lệch project/operation'))
    if approval.reviewed_payload_hash != action.payload_hash:
        errors.append(_rule_error(A, 'reviewed_payload_hash khác payload_hash của action'))
    if approval.expires_at is not None and now >= approval.expires_at:
        errors.append(_rule_error(A, 'approval đã hết hạn'))
    if approval.invalidated_at is not None:
        errors.append(_rule_error(A, 'approval đã bị vô hiệu'))
    if approval.consumed_at is not None:
        errors.append(_rule_error(A, 'approval đã được sử dụng'))
    if not approval.permission_snapshot.allowed:
        errors.append(_rule_error(PolicyRuleId.ROLE_001, 'permission_snapshot không cho phép'))
    return ValidationResult(action_id=action.action_id, revision=action.revision, passed=not errors,
                            policy_rule_ids=sorted({e.policy_rule_id for e in errors if e.policy_rule_id}),
                            errors=errors, checked_at=now)


# ============================================================================ pre-write guard

@dataclass(frozen=True)
class GuardResult:
    kind: Literal['PASS', 'INVALIDATED', 'BLOCKED']
    errors: tuple[ContractError, ...] = ()
    observed_fingerprint: str | None = None


def _target_work_item_id(payload: WritePayload) -> str | None:
    return None if isinstance(payload, CreateWorkItemPayload) else payload.work_item_id


def _new_assignees(payload: WritePayload) -> list[str]:
    if isinstance(payload, (CreateWorkItemPayload, AssignPayload)):
        return list(payload.assignee_ids or [])
    return []


def _norm_role(role: str) -> str:
    r = role.strip().lower()
    for prefix in ('workspace:', 'project:'):
        if r.startswith(prefix):
            r = r[len(prefix):]
    return r


def _read_blocked(what: str, result: ToolResult[Any]) -> GuardResult:
    code = result.error_code or ErrorCode.PAGINATION_INCOMPLETE
    err = ContractError(code=code, safe_message=f'không xác minh được {what} trước khi ghi ({result.status})',
                        retryable=default_retryable(code))
    return GuardResult('BLOCKED', (err,))


def approver_plane_member_id(approval: Approval) -> str | None:
    """Plane member ID của người duyệt. Approval.actor_id là ID tài khoản TaskMate (server session); F06 ghi Plane
    member ID vào permission_snapshot.permissions dạng 'plane_member:<id>' (snapshot thuộc approval trusted đã lưu).
    Không có → dùng actor_id (tương thích approval có actor_id == member_id). Mơ hồ (≥2 giá trị) → None (fail-closed)."""
    ids = {p.split(':', 1)[1] for p in approval.permission_snapshot.permissions if p.startswith('plane_member:')}
    if not ids:
        return approval.actor_id
    return ids.pop() if len(ids) == 1 and '' not in ids else None


def check_pre_write(action: ProposedAction, approval: Approval, reader: PlaneReadAdapter, *,
                    timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                    fingerprint_fn: FingerprintFn = compute_work_item_fingerprint,
                    verify_membership: bool = True) -> GuardResult:
    """Kiểm tra lần cuối trên Plane ngay trước claim. Chỉ đọc.

    - UPDATE/ASSIGN/ATTACH_CYCLE: item phải còn và fingerprint hiện tại == before_state_fingerprint.
      Thiếu before_state_fingerprint → INVALIDATED (F07 phải đặt nó; không ghi mù lên item có sẵn).
      CREATE: không có item đích → bỏ qua fingerprint.
    - Membership: approver vẫn là member active của project, plane_role (nếu snapshot có) không đổi; assignee mới vẫn
      eligible. `verify_membership=False` chỉ dùng khi chưa có nguồn membership đã xác minh (H-04) và đã chấp nhận rủi ro.
    """
    observed: str | None = None
    target = _target_work_item_id(action.payload)
    if target is not None:
        if action.before_state_fingerprint is None:
            return GuardResult('INVALIDATED', (_rule_error(
                PolicyRuleId.STALE_001, 'thiếu before_state_fingerprint cho thao tác trên item có sẵn'),))
        read = reader.get_work_item(project_id=action.project_id, work_item_id=target, timeout_s=timeout_s)
        if read.status == 'ERROR' and read.error_code == ErrorCode.NOT_FOUND:
            return GuardResult('INVALIDATED', (_rule_error(PolicyRuleId.STALE_001, 'work item không còn trên Plane'),))
        if read.status != 'SUCCESS' or read.data is None:
            return _read_blocked('work item', read)
        observed = fingerprint_fn(read.data)
        if observed != action.before_state_fingerprint:
            return GuardResult('INVALIDATED', (_rule_error(
                PolicyRuleId.STALE_001, 'work item đã thay đổi kể từ khi duyệt (before_state_fingerprint lệch)'),),
                observed)

    if verify_membership:
        res = reader.list_members(project_id=action.project_id, timeout_s=timeout_s)
        if res.status != 'SUCCESS' or res.data is None or not res.data.complete:
            return _read_blocked('membership', res)
        members = {m.member_id: m for m in res.data.items}
        actor = members.get(approver_plane_member_id(approval))
        if actor is None or actor.status != 'active':
            return GuardResult('INVALIDATED', (_rule_error(
                PolicyRuleId.ROLE_001, 'người duyệt không còn là member active của project'),), observed)
        snap_role = approval.permission_snapshot.plane_role
        if snap_role and _norm_role(snap_role) != _norm_role(actor.role):
            return GuardResult('INVALIDATED', (_rule_error(
                PolicyRuleId.ROLE_001, 'vai trò Plane của người duyệt đã thay đổi kể từ khi duyệt'),), observed)
        for member_id in _new_assignees(action.payload):
            m = members.get(member_id)
            if m is None or not m.eligible:
                return GuardResult('INVALIDATED', (_rule_error(
                    PolicyRuleId.SCOPE_001, 'assignee không còn là member hợp lệ của project'),), observed)
    return GuardResult('PASS', (), observed)


# ============================================================================ read-back / reconcile

def _now_from(clock: Clock | None) -> datetime:
    return (clock or _utcnow)()


def _write_step_succeeded(steps: list[ExecutionStep] | tuple[ExecutionStep, ...]) -> bool:
    return any(s.status == 'SUCCESS' and s.step != 'READBACK' for s in steps)


def _readback_payload(payload: WritePayload, *, partial: bool) -> WritePayload:
    """PARTIAL_SUCCESS (D18): item được tạo nhưng chưa gắn cycle → so phần đã ghi, cycle_id mong đợi = None."""
    if partial and isinstance(payload, CreateWorkItemPayload) and payload.cycle_id is not None:
        return payload.model_copy(update={'cycle_id': None})
    return payload


def _read_failure_code(read: ToolResult[Any] | None) -> str:
    """Mã chẩn đoán an toàn cho một lần đọc không dùng được (G08): không chứa message/response thô."""
    if read is None:
        return 'READ_EXCEPTION'
    if read.status == 'ERROR':
        return f'READ_ERROR:{(read.error_code or ErrorCode.UPSTREAM_ERROR).value}'
    return 'READ_INCOMPLETE'


def _field_mismatch(fields: list[str]) -> str:
    return f'FIELD_MISMATCH:[{",".join(fields)}]'


def _read_back_detail(action: ProposedAction, plane_work_item_id: str, *, read_adapter: ReadAdapterSource,
                      partial: bool, timeout_s: float, fingerprint_fn: FingerprintFn,
                      clock: Clock | None, verify_external_ref: bool = False
                      ) -> tuple[ReadbackResult, ExecutionStep, list[str]]:
    payload = _readback_payload(action.payload, partial=partial)
    try:
        with _open_reader(read_adapter) as reader:
            read = reader.get_work_item(project_id=action.project_id, work_item_id=plane_work_item_id,
                                        timeout_s=timeout_s)
    except Exception as exc:  # noqa: BLE001 — WRITE đã gửi: lỗi đọc không được làm mất kết quả/attempt kẹt EXECUTING
        logger.warning('F08 read-back ném %s → UNKNOWN', type(exc).__name__)
        read = None
    if read is None or read.status != 'SUCCESS' or read.data is None:
        rb = ReadbackResult(confirmed=None, plane_work_item_id=plane_work_item_id, checked_at=_now_from(clock))
        return (rb, ExecutionStep(step='READBACK', status='UNKNOWN', error_code=ErrorCode.UNKNOWN_WRITE_RESULT),
                [_read_failure_code(read)])
    bad = readback_mismatches(read.data, payload)
    if read.data.work_item_id != plane_work_item_id:
        bad.append('work_item_id')  # đọc lại phải đúng object vừa ghi, không chỉ "nội dung giống"
    if read.data.project_id != action.project_id:
        bad.append('project_id')
    if verify_external_ref and isinstance(action.payload, CreateWorkItemPayload):
        if read.data.external_source != EXTERNAL_SOURCE:
            bad.append('external_source')
        if read.data.external_id != f'{action.action_id}:{action.revision}':
            bad.append('external_id')
    if bad:
        logger.warning('F08 read-back lệch trường: %s', ', '.join(bad))
    rb = ReadbackResult(confirmed=not bad, plane_work_item_id=plane_work_item_id,
                        observed_fingerprint=fingerprint_fn(read.data), checked_at=_now_from(clock))
    step = (ExecutionStep(step='READBACK', status='SUCCESS') if not bad else
            ExecutionStep(step='READBACK', status='UNKNOWN', error_code=ErrorCode.UNKNOWN_WRITE_RESULT))
    return rb, step, ([_field_mismatch(bad)] if bad else ['MATCHED'])


def read_back(action: ProposedAction, plane_work_item_id: str, *, read_adapter: ReadAdapterSource,
              partial: bool = False, timeout_s: float = DEFAULT_READ_TIMEOUT_S,
              fingerprint_fn: FingerprintFn = compute_work_item_fingerprint,
              clock: Clock | None = None) -> tuple[ReadbackResult, ExecutionStep]:
    """Đọc lại item sau khi ghi → (ReadbackResult, step READBACK). Lệch/không đọc được → step UNKNOWN."""
    rb, step, _ = _read_back_detail(action, plane_work_item_id, read_adapter=read_adapter, partial=partial,
                                    timeout_s=timeout_s, fingerprint_fn=fingerprint_fn, clock=clock)
    return rb, step


def _reconcile_detail(action: ProposedAction, *, read_adapter: ReadAdapterSource, started_at: datetime,
                      plane_work_item_id: str | None,
                      write_steps: list[ExecutionStep] | tuple[ExecutionStep, ...],
                      timeout_s: float, fingerprint_fn: FingerprintFn, clock: Clock | None,
                      clock_skew: timedelta) -> tuple[ReadbackResult, list[str]]:
    """Lõi của reconcile_unknown: (ReadbackResult, chẩn đoán). Chẩn đoán (WI-18, G08) là mã lý do an toàn:
    MATCHED | UNCHANGED_SINCE_APPROVAL | NO_CANDIDATE | AMBIGUOUS_CANDIDATES | IDENTITY_MISMATCH | IDENTITY_UNPROVEN |
    READ_ERROR:<ErrorCode> | READ_INCOMPLETE | FIELD_MISMATCH:[<trường>,...]."""
    payload = action.payload
    any_write_ok = _write_step_succeeded(write_steps)
    now = _now_from(clock)

    def result(status: ReconciliationStatus, confirmed: bool | None, diag: str, wid: str | None = None,
               fp: str | None = None) -> tuple[ReadbackResult, list[str]]:
        return ReadbackResult(confirmed=confirmed, plane_work_item_id=wid, observed_fingerprint=fp, checked_at=now,
                              reconciliation_status=status), [diag]

    with _open_reader(read_adapter) as reader:
        if isinstance(payload, CreateWorkItemPayload) and plane_work_item_id is None:
            res = reader.search_work_items(project_id=action.project_id, query=payload.title, timeout_s=timeout_s)
            if res.status != 'SUCCESS' or res.data is None or not res.data.complete:
                return result('NEEDS_MANUAL_CHECK', None, _read_failure_code(res))
            floor = started_at - clock_skew
            want = payload.title.strip()
            external_id = f'{action.action_id}:{action.revision}'
            cands = [i for i in res.data.items if i.external_source == EXTERNAL_SOURCE
                     and i.external_id == external_id and i.title.strip() == want and i.created_at >= floor]
            if len(cands) != 1:
                return result('NEEDS_MANUAL_CHECK', None, 'NO_CANDIDATE' if not cands else 'AMBIGUOUS_CANDIDATES')
            item = cands[0]
            fp = fingerprint_fn(item)
            bad = readback_mismatches(item, payload)  # type: ignore[arg-type]  # cùng trường với WorkItemDetail
            if not bad:
                return result('SUCCESS', True, 'MATCHED', item.work_item_id, fp)
            # item có thật: tuyệt đối không tạo lại
            return result('NEEDS_MANUAL_CHECK', False, _field_mismatch(bad), item.work_item_id, fp)

        wid = plane_work_item_id or _target_work_item_id(payload)
        read = reader.get_work_item(project_id=action.project_id, work_item_id=wid, timeout_s=timeout_s)

    if read.status != 'SUCCESS' or read.data is None:
        return result('NEEDS_MANUAL_CHECK', None, _read_failure_code(read), wid)
    if read.data.work_item_id != wid:
        return result('NEEDS_MANUAL_CHECK', None, 'IDENTITY_MISMATCH', wid)
    # Earlier reconciliations could persist a title match as the item ID.
    if (isinstance(payload, CreateWorkItemPayload)
            and not any(s.step == 'CREATE' and s.status == 'SUCCESS' for s in write_steps)
            and (read.data.external_source != EXTERNAL_SOURCE
                 or read.data.external_id != f'{action.action_id}:{action.revision}')):
        return result('NEEDS_MANUAL_CHECK', None, 'IDENTITY_UNPROVEN')
    fp = fingerprint_fn(read.data)
    bad = readback_mismatches(read.data, payload)
    if not bad:
        return result('SUCCESS', True, 'MATCHED', wid, fp)
    if (not isinstance(payload, CreateWorkItemPayload) and not any_write_ok
            and action.before_state_fingerprint is not None and fp == action.before_state_fingerprint):
        return result('RETRY_ALLOWED', False, 'UNCHANGED_SINCE_APPROVAL', wid, fp)
    return result('NEEDS_MANUAL_CHECK', False, _field_mismatch(bad), wid, fp)


def reconcile_unknown(action: ProposedAction, *, read_adapter: ReadAdapterSource, started_at: datetime,
                      plane_work_item_id: str | None = None,
                      write_steps: list[ExecutionStep] | tuple[ExecutionStep, ...] = (),
                      timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                      fingerprint_fn: FingerprintFn = compute_work_item_fingerprint,
                      clock: Clock | None = None,
                      clock_skew: timedelta = DEFAULT_CLOCK_SKEW) -> ReadbackResult:
    """Đối soát lần ghi UNKNOWN (hoặc PARTIAL cần kiểm tra lại) bằng read-back (CHỈ đọc, không bao giờ ghi lại).

    Trả ReadbackResult với reconciliation_status ∈ {'SUCCESS','RETRY_ALLOWED','NEEDS_MANUAL_CHECK'}:
    - SUCCESS            trạng thái trên Plane khớp ĐỦ payload (CREATE kèm cycle: phải có cả cycle_id).
    - RETRY_ALLOWED      chứng minh được CHƯA ghi gì: UPDATE/ASSIGN/ATTACH item vẫn y hệt before_state_fingerprint VÀ
                         không step ghi nào báo SUCCESS. CREATE KHÔNG BAO GIỜ RETRY_ALLOWED: không thấy item theo
                         title không phải bằng chứng (PR-1). Retry vẫn phải qua revision + approval mới.
    - NEEDS_MANUAL_CHECK mọi trường hợp còn lại (đọc lỗi/thiếu, nhiều ứng viên, item tồn tại nhưng lệch, ...).
    Lý do chi tiết (chẩn đoán) được `reconcile_attempt` ghi vào trace RECONCILED.
    """
    rb, _ = _reconcile_detail(action, read_adapter=read_adapter, started_at=started_at,
                              plane_work_item_id=plane_work_item_id, write_steps=write_steps, timeout_s=timeout_s,
                              fingerprint_fn=fingerprint_fn, clock=clock, clock_skew=clock_skew)
    return rb


# ============================================================================ kết quả service

@dataclass(frozen=True)
class ExecutionOutcome:
    """kind:
    EXECUTED     đã claim + gọi API ghi (xem execution.status / reconciliation_status).
    REJECTED     revalidate/claim từ chối hoặc dữ liệu đầu vào lệch store — chưa ghi gì.
    DUPLICATE    (action_id, revision) đã được thực thi trước đó — chưa ghi gì.
    INVALIDATED  pre-write guard thấy dữ liệu/quyền đã đổi — action INVALIDATED, chưa ghi gì.
    BLOCKED      không đọc được Plane để xác minh — chưa ghi gì, trạng thái giữ nguyên.
    """
    kind: OutcomeKind
    action_id: str
    revision: int
    action_status: ActionStatus | None
    execution: Execution | None = None
    write_result: WriteResult | None = None
    validation: ValidationResult | None = None
    errors: tuple[ContractError, ...] = ()

    @property
    def reconciliation_status(self) -> ReconciliationStatus | None:
        rb = self.execution.readback if self.execution else None
        return rb.reconciliation_status if rb else None


# ============================================================================ nội bộ

def _trace(store: ExecutorStore, ctx: TraceContext, action: ProposedAction, phase: str, clock: Clock,
           payload: dict[str, Any] | None = None) -> None:
    body = {'phase': phase, 'revision': action.revision, **(payload or {})}
    store.append_trace_event(EventEnvelope(
        event_id=f'f08:{action.action_id}:r{action.revision}:{phase.lower()}:{uuid.uuid4().hex}',
        event_type=EventType.F08_EXECUTION, occurred_at=clock(), trace_id=ctx.trace_id, run_id=ctx.run_id,
        span_id=body.get('attempt_id'), thread_id=ctx.thread_id, action_id=action.action_id,
        project_id=action.project_id, actor_ref=ctx.actor_ref, payload=body))


def _errors_json(errors: tuple[ContractError, ...] | list[ContractError]) -> list[dict[str, Any]]:
    return [e.model_dump(mode='json', exclude={'details'}) for e in errors]


def _first_step_name(payload: WritePayload) -> str:
    if isinstance(payload, CreateWorkItemPayload):
        return 'CREATE'
    if isinstance(payload, UpdateWorkItemPayload):
        return 'UPDATE'
    if isinstance(payload, AssignPayload):
        return 'ASSIGN'
    if isinstance(payload, AttachCyclePayload):
        return 'ATTACH_CYCLE'
    raise TypeError('payload không phải OperationPayload')


def _safe_write(adapter: WriteAdapter, action: ProposedAction, timeout_s: float) -> WriteResult:
    """Gọi adapter ĐÚNG 1 lần. Exception bất ngờ sau claim = không biết đã ghi chưa → UNKNOWN (không retry)."""
    try:
        result = adapter.execute(project_id=action.project_id, payload=action.payload, timeout_s=timeout_s,
                                 external_ref=f'{action.action_id}:{action.revision}')
        if isinstance(result, WriteResult):
            return result
        logger.error('F08 write adapter trả kiểu lạ %s → UNKNOWN_RESULT', type(result).__name__)
    except Exception as exc:  # noqa: BLE001 — mọi lỗi sau khi đã claim đều phải đi đối soát
        logger.error('F08 write adapter ném %s → UNKNOWN_RESULT (không retry)', type(exc).__name__)
    return WriteResult(
        operation=action.operation, project_id=action.project_id, status=ExecutionAttemptStatus.UNKNOWN_RESULT,
        steps=[ExecutionStep(step=_first_step_name(action.payload), status='UNKNOWN',
                             error_code=ErrorCode.UNKNOWN_WRITE_RESULT)],
        error_code=ErrorCode.UNKNOWN_WRITE_RESULT,
        safe_message='write adapter lỗi bất ngờ — không rõ kết quả ghi, cần đối soát', provenance=SERVICE_PROVENANCE)


class TrustedStateMissing(StoreError):
    """Action/approval chưa được F06 backend lưu vào trusted store → F08 không có căn cứ để ghi."""


def _load_trusted(store: ExecutorStore, action: ProposedAction,
                  approval: Approval) -> tuple[ProposedAction, Approval]:
    """CHỈ ĐỌC trusted store (L-1). Không bao giờ lưu object do caller đưa vào.

    - Action (action_id, revision) hoặc approval_id chưa có → TrustedStateMissing (fail-closed, không đổi gì).
    - Có nhưng caller gửi nội dung khác bản đã lưu → StoreError (A13: sửa sau duyệt).
    Trả bản ĐÃ LƯU (status/consumed_at/invalidated_at thật); mọi bước sau chỉ dùng bản này."""
    stored_action = store.get_action(action.action_id, action.revision)
    stored_approval = store.get_approval(approval.approval_id)
    if stored_action is None or stored_approval is None:
        raise TrustedStateMissing(ErrorCode.APPROVAL_INVALID,
                                  'action/approval chưa được F06 backend lưu — F08 không tự lưu approval của caller',
                                  policy_rule_id=PolicyRuleId.APPROVAL_001.value)
    # status lấy từ store (caller không quyết định được); mọi trường khác phải y hệt bản F06 đã lưu
    if (not action.hash_is_valid() or stored_action.model_dump(mode='json', exclude={'status'})
            != action.model_dump(mode='json', exclude={'status'})):
        raise StoreError(ErrorCode.VALIDATION_FAILED, 'action lệch bản đã lưu (sửa sau duyệt)',
                         policy_rule_id=PolicyRuleId.APPROVAL_001.value)
    ignore = {'consumed_at', 'invalidated_at'}
    if stored_approval.model_dump(mode='json', exclude=ignore) != approval.model_dump(mode='json', exclude=ignore):
        raise StoreError(ErrorCode.APPROVAL_INVALID, 'approval lệch bản đã lưu',
                         policy_rule_id=PolicyRuleId.APPROVAL_001.value)
    return stored_action, stored_approval


def _check_f07_result(result: Any, action: ProposedAction) -> ContractError | None:
    """Kết quả F07 phải là ValidationResult của ĐÚNG action/revision này. Sai dạng = lỗi nối dây → fail-closed."""
    if not isinstance(result, ValidationResult):
        return _rule_error(PolicyRuleId.APPROVAL_001, 'F07 revalidation trả kết quả không hợp lệ')
    if (result.action_id, result.revision) != (action.action_id, action.revision):
        return _rule_error(PolicyRuleId.APPROVAL_001, 'F07 revalidation trả kết quả của action/revision khác')
    if result.passed is True and result.errors:
        return _rule_error(PolicyRuleId.APPROVAL_001, 'F07 revalidation passed nhưng có lỗi')
    return None


def _invalidate_if_approved(store: ExecutorStore, action_id: str, revision: int,
                            status: ActionStatus) -> ActionStatus | None:
    """Revision ĐÃ LƯU đang APPROVED và chưa claim → `status` (INVALIDATED/EXPIRED), kiểm tra + đổi trong MỘT
    transaction. Không đụng attempt đang chạy/đã xong của request khác."""
    return store.invalidate_if_unclaimed(action_id, revision, status)


def _status_of(store: ExecutorStore, action_id: str, revision: int) -> ActionStatus | None:
    a = store.get_action(action_id, revision)
    return a.status if a else None


def _check_timeout(value: float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 300:
        raise ValueError(f'{name} phải trong (0, 300]')


# ============================================================================ public

def execute_approved_action(
    action: ProposedAction,
    approval: Approval,
    *,
    store: ExecutorStore,
    write_adapter: WriteAdapter,
    read_adapter: ReadAdapterSource,
    revalidate_fn: RevalidateFn | None = None,
    ctx: TraceContext | None = None,
    fingerprint_fn: FingerprintFn = compute_work_item_fingerprint,
    verify_membership: bool = True,
    write_timeout_s: float = DEFAULT_WRITE_TIMEOUT_S,
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
    clock: Clock | None = None,
) -> ExecutionOutcome:
    """Thực thi MỘT revision đã duyệt: revalidate → guard → claim → WRITE → read-back → reconcile → audit."""
    _check_timeout(write_timeout_s, 'write_timeout_s')
    _check_timeout(read_timeout_s, 'read_timeout_s')
    clock = clock or _utcnow
    ctx = ctx or new_trace_context()
    aid, rev = action.action_id, action.revision

    def outcome(kind: OutcomeKind, **kw: Any) -> ExecutionOutcome:
        return ExecutionOutcome(kind=kind, action_id=aid, revision=rev, action_status=_status_of(store, aid, rev), **kw)

    # 0. F07 production revalidation là BẮT BUỘC (L-1). Thiếu / cắm nhầm baseline nội bộ → fail-closed, chưa đọc
    #    hay ghi gì. baseline_approval_checks không phải security gate thay thế F07.
    if not callable(revalidate_fn) or revalidate_fn is baseline_approval_checks:
        return outcome('REJECTED', errors=(_rule_error(
            PolicyRuleId.APPROVAL_001, 'thiếu F07 revalidation trên đường thực thi — không ghi'),))

    # 1. Trusted state (L-1): action + approval PHẢI do F06 backend lưu trước; F08 chỉ đọc, không tự lưu
    try:
        stored_action, stored_approval = _load_trusted(store, action, approval)
    except TrustedStateMissing as exc:
        return outcome('REJECTED', errors=(exc.to_contract_error(),))
    except StoreError as exc:
        # A13: payload/approval bị sửa sau duyệt (lệch bản đã lưu) → revision đã lưu không còn tin được
        _invalidate_if_approved(store, aid, rev, ActionStatus.INVALIDATED)
        return outcome('REJECTED', errors=(exc.to_contract_error(),))
    if store.get_claim(aid, rev) is not None:
        return outcome('DUPLICATE', errors=(_rule_error(
            PolicyRuleId.APPROVAL_001, '(action_id, revision) đã được thực thi — chặn ghi đúp'),))

    # 2. baseline nội bộ (luôn chạy, không thay được) rồi F07 production revalidation (bắt buộc)
    now = clock()
    validation = baseline_approval_checks(stored_action, stored_approval, now=now)
    if validation.passed:
        try:
            f07_result = revalidate_fn(stored_action, stored_approval)
        except Exception as exc:  # noqa: BLE001 — F07 lỗi: không có kết luận hợp lệ → không ghi, không đổi trạng thái
            logger.error('F08: F07 revalidation ném %s → REJECTED (fail-closed)', type(exc).__name__)
            _trace(store, ctx, stored_action, 'REVALIDATION_ERROR', clock, {'exception': type(exc).__name__})
            return outcome('REJECTED', errors=(_rule_error(
                PolicyRuleId.APPROVAL_001, 'F07 revalidation lỗi — không ghi'),))
        wiring_error = _check_f07_result(f07_result, stored_action)
        if wiring_error is not None:
            _trace(store, ctx, stored_action, 'REVALIDATION_ERROR', clock, {'errors': _errors_json([wiring_error])})
            return outcome('REJECTED', errors=(wiring_error,))
        validation = f07_result
    if not validation.passed:
        expired = stored_approval.expires_at is not None and now >= stored_approval.expires_at
        new_status = _invalidate_if_approved(store, aid, rev,
                                             ActionStatus.EXPIRED if expired else ActionStatus.INVALIDATED)
        _trace(store, ctx, stored_action, 'REVALIDATION_FAILED', clock,
               {'policy_rule_ids': validation.policy_rule_ids, 'errors': _errors_json(validation.errors),
                'new_status': new_status.value if new_status else None})
        return outcome('REJECTED', validation=validation, errors=tuple(validation.errors))

    # 3. pre-write guard (chỉ đọc), trước khi consume approval
    with _open_reader(read_adapter) as reader:
        guard = check_pre_write(stored_action, stored_approval, reader, timeout_s=read_timeout_s,
                                fingerprint_fn=fingerprint_fn, verify_membership=verify_membership)
    if guard.kind == 'INVALIDATED':
        # Request khác có thể đã claim + ghi giữa lúc ta đọc (khi đó item "đổi" chính vì lần ghi đó):
        # chỉ invalidate revision CHƯA claim, không bao giờ ghi đè EXECUTING/SUCCESS.
        new_status = _invalidate_if_approved(store, aid, rev, ActionStatus.INVALIDATED)
        if new_status is None and store.get_claim(aid, rev) is not None:
            return outcome('DUPLICATE', validation=validation, errors=(_rule_error(
                PolicyRuleId.APPROVAL_001, '(action_id, revision) đã được thực thi — chặn ghi đúp'),))
        _trace(store, ctx, stored_action, 'PRECHECK_INVALIDATED', clock,
               {'errors': _errors_json(guard.errors), 'observed_fingerprint': guard.observed_fingerprint,
                'new_status': new_status.value if new_status else None})
        return outcome('INVALIDATED', validation=validation, errors=guard.errors)
    if guard.kind == 'BLOCKED':
        _trace(store, ctx, stored_action, 'PRECHECK_BLOCKED', clock, {'errors': _errors_json(guard.errors)})
        return outcome('BLOCKED', validation=validation, errors=guard.errors)

    # 4. claim nguyên tử: khóa (action_id, revision) + consume approval + audit
    adapter_id = getattr(write_adapter, 'execution_adapter', None)
    try:
        claim = store.claim_execution(action_id=aid, revision=rev, approval_id=stored_approval.approval_id, ctx=ctx,
                                      adapter=adapter_id if adapter_id in ('plane-rest-v1', 'mock-write') else None)
    except DuplicateExecutionError as exc:
        return outcome('DUPLICATE', validation=validation, errors=(exc.to_contract_error(),))
    except ClaimRejectedError as exc:
        return outcome('REJECTED', validation=validation, errors=(exc.to_contract_error(),))

    # 5. WRITE — đúng 1 lần
    write = _safe_write(write_adapter, claim.action, write_timeout_s)

    # 6. read-back
    steps = list(write.steps)
    status, error_code, wid = write.status, write.error_code, write.plane_work_item_id
    readback: ReadbackResult | None = None
    rb_diag: list[str] = []
    partial = status == ExecutionAttemptStatus.PARTIAL_SUCCESS
    if status in (ExecutionAttemptStatus.SUCCESS, ExecutionAttemptStatus.PARTIAL_SUCCESS) and wid:
        adapter_rb = next((s for s in steps if s.step == 'READBACK'), None)
        if adapter_rb is not None:  # adapter (mock 'read-back') đã đọc lại — không lặp READBACK
            readback = ReadbackResult(confirmed=adapter_rb.status == 'SUCCESS', plane_work_item_id=wid,
                                      checked_at=clock())
        else:
            readback, rb_step, rb_diag = _read_back_detail(claim.action, wid, read_adapter=read_adapter,
                                                           partial=partial, timeout_s=read_timeout_s,
                                                           fingerprint_fn=fingerprint_fn, clock=clock,
                                                           verify_external_ref=adapter_id == 'plane-rest-v1')
            steps.append(rb_step)
            if not partial:  # SUCCESS + read-back lệch/không đọc được → UNKNOWN_RESULT → đối soát
                status = derive_status(steps)
                if status == ExecutionAttemptStatus.UNKNOWN_RESULT:
                    error_code = ErrorCode.UNKNOWN_WRITE_RESULT

    execution = store.finish_execution(claim.attempt_id, status=status, steps=steps, ctx=ctx,
                                       plane_work_item_id=wid, error_code=error_code, readback=readback,
                                       safe_message=write.safe_message)

    # 7. reconcile
    if status == ExecutionAttemptStatus.UNKNOWN_RESULT:
        try:
            execution = reconcile_attempt(store, claim.attempt_id, read_adapter=read_adapter, ctx=ctx,
                                          fingerprint_fn=fingerprint_fn, timeout_s=read_timeout_s, clock=clock)
        except Exception as exc:  # noqa: BLE001 — WRITE đã gửi: giữ kết quả thật UNKNOWN_RESULT, đối soát lại sau
            logger.error('F08 đối soát sau ghi lỗi (%s) — giữ UNKNOWN_RESULT, gọi lại reconcile_attempt',
                         type(exc).__name__)
    elif partial and readback is not None and readback.confirmed is not True:
        # item đã tạo nhưng đọc lại không khớp phần đã ghi → cần người kiểm tra; KHÔNG tạo lại
        execution = store.record_reconciliation(
            claim.attempt_id, ctx=ctx,
            readback=readback.model_copy(update={'reconciliation_status': 'NEEDS_MANUAL_CHECK'}),
            expect_action_status=ActionStatus.PARTIAL_SUCCESS, diagnostic=rb_diag or None)

    return outcome('EXECUTED', execution=execution, write_result=write, validation=validation)


def reconcile_attempt(store: ExecutorStore, attempt_id: str, *, read_adapter: ReadAdapterSource,
                      ctx: TraceContext | None = None,
                      fingerprint_fn: FingerprintFn = compute_work_item_fingerprint,
                      timeout_s: float = DEFAULT_READ_TIMEOUT_S, clock: Clock | None = None,
                      clock_skew: timedelta = DEFAULT_CLOCK_SKEW,
                      worker_confirmed_stopped: bool = False) -> Execution:
    """UNKNOWN_RESULT → RECONCILING → reconcile_unknown (CHỈ đọc) → record_reconciliation. Gọi lại được (sau crash,
    hoặc kiểm lại NEEDS_MANUAL_CHECK); mỗi lần là một sự kiện RECONCILED mới (kèm `diagnostic`). Không bao giờ ghi Plane.

    WI-18 (quyết định A, D18): attempt PARTIAL_SUCCESS mà action đang NEEDS_MANUAL_CHECK cũng đối soát lại được — so
    với ĐỦ payload: khớp (vd. người vận hành đã gắn cycle thủ công) → SUCCESS; còn lại → NEEDS_MANUAL_CHECK. Action
    PARTIAL_SUCCESS đã xác nhận bị từ chối: bước thiếu đi qua ProposedAction ATTACH_CYCLE mới + F07/F06.

    Set worker_confirmed_stopped only after an operator has confirmed that the claiming worker has exited.
    This closes its unfinished claim as UNKNOWN_RESULT and resumes read-only reconciliation.

    Exception safety:
    - Chuyển RECONCILING + trace RECONCILING là MỘT transaction (`_begin_reconciliation`): lỗi → rollback, ném lỗi.
    - Đọc Plane lỗi → kết luận NEEDS_MANUAL_CHECK (không suy SUCCESS).
    - `record_reconciliation` (attempt + action + trace + audit, một transaction) lỗi → rollback; action được hoàn
      CÓ ĐIỀU KIỆN về trạng thái trước đó (UNKNOWN_RESULT/NEEDS_MANUAL_CHECK), rồi ném lỗi để caller biết.
    - Fencing (R8): `_begin_reconciliation` cấp token của vòng TRƯỚC khi đọc Plane; commit và hoàn trạng thái đều kiểm
      tra token còn là vòng hiện tại (cùng transaction). Worker vòng cũ không ghi/hoàn được gì vào vòng mới.
    - Recovery contract: nếu process chết giữa begin và record (hoặc chính việc hoàn trạng thái lỗi), action ở
      RECONCILING vẫn hợp lệ để gọi lại `reconcile_attempt`: lần gọi đó THAM GIA vòng hiện tại (cùng token) và commit
      được — không cần worker riêng."""
    clock = clock or _utcnow
    ctx = ctx or new_trace_context()
    existing = store.get_execution(attempt_id)
    if existing is None:
        raise StoreError(ErrorCode.NOT_FOUND, 'không tìm thấy attempt')
    if worker_confirmed_stopped and existing.status == ExecutionAttemptStatus.EXECUTING:
        store.finish_execution(attempt_id, status=ExecutionAttemptStatus.UNKNOWN_RESULT,
                               steps=existing.steps, ctx=ctx, error_code=ErrorCode.UNKNOWN_WRITE_RESULT,
                               safe_message='worker stopped before recording the write result')
    # BẤT BIẾN R9 (ranh giới được hỗ trợ): token `rnd` được cấp NGAY trong transaction mở vòng, TRƯỚC lần đọc Plane
    # duy nhất bên dưới; `rb` chỉ đến từ lần đọc đó; commit/hoàn trạng thái chỉ dùng đúng `rnd`. Hàm không nhận token
    # hay read-back từ caller, và không bao giờ lấy token mới sau khi đọc → không ghép được read-back cũ với token mới.
    execution, before, rnd = store._begin_reconciliation(attempt_id, ctx=ctx)
    try:
        try:
            rb, diag = _reconcile_detail(before, read_adapter=read_adapter, started_at=execution.started_at,
                                         plane_work_item_id=execution.plane_work_item_id,
                                         write_steps=execution.steps, timeout_s=timeout_s,
                                         fingerprint_fn=fingerprint_fn, clock=clock, clock_skew=clock_skew)
        except Exception as exc:  # noqa: BLE001 — đọc lỗi bất ngờ: không kết luận được → NEEDS_MANUAL_CHECK
            logger.warning('F08 đối soát ném %s → NEEDS_MANUAL_CHECK', type(exc).__name__)
            rb = ReadbackResult(confirmed=None, plane_work_item_id=execution.plane_work_item_id, checked_at=clock(),
                                reconciliation_status='NEEDS_MANUAL_CHECK')
            diag = [f'RECONCILE_EXCEPTION:{type(exc).__name__}']
        # CAS + fencing: chỉ ghi nếu action VẪN RECONCILING VÀ vòng của mình vẫn là vòng hiện tại; ngược lại nhận
        # Execution ĐÃ LƯU (của bên thắng / của vòng mới), không ghi gì
        return store._record_reconciliation(attempt_id, readback=rb, ctx=ctx,
                                            expect_action_status=ActionStatus.RECONCILING, round=rnd,
                                            diagnostic=diag)
    except BaseException:
        if before.status != ActionStatus.RECONCILING:
            try:
                store._restore_status_if(before.action_id, before.revision, expected=ActionStatus.RECONCILING,
                                         restore_to=before.status, round=rnd)
            except Exception as exc:  # noqa: BLE001 — RECONCILING vẫn đối soát lại được (recovery contract)
                logger.error('F08 không hoàn được trạng thái sau lỗi đối soát (%s)', type(exc).__name__)
        raise


def reconcile_execution(store: ExecutorStore, *, action_id: str, revision: int, request_fingerprint: str,
                        read_adapter: ReadAdapterSource, ctx: TraceContext | None = None,
                        fingerprint_fn: FingerprintFn = compute_work_item_fingerprint,
                        timeout_s: float = DEFAULT_READ_TIMEOUT_S, clock: Clock | None = None,
                        clock_skew: timedelta = DEFAULT_CLOCK_SKEW) -> Execution:
    """Facade theo Contracts v1.4 §7: reconcile_unknown(action_id, revision, request_fingerprint, Plane read access).

    Tra claim của (action_id, revision); `request_fingerprint` phải khớp ĐÚNG fingerprint đã lưu trước WRITE (cả ở
    claim lẫn attempt) — lệch nghĩa là caller đang đối soát một request khác → StoreError, không đổi gì, không đọc
    Plane. Khớp → `reconcile_attempt` (CHỈ đọc, fencing, CAS như thường)."""
    _check_timeout(timeout_s, 'timeout_s')
    if not isinstance(request_fingerprint, str) or not request_fingerprint:
        raise StoreError(ErrorCode.VALIDATION_FAILED, 'request_fingerprint bắt buộc')
    claim = store.get_claim(action_id, revision)
    if claim is None:
        raise StoreError(ErrorCode.NOT_FOUND, 'không có execution claim cho (action_id, revision)')
    execution = store.get_execution(claim['attempt_id'])
    if (execution is None or claim['request_fingerprint'] != request_fingerprint
            or execution.request_fingerprint != request_fingerprint):
        raise StoreError(ErrorCode.VALIDATION_FAILED, 'request_fingerprint không khớp request đã claim')
    return reconcile_attempt(store, claim['attempt_id'], read_adapter=read_adapter, ctx=ctx,
                             fingerprint_fn=fingerprint_fn, timeout_s=timeout_s, clock=clock, clock_skew=clock_skew)


__all__ = [
    'PlaneReadAdapter', 'WriteAdapter', 'ReadAdapterSource', 'RevalidateFn', 'FingerprintFn', 'ReconciliationStatus',
    'OutcomeKind', 'ExecutionOutcome', 'GuardResult', 'TrustedStateMissing', 'compute_work_item_fingerprint',
    'baseline_approval_checks',
    'check_pre_write', 'read_back', 'reconcile_unknown', 'reconcile_attempt', 'reconcile_execution',
    'execute_approved_action',
    'new_trace_context', 'DEFAULT_WRITE_TIMEOUT_S', 'DEFAULT_READ_TIMEOUT_S',
]
