"""WI-22 — composition root: UI/backend → Agent LangGraph → Plane READ/F03 → F07 → F06 → F07 → F08 → Plane WRITE
→ read-back/audit.

Chỉ NỐI các hợp đồng đã có, không thêm nghiệp vụ:

| Port của Agent (agent.ports / agent.hitl)  | Hiện thực production được nối                                  |
|--------------------------------------------|-----------------------------------------------------------------|
| PlaneReadPort                              | plane.PlaneMCPReadAdapter (live) / plane.PlaneMockAdapter (mock) |
| RecommenderPort (F03)                      | f03.agent_adapter.F03RecommenderAdapter (cần seed snapshot WI-08) |
| ProposalValidatorPort (F07 validate)       | F07ProposalValidator → validator.proposal.validate_proposal       |
| ReviewServicePort + ExecutionStorePort (F06)| agent.durable_hitl.SQLiteReviewService (+ ghi requester)        |
| ApprovedActionValidatorPort (F07 revalidate)| F07ApprovalRevalidator → validator.revalidate                    |
| ExecutorPort (F08)                         | TIÊM VÀO: executor.agent_port.F08Executor (process F08)          |
| TraceSink                                  | ObservabilityTraceSink → observability.TraceStore                |

Ranh giới tin cậy (SPEC §6.1, §7; Contracts §5–§7; D05; G07):
- Actor/vai trò chỉ lấy từ server session (SessionDirectory) + vai trò Plane đọc lại từ Plane READ; không từ LLM/client.
- G07: module này KHÔNG import executor/ (không writer, không credential). F08 là ExecutorPort được tiêm vào; kênh
  gọi giữa process backend và process F08 chưa có hợp đồng → NOT WIRED. Không truyền executor → Agent dừng ở
  APPROVED (đã duyệt, chưa thực thi; graph: "APPROVED ≠ EXECUTED"), không ghi Plane.
- Mọi lỗi ở lớp nối đều fail-closed: ném exception để graph/F08 tự xử lý theo hợp đồng (BLOCKED / INVALIDATED /
  UNKNOWN_RESULT), không bao giờ coi là passed.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Protocol

from agent.checkpoint import open_sqlite_checkpointer
from agent.durable_hitl import SQLiteReviewService
from agent.graph import AgentDeps
from agent.hitl import ReviewerContext
from agent.hitl import ExecutorPort
from agent.ports import Clock, LLMPort, PlaneReadPort, RecommenderPort
from agent.runner import AgentRunner
from agent.state import AgentGraphState
from observability.store import TraceStore
from shared.contracts import ToolResult
from shared.errors import default_retryable
from shared.models import (
    Approval,
    ApproverRole,
    ErrorCode,
    EventEnvelope,
    MemberSummary,
    PaginatedResult,
    PlaneRef,
    ProposedAction,
    ValidationResult,
    WorkItemSummary,
)
from validator.context import AuthenticatedActorContext, normalize_plane_role
from validator.proposal import validate_proposal
from validator.revalidate import revalidate_approved_action
from validator.snapshot import WorkItemLookup
from validator.fingerprint import compute_work_item_fingerprint
from plane import telemetry
from plane.read_failure import ReadFailure, data_failure

logger = logging.getLogger(__name__)

DEFAULT_READ_TIMEOUT_S = 10.0
ROSTER_FIRST_ATTEMPT_SHARE = 0.6
MIN_RETRY_ATTEMPT_S = 1.0       # còn ít hơn mức này sau khi chờ → không thử lại (lần thử gần như chắc chắn hết giờ)
RATE_LIMIT_BACKOFF_S = 0.5      # 429 không có Retry-After: chờ ngắn trước lần thử lại duy nhất
"""Phần ngân sách đọc roster cho lần thử đầu; phần còn lại dành cho MỘT lần thử lại khi TIMEOUT."""
MAX_PAGES = 20


def as_port_result(result: ValidationResult) -> ValidationResult:
    """Port của Agent quy định trả ĐÚNG `ValidationResult` (shared): state graph strict (extra=forbid) và serializer
    checkpoint chỉ cho phép kiểu shared. F07 trả lớp con (ProposalValidationResult có required_role/role_reasons)
    → chuyển về ValidationResult, giữ nguyên action_id/revision/passed/errors/policy_rule_ids/checked_at."""
    if type(result) is ValidationResult:
        return result
    fields = set(ValidationResult.model_fields)
    return ValidationResult.model_validate(result.model_dump(include=fields))


# ============================================================================ clock / session / trace


class SystemClock:
    """Clock port (agent.ports.Clock) theo giờ hệ thống, UTC."""

    def monotonic(self) -> float:
        return time.monotonic()

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def sleep(self, seconds: float) -> None:
        time.sleep(seconds)


class SessionDirectory(Protocol):
    """Backend tra vai trò TaskMate của tài khoản trong project từ server session (KHÔNG từ client/LLM)."""

    def taskmate_role(self, *, session_user_id: str, project_id: str) -> ApproverRole | None: ...


@dataclass(frozen=True)
class StaticSessionDirectory:
    """SessionDirectory dựng sẵn (backend/demo/test): {(session_user_id, project_id): ApproverRole}."""
    roles: Mapping[tuple[str, str], ApproverRole]

    def taskmate_role(self, *, session_user_id: str, project_id: str) -> ApproverRole | None:
        return self.roles.get((session_user_id, project_id))


class ObservabilityTraceSink:
    """agent.ports.TraceSink → observability.TraceStore (insert_event bỏ qua event_id trùng, đúng hợp đồng sink)."""

    def __init__(self, store: TraceStore):
        self.store = store

    def emit(self, event: EventEnvelope) -> None:
        self.store.insert_event(event)


# ============================================================================ Plane READ


class FreshPlaneRead:
    """PlaneReadPort mở adapter MỚI cho mỗi lời gọi rồi đóng lại.

    Dùng cho adapter chụp trạng thái lúc tạo (vd. `MockPlaneWriteAdapter.read_adapter`): Agent và F07 luôn đọc
    trạng thái hiện tại của cùng "server" mà F08 ghi vào, nên read-back/duplicate check thấy dữ liệu vừa ghi.
    Adapter live (PlaneMCPReadAdapter) đọc thẳng Plane thì truyền trực tiếp, không cần lớp này."""

    def __init__(self, factory: Callable[[], Any]):
        self._factory = factory

    def _call(self, method: str, **kwargs: Any) -> ToolResult[Any]:
        adapter = self._factory()
        try:
            return getattr(adapter, method)(**kwargs)
        finally:
            close = getattr(adapter, 'close', None)
            if callable(close):
                close()

    def list_projects(self, *, actor_scope: str, page_cursor: str | None = None, timeout_s: float):
        return self._call('list_projects', actor_scope=actor_scope, page_cursor=page_cursor, timeout_s=timeout_s)

    def list_members(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._call('list_members', project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s)

    def search_work_items(self, *, project_id: str, query: str | None = None, page_cursor: str | None = None,
                          timeout_s: float):
        return self._call('search_work_items', project_id=project_id, query=query, page_cursor=page_cursor,
                          timeout_s=timeout_s)

    def get_work_item(self, *, project_id: str, work_item_id: str, timeout_s: float):
        return self._call('get_work_item', project_id=project_id, work_item_id=work_item_id, timeout_s=timeout_s)

    def list_cycles(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._call('list_cycles', project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s)

    def list_labels(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._call('list_labels', project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s)

    def list_states(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._call('list_states', project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s)

    def workspace_member_roles(self, *, timeout_s: float):
        """Vai trò WORKSPACE (nhận diện Workspace Owner) — ngoài 7 contract PlaneReadPort; adapter không có → None."""
        adapter = self._factory()
        try:
            fn = getattr(adapter, 'workspace_member_roles', None)
            return fn(timeout_s=timeout_s) if callable(fn) else None
        finally:
            close = getattr(adapter, 'close', None)
            if callable(close):
                close()


def _retry_sleep(seconds: float) -> None:
    time.sleep(seconds)


def _failure_of(res: Any) -> ReadFailure | None:
    """Nguyên nhân an toàn từ ToolResult không đầy đủ (None nếu SUCCESS đầy đủ / không phải ToolResult)."""
    if not isinstance(res, ToolResult) or (res.status == 'SUCCESS' and res.read_complete):
        return None
    code = res.cause_code or res.error_code or ErrorCode.PAGINATION_INCOMPLETE
    reason = res.failure_reason or (code.value.lower() if res.status == 'ERROR' else 'incomplete_unknown')
    return ReadFailure(reason, code, res.retry_after_s)


def _retry_wait(res: Any) -> float | None:
    """Số giây chờ trước lần thử lại duy nhất, hoặc None = không retry (thành công / lỗi không tạm thời)."""
    if not isinstance(res, ToolResult) or res.status == 'SUCCESS':
        return None
    if res.status == 'ERROR':
        if not res.error_code or not default_retryable(res.error_code, is_write=False):
            return None
        code = res.error_code
    else:
        failure = _failure_of(res)
        if failure is None or res.cause_code is None and res.failure_reason is None or not failure.transient:
            return None                 # INCOMPLETE không rõ nguyên nhân / dữ liệu sai giao thức → không retry mù
        code = failure.code
    if res.retry_after_s is not None:
        return float(res.retry_after_s)
    return RATE_LIMIT_BACKOFF_S if code == ErrorCode.RATE_LIMITED else 0.0


class PlaneReadSnapshotBridge:
    """validator.context.PlaneReadSnapshot dựng từ agent.ports.PlaneReadPort (đọc lại Plane cho MỘT project).

    - Mỗi danh sách đọc một lần cho mỗi snapshot (cache), theo next_cursor tối đa MAX_PAGES trang.
    - Đọc lỗi / thiếu trang → complete=False (F07 không kết luận "không tồn tại / không trùng" trên đó: READ-001).
    - get_work_item: SUCCESS → FOUND, ERROR NOT_FOUND → NOT_FOUND, còn lại → UNKNOWN (fail-closed)."""

    def __init__(self, plane: PlaneReadPort, project_id: str, *, timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                 deadline: float | None = None):
        """deadline (time.monotonic tuyệt đối, tùy chọn): ngân sách CHUNG của một luồng (vd. một lần đăng nhập) —
        mỗi lần đọc dùng min(timeout_s, thời gian còn lại của ngân sách chung); không kéo dài timeout."""
        if not project_id:
            raise ValueError('project_id phải lấy từ server session')
        self._plane = plane
        self._project_id = project_id
        self._timeout_s = timeout_s
        self._deadline = deadline
        self._cache: dict[tuple[str, str | None], PaginatedResult[Any]] = {}
        self._failures: dict[str, ReadFailure] = {}
        self._inflight: dict[tuple[str, str | None], threading.Event] = {}
        self._lock = threading.Lock()
        self._sleep = None             # None → _retry_sleep của module (test thay ở cấp module, không đụng time.sleep)

    def _deadline_for(self) -> float:
        own = time.monotonic() + self._timeout_s
        return own if self._deadline is None else min(own, self._deadline)

    def roster_reusable(self) -> bool:
        """Roster đã đọc ĐỦ trong snapshot này hoặc đang được đọc (single-flight) — dùng lại được thay vì đọc mới."""
        key = ('list_members', None)
        with self._lock:
            return key in self._cache or key in self._inflight

    def failure(self, method: str = 'list_members') -> ReadFailure | None:
        """Nguyên nhân an toàn của lần đọc `method` gần nhất KHÔNG đầy đủ (None nếu đầy đủ / chưa đọc)."""
        with self._lock:
            return self._failures.get(method)

    @property
    def project_id(self) -> str:
        return self._project_id

    def _list(self, method: str, **extra: Any) -> PaginatedResult[Any]:
        """Single-flight theo khóa trong CÙNG snapshot: thread thứ hai chờ lần đọc đang chạy thay vì đọc lại song song
        (vd. Dashboard sau đăng nhập dùng lại snapshot mà lần đăng nhập còn đang đọc). Lần đọc kia thiếu → tự đọc."""
        key = (method, extra.get('query'))
        with self._lock:
            if key in self._cache:
                return self._cache[key]
            running = self._inflight.get(key)
            if running is None:
                running = self._inflight[key] = threading.Event()
                owner = True
            else:
                owner = False
        if not owner:
            running.wait(timeout=max(0.0, self._deadline_for() - time.monotonic()))
            with self._lock:
                if key in self._cache:
                    return self._cache[key]
            return self._list_uncached(method, key, **extra)
        try:
            return self._list_uncached(method, key, **extra)
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            running.set()

    def _list_uncached(self, method: str, key: tuple[str, str | None], **extra: Any) -> PaginatedResult[Any]:
        items: list[Any] = []
        cursor: str | None = None
        cursors: set[str] = set()
        ids: set[str] = set()
        id_field = {'search_work_items': 'work_item_id', 'list_members': 'member_id'}.get(method, 'id')
        deadline = self._deadline_for()
        complete = False
        fetched_at = datetime.now(timezone.utc)
        provenance: str | None = None
        failure: ReadFailure | None = None
        t0 = time.monotonic()
        for _ in range(MAX_PAGES):
            try:
                res = self._read(method, deadline, page_cursor=cursor, **extra)
            except Exception as exc:
                logger.warning('plane read %s failed: %s', method, type(exc).__name__)
                failure = ReadFailure(f'exception_{type(exc).__name__}'[:60], ErrorCode.UPSTREAM_ERROR)
                break
            failure = _failure_of(res)
            logger.debug('plane read %s status=%s error=%s complete=%s', method, getattr(res, 'status', None),
                         getattr(res, 'error_code', None), getattr(res, 'read_complete', None))

            page = res.data if isinstance(res, ToolResult) else None
            if not isinstance(page, PaginatedResult) or res.status == 'ERROR':
                break
            page_ids = [getattr(item, id_field, None) for item in page.items]
            if (any(getattr(item, 'project_id', None) != self._project_id for item in page.items)
                    or None in page_ids or len(set(page_ids)) != len(page_ids) or ids.intersection(page_ids)):
                break
            ids.update(page_ids)
            items.extend(page.items)
            fetched_at, provenance = page.fetched_at, page.provenance or res.provenance
            if page.complete:
                complete = res.status == 'SUCCESS' and res.read_complete and page.next_cursor is None
                break
            cursor = page.next_cursor
            if not cursor or cursor in cursors:
                break
            cursors.add(cursor)
        result = PaginatedResult[Any](items=items, complete=complete, next_cursor=None, fetched_at=fetched_at,
                                      provenance=provenance)
        if not complete and failure is None:
            failure = (ReadFailure('budget_exhausted', ErrorCode.TIMEOUT) if time.monotonic() >= deadline
                       else data_failure('page_inconsistent'))
        with self._lock:
            if complete:
                self._cache[key] = result
                self._failures.pop(method, None)
            else:
                self._failures[method] = failure
        if method == 'list_members':
            telemetry.record('roster', (time.monotonic() - t0) * 1000, ok=complete,
                             detail='' if complete else failure.reason)
        return result

    
    def _read(self, method: str, deadline: float, **kwargs: Any) -> ToolResult[Any] | None:
        """Đọc một trang, thử lại TỐI ĐA một lần TRONG CÙNG deadline (không kéo dài ngân sách), theo NGUYÊN NHÂN:

        - ERROR có mã retry được (TIMEOUT/RATE_LIMITED/UPSTREAM_ERROR/PAGINATION_INCOMPLETE) → thử lại.
        - INCOMPLETE chỉ thử lại khi nguyên nhân là TẠM THỜI (timeout, 429, 5xx, mạng, hồ sơ workspace chưa khớp) —
          trước đây INCOMPLETE luôn bị bỏ qua retry dù nguyên nhân chỉ là 429/timeout của roster REST.
        - 401/403, dữ liệu sai giao thức, INCOMPLETE không rõ nguyên nhân → KHÔNG retry mù.
        - Retry-After được tôn trọng: chờ đúng thời gian server yêu cầu nếu còn đủ ngân sách cho một lần thử; không đủ
          → dừng ngay (nguyên nhân + Retry-After được giữ để báo người dùng thử lại sau).

        Roster (list_members) là căn cứ phân quyền: lần thử đầu chỉ dùng ROSTER_FIRST_ATTEMPT_SHARE ngân sách để còn
        thời gian cho một lần đọc LẠI (đo live: MCP đôi khi chậm đột biến ~8,6s). Lần thử lại là lần đọc mới (ủy quyền
        vẫn tươi, không cache); cả hai lỗi → vẫn fail closed như trước."""
        result = None
        for attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            budget = remaining * ROSTER_FIRST_ATTEMPT_SHARE if method == 'list_members' and attempt == 0 else remaining
            result = getattr(self._plane, method)(project_id=self._project_id, timeout_s=budget, **kwargs)
            if attempt == 1:
                break
            wait = _retry_wait(result)
            if wait is None:
                break
            if deadline - time.monotonic() - wait < MIN_RETRY_ATTEMPT_S:
                logger.warning('plane read %s not retried: wait %.1fs exceeds remaining budget (project=%s)',
                               method, wait, self._project_id)
                break
            cause = _failure_of(result)
            logger.warning('plane read %s retry once after %s (reason=%s, project=%s, wait=%.1fs)', method,
                           cause.code.value if cause else None, cause.reason if cause else None, self._project_id,
                           wait)
            if wait > 0:
                (self._sleep or _retry_sleep)(wait)
        return result

    def list_members(self) -> PaginatedResult[MemberSummary]:
        return self._list('list_members')

    def list_cycles(self) -> PaginatedResult[PlaneRef]:
        return self._list('list_cycles')

    def list_labels(self) -> PaginatedResult[PlaneRef]:
        return self._list('list_labels')

    def list_states(self) -> PaginatedResult[PlaneRef]:
        return self._list('list_states')

    def search_work_items(self, query: str | None = None) -> PaginatedResult[WorkItemSummary]:
        return self._list('search_work_items', query=query)

    def get_work_item(self, work_item_id: str) -> WorkItemLookup:
        with self._lock:
            page = self._cache.get(('search_work_items', None))
        if page is not None:
            for item in page.items:
                if item.work_item_id == work_item_id:
                    return WorkItemLookup('FOUND', item)
        try:
            res = self._read('get_work_item', self._deadline_for(), work_item_id=work_item_id)
        except Exception:  # noqa: BLE001
            return WorkItemLookup('UNKNOWN')
        if not isinstance(res, ToolResult):
            return WorkItemLookup('UNKNOWN')
        if (res.status == 'SUCCESS' and isinstance(res.data, WorkItemSummary)
                and res.data.project_id == self._project_id and res.data.work_item_id == work_item_id):
            return WorkItemLookup('FOUND', res.data)
        if res.status == 'ERROR' and res.error_code == ErrorCode.NOT_FOUND:
            return WorkItemLookup('NOT_FOUND')
        return WorkItemLookup('UNKNOWN')

    def plane_role_of(self, member_id: str | None) -> str | None:
        """Vai trò Plane hiện tại của member (đọc lại từ Plane). None = không có trong danh sách đã đọc."""
        if not member_id:
            return None
        page = self.list_members()
        if not page.complete:
            return None
        return next((m.role for m in page.items if m.member_id == member_id and m.project_id == self._project_id),
                    None)


# ============================================================================ F07 / F06


class MeetingSourceStore:
    """Văn bản GỐC biên bản họp mà backend đã nhận (server-side, khóa theo project + source_ref).

    F07 validate_proposal cần meeting_sources (source_id → văn bản) để kiểm MEETING_SPAN (hash + span + excerpt) của
    proposal F02. Port Agent (ProposalValidatorPort) không mang văn bản này, nên lớp nối giữ bản backend nhận qua
    Runtime.start_meeting và tra theo evidence_refs của action — KHÔNG lấy từ LLM/client, không đổi port/contract.
    Chỉ trả nguồn cùng project với action; source_ref trùng mà khác nội dung → ValueError (không ghi đè bằng chứng).
    path=None: chỉ in-memory (test/demo). Có path: ghi xuyên SQLite (cùng data dir với checkpoint vốn đã chứa văn bản
    này) và nạp lại khi khởi động → sau restart EDIT/duyệt đề xuất F02 vẫn kiểm được MEETING_SPAN. Bản ghi bất biến:
    INSERT không ghi đè; nguồn thiếu → F07 fail closed như cũ."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._texts: dict[tuple[str, str], str] = {}
        self._lock = threading.Lock()
        self._conn = None
        if path is not None:
            import sqlite3
            self._conn = sqlite3.connect(str(path), check_same_thread=False)
            with self._conn:
                self._conn.execute('PRAGMA journal_mode=WAL')
                self._conn.execute('CREATE TABLE IF NOT EXISTS meeting_sources(project_id TEXT NOT NULL, '
                                   'source_ref TEXT NOT NULL, meeting_text TEXT NOT NULL, '
                                   'PRIMARY KEY(project_id, source_ref))')
            for pid, ref, text in self._conn.execute('SELECT project_id, source_ref, meeting_text FROM meeting_sources'):
                self._texts[(pid, ref)] = text

    def register(self, *, project_id: str, source_ref: str, meeting_text: str) -> None:
        key = (project_id, source_ref)
        with self._lock:
            if key in self._texts and self._texts[key] != meeting_text:
                raise ValueError('source_ref đã dùng cho một biên bản khác trong project')
            if self._conn is not None:
                with self._conn:   # commit trước khi nhận vào bộ nhớ: không có nguồn "chỉ trong RAM"
                    self._conn.execute('INSERT OR IGNORE INTO meeting_sources VALUES (?,?,?)',
                                       (project_id, source_ref, meeting_text))
                    (stored,) = self._conn.execute('SELECT meeting_text FROM meeting_sources WHERE project_id=? '
                                                   'AND source_ref=?', key).fetchone()
                if stored != meeting_text:
                    raise ValueError('source_ref đã dùng cho một biên bản khác trong project')
            self._texts[key] = meeting_text

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def sources_for(self, action: ProposedAction) -> dict[str, str]:
        with self._lock:
            return {ev.source_id: self._texts[(action.project_id, ev.source_id)] for ev in action.evidence_refs
                    if ev.kind == 'MEETING_SPAN' and (action.project_id, ev.source_id) in self._texts}


class F07ProposalValidator:
    """agent.hitl.ProposalValidatorPort → validator.proposal.validate_proposal (F07 production, deterministic).

    Port của Agent chỉ mang session_user_id / session_member_id / project_id (từ server session). Lớp nối bổ sung:
    vai trò TaskMate từ SessionDirectory, vai trò Plane đọc lại từ Plane, snapshot Plane của project.
    Không xác định được actor → ném PermissionError (graph: F07 lỗi → fail closed, không bao giờ passed).

    F02: meeting_sources lấy từ MeetingSourceStore (văn bản backend đã nhận). Không có nguồn → F07 từ chối
    MEETING_SPAN (fail closed)."""

    def __init__(self, plane: PlaneReadPort, sessions: SessionDirectory, *,
                 read_timeout_s: float = DEFAULT_READ_TIMEOUT_S, trace_store: TraceStore | None = None,
                 meetings: MeetingSourceStore | None = None):
        self._plane = plane
        self._sessions = sessions
        self._timeout_s = read_timeout_s
        self._trace_store = trace_store
        self._meetings = meetings

    def for_batch(self, project_id: str):
        snapshot = PlaneReadSnapshotBridge(self._plane, project_id, timeout_s=self._timeout_s)
        return partial(self.validate_proposal, snapshot=snapshot)

    def validate_proposal(self, action: ProposedAction, *, session_user_id: str, session_member_id: str | None,
                          project_id: str, now: datetime,
                          snapshot: PlaneReadSnapshotBridge | None = None) -> ValidationResult:
        snapshot = snapshot or PlaneReadSnapshotBridge(self._plane, project_id, timeout_s=self._timeout_s)
        if snapshot.project_id != project_id:
            raise PermissionError('snapshot ngoài project của phiên')
        # Vai trò TaskMate trên CÙNG bản đọc roster mà F07 dùng cho vai trò Plane (snapshot luôn là bản đọc của chính
        # lần validate/lô này) → một lần đọc roster thay vì hai; nguồn không hỗ trợ → tra như cũ.
        role_from_snapshot = getattr(self._sessions, 'taskmate_role_from_snapshot', None)
        role = (role_from_snapshot(session_user_id=session_user_id, project_id=project_id, snapshot=snapshot)
                if callable(role_from_snapshot)
                else self._sessions.taskmate_role(session_user_id=session_user_id, project_id=project_id))
        if role is None or not session_member_id:
            raise PermissionError('không xác định được actor của phiên trong project (fail closed)')
        actor = AuthenticatedActorContext.from_server_session(
            actor_id=session_user_id, project_id=project_id, plane_member_id=session_member_id, taskmate_role=role,
            plane_role=snapshot.plane_role_of(session_member_id), authenticated_at=now)
        sources = self._meetings.sources_for(action) if self._meetings is not None else None
        return as_port_result(validate_proposal(action, actor, snapshot, now=now, meeting_sources=sources,
                                                store=self._trace_store))


class RequesterTrackingReviewService(SQLiteReviewService):
    """F06 durable (SQLiteReviewService) + requester_member_id của mỗi ReviewRequest.

    F07 revalidate cần requester_member_id (Plane member người đề xuất) để chỉ cho MEMBER duyệt việc của chính mình.
    Giá trị được ghi MỘT lần lúc open_review vào document F06 bền (SQLiteReviewService), nên process F08 riêng và
    backend sau restart đọc được đúng người đề xuất. Document cũ không có giá trị → None → F07 coi requester là không
    xác định (fail closed với approval của MEMBER; OWNER không bị ảnh hưởng). `requester_of` kế thừa từ F06."""


class F07ApprovalRevalidator:
    """agent.hitl.ApprovedActionValidatorPort → validator.revalidate.revalidate_approved_action.

    ReviewRequest HIỆN TẠI nạp lại từ F06 store tin cậy (không từ client); vai trò Plane của người duyệt đọc lại
    từ Plane ngay trước F08. Cùng hàm này được F08 dùng làm revalidate_fn (F08 yêu cầu F07 production)."""

    def __init__(self, plane: PlaneReadPort, review: Any, sessions: SessionDirectory, *,
                 read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                 trace_store: TraceStore | None = None):
        self._plane = plane
        self._review = review
        self._sessions = sessions
        self._timeout_s = read_timeout_s
        self._trace_store = trace_store

    def revalidate_approved_action(self, action: ProposedAction, approval: Approval, *,
                                   actor: ReviewerContext, now: datetime) -> ValidationResult:
        req = self._review.get_request(approval.review_request_id)
        if req is None:
            raise LookupError('không tìm thấy ReviewRequest của approval trong F06 store (fail closed)')
        if action.action_id not in req.required_roles_by_action:
            raise LookupError('action không thuộc ReviewRequest của approval (fail closed)')
        current_role = self._sessions.taskmate_role(
            session_user_id=actor.session_user_id, project_id=actor.project_id)
        if current_role is None:
            raise PermissionError('người duyệt không còn vai trò TaskMate trong project (fail closed)')
        snapshot = PlaneReadSnapshotBridge(self._plane, actor.project_id, timeout_s=self._timeout_s)
        actor_ctx = AuthenticatedActorContext.from_server_session(
            actor_id=actor.session_user_id, project_id=actor.project_id, plane_member_id=actor.plane_member_id,
            taskmate_role=current_role, plane_role=snapshot.plane_role_of(actor.plane_member_id),
            authenticated_at=now)
        requester = getattr(self._review, 'requester_of', lambda _rid: None)(req.review_request_id)
        return as_port_result(revalidate_approved_action(
            action, approval, actor_ctx, snapshot, now=now,
            required_role=req.required_roles_by_action[action.action_id], review_expires_at=req.expires_at,
            requester_member_id=requester, review_request_id=req.review_request_id, current_review=req,
            store=self._trace_store))


# ============================================================================ composition root


def _flag(name: str) -> bool:
    """Cờ tính năng V3 (mặc định tắt): '1/true/yes/on' → bật."""
    return (os.getenv(name) or '').strip().lower() in ('1', 'true', 'yes', 'on')


RecommenderFactory = Callable[[PlaneReadPort], RecommenderPort]
"""Dựng RecommenderPort (F03) từ PlaneReadPort của runtime (f03.agent_adapter.F03RecommenderAdapter(plane=...))."""

ExecutorFactory = Callable[[F07ApprovalRevalidator], ExecutorPort]
"""Dựng ExecutorPort (F08) từ F07 revalidator của runtime. G07: hiện thực nằm trong executor/ (vd.
`lambda rv: executor.agent_port.F08Executor(..., revalidate=rv.revalidate_approved_action, ...)`) và chỉ được ghép
trong process F08 / test harness — module này không import executor/."""


@dataclass
class Runtime:
    runner: AgentRunner
    review: RequesterTrackingReviewService
    trace_store: TraceStore
    plane: PlaneReadPort
    revalidator: F07ApprovalRevalidator
    executor: ExecutorPort | None
    sessions: SessionDirectory
    read_timeout_s: float = DEFAULT_READ_TIMEOUT_S
    wiring: dict[str, str] = field(default_factory=dict)
    meetings: MeetingSourceStore = field(default_factory=MeetingSourceStore)

    def start_meeting(self, *, thread_id: str, session_user_id: str, project_id: str, source_ref: str,
                      meeting_text: str, session_member_id: str | None = None) -> AgentGraphState:
        """F02 qua runtime: lưu văn bản gốc (server-side) cho F07 MEETING_SPAN rồi chạy AgentRunner.start_meeting.
        project_id / session_* phải từ server session; source_ref do backend cấp (duy nhất)."""
        self.meetings.register(project_id=project_id, source_ref=source_ref, meeting_text=meeting_text)
        return self.runner.start_meeting(thread_id=thread_id, session_user_id=session_user_id, project_id=project_id,
                                         source_ref=source_ref, meeting_text=meeting_text,
                                         session_member_id=session_member_id)

    def reviewer(self, *, session_user_id: str, project_id: str, plane_member_id: str,
                 snapshot: PlaneReadSnapshotBridge | None = None) -> ReviewerContext:
        """ReviewerContext cho POST quyết định, dựng PHÍA SERVER: vai trò TaskMate từ SessionDirectory, vai trò Plane
        đọc lại từ Plane READ (TaskMate ∩ Plane, §6.2). Không có vai trò TaskMate → PermissionError.

        snapshot: bản đọc Plane của CHÍNH request hiện tại (dựng màn hình: cùng lần dựng trang; POST quyết định: bản
        đọc mới tạo trong request đó). Không bao giờ là cache theo thời gian hay bản đọc của request trước."""
        role_from_snapshot = getattr(
            self.sessions, 'taskmate_role_from_snapshot', None
        )

        if snapshot is not None and callable(role_from_snapshot):
            if snapshot.project_id != project_id:
                raise ValueError('Snapshot thuộc project khác')

            role = role_from_snapshot(
                session_user_id=session_user_id,
                project_id=project_id,
                snapshot=snapshot,
            )
        else:
            role = self.sessions.taskmate_role(
                session_user_id=session_user_id,
                project_id=project_id,
            )
        if role is None:
            raise PermissionError('tài khoản không có vai trò trong project (server session)')
        if snapshot is None:
            snapshot = PlaneReadSnapshotBridge(self.plane, project_id, timeout_s=self.read_timeout_s)
        elif snapshot.project_id != project_id:
            raise ValueError('snapshot thuộc project khác với project của phiên')
        plane_role = snapshot.plane_role_of(plane_member_id)
        return ReviewerContext(session_user_id=session_user_id, plane_member_id=plane_member_id,
                               project_id=project_id, taskmate_role=role,
                               plane_can_write=normalize_plane_role(plane_role) in ('admin', 'member'),
                               plane_role=plane_role)

    def close(self) -> None:
        self.review.close()
        self.trace_store.close()
        self.meetings.close()


def build_runtime(*, data_dir: str | Path, llm: LLMPort, sessions: SessionDirectory,
                  plane: PlaneReadPort | None = None, executor_factory: ExecutorFactory | None = None,
                  recommender: RecommenderPort | None = None, clock: Clock | None = None,
                  read_timeout_s: float = DEFAULT_READ_TIMEOUT_S,
                  recommender_factory: RecommenderFactory | None = None,
                  analysis_plane: PlaneReadPort | None = None, limits: Any = None) -> Runtime:
    """Dựng Agent runtime với F07 / F06 durable production + Plane READ + trace.

    - plane=None → PlaneMockAdapter offline (MOCK, không chứng minh kết nối Plane; Gate PENDING). Plane thật: truyền
      PlaneMCPReadAdapter đã cấu hình (resolve_live_config + stdio_session_factory) — cần token + Gate G01–G04.
    - executor_factory=None → F08 NOT WIRED: approval hợp lệ dừng ở APPROVED, không có thao tác ghi.
    - recommender / recommender_factory: F03 (RecommenderPort). recommender_factory nhận CÙNG PlaneReadPort mà Agent và
      F07 dùng (vd. `lambda p: F03RecommenderAdapter(plane=p, ...)`, f03.plane_source) — F03 đọc members/Work Item
      qua port này, không qua snapshot. Không có cả hai → F03 không khả dụng (Agent ghi F03_UNAVAILABLE).
    """
    from plane.mock_adapter import PlaneMockAdapter

    clock = clock or SystemClock()
    data = Path(data_dir)
    data.mkdir(parents=True, exist_ok=True)
    wiring: dict[str, str] = {}
    if plane is None:
        plane = FreshPlaneRead(lambda: PlaneMockAdapter('success'))
        wiring['plane_read'] = 'MOCK (PlaneMockAdapter, snapshot tổng hợp)'
    else:
        wiring['plane_read'] = type(plane).__name__
    # V3.2 §4: analysis_plane (CachedPlaneRead PREFER_LOCAL) chỉ cho Agent + F03; F07/F08/read-back luôn dùng `plane`
    # (fresh, độc lập với cache). None → hành vi V2 (một port cho tất cả).
    agent_plane = analysis_plane if analysis_plane is not None else plane
    if analysis_plane is not None:
        wiring['analysis_plane'] = f'{type(analysis_plane).__name__} (Agent/F03); F07/F08 fresh: {type(plane).__name__}'
    if recommender is None and recommender_factory is not None:
        recommender = recommender_factory(agent_plane)  # §5.2: Plane là nguồn members/items (qua snapshot nếu bật)
    wiring['f03'] = type(recommender).__name__ if recommender is not None else 'NOT WIRED (None → F03_UNAVAILABLE)'

    trace_store = TraceStore(data / 'trace.sqlite3')
    review = RequesterTrackingReviewService(data / 'agent_review.sqlite3')
    revalidator = F07ApprovalRevalidator(plane, review, sessions, read_timeout_s=read_timeout_s,
                                         trace_store=trace_store)
    executor = executor_factory(revalidator) if executor_factory is not None else None
    wiring['f08'] = type(executor).__name__ if executor is not None else 'NOT WIRED (dừng ở APPROVED)'
    meetings = MeetingSourceStore(data / 'meeting_sources.sqlite3')
    if limits is None:
        from agent.state import AgentLimits
        from runtime.v3 import f03_parallel_from_env
        limits = AgentLimits(planning_enabled=_flag('TASKMATE_PLANNING_ENABLED'), f03_parallel=f03_parallel_from_env())
    wiring['planning'] = 'ON (TASKMATE_PLANNING_ENABLED)' if limits.planning_enabled else 'OFF'
    deps = AgentDeps(plane=agent_plane, llm=llm, clock=clock, recommender=recommender, limits=limits,
                     validator=F07ProposalValidator(plane, sessions, read_timeout_s=read_timeout_s,
                                                    trace_store=trace_store, meetings=meetings),
                     review=review, write_basis_plane=plane,      # B1: before-state đọc fresh, không qua cache V3
                     work_item_fingerprint=compute_work_item_fingerprint,
                     # Graph: có F07 revalidate mà thiếu F08 → INVALIDATED (fail closed); không có cả hai → APPROVED.
                     approval_validator=revalidator if executor is not None else None,
                     executor=executor, execution_store=review,
                     # Ô chat chung → F02: Agent đăng ký nguyên văn tin nhắn vào CÙNG kho F07 đọc (MEETING_SPAN).
                     meeting_sources=meetings)
    runner = AgentRunner(deps, trace_sink=ObservabilityTraceSink(trace_store),
                         checkpointer=open_sqlite_checkpointer(data / 'agent_checkpoints.sqlite3'))
    wiring.update({'agent': 'LangGraph AgentRunner (SQLite checkpointer)', 'llm': type(llm).__name__,
                   'f07': 'validator.proposal + validator.revalidate (production)',
                   'f06': 'SQLiteReviewService (durable; required-role policy của agent.hitl)',
                   'trace': 'observability.TraceStore'})
    # Provider/model của LLMPort đang dùng (một provider cho cả runtime, không fallback) — hiển thị ở UI/trace wiring.
    wiring['llm_provider'] = str(getattr(llm, 'provider', None)
                                 or ('anthropic' if type(llm).__name__ == 'AnthropicLLM' else 'custom'))
    wiring['llm_model'] = str(getattr(llm, 'model_version', '') or '?')
    wiring['f02_sources'] = ('MeetingSourceStore (SQLite bền, server-side) → F07 meeting_sources; nguồn từ '
                             'start_meeting hoặc Agent REGISTER_MEETING_SOURCE (ô chat chung)')
    return Runtime(runner=runner, review=review, trace_store=trace_store, plane=plane, revalidator=revalidator,
                   executor=executor, sessions=sessions, read_timeout_s=read_timeout_s, wiring=wiring,
                   meetings=meetings)


__all__ = ['SystemClock', 'SessionDirectory', 'StaticSessionDirectory', 'ObservabilityTraceSink', 'FreshPlaneRead',
           'PlaneReadSnapshotBridge', 'MeetingSourceStore', 'F07ProposalValidator', 'RequesterTrackingReviewService',
           'F07ApprovalRevalidator', 'ExecutorFactory', 'RecommenderFactory', 'Runtime', 'build_runtime',
           'as_port_result']
