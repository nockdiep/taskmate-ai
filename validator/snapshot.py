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

InMemoryPlaneSnapshot là bản cài đặt dùng cho mock/test và cho adapter nào đã đọc sẵn toàn bộ dữ liệu.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Protocol, runtime_checkable

from shared.models import MemberSummary, PaginatedResult, PlaneRef, WorkItemSummary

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


def _empty(complete: bool = True) -> PaginatedResult:
    return PaginatedResult(items=[], complete=complete, fetched_at=datetime.now(timezone.utc))


class InMemoryPlaneSnapshot:
    """Snapshot từ các PaginatedResult có sẵn (mock, seed, hoặc dữ liệu adapter đã đọc)."""

    def __init__(self, project_id: str, *,
                 members: PaginatedResult[MemberSummary] | None = None,
                 cycles: PaginatedResult[PlaneRef] | None = None,
                 labels: PaginatedResult[PlaneRef] | None = None,
                 states: PaginatedResult[PlaneRef] | None = None,
                 work_items: PaginatedResult[WorkItemSummary] | None = None):
        self._project_id = project_id
        self._members = members or _empty()
        self._refs: dict[str, PaginatedResult[PlaneRef]] = {
            'CYCLE': cycles or _empty(), 'LABEL': labels or _empty(), 'STATE': states or _empty()}
        self._work_items = work_items or _empty()

    @property
    def project_id(self) -> str:
        return self._project_id

    def members(self) -> PaginatedResult[MemberSummary]:
        return self._members

    def refs(self, kind: RefKind) -> PaginatedResult[PlaneRef]:
        return self._refs[kind]

    def get_work_item(self, work_item_id: str) -> WorkItemLookup:
        for wi in self._work_items.items:
            if wi.work_item_id == work_item_id:
                return WorkItemLookup('FOUND', wi)
        return WorkItemLookup('NOT_FOUND' if self._work_items.complete else 'UNKNOWN')
