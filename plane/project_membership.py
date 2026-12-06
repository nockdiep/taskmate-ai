"""Plane Cloud v2 project roster for the READ adapter's project_member_source hook."""
from __future__ import annotations

from plane.http_pool import async_client
import logging
import re
from typing import TYPE_CHECKING
from uuid import UUID

from plane import telemetry
from plane.read_failure import ReadFailure, data_failure, from_exception, from_status
from plane.rest_read import get_page

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger(__name__)


def _incomplete(project_id: str, reason: str, **safe: object) -> None:
    """Log AN TOÀN vì sao roster không chứng minh được là đầy đủ (status / loại lỗi / mã lý do) — không body, không
    token. Hành vi không đổi: caller vẫn nhận None → fail closed."""
    logger.warning('plane roster incomplete project=%s reason=%s %s', project_id, reason,
                   ' '.join(f'{k}={v}' for k, v in safe.items()))


class CloudProjectMembership:
    def __init__(self, *, workspace_slug: str, api_key: str, per_page: int = 100,
                 transport: httpx.AsyncBaseTransport | None = None):
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', workspace_slug):
            raise ValueError('invalid Plane workspace slug')
        if not 1 <= per_page <= 200:
            raise ValueError('per_page must be between 1 and 200')
        self._workspace = workspace_slug
        self._key = api_key
        self._per_page = per_page
        self._transport = transport

    async def __call__(self, project_id: str) -> tuple[dict[str, str], bool] | None:
        """Return only an exhausted roster. Never reuse a cursor or partial IDs across calls."""
        return (await self.fetch(project_id))[0]

    async def fetch(self, project_id: str) -> tuple[tuple[dict[str, str], bool] | None, ReadFailure | None]:
        """Như __call__ nhưng kèm NGUYÊN NHÂN an toàn khi không có roster đầy đủ (timeout / 429 + Retry-After /
        401 / 403 / dữ liệu thiếu) để tầng trên quyết định retry đúng thay vì chỉ thấy INCOMPLETE."""
        with telemetry.timed('roster_rest', detail=str(project_id)[:8]) as t:
            result, failure = await self._fetch(project_id)
            t.ok = result is not None
        return result, failure

    async def _fetch(self, project_id: str) -> tuple[tuple[dict[str, str], bool] | None, ReadFailure | None]:
        import httpx

        pid = project_id
        try:
            pid = str(UUID(project_id))
            url = f'https://api.plane.so/api/v2/workspaces/{self._workspace}/projects/{pid}/members/'
            params = {'fields': 'member_id,role', 'order_by': 'id', 'paginate': 'cursor',
                      'per_page': str(self._per_page)}
            members: dict[str, str] = {}
            cursors: set[str] = set()
            async with async_client(api_key=self._key, transport=self._transport, timeout=5.0) as client:
                for _ in range(50):
                    response = await get_page(client, url, params)
                    if response.status_code != 200:
                        _incomplete(pid, 'http_status', status=response.status_code,
                                    retry_after='Retry-After' in response.headers)
                        return None, from_status(response.status_code, response.headers)
                    page = response.json()
                    if (not isinstance(page, dict) or not isinstance(page.get('data'), list)
                            or len(page['data']) > self._per_page):
                        _incomplete(pid, 'malformed_page')
                        return None, data_failure('malformed_page')
                    for row in page['data']:
                        if not isinstance(row, dict) or not isinstance(row.get('member_id'), str):
                            return None, data_failure('malformed_row')
                        if row.get('project_id', pid) != pid:
                            return None, data_failure('foreign_row')
                        member = str(UUID(row['member_id']))
                        if member in members:
                            return None, data_failure('duplicate_row')
                        role = row.get('role')
                        if not isinstance(role, str) or not role.strip():
                            return None, data_failure('role_missing')
                        members[member] = role
                    more, cursor = page['has_more'], page['next_cursor']
                    if more is False and cursor is None:
                        return (members, True), None
                    if (more is not True or not page['data'] or not isinstance(cursor, str)
                            or not cursor.strip() or cursor in cursors):
                        _incomplete(pid, 'inconsistent_cursor')
                        return None, data_failure('inconsistent_cursor')
                    cursors.add(cursor)
                    params['cursor'] = cursor
        except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
            _incomplete(pid, 'exception', type=type(exc).__name__)
            return None, from_exception(exc)
        _incomplete(pid, 'page_limit')
        return None, data_failure('page_limit')
