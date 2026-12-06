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

from plane import telemetry
from plane.http_pool import sync_client
from plane.read_failure import ReadFailure, data_failure, from_exception, from_status
import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

if TYPE_CHECKING:
    import httpx

MAX_PAGES = 500
logger = logging.getLogger(__name__)


def _incomplete(reason: str, **safe: object) -> None:
    """Log AN TOÀN vì sao discovery không chứng minh được danh sách đầy đủ — không body/token. Hành vi không đổi."""
    logger.warning('plane discovery incomplete reason=%s %s', reason, ' '.join(f'{k}={v}' for k, v in safe.items()))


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
        return self.fetch()[0]

    def fetch(self) -> tuple[list[DiscoveredProject] | None, ReadFailure | None]:
        """Như __call__, kèm nguyên nhân an toàn khi không chứng minh được danh sách đầy đủ."""
        with telemetry.timed('discovery') as t:
            found, failure = self._fetch()
            t.ok = found is not None
        return found, failure

    def _fetch(self) -> tuple[list[DiscoveredProject] | None, ReadFailure | None]:
        import httpx

        url = f'https://api.plane.so/api/v2/workspaces/{self._workspace}/projects/'
        params = {'paginate': 'cursor', 'per_page': str(self._per_page)}
        found: dict[str, DiscoveredProject] = {}
        cursors: set[str] = set()
        try:
            with sync_client(api_key=self._key, transport=self._transport, timeout=self._timeout_s) as client:
                for _ in range(MAX_PAGES):
                    response = client.get(url, params=params)
                    if response.status_code != 200:
                        _incomplete('http_status', status=response.status_code,
                                    retry_after='Retry-After' in response.headers)
                        return None, from_status(response.status_code, response.headers)
                    page = response.json()
                    if (not isinstance(page, dict) or not isinstance(page.get('data'), list)
                            or len(page['data']) > self._per_page):
                        _incomplete('malformed_page')
                        return None, data_failure('malformed_page')
                    for row in page['data']:
                        if not isinstance(row, dict) or not isinstance(row.get('id'), str):
                            _incomplete('malformed_row')
                            return None, data_failure('malformed_row')
                        pid = str(UUID(row['id']))
                        name = row.get('name')
                        if pid in found or not isinstance(name, str) or not name.strip():
                            _incomplete('duplicate_or_unnamed_row')
                            return None, data_failure('duplicate_or_unnamed_row')
                        if row.get('archived_at') is not None or row.get('deleted_at') is not None:
                            _incomplete('archived_row')
                            return None, data_failure('archived_row')   # v2 không trả archived theo mặc định: lẫn vào = response lạ
                        found[pid] = DiscoveredProject(pid, name.strip())
                    more, cursor = page.get('has_more'), page.get('next_cursor')
                    if more is False and cursor is None:
                        return list(found.values()), None
                    if (more is not True or not page['data'] or not isinstance(cursor, str)
                            or not cursor.strip() or cursor in cursors):
                        _incomplete('inconsistent_cursor')
                        return None, data_failure('inconsistent_cursor')
                    cursors.add(cursor)
                    params['cursor'] = cursor
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            _incomplete('exception', type=type(exc).__name__)
            return None, from_exception(exc)
        _incomplete('page_limit')
        return None, data_failure('page_limit')


__all__ = ['CloudWorkspaceProjects', 'DiscoveredProject']
