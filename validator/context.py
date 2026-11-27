"""Ngữ cảnh actor đã xác thực + interface snapshot đọc Plane cho F07.

AuthenticatedActorContext
    CHỈ backend tạo, từ server session (đặc tả §7.1: "actor lấy từ server session, không dùng client-supplied
    actor_id"). Dùng AuthenticatedActorContext.from_server_session(...). Không bao giờ dựng từ body request,
    từ ProposedAction, hay từ ReviewDecisionInput (ReviewDecisionInput cố ý không có actor_id).

PlaneReadSnapshot
    Dữ liệu Plane đã đọc của MỘT project (project_id do server xác định). Danh sách trả PaginatedResult có cờ
    complete; complete=False nghĩa "chưa đọc đủ" — F07 không kết luận "không tồn tại / không trùng" trên đó.
    get_work_item trả WorkItemLookup (FOUND / NOT_FOUND / UNKNOWN), cùng quy ước với validator.snapshot.

InMemoryPlaneSnapshot (bản ở module này) kế thừa validator.snapshot.InMemoryPlaneSnapshot nên thỏa cả
interface cũ (members()/refs()) lẫn interface mới (list_*/search_work_items).
"""
from __future__ import annotations

import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Literal, Protocol, runtime_checkable

from shared.models import ApproverRole, MemberSummary, PaginatedResult, PlaneRef, WorkItemSummary
from validator.snapshot import InMemoryPlaneSnapshot as _LegacyInMemorySnapshot
from validator.snapshot import WorkItemLookup

PlaneRole = Literal['admin', 'member', 'guest', 'unknown']
SERVER_SESSION = 'server_session'

# Plane: 20 = Admin, 15 = Member, 10 = Viewer (bản cũ), 5 = Guest. Viewer coi như guest (chỉ đọc).
_PLANE_ROLE_ALIASES: dict[str, PlaneRole] = {
    'admin': 'admin', '20': 'admin', 'owner': 'admin',
    'member': 'member', '15': 'member', 'contributor': 'member',
    'viewer': 'guest', '10': 'guest', 'guest': 'guest', '5': 'guest', 'commenter': 'guest',
}


_PLANE_ROLE_PREFIXES = ('workspace:', 'project:')


def normalize_plane_role(value: object) -> PlaneRole:
    """Chuẩn hóa vai trò Plane; giá trị lạ/thiếu → 'unknown' (fail-closed: không được ghi).

    Plane READ adapter trả `MemberSummary.role = "workspace:<role>"` (plane/mcp_read_adapter.py; F08 `_norm_role`
    cũng bỏ tiền tố này) → bỏ tiền tố `workspace:` / `project:` rồi mới tra bảng alias."""
    if isinstance(value, bool) or value is None:
        return 'unknown'
    key = str(value).strip().lower()
    for prefix in _PLANE_ROLE_PREFIXES:
        if key.startswith(prefix):
            key = key[len(prefix):].strip()
            break
    return _PLANE_ROLE_ALIASES.get(key, 'unknown')


@dataclass(frozen=True)
class AuthenticatedActorContext:
    """Danh tính người dùng do backend lấy từ server session.

    - actor_id: ID tài khoản TaskMate (ghi vào Approval/PermissionSnapshot).
    - plane_member_id: Plane member ID tương ứng (để đối chiếu assignee / danh sách member).
    - taskmate_role: vai trò TaskMate trong project (ApproverRole).
    - plane_role: vai trò thật trên Plane, đã chuẩn hóa ('admin'/'member'/'guest'/'unknown').
    - source: luôn "server_session"; giá trị khác bị từ chối.
    """
    actor_id: str
    project_id: str
    plane_member_id: str
    taskmate_role: ApproverRole
    plane_role: PlaneRole
    authenticated_at: datetime
    source: Literal['server_session'] = field(default=SERVER_SESSION)

    def __post_init__(self) -> None:
        if self.source != SERVER_SESSION:
            raise ValueError('AuthenticatedActorContext chỉ được tạo từ server session')
        for name in ('actor_id', 'project_id', 'plane_member_id'):
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f'{name} phải là chuỗi khác rỗng')
        object.__setattr__(self, 'taskmate_role', ApproverRole(self.taskmate_role))
        object.__setattr__(self, 'plane_role', normalize_plane_role(self.plane_role))
        at = self.authenticated_at
        if not isinstance(at, datetime) or at.tzinfo is None or at.utcoffset() is None:
            raise ValueError('authenticated_at phải là datetime có múi giờ')
        object.__setattr__(self, 'authenticated_at', at.astimezone(timezone.utc))

    @classmethod
    def from_server_session(cls, *, actor_id: str, project_id: str, plane_member_id: str,
                            taskmate_role: ApproverRole | str, plane_role: object,
                            authenticated_at: datetime) -> 'AuthenticatedActorContext':
        """Điểm tạo duy nhất được khuyến nghị: backend gọi sau khi xác thực session."""
        return cls(actor_id=actor_id, project_id=project_id, plane_member_id=plane_member_id,
                   taskmate_role=ApproverRole(taskmate_role), plane_role=normalize_plane_role(plane_role),
                   authenticated_at=authenticated_at)

    @property
    def plane_can_write(self) -> bool:
        return self.plane_role in ('admin', 'member')


@runtime_checkable
class PlaneReadSnapshot(Protocol):
    """Read contract F07 cần (tên theo READ tool registry File 02: list_members, list_cycles, ...)."""

    @property
    def project_id(self) -> str: ...

    def list_members(self) -> PaginatedResult[MemberSummary]: ...

    def list_cycles(self) -> PaginatedResult[PlaneRef]: ...

    def list_labels(self) -> PaginatedResult[PlaneRef]: ...

    def list_states(self) -> PaginatedResult[PlaneRef]: ...

    def get_work_item(self, work_item_id: str) -> WorkItemLookup: ...

    def search_work_items(self, query: str | None = None) -> PaginatedResult[WorkItemSummary]: ...


def _fold(text: str) -> str:
    return unicodedata.normalize('NFC', text).casefold().strip()


class InMemoryPlaneSnapshot(_LegacyInMemorySnapshot):
    """Snapshot dựng sẵn cho test/mock. Danh sách không truyền vào = CHƯA ĐỌC (complete=False)."""

    def list_members(self) -> PaginatedResult[MemberSummary]:
        return self.members()

    def list_cycles(self) -> PaginatedResult[PlaneRef]:
        return self.refs('CYCLE')

    def list_labels(self) -> PaginatedResult[PlaneRef]:
        return self.refs('LABEL')

    def list_states(self) -> PaginatedResult[PlaneRef]:
        return self.refs('STATE')

    def search_work_items(self, query: str | None = None) -> PaginatedResult[WorkItemSummary]:
        """Lọc theo chuỗi con của title (không phân biệt hoa thường). Giữ nguyên complete của nguồn."""
        src = self._work_items
        items = [wi for wi in src.items if wi.project_id == self.project_id]
        if query:
            q = _fold(query)
            items = [wi for wi in items if q in _fold(wi.title)]
        return PaginatedResult[WorkItemSummary](items=items, complete=src.complete, next_cursor=src.next_cursor,
                                                fetched_at=src.fetched_at, provenance=src.provenance)


class LegacySnapshotView:
    """Bọc PlaneReadSnapshot mới thành interface cũ (members()/refs()/get_work_item) để dùng lại phần
    kiểm tra ID/scope đã có ở validator.validate mà không viết lại."""

    def __init__(self, snap: PlaneReadSnapshot):
        self._snap = snap

    @property
    def project_id(self) -> str:
        return self._snap.project_id

    def members(self) -> PaginatedResult[MemberSummary]:
        return self._snap.list_members()

    def refs(self, kind: str) -> PaginatedResult[PlaneRef]:
        return {'CYCLE': self._snap.list_cycles, 'LABEL': self._snap.list_labels,
                'STATE': self._snap.list_states}[kind]()

    def get_work_item(self, work_item_id: str) -> WorkItemLookup:
        return self._snap.get_work_item(work_item_id)


__all__ = ['AuthenticatedActorContext', 'PlaneReadSnapshot', 'InMemoryPlaneSnapshot', 'LegacySnapshotView',
           'WorkItemLookup', 'normalize_plane_role', 'PlaneRole', 'SERVER_SESSION']
