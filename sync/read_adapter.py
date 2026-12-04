"""CachedPlaneRead + Gateway (V3.2 §6 CachedPlaneRead, §13.2 Gateway) — hiện thực PlaneReadPort.

Chế độ (ReadMode):
- LOCAL         : chỉ snapshot; thiếu/stale → INCOMPLETE (người gọi abstain, không coi là vắng mặt).
- PREFER_LOCAL  : snapshot đủ + còn hạn → dùng; ngược lại đọc live (fallback có budget của adapter live).
- LIVE_REQUIRED : luôn live (quyền, F07/F08, read-back — KHÔNG đi qua lớp này ở runtime, vẫn hỗ trợ cho chắc).
- REFRESH       : live (người dùng bấm Làm mới).

Quy tắc an toàn:
- list_projects / get_work_item luôn live: phạm vi quyền và detail không lấy từ cache (không biến summary thành detail).
- Snapshot chỉ trả khi generation PUBLISHED (đọc đủ mọi trang lúc sync) → SUCCESS + complete; provenance
  `local_snapshot:<gen8>`; observed_at = thời điểm snapshot (không giả là mới).
- search_work_items(query) lọc cục bộ đúng ngữ nghĩa adapter live (casefold trên title + description).
- Có page_cursor (chỉ khi lần trước live trả cursor) → chuyển live.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from shared.contracts import ToolResult
from shared.models import ErrorCode, MemberSummary, PaginatedResult, PlaneRef, WorkItemSummary
from sync.store import SyncStore

ReadMode = Literal['LOCAL', 'PREFER_LOCAL', 'LIVE_REQUIRED', 'REFRESH']
DEFAULT_MAX_AGE_S = 600.0   # 2 × chu kỳ sync 300s
_MODELS = {'MEMBER': MemberSummary, 'WORK_ITEM': WorkItemSummary, 'STATE': PlaneRef, 'CYCLE': PlaneRef, 'LABEL': PlaneRef}


class CachedPlaneRead:
    """PlaneReadPort đọc snapshot SQLite; fallback live theo ReadMode."""

    def __init__(self, live: Any, store: SyncStore, *, workspace: str, mode: ReadMode = 'PREFER_LOCAL',
                 max_age_s: float = DEFAULT_MAX_AGE_S, now: Callable[[], datetime] | None = None):
        self.live = live
        self.store = store
        self.workspace = workspace
        self.mode = mode
        self.max_age_s = max_age_s
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self.stats = {'hit': 0, 'miss': 0, 'stale': 0, 'live': 0}

    def with_mode(self, mode: ReadMode) -> 'CachedPlaneRead':
        twin = CachedPlaneRead(self.live, self.store, workspace=self.workspace, mode=mode, max_age_s=self.max_age_s,
                               now=self._now)
        twin.stats = self.stats       # thống kê dùng chung
        twin._lock = self._lock
        return twin

    # ------------------------------------------------------------------ nội bộ

    def _count(self, key: str) -> None:
        with self._lock:
            self.stats[key] += 1

    def snapshot_age_s(self, project_id: str) -> float | None:
        info = self.store.snapshot_info(self.workspace, project_id)
        if info is None or info['observed_at'] is None:
            return None
        return max(0.0, (self._now() - info['observed_at']).total_seconds())

    def _local(self, kind: str, tool: str, project_id: str, page_cursor: str | None,
               live_call: Callable[[], ToolResult]) -> ToolResult:
        if self.mode == 'LOCAL' and page_cursor is not None:
            self._count('miss')
            return ToolResult(
                tool_name=tool, call_id=uuid.uuid4().hex,
                status='INCOMPLETE', data=None,
                read_complete=False,
                error_code=ErrorCode.PAGINATION_INCOMPLETE,
                provenance='local_snapshot:unavailable',
                observed_at=self._now()
            )
        if self.mode in ('LIVE_REQUIRED', 'REFRESH') or page_cursor is not None:
            self._count('live')
            return live_call()
        payloads, info = self.store.entities(self.workspace, project_id, kind)
        age = (
            (self._now() - info['observed_at']).total_seconds()
            if info is not None and info['observed_at'] is not None
            else None
        )
        fresh = age is not None and 0 <= age <= self.max_age_s
        if info is not None and fresh:
            self._count('hit')
            items = [_MODELS[kind].model_validate(p) for p in payloads]
            return self._success(tool, items, info)
        self._count('stale' if info is not None else 'miss')
        if self.mode == 'LOCAL':
            return ToolResult(tool_name=tool, call_id=uuid.uuid4().hex, status='INCOMPLETE', data=None,
                              read_complete=False, error_code=ErrorCode.PAGINATION_INCOMPLETE,
                              provenance='local_snapshot:unavailable', observed_at=self._now())
        self._count('live')
        return live_call()

    @staticmethod
    def _success(tool: str, items: list, info: dict) -> ToolResult:
        prov = f"local_snapshot:{info['generation_id'][:8]}"
        page = PaginatedResult[Any](items=items, complete=True, next_cursor=None, fetched_at=info['observed_at'],
                                    provenance=prov)
        return ToolResult(tool_name=tool, call_id=uuid.uuid4().hex, status='SUCCESS', data=page, read_complete=True,
                          provenance=prov, observed_at=info['observed_at'])

    # ------------------------------------------------------------------ PlaneReadPort

    def list_projects(self, *, actor_scope: str, page_cursor: str | None = None, timeout_s: float):
        self._count('live')
        return self.live.list_projects(actor_scope=actor_scope, page_cursor=page_cursor, timeout_s=timeout_s)

    def list_members(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._local('MEMBER', 'list_members', project_id, page_cursor, lambda: self.live.list_members(
            project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s))

    def list_states(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._local('STATE', 'list_states', project_id, page_cursor, lambda: self.live.list_states(
            project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s))

    def list_cycles(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._local('CYCLE', 'list_cycles', project_id, page_cursor, lambda: self.live.list_cycles(
            project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s))

    def list_labels(self, *, project_id: str, page_cursor: str | None = None, timeout_s: float):
        return self._local('LABEL', 'list_labels', project_id, page_cursor, lambda: self.live.list_labels(
            project_id=project_id, page_cursor=page_cursor, timeout_s=timeout_s))

    def search_work_items(self, *, project_id: str, query: str | None = None, page_cursor: str | None = None,
                          timeout_s: float):
        res = self._local('WORK_ITEM', 'search_work_items', project_id, page_cursor,
                          lambda: self.live.search_work_items(project_id=project_id, query=query,
                                                              page_cursor=page_cursor, timeout_s=timeout_s))
        if not query or res.status != 'SUCCESS' or not str(res.provenance or '').startswith('local_snapshot'):
            return res
        q = query.casefold()
        items = [i for i in res.data.items if q in i.title.casefold() or q in (i.description or '').casefold()]
        return res.model_copy(update={'data': res.data.model_copy(update={'items': items})})

    def get_work_item(self, *, project_id: str, work_item_id: str, timeout_s: float):
        self._count('live')   # detail luôn live: cache chỉ có summary, không dựng detail giả
        return self.live.get_work_item(project_id=project_id, work_item_id=work_item_id, timeout_s=timeout_s)
