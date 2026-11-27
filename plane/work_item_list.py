"""Plane Cloud REST v1 Work Item list for the READ adapter's work_item_source hook (search_work_items / get_work_item).

Why: MCP list_project_issues rows lack assignees/labels/cycle/target_date/description/state_group/project, so the MCP
path reads one detail per item (1 + N calls, 6–16 s live for 16 items) and MCP 0.1.5 detail returns cycle_id = null for
items that ARE in a cycle (verified live 2026-11-23: REST cycle distribution == Plane cycle total_issues, 16/16). One
REST list page carries the full detail fields, including `project` on every row (ownership proof, H-01).

Same rules as CloudProjectMembership: READ only, X-Api-Key, no redirects, every page validated, never reuse a cursor,
return rows ONLY for an exhausted, consistent list; anything else -> None (the adapter fails closed: INCOMPLETE).
Ownership of every row and the mapping are checked by the adapter with its existing helpers.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any
from uuid import UUID

from plane.rest_read import get_page

if TYPE_CHECKING:
    import httpx

MAX_PAGES = 50


class CloudWorkItemList:
    def __init__(self, *, workspace_slug: str, api_key: str, per_page: int = 100,
                 host: str = 'https://api.plane.so', transport: httpx.AsyncBaseTransport | None = None):
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', workspace_slug):
            raise ValueError('invalid Plane workspace slug')
        if not 1 <= per_page <= 100:
            raise ValueError('per_page must be between 1 and 100')
        self._workspace = workspace_slug
        self._key = api_key
        self._per_page = per_page
        self._host = host.rstrip('/')
        self._transport = transport

    async def __call__(self, project_id: str) -> tuple[list[dict[str, Any]], bool] | None:
        """Every Work Item row of the project, or None when the list cannot be proven complete and consistent."""
        import httpx

        try:
            pid = str(UUID(project_id))
            url = f'{self._host}/api/v1/workspaces/{self._workspace}/projects/{pid}/issues/'
            params = {'per_page': str(self._per_page)}
            rows: list[dict[str, Any]] = []
            ids: set[str] = set()
            cursors: set[str] = set()
            async with httpx.AsyncClient(headers={'X-Api-Key': self._key}, follow_redirects=False,
                                         transport=self._transport, timeout=5.0) as client:
                for _ in range(MAX_PAGES):
                    response = await get_page(client, url, params)
                    if response.status_code != 200:
                        return None
                    page = response.json()
                    results = page.get('results') if isinstance(page, dict) else None
                    if not isinstance(results, list) or len(results) > self._per_page:
                        return None
                    for row in results:
                        if not isinstance(row, dict) or not isinstance(row.get('id'), str) or row['id'] in ids:
                            return None
                        ids.add(row['id'])
                        rows.append(row)
                    more, cursor = page.get('next_page_results'), page.get('next_cursor')
                    if more is False:
                        total = page.get('total_count')
                        if total is not None and (isinstance(total, bool) or not isinstance(total, int)
                                                  or total != len(rows)):
                            return None
                        return rows, True
                    if (more is not True or not results or not isinstance(cursor, str) or not cursor.strip()
                            or cursor in cursors):
                        return None
                    cursors.add(cursor)
                    params['cursor'] = cursor
                return None   # too many pages: cannot prove completeness
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            return None
