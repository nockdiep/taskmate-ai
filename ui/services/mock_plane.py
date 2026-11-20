"""Plane MOCK cho demo: một kho dữ liệu in-memory theo project, tách READ và WRITE.

- `MockPlaneReader`: READ contract (§9.1) — Agent, F03, F07 dùng. Trả PaginatedResult có `complete`/`provenance`.
- `MockPlaneWriter`: WRITE — CHỈ Executor mock giữ. Không có token thật, không gọi mạng.
Đây KHÔNG chứng minh đã kết nối Plane Cloud (P01–P07 vẫn PENDING GATE); UI gắn nhãn MOCK.
"""
from __future__ import annotations

import itertools
import threading
from datetime import datetime, timezone

from shared.models import (
    CreateWorkItemPayload,
    ErrorCode,
    MemberSummary,
    PaginatedResult,
    PlaneRef,
    UpdateWorkItemPayload,
    WorkItemSummary,
)

from .text import fold, overlap

READ_PROVENANCE = 'mock-plane:ui-demo-v2 (READ mock, chưa qua API Gate)'
SEARCH_MIN_OVERLAP = 0.6


class PlaneToolError(Exception):
    """Lỗi có mã của tool READ/WRITE (File 02 §9)."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        self.code = code
        super().__init__(f'{code.value}: {message}')


class WriteTimeout(PlaneToolError):
    """Mô phỏng timeout SAU khi request đã tới Plane: không biết đã ghi hay chưa."""

    def __init__(self) -> None:
        super().__init__(ErrorCode.TIMEOUT, 'write timeout (mock)')


def _now() -> datetime:
    return datetime.now(timezone.utc)


class MockPlaneStore:
    """Dữ liệu Plane giả lập của MỘT project. Mỗi lần reset sandbox tạo store mới từ seed."""

    def __init__(self, project_id: str, *, members: list[MemberSummary], cycles: list[PlaneRef],
                 labels: list[PlaneRef], states: list[PlaneRef], done_state_ids: list[str],
                 work_items: list[WorkItemSummary]) -> None:
        self.project_id = project_id
        self._lock = threading.RLock()
        self.members = [m.model_copy(deep=True) for m in members]
        self.cycles = [c.model_copy(deep=True) for c in cycles]
        self.labels = [x.model_copy(deep=True) for x in labels]
        self.states = [x.model_copy(deep=True) for x in states]
        self.done_state_ids = set(done_state_ids)
        self.work_items: dict[str, WorkItemSummary] = {w.work_item_id: w.model_copy(deep=True) for w in work_items}
        self.client_refs: dict[str, str] = {}          # client_ref (action_id) -> work_item_id, để đối soát
        # Tiêu chí chấp nhận đã ghi, theo work_item_id. WorkItemSummary (shared) không có trường này và cách
        # biểu diễn AC trên Plane thật chưa chốt (G05 — NEEDS DECISION), nên mock lưu riêng thay vì bịa mapping.
        self.acceptance_criteria: dict[str, list[str]] = {}
        self._seq = itertools.count(1)
        # Điều khiển mô phỏng lỗi cho test/demo (không có trên Plane thật).
        self.incomplete_reads: set[str] = set()         # tên tool trả complete=False
        self.fail_next_writes: list[str] = []            # 'CREATE_TIMEOUT' | 'ATTACH_CYCLE'
        self.write_calls: list[tuple[str, str]] = []     # nhật ký ghi (kiểm tra không ghi ngoài Executor)

    def reader(self) -> 'MockPlaneReader':
        return MockPlaneReader(self)

    def writer(self) -> 'MockPlaneWriter':
        return MockPlaneWriter(self)


class MockPlaneReader:
    """READ-only. Không có phương thức ghi."""

    def __init__(self, store: MockPlaneStore) -> None:
        self._s = store

    def _scope(self, project_id: str) -> None:
        if project_id != self._s.project_id:
            raise PlaneToolError(ErrorCode.SCOPE_VIOLATION, 'project ngoài phạm vi của adapter')

    def _page(self, tool: str, items: list) -> PaginatedResult:
        incomplete = tool in self._s.incomplete_reads
        return PaginatedResult(items=items, complete=not incomplete, next_cursor='mock-cursor' if incomplete else None,
                               fetched_at=_now(), provenance=READ_PROVENANCE)

    def list_members(self, project_id: str) -> PaginatedResult[MemberSummary]:
        self._scope(project_id)
        with self._s._lock:
            return self._page('list_members', [m.model_copy(deep=True) for m in self._s.members])

    def list_cycles(self, project_id: str) -> PaginatedResult[PlaneRef]:
        self._scope(project_id)
        with self._s._lock:
            return self._page('list_cycles', [c.model_copy(deep=True) for c in self._s.cycles])

    def list_labels(self, project_id: str) -> PaginatedResult[PlaneRef]:
        self._scope(project_id)
        with self._s._lock:
            return self._page('list_labels', [x.model_copy(deep=True) for x in self._s.labels])

    def search_work_items(self, project_id: str, *, query: str | None = None,
                          assignee_id: str | None = None) -> PaginatedResult[WorkItemSummary]:
        """Tìm theo từ khóa (mock). Trả cả item có độ trùng từ khóa ≥ 50% để Agent tự đánh giá trùng."""
        self._scope(project_id)
        with self._s._lock:
            items = list(self._s.work_items.values())
        if assignee_id is not None:
            items = [w for w in items if assignee_id in w.assignee_ids]
        if query:
            items = [w for w in items if fold(w.title) == fold(query) or overlap(w.title, query) >= SEARCH_MIN_OVERLAP]
        return self._page('search_work_items', [w.model_copy(deep=True) for w in items])

    def get_work_item(self, project_id: str, work_item_id: str) -> WorkItemSummary | None:
        self._scope(project_id)
        with self._s._lock:
            w = self._s.work_items.get(work_item_id)
            return w.model_copy(deep=True) if w else None

    def get_acceptance_criteria(self, project_id: str, work_item_id: str) -> list[str] | None:
        """MOCK-only (không thuộc PlaneReader Protocol): AC đã lưu của item để Executor mock read-back.
        None = item không tồn tại; [] = item không có AC."""
        self._scope(project_id)
        with self._s._lock:
            if work_item_id not in self._s.work_items:
                return None
            return list(self._s.acceptance_criteria.get(work_item_id, []))

    def read_back(self, project_id: str, work_item_id: str) -> tuple[WorkItemSummary | None, list[str] | None]:
        """Read the item and its criteria from the same version of the mock store."""
        with self._s._lock:
            return (self.get_work_item(project_id, work_item_id),
                    self.get_acceptance_criteria(project_id, work_item_id))

    def is_done(self, project_id: str, item: WorkItemSummary) -> bool:
        self._scope(project_id)
        return item.state_id in self._s.done_state_ids


class MockPlaneWriter:
    """WRITE mock — chỉ Executor giữ object này."""

    def __init__(self, store: MockPlaneStore) -> None:
        self._s = store

    def _scope(self, project_id: str) -> None:
        if project_id != self._s.project_id:
            raise PlaneToolError(ErrorCode.SCOPE_VIOLATION, 'project ngoài phạm vi của adapter')

    def _maybe_fail(self, step: str) -> str | None:
        if self._s.fail_next_writes and self._s.fail_next_writes[0] == step:
            return self._s.fail_next_writes.pop(0)
        return None

    def create_work_item(self, project_id: str, payload: CreateWorkItemPayload, *, client_ref: str) -> str:
        """Tạo item (không gắn Cycle — Cycle là bước 2 theo D18). Trả Plane ID."""
        self._scope(project_id)
        with self._s._lock:
            wid = f'MOCK-{next(self._s._seq):04d}'
            now = _now()
            todo = next((s.id for s in self._s.states if s.id not in self._s.done_state_ids), None)
            self._s.work_items[wid] = WorkItemSummary(
                work_item_id=wid, project_id=project_id, title=payload.title, description=payload.description,
                assignee_ids=list(payload.assignee_ids or []), state_id=todo, cycle_id=None,
                label_ids=list(payload.label_ids or []), priority=payload.priority, due_date=payload.due_date,
                created_at=now, updated_at=now)
            self._s.acceptance_criteria[wid] = list(payload.acceptance_criteria or [])
            self._s.client_refs[client_ref] = wid
            self._s.write_calls.append(('CREATE', wid))
            if self._maybe_fail('CREATE_TIMEOUT'):
                raise WriteTimeout()          # đã ghi nhưng client không nhận được phản hồi
            return wid

    def update_work_item(self, project_id: str, payload: UpdateWorkItemPayload) -> None:
        self._scope(project_id)
        wid = payload.work_item_id
        with self._s._lock:
            item = self._s.work_items.get(wid)
            if item is None:
                raise PlaneToolError(ErrorCode.NOT_FOUND, 'work item không tồn tại')
            patch = payload.model_dump(exclude={'operation', 'work_item_id'})
            if 'acceptance_criteria' in patch:
                self._s.acceptance_criteria[wid] = list(patch.pop('acceptance_criteria') or [])
            self._s.work_items[wid] = item.model_copy(update={**patch, 'updated_at': _now()})
            self._s.write_calls.append(('UPDATE', wid))

    def attach_cycle(self, project_id: str, work_item_id: str, cycle_id: str) -> None:
        self._scope(project_id)
        with self._s._lock:
            if self._maybe_fail('ATTACH_CYCLE'):
                raise PlaneToolError(ErrorCode.UPSTREAM_ERROR, 'attach cycle failed (mock)')
            w = self._s.work_items.get(work_item_id)
            if w is None:
                raise PlaneToolError(ErrorCode.NOT_FOUND, 'work item không tồn tại')
            if cycle_id not in {c.id for c in self._s.cycles}:
                raise PlaneToolError(ErrorCode.NOT_FOUND, 'cycle không tồn tại')
            self._s.work_items[work_item_id] = w.model_copy(update={'cycle_id': cycle_id, 'updated_at': _now()})
            self._s.write_calls.append(('ATTACH_CYCLE', work_item_id))

    def find_by_client_ref(self, project_id: str, client_ref: str) -> str | None:
        """Đối soát sau timeout: tìm item đã tạo theo dấu vết client_ref (action_id)."""
        self._scope(project_id)
        with self._s._lock:
            return self._s.client_refs.get(client_ref)
