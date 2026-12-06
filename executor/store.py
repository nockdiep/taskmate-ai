"""WI-14 (F08) — SQLite store: actions, approvals, execution claims, executions, trace, audit.

Chỉ dùng thư viện chuẩn `sqlite3`. Một ExecutorStore = một connection (isolation_level=None, tự quản transaction);
nhiều process/thread dùng CÙNG file DB được tuần tự hóa bằng `BEGIN IMMEDIATE` + busy_timeout.

Bất biến chống ghi đúp (SPEC §9, D3; Contracts F07-APPROVAL-001 "đã dùng"):
- `execution_claims` có UNIQUE(action_id, revision) và UNIQUE(approval_id): mỗi revision chỉ được thực thi MỘT lần.
- `claim_execution()` trong MỘT transaction BEGIN IMMEDIATE: kiểm tra claim chưa có + approval hợp lệ và
  consumed_at IS NULL → INSERT claim → UPDATE approvals.consumed_at → tạo Execution(EXECUTING) → trace + audit.
  Chỉ SAU KHI commit, F08 mới được gọi API ghi Plane. Trùng → DuplicateExecutionError, không ghi gì.
- RETRY_ALLOWED sau đối soát KHÔNG mở lại revision cũ: retry cần revision mới + approval mới (qua F07/F06).
- Index duy nhất một-approval-đã-consume cho mỗi (action_id, revision); trigger chặn consumed_at bị đổi/xóa.
- trace_events, audit_events, execution_claims là append-only (trigger chặn UPDATE/DELETE).
- trace_events.event_id là PRIMARY KEY: ghi lại cùng sự kiện (cùng event_id, cùng nội dung) là no-op.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator

from shared.errors import PolicyRuleId, default_retryable
from shared.hashing import canonical_json, sha256_hex
from shared.models import (
    ActionStatus,
    Approval,
    AuditEvent,
    ContractError,
    ErrorCode,
    EventEnvelope,
    EventType,
    Execution,
    ExecutionAttemptStatus,
    ExecutionStep,
    ProposedAction,
    ReadbackResult,
    ReviewDecision,
)

DB_SCHEMA_VERSION = 2  # v2: reconciliation_rounds (fencing token, WI-14 R8)
DEFAULT_ACTOR_REF = 'system:f08-executor'

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS actions (
    action_id    TEXT    NOT NULL,
    revision     INTEGER NOT NULL CHECK (revision >= 1),
    project_id   TEXT    NOT NULL,
    operation    TEXT    NOT NULL,
    payload_hash TEXT    NOT NULL,
    status       TEXT    NOT NULL,
    data         TEXT    NOT NULL,
    created_at   TEXT    NOT NULL,
    updated_at   TEXT    NOT NULL,
    PRIMARY KEY (action_id, revision)
);

CREATE TABLE IF NOT EXISTS approvals (
    approval_id           TEXT    PRIMARY KEY,
    action_id             TEXT    NOT NULL,
    revision              INTEGER NOT NULL,
    project_id            TEXT    NOT NULL,
    operation             TEXT    NOT NULL,
    decision              TEXT    NOT NULL,
    reviewed_payload_hash TEXT    NOT NULL,
    actor_id              TEXT    NOT NULL,
    decided_at            TEXT    NOT NULL,
    expires_at            TEXT,
    consumed_at           TEXT,
    invalidated_at        TEXT,
    data                  TEXT    NOT NULL,
    FOREIGN KEY (action_id, revision) REFERENCES actions (action_id, revision)
);
CREATE INDEX IF NOT EXISTS ix_approvals_action ON approvals (action_id, revision);
CREATE UNIQUE INDEX IF NOT EXISTS ux_approvals_one_consumed
    ON approvals (action_id, revision) WHERE consumed_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS execution_claims (
    attempt_id          TEXT    PRIMARY KEY,
    action_id           TEXT    NOT NULL,
    revision            INTEGER NOT NULL,
    approval_id         TEXT    NOT NULL UNIQUE REFERENCES approvals (approval_id),
    request_fingerprint TEXT    NOT NULL,
    payload_hash        TEXT    NOT NULL,
    claimed_at          TEXT    NOT NULL,
    UNIQUE (action_id, revision),
    FOREIGN KEY (action_id, revision) REFERENCES actions (action_id, revision)
);

CREATE TABLE IF NOT EXISTS executions (
    attempt_id          TEXT    PRIMARY KEY REFERENCES execution_claims (attempt_id),
    action_id           TEXT    NOT NULL,
    revision            INTEGER NOT NULL,
    approval_id         TEXT    NOT NULL,
    status              TEXT    NOT NULL,
    request_fingerprint TEXT    NOT NULL,
    plane_work_item_id  TEXT,
    error_code          TEXT,
    started_at          TEXT    NOT NULL,
    finished_at         TEXT,
    data                TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_executions_action ON executions (action_id, revision);

CREATE TABLE IF NOT EXISTS trace_events (
    event_id    TEXT PRIMARY KEY,
    event_type  TEXT NOT NULL,
    occurred_at TEXT NOT NULL,
    trace_id    TEXT NOT NULL,
    run_id      TEXT NOT NULL,
    action_id   TEXT,
    project_id  TEXT,
    data        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_trace_action ON trace_events (action_id, occurred_at);

CREATE TABLE IF NOT EXISTS audit_events (
    audit_id           TEXT    PRIMARY KEY,
    event_id           TEXT    NOT NULL,
    action_id          TEXT,
    revision           INTEGER,
    actor_ref          TEXT    NOT NULL,
    event_type         TEXT    NOT NULL,
    before_fingerprint TEXT,
    after_fingerprint  TEXT,
    result             TEXT    NOT NULL,
    occurred_at        TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_action ON audit_events (action_id, revision, occurred_at);

-- v2 (WI-14 R8): fencing token cho vòng đối soát. Append-only; vòng hiện tại = generation lớn nhất của
-- (action_id, revision). PRIMARY KEY + generation đơn điệu → token không bao giờ tái sử dụng.
CREATE TABLE IF NOT EXISTS reconciliation_rounds (
    action_id  TEXT    NOT NULL,
    revision   INTEGER NOT NULL,
    generation INTEGER NOT NULL CHECK (generation >= 1),
    round_id   TEXT    NOT NULL UNIQUE,
    attempt_id TEXT    NOT NULL REFERENCES executions (attempt_id),
    started_at TEXT    NOT NULL,
    PRIMARY KEY (action_id, revision, generation),
    FOREIGN KEY (action_id, revision) REFERENCES actions (action_id, revision)
);
CREATE TRIGGER IF NOT EXISTS trg_rounds_no_update BEFORE UPDATE ON reconciliation_rounds
BEGIN SELECT RAISE(ABORT, 'reconciliation_rounds is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_rounds_no_delete BEFORE DELETE ON reconciliation_rounds
BEGIN SELECT RAISE(ABORT, 'reconciliation_rounds is append-only'); END;

CREATE TRIGGER IF NOT EXISTS trg_approvals_consume_once
BEFORE UPDATE OF consumed_at ON approvals
WHEN OLD.consumed_at IS NOT NULL
BEGIN SELECT RAISE(ABORT, 'approval already consumed'); END;

CREATE TRIGGER IF NOT EXISTS trg_claims_no_update BEFORE UPDATE ON execution_claims
BEGIN SELECT RAISE(ABORT, 'execution_claims is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_claims_no_delete BEFORE DELETE ON execution_claims
BEGIN SELECT RAISE(ABORT, 'execution_claims is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_trace_no_update BEFORE UPDATE ON trace_events
BEGIN SELECT RAISE(ABORT, 'trace_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_trace_no_delete BEFORE DELETE ON trace_events
BEGIN SELECT RAISE(ABORT, 'trace_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_audit_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END;
"""


class AuditType(str, Enum):
    APPROVAL_CONSUMED = 'APPROVAL_CONSUMED'
    EXECUTION_STARTED = 'EXECUTION_STARTED'
    EXECUTION_FINISHED = 'EXECUTION_FINISHED'
    RECONCILED = 'RECONCILED'


_FINAL_TO_ACTION_STATUS = {
    ExecutionAttemptStatus.SUCCESS: ActionStatus.SUCCESS,
    ExecutionAttemptStatus.PARTIAL_SUCCESS: ActionStatus.PARTIAL_SUCCESS,
    ExecutionAttemptStatus.UNKNOWN_RESULT: ActionStatus.UNKNOWN_RESULT,
    ExecutionAttemptStatus.FAILED: ActionStatus.FAILED,
}
_REOPENABLE_ACTION_STATUSES = frozenset({ActionStatus.RETRY_ALLOWED.value, ActionStatus.FAILED.value})
"""Trạng thái của một revision ĐÃ claim cho phép revision mới cùng action_id được claim: chứng minh chưa ghi gì."""
_RECONCILABLE_ACTION_STATUSES = frozenset({ActionStatus.UNKNOWN_RESULT, ActionStatus.RECONCILING,
                                           ActionStatus.NEEDS_MANUAL_CHECK})
_RECONCILABLE_PARTIAL_ACTION_STATUSES = frozenset({ActionStatus.NEEDS_MANUAL_CHECK, ActionStatus.RECONCILING})
"""WI-18 (quyết định A, D18): attempt PARTIAL_SUCCESS chỉ được đối soát lại khi action đang NEEDS_MANUAL_CHECK (read-back
lệch phần đã ghi) — hoặc RECONCILING (tham gia lại vòng sau crash). Action PARTIAL_SUCCESS đã xác nhận thì KHÔNG: bước
thiếu (ATTACH_CYCLE) phải đi qua ProposedAction mới + F07/F06, F08 không tự sinh proposal."""
_RECONCILE_TO_ACTION_STATUS = {
    'SUCCESS': ActionStatus.SUCCESS,
    'RETRY_ALLOWED': ActionStatus.RETRY_ALLOWED,
    'NEEDS_MANUAL_CHECK': ActionStatus.NEEDS_MANUAL_CHECK,
}


# ============================================================================ lỗi

class StoreError(Exception):
    """Lỗi store đã chuẩn hóa; message an toàn (không chứa payload, token)."""

    def __init__(self, code: ErrorCode, safe_message: str, *, policy_rule_id: str | None = None):
        super().__init__(f'{code.value}: {safe_message}')
        self.code = code
        self.safe_message = safe_message
        self.policy_rule_id = policy_rule_id

    def to_contract_error(self) -> ContractError:
        return ContractError(code=self.code, safe_message=self.safe_message, policy_rule_id=self.policy_rule_id,
                             retryable=default_retryable(self.code, is_write=True))


class ClaimRejectedError(StoreError):
    """Không được thực thi: approval/action không hợp lệ. Chưa ghi gì vào DB."""


class DuplicateExecutionError(ClaimRejectedError):
    """(action_id, revision) đã được claim hoặc approval đã consume — chặn ghi đúp."""


def _reject(msg: str) -> ClaimRejectedError:
    return ClaimRejectedError(ErrorCode.APPROVAL_INVALID, msg, policy_rule_id=PolicyRuleId.APPROVAL_001.value)


def _duplicate(msg: str) -> DuplicateExecutionError:
    return DuplicateExecutionError(ErrorCode.APPROVAL_INVALID, msg, policy_rule_id=PolicyRuleId.APPROVAL_001.value)


# ============================================================================ tiện ích

@dataclass(frozen=True)
class TraceContext:
    trace_id: str
    run_id: str
    actor_ref: str = DEFAULT_ACTOR_REF
    thread_id: str | None = None


@dataclass(frozen=True)
class ReconcileRound:
    """Fencing token của MỘT vòng đối soát, do `_begin_reconciliation` cấp trong transaction mở vòng. NỘI BỘ executor.
    Hợp lệ khi và chỉ khi trùng nguyên bộ (kể cả round_id ngẫu nhiên) với vòng hiện tại trong DB."""

    action_id: str
    revision: int
    generation: int
    round_id: str
    attempt_id: str


@dataclass(frozen=True)
class ExecutionClaim:
    """Kết quả claim đã COMMIT. Chỉ khi có đối tượng này F08 mới được gọi API ghi."""

    attempt_id: str
    action: ProposedAction
    approval: Approval
    request_fingerprint: str
    claimed_at: datetime
    execution: Execution


def _ts(dt: datetime) -> str:
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError('datetime phải có múi giờ')
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def compute_request_fingerprint(action: ProposedAction, approval_id: str) -> str:
    """SHA-256(JCS) của đúng thứ sẽ được ghi: action/revision/project/operation/payload_hash + approval."""
    doc = {
        'action_id': action.action_id, 'approval_id': approval_id, 'operation': action.operation.value,
        'payload_hash': action.payload_hash, 'project_id': action.project_id, 'revision': action.revision,
    }
    return sha256_hex(canonical_json(doc))


# ============================================================================ store

class ExecutorStore:
    def __init__(self, path: str | Path = ':memory:', *, clock: Callable[[], datetime] | None = None,
                 busy_timeout_s: float = 5.0):
        self.path = str(path)
        self._conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False,
                                     timeout=busy_timeout_s)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute('PRAGMA foreign_keys = ON')
        self._conn.execute(f'PRAGMA busy_timeout = {int(busy_timeout_s * 1000)}')
        if self.path != ':memory:' and not self.path.startswith('file::memory:'):
            self._enable_wal(busy_timeout_s)
        self._lock = threading.RLock()
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self.init_schema()

    def _enable_wal(self, busy_timeout_s: float) -> None:
        """Đổi sang WAL có retry: SQLite KHÔNG luôn gọi busy handler khi đổi journal_mode, nên nhiều process mở
        cùng một file DB mới cùng lúc có thể nhận 'database is locked' ngay lập tức dù đã đặt busy_timeout."""
        deadline = time.monotonic() + busy_timeout_s
        delay = 0.005
        while True:
            try:
                mode = self._conn.execute('PRAGMA journal_mode').fetchone()[0]
                if str(mode).lower() != 'wal':
                    self._conn.execute('PRAGMA journal_mode = WAL')
                return
            except sqlite3.OperationalError as exc:
                if 'locked' not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(delay)
                delay = min(delay * 2, 0.1)

    @classmethod
    def from_settings(cls, **kwargs: Any) -> 'ExecutorStore':
        from shared.config import load_settings

        path = Path(load_settings().sqlite_db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        return cls(path, **kwargs)

    def init_schema(self) -> None:
        """Tạo schema / migrate DB cũ. Migration chỉ CỘNG thêm (v1 → v2: bảng reconciliation_rounds + trigger,
        tạo bằng IF NOT EXISTS) — không ALTER/DROP, không đụng dữ liệu cũ; chạy lại nhiều lần an toàn."""
        with self._lock:
            self._conn.executescript(SCHEMA_SQL)
            self._conn.execute(
                'INSERT INTO schema_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value'
                ' WHERE CAST(schema_meta.value AS INTEGER) < CAST(excluded.value AS INTEGER)',
                ('db_schema_version', str(DB_SCHEMA_VERSION)))

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> 'ExecutorStore':
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _now(self) -> datetime:
        now = self._clock()
        _ts(now)  # bắt clock trả datetime không múi giờ
        return now.astimezone(timezone.utc)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """BEGIN IMMEDIATE: giữ write lock từ đầu → hai process không thể cùng qua bước kiểm tra."""
        with self._lock:
            if self._conn.in_transaction:
                raise RuntimeError('không hỗ trợ transaction lồng nhau')
            self._conn.execute('BEGIN IMMEDIATE')
            try:
                yield self._conn
                self._conn.execute('COMMIT')
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute('ROLLBACK')
                raise

    # ------------------------------------------------------------------ actions / approvals

    def save_action(self, action: ProposedAction) -> None:
        """Lưu MỘT revision. Revision bất biến: lưu lại y hệt → no-op; khác nội dung → lỗi."""
        if not action.hash_is_valid():
            raise StoreError(ErrorCode.VALIDATION_FAILED, 'payload_hash không khớp nội dung action')
        data = action.model_dump_json()
        now = _ts(self._now())
        with self.transaction() as db:
            row = db.execute('SELECT payload_hash, project_id, operation FROM actions WHERE action_id=? AND revision=?',
                             (action.action_id, action.revision)).fetchone()
            if row is not None:
                if (row['payload_hash'], row['project_id'], row['operation']) != (
                        action.payload_hash, action.project_id, action.operation.value):
                    raise StoreError(ErrorCode.VALIDATION_FAILED, 'revision đã tồn tại với nội dung khác')
                return
            db.execute('INSERT INTO actions (action_id, revision, project_id, operation, payload_hash, status, data,'
                       ' created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                       (action.action_id, action.revision, action.project_id, action.operation.value,
                        action.payload_hash, action.status.value, data, now, now))

    def set_action_status(self, action_id: str, revision: int, status: ActionStatus) -> None:
        with self.transaction() as db:
            self._set_action_status(db, action_id, revision, status)

    def _set_action_status(self, db: sqlite3.Connection, action_id: str, revision: int, status: ActionStatus) -> None:
        cur = db.execute('UPDATE actions SET status=?, updated_at=? WHERE action_id=? AND revision=?',
                         (ActionStatus(status).value, _ts(self._now()), action_id, revision))
        if cur.rowcount != 1:
            raise StoreError(ErrorCode.NOT_FOUND, 'không tìm thấy action/revision')

    def invalidate_if_unclaimed(self, action_id: str, revision: int, status: ActionStatus) -> ActionStatus | None:
        """NGUYÊN TỬ: revision đang APPROVED và chưa claim → `status` (INVALIDATED/EXPIRED); INVALIDATED còn đặt
        approvals.invalidated_at (D20) cho approval chưa dùng. Đã claim / không còn APPROVED → None, không đổi gì
        (không bao giờ ghi đè EXECUTING/SUCCESS của một request khác đang hoặc đã thực thi)."""
        status = ActionStatus(status)
        if status not in (ActionStatus.INVALIDATED, ActionStatus.EXPIRED):
            raise ValueError('chỉ chuyển sang INVALIDATED hoặc EXPIRED')
        now_s = _ts(self._now())
        with self.transaction() as db:
            row = db.execute('SELECT status FROM actions WHERE action_id=? AND revision=?',
                             (action_id, revision)).fetchone()
            if row is None or row['status'] != ActionStatus.APPROVED.value:
                return None
            if db.execute('SELECT 1 FROM execution_claims WHERE action_id=? AND revision=?',
                          (action_id, revision)).fetchone():
                return None
            self._set_action_status(db, action_id, revision, status)
            if status == ActionStatus.INVALIDATED:
                db.execute('UPDATE approvals SET invalidated_at=? WHERE action_id=? AND revision=?'
                           ' AND consumed_at IS NULL AND invalidated_at IS NULL', (now_s, action_id, revision))
        return status

    def get_action(self, action_id: str, revision: int) -> ProposedAction | None:
        with self._lock:
            row = self._conn.execute('SELECT data, status FROM actions WHERE action_id=? AND revision=?',
                                     (action_id, revision)).fetchone()
        return None if row is None else self._action_from_row(row)

    @staticmethod
    def _action_from_row(row: sqlite3.Row) -> ProposedAction:
        return ProposedAction.model_validate({**json.loads(row['data']), 'status': row['status']})

    def save_approval(self, approval: Approval) -> None:
        """Lưu quyết định review. consumed_at chỉ được đặt bởi claim_execution()."""
        if approval.consumed_at is not None:
            raise StoreError(ErrorCode.APPROVAL_INVALID, 'approval mới không được mang consumed_at',
                             policy_rule_id=PolicyRuleId.APPROVAL_001.value)
        data = approval.model_dump_json()
        a = approval.model_dump(mode='json')
        with self.transaction() as db:
            row = db.execute('SELECT data FROM approvals WHERE approval_id=?', (approval.approval_id,)).fetchone()
            if row is not None:
                if json.loads(row['data']) != json.loads(data):
                    raise StoreError(ErrorCode.APPROVAL_INVALID, 'approval_id đã tồn tại với nội dung khác',
                                     policy_rule_id=PolicyRuleId.APPROVAL_001.value)
                return
            try:
                db.execute('INSERT INTO approvals (approval_id, action_id, revision, project_id, operation, decision,'
                           ' reviewed_payload_hash, actor_id, decided_at, expires_at, consumed_at, invalidated_at,'
                           ' data) VALUES (?,?,?,?,?,?,?,?,?,?,NULL,?,?)',
                           (a['approval_id'], a['action_id'], a['revision'], a['project_id'], a['operation'],
                            a['decision'], a['reviewed_payload_hash'], a['actor_id'], a['decided_at'],
                            a['expires_at'], a['invalidated_at'], data))
            except sqlite3.IntegrityError as exc:
                raise StoreError(ErrorCode.NOT_FOUND, 'approval trỏ tới action/revision chưa lưu') from exc

    def get_approval(self, approval_id: str) -> Approval | None:
        with self._lock:
            row = self._conn.execute('SELECT data, consumed_at, invalidated_at FROM approvals WHERE approval_id=?',
                                     (approval_id,)).fetchone()
        return None if row is None else self._approval_from_row(row)

    @staticmethod
    def _approval_from_row(row: sqlite3.Row) -> Approval:
        return Approval.model_validate({**json.loads(row['data']), 'consumed_at': row['consumed_at'],
                                        'invalidated_at': row['invalidated_at']})

    # ------------------------------------------------------------------ claim (nguyên tử)

    def claim_execution(self, *, action_id: str, revision: int, approval_id: str, ctx: TraceContext,
                        attempt_id: str | None = None, request_fingerprint: str | None = None,
                        adapter: str | None = None) -> ExecutionClaim:
        """Giành quyền thực thi (action_id, revision) — MỘT transaction BEGIN IMMEDIATE.

        Thành công: claim + approvals.consumed_at + Execution(EXECUTING) + action EXECUTING + trace + audit
        (APPROVAL_CONSUMED, EXECUTION_STARTED) đã commit cùng nhau. Lỗi bất kỳ → rollback toàn bộ, không ghi gì.
        """
        attempt_id = attempt_id or f'att-{uuid.uuid4()}'
        try:
            with self.transaction() as db:
                # PR-3: thời điểm hiệu lực lấy SAU khi BEGIN IMMEDIATE giành được write lock — chờ lock lâu không được
                # làm approval đã hết hạn vẫn qua kiểm tra expiry; dùng chung cho claimed_at/consumed_at/started_at.
                now = self._now()
                now_s = _ts(now)
                if db.execute('SELECT 1 FROM execution_claims WHERE action_id=? AND revision=?',
                              (action_id, revision)).fetchone():
                    raise _duplicate('(action_id, revision) đã được thực thi — chặn ghi đúp')

                arow = db.execute('SELECT data, status FROM actions WHERE action_id=? AND revision=?',
                                  (action_id, revision)).fetchone()
                if arow is None:
                    raise _reject('không tìm thấy action/revision')
                action = self._action_from_row(arow)
                if action.status != ActionStatus.APPROVED:
                    raise _reject(f'action không ở trạng thái APPROVED ({action.status.value})')
                if not action.hash_is_valid():
                    raise _reject('payload_hash của action không khớp nội dung')
                # action_id là khóa nghiệp vụ (SPEC §8): revision khác chỉ được thực thi khi mọi revision đã claim
                # trước đó kết thúc mà CHẮC CHẮN chưa ghi gì (RETRY_ALLOWED sau đối soát, hoặc FAILED dứt khoát).
                for other in db.execute(
                        'SELECT a.revision, a.status FROM execution_claims c JOIN actions a'
                        ' ON a.action_id = c.action_id AND a.revision = c.revision'
                        ' WHERE c.action_id=? AND c.revision<>?', (action_id, revision)).fetchall():
                    if other['status'] not in _REOPENABLE_ACTION_STATUSES:
                        raise _duplicate(f'revision {other["revision"]} của action này đã/đang thực thi '
                                         f'({other["status"]}) — chặn ghi đúp')

                prow = db.execute('SELECT data, consumed_at, invalidated_at FROM approvals WHERE approval_id=?',
                                  (approval_id,)).fetchone()
                if prow is None:
                    raise _reject('không tìm thấy approval')
                approval = self._approval_from_row(prow)
                if approval.consumed_at is not None:
                    raise _duplicate('approval đã được sử dụng')
                self._check_approval(approval, action, now)

                fingerprint = request_fingerprint or compute_request_fingerprint(action, approval_id)
                try:
                    db.execute('INSERT INTO execution_claims (attempt_id, action_id, revision, approval_id,'
                               ' request_fingerprint, payload_hash, claimed_at) VALUES (?,?,?,?,?,?,?)',
                               (attempt_id, action_id, revision, approval_id, fingerprint, action.payload_hash, now_s))
                except sqlite3.IntegrityError as exc:  # phòng thủ: UNIQUE(action_id, revision)/approval_id/attempt_id
                    raise _duplicate('claim trùng (action_id, revision) hoặc approval/attempt') from exc
                cur = db.execute('UPDATE approvals SET consumed_at=? WHERE approval_id=? AND consumed_at IS NULL',
                                 (now_s, approval_id))
                if cur.rowcount != 1:
                    raise _duplicate('approval đã được sử dụng')
                self._set_action_status(db, action_id, revision, ActionStatus.EXECUTING)

                execution = Execution(action_id=action_id, revision=revision, approval_id=approval_id,
                                      attempt_id=attempt_id, status=ExecutionAttemptStatus.EXECUTING,
                                      request_fingerprint=fingerprint, started_at=now, adapter=adapter)
                self._insert_execution(db, execution)

                event = self._event(f'f08:{attempt_id}:claimed', now, ctx, action, {
                    'phase': 'CLAIMED', 'attempt_id': attempt_id, 'revision': revision, 'approval_id': approval_id,
                    'operation': action.operation.value, 'request_fingerprint': fingerprint,
                    'status': ExecutionAttemptStatus.EXECUTING.value,
                    'adapter': execution.adapter,
                })
                self._insert_trace(db, event)
                for kind, result in ((AuditType.APPROVAL_CONSUMED, 'CONSUMED'),
                                     (AuditType.EXECUTION_STARTED, ExecutionAttemptStatus.EXECUTING.value)):
                    self._insert_audit(db, AuditEvent(
                        audit_id=f'audit:{attempt_id}:{kind.value}', event_id=event.event_id, action_id=action_id,
                        revision=revision, actor_ref=ctx.actor_ref, event_type=kind.value,
                        before_fingerprint=action.before_state_fingerprint, result=result, occurred_at=now))
        except sqlite3.IntegrityError as exc:
            raise StoreError(ErrorCode.VALIDATION_FAILED, 'vi phạm ràng buộc DB khi claim') from exc

        approval = approval.model_copy(update={'consumed_at': now})
        action = action.model_copy(update={'status': ActionStatus.EXECUTING})
        return ExecutionClaim(attempt_id=attempt_id, action=action, approval=approval,
                              request_fingerprint=fingerprint, claimed_at=now, execution=execution)

    @staticmethod
    def _check_approval(approval: Approval, action: ProposedAction, now: datetime) -> None:
        if approval.decision != ReviewDecision.APPROVE:
            raise _reject('approval không phải APPROVE')
        if approval.invalidated_at is not None:
            raise _reject('approval đã bị vô hiệu')
        if approval.expires_at is not None and now >= approval.expires_at:
            raise _reject('approval đã hết hạn')
        if (approval.action_id, approval.revision) != (action.action_id, action.revision):
            raise _reject('approval không thuộc action/revision này')
        if approval.project_id != action.project_id or approval.operation != action.operation:
            raise _reject('approval lệch project/operation')
        if approval.reviewed_payload_hash != action.payload_hash:
            raise _reject('reviewed_payload_hash khác payload_hash của action')
        if not approval.permission_snapshot.allowed:
            raise _reject('permission_snapshot không cho phép')

    # ------------------------------------------------------------------ execution

    @staticmethod
    def _insert_execution(db: sqlite3.Connection, e: Execution) -> None:
        d = e.model_dump(mode='json')
        db.execute('INSERT INTO executions (attempt_id, action_id, revision, approval_id, status, request_fingerprint,'
                   ' plane_work_item_id, error_code, started_at, finished_at, data) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                   (d['attempt_id'], d['action_id'], d['revision'], d['approval_id'], d['status'],
                    d['request_fingerprint'], d['plane_work_item_id'], d['error_code'], d['started_at'],
                    d['finished_at'], e.model_dump_json()))

    @staticmethod
    def _update_execution(db: sqlite3.Connection, e: Execution, *, expect_status: str | None) -> None:
        d = e.model_dump(mode='json')
        sql = ('UPDATE executions SET status=?, plane_work_item_id=?, error_code=?, finished_at=?, data=?'
               ' WHERE attempt_id=?')
        args: list[Any] = [d['status'], d['plane_work_item_id'], d['error_code'], d['finished_at'],
                           e.model_dump_json(), d['attempt_id']]
        if expect_status is not None:
            sql += ' AND status=?'
            args.append(expect_status)
        if db.execute(sql, args).rowcount != 1:
            raise StoreError(ErrorCode.VALIDATION_FAILED, 'attempt không ở trạng thái mong đợi (đã kết thúc?)')

    def get_execution(self, attempt_id: str) -> Execution | None:
        with self._lock:
            row = self._conn.execute('SELECT data FROM executions WHERE attempt_id=?', (attempt_id,)).fetchone()
        return None if row is None else Execution.model_validate_json(row['data'])

    def list_executions(self, action_id: str, revision: int | None = None) -> list[Execution]:
        sql, args = 'SELECT data FROM executions WHERE action_id=?', [action_id]
        if revision is not None:
            sql += ' AND revision=?'
            args.append(revision)
        with self._lock:
            rows = self._conn.execute(sql + ' ORDER BY started_at, attempt_id', args).fetchall()
        return [Execution.model_validate_json(r['data']) for r in rows]

    def get_claim(self, action_id: str, revision: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute('SELECT * FROM execution_claims WHERE action_id=? AND revision=?',
                                     (action_id, revision)).fetchone()
        return None if row is None else dict(row)

    def finish_execution(self, attempt_id: str, *, status: ExecutionAttemptStatus, steps: list[ExecutionStep],
                         ctx: TraceContext, plane_work_item_id: str | None = None,
                         error_code: ErrorCode | None = None, readback: ReadbackResult | None = None,
                         safe_message: str | None = None) -> Execution:
        """Đóng attempt EXECUTING với kết quả cuối; cập nhật action.status; trace + audit EXECUTION_FINISHED."""
        status = ExecutionAttemptStatus(status)
        if status == ExecutionAttemptStatus.EXECUTING:
            raise ValueError('status cuối không được là EXECUTING')
        if (status == ExecutionAttemptStatus.SUCCESS) != (error_code is None):
            raise ValueError('SUCCESS không có error_code; trạng thái khác bắt buộc có error_code')
        if status == ExecutionAttemptStatus.UNKNOWN_RESULT and error_code != ErrorCode.UNKNOWN_WRITE_RESULT:
            raise ValueError('UNKNOWN_RESULT phải mang UNKNOWN_WRITE_RESULT')
        now = self._now()
        with self.transaction() as db:
            current = self._load_execution(db, attempt_id)
            if current.status != ExecutionAttemptStatus.EXECUTING:
                raise StoreError(ErrorCode.VALIDATION_FAILED, 'attempt đã kết thúc trước đó')
            finished = Execution.model_validate({
                **current.model_dump(), 'status': status, 'steps': [s.model_dump() for s in steps],
                'plane_work_item_id': plane_work_item_id, 'error_code': error_code,
                'readback': readback.model_dump() if readback else None, 'finished_at': now,
            })
            self._update_execution(db, finished, expect_status=ExecutionAttemptStatus.EXECUTING.value)
            action = self._load_action(db, current.action_id, current.revision)
            self._set_action_status(db, action.action_id, action.revision, _FINAL_TO_ACTION_STATUS[status])
            payload: dict[str, Any] = {
                'phase': 'FINISHED', 'attempt_id': attempt_id, 'revision': action.revision, 'status': status.value,
                'error_code': error_code.value if error_code else None, 'plane_work_item_id': plane_work_item_id,
                'steps': [s.model_dump(mode='json') for s in steps],
                'adapter': finished.adapter,
            }
            if safe_message:
                payload['safe_message'] = safe_message
            event = self._event(f'f08:{attempt_id}:finished', now, ctx, action, payload)
            self._insert_trace(db, event)
            self._insert_audit(db, AuditEvent(
                audit_id=f'audit:{attempt_id}:{AuditType.EXECUTION_FINISHED.value}', event_id=event.event_id,
                action_id=action.action_id, revision=action.revision, actor_ref=ctx.actor_ref,
                event_type=AuditType.EXECUTION_FINISHED.value, before_fingerprint=action.before_state_fingerprint,
                after_fingerprint=readback.observed_fingerprint if readback else None, result=status.value,
                occurred_at=now))
        return finished

    @staticmethod
    def _current_round(db: sqlite3.Connection, action_id: str, revision: int) -> ReconcileRound | None:
        row = db.execute('SELECT action_id, revision, generation, round_id, attempt_id FROM reconciliation_rounds'
                         ' WHERE action_id=? AND revision=? ORDER BY generation DESC LIMIT 1',
                         (action_id, revision)).fetchone()
        return None if row is None else ReconcileRound(row['action_id'], row['revision'], row['generation'],
                                                       row['round_id'], row['attempt_id'])

    @classmethod
    def _holds_current_round(cls, db: sqlite3.Connection, rnd: ReconcileRound) -> bool:
        return cls._current_round(db, rnd.action_id, rnd.revision) == rnd

    def _begin_reconciliation(self, attempt_id: str, *,
                             ctx: TraceContext) -> tuple[Execution, ProposedAction, ReconcileRound]:
        """NGUYÊN TỬ (một BEGIN IMMEDIATE): kiểm tra attempt UNKNOWN_RESULT + action ∈ {UNKNOWN_RESULT, RECONCILING,
        NEEDS_MANUAL_CHECK} — hoặc (WI-18) attempt PARTIAL_SUCCESS + action ∈ {NEEDS_MANUAL_CHECK, RECONCILING}; cấp/nhận
        fencing token của VÒNG đối soát; chuyển action → RECONCILING; ghi trace. Lỗi bất kỳ → rollback (không cấp token,
        không đổi trạng thái).

        Vòng (fencing token = ReconcileRound):
        - action UNKNOWN_RESULT / NEEDS_MANUAL_CHECK → RECONCILING: MỞ VÒNG MỚI, generation = max + 1 (đơn điệu, không
          bao giờ tái sử dụng; round_id ngẫu nhiên). Mọi worker của vòng trước bị fence.
        - action đã RECONCILING và có vòng hiện tại: THAM GIA vòng đó (cùng token) — worker cùng vòng cạnh tranh commit
          bằng CAS; đây cũng là đường retry sau crash (worker chết giữa vòng).
        - action RECONCILING nhưng chưa có vòng (DB cũ trước migration): mở vòng mới.
        Trả (attempt, action TRƯỚC khi chuyển, token). Token chỉ do store cấp; caller không tự tạo được token hợp lệ."""
        now = self._now()
        with self.transaction() as db:
            execution = self._load_execution(db, attempt_id)
            if execution.status == ExecutionAttemptStatus.UNKNOWN_RESULT:
                allowed = _RECONCILABLE_ACTION_STATUSES
            elif execution.status == ExecutionAttemptStatus.PARTIAL_SUCCESS:
                allowed = _RECONCILABLE_PARTIAL_ACTION_STATUSES
            else:
                raise StoreError(ErrorCode.VALIDATION_FAILED,
                                 'chỉ đối soát attempt UNKNOWN_RESULT hoặc PARTIAL_SUCCESS cần kiểm tra')
            action = self._load_action(db, execution.action_id, execution.revision)
            if action.status not in allowed:
                raise StoreError(ErrorCode.VALIDATION_FAILED,
                                 f'action đã ở trạng thái {action.status.value}, không đối soát lại')
            rnd = self._current_round(db, action.action_id, action.revision)
            joined = action.status == ActionStatus.RECONCILING and rnd is not None
            if not joined:
                rnd = ReconcileRound(action.action_id, action.revision, (rnd.generation if rnd else 0) + 1,
                                     f'rr-{uuid.uuid4().hex}', attempt_id)
                db.execute('INSERT INTO reconciliation_rounds (action_id, revision, generation, round_id, attempt_id,'
                           ' started_at) VALUES (?,?,?,?,?,?)',
                           (rnd.action_id, rnd.revision, rnd.generation, rnd.round_id, attempt_id, _ts(now)))
            if action.status != ActionStatus.RECONCILING:
                self._set_action_status(db, action.action_id, action.revision, ActionStatus.RECONCILING)
            assert rnd is not None
            self._insert_trace(db, self._event(
                f'f08:{action.action_id}:r{action.revision}:reconciling:{uuid.uuid4().hex}', now, ctx, action,
                {'phase': 'RECONCILING', 'revision': action.revision, 'attempt_id': attempt_id,
                 'attempt_status': execution.status.value,
                 'previous_status': action.status.value, 'round_generation': rnd.generation,
                 'round_joined': joined}))
        return execution, action, rnd

    def _restore_status_if(self, action_id: str, revision: int, *, expected: ActionStatus,
                          restore_to: ActionStatus, round: ReconcileRound) -> bool:
        """Hoàn trạng thái CÓ ĐIỀU KIỆN: action vẫn đang `expected` VÀ `round` vẫn là vòng hiện tại (fencing) — worker
        vòng cũ không thể hoàn trạng thái của vòng mới. Không ghi trace (đường trace có thể chính là thứ đang lỗi)."""
        if (round.action_id, round.revision) != (action_id, revision):
            raise ValueError('round không thuộc action/revision này')
        with self.transaction() as db:
            if not self._holds_current_round(db, round):
                return False
            cur = db.execute('UPDATE actions SET status=?, updated_at=? WHERE action_id=? AND revision=? AND status=?',
                             (ActionStatus(restore_to).value, _ts(self._now()), action_id, revision,
                              ActionStatus(expected).value))
            return cur.rowcount == 1

    def record_reconciliation(self, attempt_id: str, *, readback: ReadbackResult, ctx: TraceContext,
                              expect_action_status: ActionStatus,
                              diagnostic: list[str] | None = None) -> Execution:
        """API công khai: ghi kết quả đối soát NGOÀI vòng (vd. PARTIAL_SUCCESS có read-back lệch, ngay sau WRITE trong
        cùng execute_approved_action). Kết quả của một vòng đối soát (expect RECONCILING) KHÔNG được ghi qua đây — chỉ qua
        `executor.service.reconcile_attempt`, nơi token và read-back được sinh trong cùng một lời gọi (R9)."""
        if ActionStatus(expect_action_status) == ActionStatus.RECONCILING:
            raise ValueError('kết quả vòng đối soát chỉ được ghi qua executor.service.reconcile_attempt')
        return self._record_reconciliation(attempt_id, readback=readback, ctx=ctx,
                                           expect_action_status=expect_action_status, round=None,
                                           diagnostic=diagnostic)

    def _record_reconciliation(self, attempt_id: str, *, readback: ReadbackResult, ctx: TraceContext,
                               expect_action_status: ActionStatus, round: ReconcileRound | None,
                               diagnostic: list[str] | None = None) -> Execution:
        """NỘI BỘ. Ghi kết quả đối soát cho attempt ĐÃ kết thúc (thường UNKNOWN_RESULT/PARTIAL_SUCCESS).

        `diagnostic` (WI-18, G08): mã lý do an toàn (vd. 'READ_ERROR:RATE_LIMITED', 'FIELD_MISMATCH:[cycle_id]') — chỉ
        ghi vào payload trace RECONCILED (không chứa giá trị trường, token hay response thô).

        attempt.status giữ nguyên (lịch sử thật của lần ghi); action.status theo readback.reconciliation_status.
        RETRY_ALLOWED không mở lại claim: retry cần revision + approval mới.

        CAS (một transaction BEGIN IMMEDIATE): action.status chỉ được chuyển nếu VẪN đang `expect_action_status`
        (UPDATE ... WHERE status=?). Worker khác đã ghi kết quả trước (vd. SUCCESS) → KHÔNG ghi gì (attempt, action,
        trace, audit giữ nguyên của bên thắng) và trả Execution ĐÃ LƯU — kết quả đọc cũ không bao giờ ghi đè.

        Fencing: expect RECONCILING bắt buộc kèm `round` (token từ _begin_reconciliation) và token đó phải vẫn là vòng
        hiện tại, kiểm tra trong CÙNG transaction với CAS. Worker vòng cũ → không ghi gì, trả Execution ĐÃ LƯU.

        TRUST BOUNDARY (R9): store KHÔNG thể xác minh `readback` được đọc trong vòng `round` — read-back là dữ liệu tính
        ngoài DB. Bất biến "token cấp TRƯỚC lần đọc và gắn với đúng kết quả đọc đó" chỉ được bảo đảm bởi luồng của
        `reconcile_attempt`. Code backend gọi thẳng primitive nội bộ này được coi là tin cậy và tự chịu bất biến."""
        if readback.reconciliation_status is None:
            raise ValueError('readback.reconciliation_status bắt buộc khi đối soát')
        expect_action_status = ActionStatus(expect_action_status)
        if (expect_action_status == ActionStatus.RECONCILING) != (round is not None):
            raise ValueError('expect RECONCILING phải kèm round token (và chỉ khi đó)')
        now = self._now()
        with self.transaction() as db:
            current = self._load_execution(db, attempt_id)
            if current.status == ExecutionAttemptStatus.EXECUTING:
                raise StoreError(ErrorCode.VALIDATION_FAILED, 'attempt chưa kết thúc — gọi finish_execution trước')
            action = self._load_action(db, current.action_id, current.revision)
            if round is not None and ((round.action_id, round.revision) != (action.action_id, action.revision)
                                      or not self._holds_current_round(db, round)):
                return current  # vòng cũ bị fence: không ghi kết quả/trace/audit vào vòng mới
            cas = db.execute('UPDATE actions SET status=?, updated_at=? WHERE action_id=? AND revision=? AND status=?',
                             (_RECONCILE_TO_ACTION_STATUS[readback.reconciliation_status].value, _ts(now),
                              action.action_id, action.revision, expect_action_status.value))
            if cas.rowcount != 1:
                return current  # thua race: trạng thái đã do worker khác quyết định → không ghi gì
            updated = Execution.model_validate({
                **current.model_dump(), 'readback': readback.model_dump(),
                'plane_work_item_id': current.plane_work_item_id or readback.plane_work_item_id,
            })
            self._update_execution(db, updated, expect_status=current.status.value)
            seq = db.execute("SELECT COUNT(*) FROM trace_events WHERE event_id LIKE ?",
                             (f'f08:{attempt_id}:reconciled:%',)).fetchone()[0] + 1
            body: dict[str, Any] = {
                'phase': 'RECONCILED', 'attempt_id': attempt_id, 'revision': action.revision,
                'adapter': updated.adapter,
                'attempt_status': current.status.value, 'confirmed': readback.confirmed,
                'reconciliation_status': readback.reconciliation_status,
                'plane_work_item_id': updated.plane_work_item_id,
                'round_generation': round.generation if round else None,
            }
            if diagnostic:
                body['diagnostic'] = [str(d) for d in diagnostic]
            event = self._event(f'f08:{attempt_id}:reconciled:{seq}', now, ctx, action, body)
            self._insert_trace(db, event)
            self._insert_audit(db, AuditEvent(
                audit_id=f'audit:{attempt_id}:{AuditType.RECONCILED.value}:{seq}', event_id=event.event_id,
                action_id=action.action_id, revision=action.revision, actor_ref=ctx.actor_ref,
                event_type=AuditType.RECONCILED.value, before_fingerprint=action.before_state_fingerprint,
                after_fingerprint=readback.observed_fingerprint, result=readback.reconciliation_status,
                occurred_at=now))
        return updated

    def _load_execution(self, db: sqlite3.Connection, attempt_id: str) -> Execution:
        row = db.execute('SELECT data FROM executions WHERE attempt_id=?', (attempt_id,)).fetchone()
        if row is None:
            raise StoreError(ErrorCode.NOT_FOUND, 'không tìm thấy attempt')
        return Execution.model_validate_json(row['data'])

    def _load_action(self, db: sqlite3.Connection, action_id: str, revision: int) -> ProposedAction:
        row = db.execute('SELECT data, status FROM actions WHERE action_id=? AND revision=?',
                         (action_id, revision)).fetchone()
        if row is None:
            raise StoreError(ErrorCode.NOT_FOUND, 'không tìm thấy action/revision')
        return self._action_from_row(row)

    # ------------------------------------------------------------------ trace / audit

    @staticmethod
    def _event(event_id: str, now: datetime, ctx: TraceContext, action: ProposedAction,
               payload: dict[str, Any]) -> EventEnvelope:
        return EventEnvelope(event_id=event_id, event_type=EventType.F08_EXECUTION, occurred_at=now,
                             trace_id=ctx.trace_id, run_id=ctx.run_id, span_id=payload.get('attempt_id'),
                             thread_id=ctx.thread_id, action_id=action.action_id, project_id=action.project_id,
                             actor_ref=ctx.actor_ref, payload=payload)

    @staticmethod
    def _insert_trace(db: sqlite3.Connection, event: EventEnvelope) -> None:
        data = event.model_dump_json()
        d = event.model_dump(mode='json')
        row = db.execute('SELECT data FROM trace_events WHERE event_id=?', (event.event_id,)).fetchone()
        if row is not None:
            if json.loads(row['data']) != json.loads(data):
                raise StoreError(ErrorCode.VALIDATION_FAILED, 'event_id đã tồn tại với nội dung khác')
            return  # cùng sự kiện logic ghi lại → no-op
        db.execute('INSERT INTO trace_events (event_id, event_type, occurred_at, trace_id, run_id, action_id,'
                   ' project_id, data) VALUES (?,?,?,?,?,?,?,?)',
                   (d['event_id'], d['event_type'], d['occurred_at'], d['trace_id'], d['run_id'], d['action_id'],
                    d['project_id'], data))

    @staticmethod
    def _insert_audit(db: sqlite3.Connection, audit: AuditEvent) -> None:
        d = audit.model_dump(mode='json')
        row = db.execute('SELECT * FROM audit_events WHERE audit_id=?', (audit.audit_id,)).fetchone()
        if row is not None:
            if dict(row) != d:
                raise StoreError(ErrorCode.VALIDATION_FAILED, 'audit_id đã tồn tại với nội dung khác')
            return
        db.execute('INSERT INTO audit_events (audit_id, event_id, action_id, revision, actor_ref, event_type,'
                   ' before_fingerprint, after_fingerprint, result, occurred_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                   (d['audit_id'], d['event_id'], d['action_id'], d['revision'], d['actor_ref'], d['event_type'],
                    d['before_fingerprint'], d['after_fingerprint'], d['result'], d['occurred_at']))

    def append_trace_event(self, event: EventEnvelope) -> None:
        with self.transaction() as db:
            self._insert_trace(db, event)

    def append_audit_event(self, audit: AuditEvent) -> None:
        with self.transaction() as db:
            self._insert_audit(db, audit)

    def list_trace_events(self, action_id: str | None = None) -> list[EventEnvelope]:
        sql, args = 'SELECT data FROM trace_events', []
        if action_id is not None:
            sql, args = sql + ' WHERE action_id=?', [action_id]
        with self._lock:
            rows = self._conn.execute(sql + ' ORDER BY occurred_at, rowid', args).fetchall()
        return [EventEnvelope.model_validate_json(r['data']) for r in rows]

    def list_audit_events(self, action_id: str | None = None) -> list[AuditEvent]:
        sql, args = 'SELECT * FROM audit_events', []
        if action_id is not None:
            sql, args = sql + ' WHERE action_id=?', [action_id]
        with self._lock:
            rows = self._conn.execute(sql + ' ORDER BY occurred_at, rowid', args).fetchall()
        return [AuditEvent.model_validate(dict(r)) for r in rows]


__all__ = [
    'ExecutorStore', 'ExecutionClaim', 'TraceContext', 'AuditType', 'StoreError', 'ClaimRejectedError',
    'DuplicateExecutionError', 'compute_request_fingerprint', 'SCHEMA_SQL', 'DB_SCHEMA_VERSION',
]
