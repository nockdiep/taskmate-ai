"""F08 MOCK — Executor deterministic ghi vào MockPlaneStore (không có token thật, không gọi mạng).

Hành vi theo §8 / D18:
- Claim theo (action_id, revision): gọi lại không ghi lần hai, trả Execution cũ.
- Chỉ nhận action APPROVED có Approval APPROVE khớp hash/revision, chưa dùng, chưa hết hạn → nếu không: chặn,
  KHÔNG gọi write.
- CREATE + Cycle = 2 bước; bước 2 lỗi → PARTIAL_SUCCESS, giữ Plane ID, không tạo lại.
- Timeout sau khi ghi → đối soát theo client_ref (action_id); KHÔNG blind retry CREATE. Không đối soát được →
  UNKNOWN_RESULT / NEEDS_MANUAL_CHECK.
- Read-back sau ghi để xác nhận.
WRITE token thật chỉ đọc qua executor.credentials trong process executor — bản mock này không đọc token.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime

from shared.hashing import canonical_json, sha256_hex
from shared.models import (
    ActionStatus,
    Approval,
    CreateWorkItemPayload,
    ErrorCode,
    Execution,
    ExecutionAttemptStatus,
    ExecutionStep,
    Operation,
    ProposedAction,
    ReadbackResult,
    ReviewDecision,
)

from .mock_plane import MockPlaneReader, MockPlaneWriter, PlaneToolError, WriteTimeout


class ExecutionBlocked(Exception):
    """Không đủ điều kiện ghi — không có lời gọi write nào được thực hiện."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        self.code = code
        super().__init__(message)


ATTEMPT_TO_ACTION_STATUS = {
    ExecutionAttemptStatus.SUCCESS: ActionStatus.SUCCESS,
    ExecutionAttemptStatus.PARTIAL_SUCCESS: ActionStatus.PARTIAL_SUCCESS,
    ExecutionAttemptStatus.UNKNOWN_RESULT: ActionStatus.UNKNOWN_RESULT,
    ExecutionAttemptStatus.FAILED: ActionStatus.FAILED,
}


def _fingerprint(item, criteria) -> str:
    return sha256_hex(canonical_json({'title': item.title, 'acceptance_criteria': criteria,
                                      'assignee_ids': sorted(item.assignee_ids),
                                      'cycle_id': item.cycle_id, 'priority': item.priority.value if item.priority else None,
                                      'due_date': item.due_date.isoformat() if item.due_date else None}))


class MockExecutor:
    def __init__(self, writer: MockPlaneWriter, reader: MockPlaneReader) -> None:
        self._w = writer
        self._r = reader
        self._lock = threading.Lock()
        self._claims: dict[tuple[str, int], Execution] = {}

    def execution_for(self, action_id: str, revision: int) -> Execution | None:
        return self._claims.get((action_id, revision))

    def execute(self, action: ProposedAction, approval: Approval, *, now: datetime) -> Execution:
        self._check(action, approval, now)
        key = (action.action_id, action.revision)
        with self._lock:
            if key in self._claims:                       # đã claim: không ghi lại
                return self._claims[key]
            fp = sha256_hex(canonical_json({'action_id': action.action_id, 'revision': action.revision,
                                            'payload_hash': action.payload_hash}))
            ex = self._run(action, approval, fp, now)
            self._claims[key] = ex
            return ex

    def _check(self, action: ProposedAction, approval: Approval, now: datetime) -> None:
        if action.status != ActionStatus.APPROVED:
            raise ExecutionBlocked(ErrorCode.APPROVAL_INVALID, 'Action chưa ở trạng thái APPROVED.')
        bad = (approval.decision != ReviewDecision.APPROVE or approval.action_id != action.action_id
               or approval.revision != action.revision or approval.reviewed_payload_hash != action.payload_hash
               or not action.hash_is_valid() or approval.consumed_at is not None
               or approval.invalidated_at is not None or approval.expires_at is None or now >= approval.expires_at)
        if bad:
            raise ExecutionBlocked(ErrorCode.APPROVAL_INVALID, 'Không có approval hợp lệ cho đúng hash/revision.')
        if action.operation != Operation.CREATE_WORK_ITEM:
            raise ExecutionBlocked(ErrorCode.VALIDATION_FAILED, 'Executor mock hiện chỉ hỗ trợ CREATE_WORK_ITEM.')

    def _run(self, action: ProposedAction, approval: Approval, fp: str, now: datetime) -> Execution:
        p: CreateWorkItemPayload = action.payload
        pid = action.project_id
        steps: list[ExecutionStep] = []
        create_payload = p.model_copy(update={'cycle_id': None})      # D18: Cycle là bước riêng
        wid: str | None = None
        try:
            wid = self._w.create_work_item(pid, create_payload, client_ref=action.action_id)
            steps.append(ExecutionStep(step='CREATE', status='SUCCESS'))
        except WriteTimeout:
            wid = self._w.find_by_client_ref(pid, action.action_id)   # đối soát, KHÔNG gọi create lần hai
            if wid is None:
                steps.append(ExecutionStep(step='CREATE', status='UNKNOWN', error_code=ErrorCode.UNKNOWN_WRITE_RESULT))
                return self._done(action, approval, fp, now, ExecutionAttemptStatus.UNKNOWN_RESULT, steps, None,
                                  ReadbackResult(confirmed=None, checked_at=now,
                                                 reconciliation_status='NEEDS_MANUAL_CHECK'),
                                  ErrorCode.UNKNOWN_WRITE_RESULT)
            steps.append(ExecutionStep(step='CREATE', status='SUCCESS'))
        except PlaneToolError as e:
            steps.append(ExecutionStep(step='CREATE', status='FAILED', error_code=e.code))
            return self._done(action, approval, fp, now, ExecutionAttemptStatus.FAILED, steps, None, None, e.code)

        status, err = ExecutionAttemptStatus.SUCCESS, None
        if p.cycle_id:
            try:
                self._w.attach_cycle(pid, wid, p.cycle_id)
                steps.append(ExecutionStep(step='ATTACH_CYCLE', status='SUCCESS'))
            except PlaneToolError as e:
                steps.append(ExecutionStep(step='ATTACH_CYCLE', status='FAILED', error_code=e.code))
                status, err = ExecutionAttemptStatus.PARTIAL_SUCCESS, e.code

        item, criteria = self._r.read_back(pid, wid)
        # Read-back so MỌI trường của payload đã duyệt (kể cả mô tả và tiêu chí chấp nhận): lệch bất kỳ trường
        # nào → không xác nhận, không báo SUCCESS.
        confirmed = item is not None and item.title == p.title and item.description == p.description and \
            criteria == list(p.acceptance_criteria or []) and \
            item.priority == p.priority and item.due_date == p.due_date and \
            sorted(item.label_ids) == sorted(p.label_ids or []) and \
            sorted(item.assignee_ids) == sorted(p.assignee_ids or []) and \
            (item.cycle_id == p.cycle_id or status == ExecutionAttemptStatus.PARTIAL_SUCCESS)
        steps.append(ExecutionStep(step='READBACK', status='SUCCESS' if confirmed else 'FAILED'))
        readback = ReadbackResult(confirmed=confirmed, plane_work_item_id=wid, checked_at=now,
                                  observed_fingerprint=_fingerprint(item, criteria) if item else None,
                                  reconciliation_status='SUCCESS' if confirmed else 'NEEDS_MANUAL_CHECK')
        if not confirmed and status == ExecutionAttemptStatus.SUCCESS:
            status, err = ExecutionAttemptStatus.UNKNOWN_RESULT, ErrorCode.UNKNOWN_WRITE_RESULT
        return self._done(action, approval, fp, now, status, steps, wid, readback, err)

    @staticmethod
    def _done(action, approval, fp, now, status, steps, wid, readback, err) -> Execution:
        return Execution(action_id=action.action_id, revision=action.revision, approval_id=approval.approval_id,
                         attempt_id=f'att-{uuid.uuid4().hex[:12]}', status=status, request_fingerprint=fp,
                         adapter='ui-mock',
                         steps=steps, plane_work_item_id=wid, readback=readback, error_code=err,
                         started_at=now, finished_at=now)
