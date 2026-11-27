"""Plane Cloud v2 workspace project discovery (READ, GET only) cho workspace mode.

Bằng chứng Live READ 2026-11-26 (chỉ GET, token READ):
- `GET /api/v2/workspaces/{slug}/projects/?paginate=cursor&per_page=N` → `{data, has_more, next_cursor, pagination}`;
  đi trang với per_page=1/2/3 ra đúng cùng tập, không trùng, kết thúc `has_more=false, next_cursor=null`.
- Mặc định không trả project đã lưu trữ (v1 có thêm 1 project archived).
- v1 `/projects/` với cursor + per_page nhỏ trả TRÙNG / BỎ SÓT project → KHÔNG dùng v1 để liệt kê.

Chỉ coi là đầy đủ khi đi hết trang theo đúng giao thức; mọi bất thường (HTTP khác 200, schema lạ, trùng ID, cursor
lặp, trang dài hơn per_page, row đã archived/deleted lẫn vào) → None (không có dữ liệu) — không bao giờ trả danh sách
đọc thiếu như danh sách đủ. Discovery chỉ cho biết project TỒN TẠI; quyền luôn xác minh riêng qua roster của project.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    import httpx

MAX_PAGES = 500


@dataclass(frozen=True)
class DiscoveredProject:
    project_id: str
    name: str


class CloudWorkspaceProjects:
    def __init__(self, *, workspace_slug: str, api_key: str, per_page: int = 100,
                 transport: 'httpx.BaseTransport | None' = None, timeout_s: float = 10.0):
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', workspace_slug):
            raise ValueError('invalid Plane workspace slug')
        if not 1 <= per_page <= 100:
            raise ValueError('per_page must be between 1 and 100')
        self._workspace = workspace_slug
        self._key = api_key
        self._per_page = per_page
        self._transport = transport
        self._timeout_s = timeout_s

    def __call__(self) -> list[DiscoveredProject] | None:
        """Danh sách project ĐẦY ĐỦ mà token READ nhìn thấy, hoặc None nếu không chứng minh được là đầy đủ."""
        import httpx

        url = f'https://api.plane.so/api/v2/workspaces/{self._workspace}/projects/'
        params = {'paginate': 'cursor', 'per_page': str(self._per_page)}
        found: dict[str, DiscoveredProject] = {}
        cursors: set[str] = set()
        try:
            with httpx.Client(headers={'X-Api-Key': self._key}, follow_redirects=False,
                              transport=self._transport, timeout=self._timeout_s) as client:
                for _ in range(MAX_PAGES):
                    response = client.get(url, params=params)
                    if response.status_code != 200:
                        return None
                    page = response.json()
                    if (not isinstance(page, dict) or not isinstance(page.get('data'), list)
                            or len(page['data']) > self._per_page):
                        return None
                    for row in page['data']:
                        if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                            return None
                        pid = str(UUID(row['id']))
                        name = row.get('name')
                        if pid in found or not isinstance(name, str) or not name.strip():
                            return None
                        if row.get('archived_at') is not None or row.get('deleted_at') is not None:
                            return None          # v2 không trả archived theo mặc định: lẫn vào = response lạ
                        found[pid] = DiscoveredProject(pid, name.strip())
                    more, cursor = page.get('has_more'), page.get('next_cursor')
                    if more is False and cursor is None:
                        return list(found.values())
                    if (more is not True or not page['data'] or not isinstance(cursor, str)
                            or not cursor.strip() or cursor in cursors):
                        return None
                    cursors.add(cursor)
                    params['cursor'] = cursor
        except (httpx.HTTPError, ValueError, TypeError, KeyError):
            return None
        return None


__all__ = ['CloudWorkspaceProjects', 'DiscoveredProject']
