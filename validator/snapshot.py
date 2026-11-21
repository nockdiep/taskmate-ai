"""Interface "snapshot đọc Plane" mà F07 cần — Nhánh 2 cắm adapter thật (MCP/REST) sau.

F07 chỉ cần 3 thao tác đọc trên MỘT project:
- members()            → PaginatedResult[MemberSummary]
- refs(kind)           → PaginatedResult[PlaneRef] với kind CYCLE / LABEL / STATE
- get_work_item(id)    → WorkItemLookup (FOUND / NOT_FOUND / UNKNOWN)

Quy ước bắt buộc với adapter:
- Danh sách đọc thiếu trang → complete=False. F07 KHÔNG kết luận "không tồn tại" khi complete=False.
- get_work_item: NOT_FOUND chỉ khi chắc chắn không có trong project (404 đã xác minh / danh sách đầy đủ);
  lỗi mạng, 429, timeout, đọc thiếu → UNKNOWN.
- Adapter không ném exception cho lỗi đọc thông thường; trả complete=False / UNKNOWN.
- Danh sách có ≥2 bản ghi cùng ID nhưng khác dữ kiện (project/status/eligible) → F07 coi là mâu thuẫn và
  trả READ-001; get_work_item trả FOUND thì item.work_item_id PHẢI bằng ID đã hỏi.
- get_work_item: ≥2 bản ghi cùng work_item_id mà khác BẤT KỲ field nào của WorkItemSummary (so bằng
  compute_work_item_fingerprint, không phụ thuộc thứ tự) → UNKNOWN; chỉ FOUND khi các bản trùng giống hệt.

InMemoryPlaneSnapshot là bản cài đặt dùng cho mock/test và cho adapter nào đã đọc sẵn toàn bộ dữ liệu.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Protocol, runtime_checkable

from shared.models import MemberSummary, PaginatedResult, PlaneRef, WorkItemSummary
from validator.fingerprint import compute_work_item_fingerprint

RefKind = Literal['CYCLE', 'LABEL', 'STATE']


@dataclass(frozen=True)
class WorkItemLookup:
    status: Literal['FOUND', 'NOT_FOUND', 'UNKNOWN']
    item: WorkItemSummary | None = None

    def __post_init__(self) -> None:
        if (self.status == 'FOUND') != (self.item is not None):
            raise ValueError('FOUND phải kèm item; NOT_FOUND/UNKNOWN không có item')


@runtime_checkable
class PlaneReadSnapshot(Protocol):
    """Dữ liệu Plane đã đọc của MỘT project (project_id do server xác định, không lấy từ payload)."""

    @property
    def project_id(self) -> str: ...

    def members(self) -> PaginatedResult[MemberSummary]: ...

    def refs(self, kind: RefKind) -> PaginatedResult[PlaneRef]: ...

    def get_work_item(self, work_item_id: str) -> WorkItemLookup: ...


def _not_read() -> PaginatedResult:
    """Dữ liệu không được cung cấp = CHƯA ĐỌC (complete=False), không phải "đã đọc và rỗng" —
    để F07 trả READ-001 thay vì kết luận nhầm "không thuộc project"."""
    return PaginatedResult(items=[], complete=False, fetched_at=datetime.now(timezone.utc),
                           provenance='not_provided')


class InMemoryPlaneSnapshot:
    """Snapshot từ các PaginatedResult có sẵn (mock, seed, hoặc dữ liệu adapter đã đọc).

    Danh sách nào không truyền vào được coi là CHƯA ĐỌC (complete=False). Muốn khẳng định
    "project không có label nào" phải truyền rõ PaginatedResult(items=[], complete=True)."""

    def __init__(self, project_id: str, *,
                 members: PaginatedResult[MemberSummary] | None = None,
                 cycles: PaginatedResult[PlaneRef] | None = None,
                 labels: PaginatedResult[PlaneRef] | None = None,
                 states: PaginatedResult[PlaneRef] | None = None,
                 work_items: PaginatedResult[WorkItemSummary] | None = None):
        self._project_id = project_id
        self._members = members if members is not None else _not_read()
        self._refs: dict[str, PaginatedResult[PlaneRef]] = {
            'CYCLE': cycles if cycles is not None else _not_read(),
            'LABEL': labels if labels is not None else _not_read(),
            'STATE': states if states is not None else _not_read()}
        self._work_items = work_items if work_items is not None else _not_read()

    @property
    def project_id(self) -> str:
        return self._project_id

    def members(self) -> PaginatedResult[MemberSummary]:
        return self._members

    def refs(self, kind: RefKind) -> PaginatedResult[PlaneRef]:
        return self._refs[kind]

    def get_work_item(self, work_item_id: str) -> WorkItemLookup:
        hits = [wi for wi in self._work_items.items if wi.work_item_id == work_item_id]
        if hits:
            # Nhiều bản ghi cùng ID nhưng khác dữ kiện (project, title, priority, assignee, cycle, updated_at, …)
            # → mâu thuẫn, không chọn theo thứ tự (Codex PR #5 P2). So bằng fingerprint toàn schema WorkItemSummary
            # (id list đã sắp xếp → không phụ thuộc thứ tự) = đúng dữ kiện F07 dùng cho STALE/RBAC/scope.
            if len({compute_work_item_fingerprint(wi) for wi in hits}) > 1:
                return WorkItemLookup('UNKNOWN')
            return WorkItemLookup('FOUND', hits[0])
        return WorkItemLookup('NOT_FOUND' if self._work_items.complete else 'UNKNOWN')
