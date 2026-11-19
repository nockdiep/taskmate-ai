"""WI-07 — Plane READ adapter qua Official Plane MCP (Phương án A, ADR-001 trong docs/08_TEST_RESULTS.md).

Luồng: Agent → PlaneReadAdapter (7 internal read contracts) → allowlist 7 MCP read tools → MCP session
(stdio, `@makeplane/plane-mcp-server`) → parse JSON / lỗi HTTP trong text → DTO shared/models.py →
ToolResult (shared/contracts.py).

Ràng buộc lấy từ Gate:
- G02/G07: chỉ 7 tool READ trong READ_TOOL_ALLOWLIST; mọi tool khác bị chặn TRƯỚC transport,
  lỗi SCOPE_VIOLATION.
- G03/G10: member bỏ email; eligible = is_active and not is_bot (bot "Plane" → eligible=False).
- G04: list_project_issues chỉ có 7 trường rút gọn → enrich bằng get_issue_using_readable_identifier.
- G08: lỗi HTTP có thể về với is_error=False, text "…status code 404" → parse mã HTTP từ text.
- Phân trang: next_page_results=True hoặc len(results) < total_count → complete=False + next_cursor,
  ToolResult INCOMPLETE + PAGINATION_INCOMPLETE. Read đầy đủ thì bỏ next_cursor thô của Plane
  (Plane vẫn trả "1000:1:0" khi đã hết trang).

Token chỉ dùng để khởi động MCP server con; không log, không đưa vào ToolResult. Retry chỉ cho READ
(TIMEOUT / RATE_LIMITED / UPSTREAM_ERROR) theo shared.errors.default_retryable.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Protocol, TypeVar

from shared.contracts import ToolResult
from shared.errors import default_retryable
from shared.models import (
    ErrorCode,
    MemberSummary,
    PaginatedResult,
    PlaneCycleID,
    PlaneLabelID,
    PlaneMemberID,
    PlaneProjectID,
    PlaneRef,
    PlaneStateID,
    PlaneWorkItemID,
    Priority,
    ProjectSummary,
    WorkItemDetail,
    WorkItemSummary,
)

logger = logging.getLogger(__name__)

READ_TOOL_ALLOWLIST: frozenset[str] = frozenset({
    'get_projects',
    'get_workspace_members',
    'list_project_issues',
    'get_issue_using_readable_identifier',
    'list_cycles',
    'list_labels',
    'list_states',
})
"""G02/G07: 7 MCP read tools duy nhất được gọi. Danh sách đóng (deny-by-default)."""

PLANE_MCP_PACKAGE = '@makeplane/plane-mcp-server'
PROVENANCE_PREFIX = 'plane-mcp'
DEFAULT_TIMEOUT_SECONDS = 20.0

_STATUS_RE = re.compile(r'status code (\d{3})', re.IGNORECASE)
_REQUEST_FAILED_RE = re.compile(r'^\s*(request failed|error\b)', re.IGNORECASE)
_READABLE_ID_RE = re.compile(r'^([A-Za-z0-9]+)-(\d+)$')
_PLANE_ROLE_BY_NUMBER = {20: 'admin', 15: 'member', 5: 'guest'}
_SENSITIVE_KEYS = frozenset({'email', 'avatar', 'avatar_url', 'api_key', 'token'})

T = TypeVar('T')


# ============================================================================ lỗi

def error_code_for_status(status: int) -> ErrorCode:
    if status == 401:
        return ErrorCode.AUTH_FAILED
    if status == 403:
        return ErrorCode.FORBIDDEN
    if status == 404:
        return ErrorCode.NOT_FOUND
    if status == 429:
        return ErrorCode.RATE_LIMITED
    if status in (408, 504):
        return ErrorCode.TIMEOUT
    return ErrorCode.UPSTREAM_ERROR


def classify_error_text(text: str) -> ErrorCode | None:
    """G08: trả ErrorCode nếu text là thông báo lỗi của MCP server; None nếu trông như dữ liệu."""
    m = _STATUS_RE.search(text or '')
    if m:
        return error_code_for_status(int(m.group(1)))
    if _REQUEST_FAILED_RE.match(text or ''):
        return ErrorCode.UPSTREAM_ERROR
    return None


class PlaneReadError(Exception):
    """Lỗi READ đã chuẩn hóa. Message an toàn: không chứa token, email hay response thô."""

    def __init__(self, code: ErrorCode, safe_message: str):
        super().__init__(f'{code.value}: {safe_message}')
        self.code = code
        self.safe_message = safe_message


class ToolNotAllowedError(PlaneReadError):
    """G07: tool ngoài allowlist bị chặn trước khi chạm transport."""

    def __init__(self, tool_name: str):
        super().__init__(ErrorCode.SCOPE_VIOLATION, f'tool "{tool_name}" không nằm trong allowlist READ')
        self.tool_name = tool_name


class _Incomplete(Exception):
    """Đọc thiếu khi cần tra cứu nội bộ (vd. resolve work_item_id) → ToolResult INCOMPLETE."""


# ============================================================================ session

class McpSession(Protocol):
    """Phần tối thiểu của mcp.ClientSession mà adapter dùng — cho phép inject session giả trong test."""

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


def _response_text(result: Any) -> tuple[bool, str]:
    """Lấy (is_error, text) từ CallToolResult (mcp 2.x: is_error; 1.x: isError)."""
    is_error = bool(getattr(result, 'is_error', None) or getattr(result, 'isError', None))
    parts: list[str] = []
    for block in getattr(result, 'content', None) or []:
        text = getattr(block, 'text', None)
        if text is None and isinstance(block, dict):
            text = block.get('text')
        if text:
            parts.append(text)
    return is_error, '\n'.join(parts)


def redact(value: Any) -> Any:
    """Bỏ khóa nhạy cảm (email, avatar, token) đệ quy."""
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items() if k not in _SENSITIVE_KEYS}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


# ============================================================================ mapping thô → DTO

def _id_of(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get('id')
    return value if isinstance(value, str) and value else None


def _ids_of(values: Any) -> list[str]:
    return [i for i in (_id_of(v) for v in (values or [])) if i]


def _priority(value: Any) -> Priority | None:
    if isinstance(value, dict):
        value = value.get('id') or value.get('key')
    try:
        return Priority(value) if value is not None else None
    except ValueError:
        return None


def _due_date(value: Any) -> date | None:
    if not value:
        return None
    return date.fromisoformat(str(value)[:10])


def _description(raw: dict[str, Any]) -> str | None:
    text = raw.get('description_stripped')
    return text if isinstance(text, str) and text.strip() else None


def map_project(raw: dict[str, Any], *, fetched_at: datetime, provenance: str) -> ProjectSummary:
    return ProjectSummary(project_id=raw['id'], name=raw['name'], provenance=provenance, fetched_at=fetched_at)


def map_member(raw: dict[str, Any], *, project_id: str, fetched_at: datetime) -> MemberSummary:
    is_active = bool(raw.get('is_active', False))
    is_bot = bool(raw.get('is_bot', False))
    role = raw.get('role_slug') or _PLANE_ROLE_BY_NUMBER.get(raw.get('role'), str(raw.get('role') or 'unknown'))
    display = raw.get('display_name') or ' '.join(
        p for p in (raw.get('first_name'), raw.get('last_name')) if p) or raw['id']
    return MemberSummary(
        member_id=raw['id'], project_id=project_id, display_name=display,
        status='active' if is_active else 'inactive', role=role,
        eligible=is_active and not is_bot, fetched_at=fetched_at,
    )


def _work_item_fields(raw: dict[str, Any], *, project_id: str) -> dict[str, Any]:
    """Map row (list rút gọn) hoặc detail sang các trường WorkItemSummary; bỏ mọi trường dư."""
    cycle = raw.get('cycle_id', raw.get('cycle'))
    return {
        'work_item_id': raw['id'],
        'project_id': project_id,
        'title': raw['name'],
        'description': _description(raw),
        'assignee_ids': _ids_of(raw.get('assignees')),
        'state_id': _id_of(raw.get('state')),
        'cycle_id': _id_of(cycle),
        'label_ids': _ids_of(raw.get('labels')),
        'priority': _priority(raw.get('priority')),
        'due_date': _due_date(raw.get('target_date')),
        'created_at': raw['created_at'],
        'updated_at': raw['updated_at'],
    }


def map_work_item_summary(raw: dict[str, Any], *, project_id: str) -> WorkItemSummary:
    return WorkItemSummary(**_work_item_fields(raw, project_id=project_id))


def map_work_item_detail(raw: dict[str, Any], *, project_id: str, provenance: str) -> WorkItemDetail:
    return WorkItemDetail(**_work_item_fields(raw, project_id=project_id), provenance=provenance)


def map_plane_ref(raw: dict[str, Any], *, project_id: str, kind: str) -> PlaneRef:
    return PlaneRef(id=raw['id'], project_id=project_id, name=raw['name'], kind=kind)


def extract_page(raw: Any) -> tuple[list[Any], bool, str | None]:
    """(rows, complete, next_cursor). List trần = trả hết trong một lần (G03)."""
    if isinstance(raw, list):
        return raw, True, None
    if not isinstance(raw, dict) or not isinstance(raw.get('results'), list):
        raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'response MCP không có dạng danh sách mong đợi')
    rows = raw['results']
    total = raw.get('total_count', raw.get('total_results'))
    more = raw.get('next_page_results') is True or (isinstance(total, int) and len(rows) < total)
    if not more:
        return rows, True, None  # bỏ next_cursor thô — PaginatedResult.complete=True cấm cursor
    cursor = raw.get('next_cursor') or f'offset:{len(rows)}'
    return rows, False, str(cursor)


# ============================================================================ interface

class PlaneReadAdapter(Protocol):
    """Interface chung cho adapter thật (MCP) và mock. Mọi hàm trả ToolResult hợp lệ."""

    async def list_projects(self) -> ToolResult[list[ProjectSummary]]: ...
    async def list_members(self, project_id: PlaneProjectID) -> ToolResult[list[MemberSummary]]: ...
    async def search_work_items(
        self, project_id: PlaneProjectID, *, query: str | None = None, state_id: PlaneStateID | None = None,
        assignee_id: PlaneMemberID | None = None, cycle_id: PlaneCycleID | None = None,
        label_id: PlaneLabelID | None = None, enrich_details: bool = True,
    ) -> ToolResult[PaginatedResult[WorkItemSummary]]: ...
    async def get_work_item(self, project_id: PlaneProjectID, work_item_id: PlaneWorkItemID) -> ToolResult[WorkItemDetail]: ...
    async def list_states(self, project_id: PlaneProjectID) -> ToolResult[PaginatedResult[PlaneRef]]: ...
    async def list_labels(self, project_id: PlaneProjectID) -> ToolResult[PaginatedResult[PlaneRef]]: ...
    async def list_cycles(self, project_id: PlaneProjectID) -> ToolResult[PaginatedResult[PlaneRef]]: ...


# ============================================================================ adapter

class PlaneMCPReadAdapter:
    """Adapter READ trên một MCP session đã khởi tạo (thật hoặc giả).

    - Live: `async with PlaneMCPReadAdapter.connect() as adapter: ...`
    - Test: `PlaneMCPReadAdapter(session=fake_session)`
    - `allowed_project_ids`: phạm vi project của actor (lấy từ server session); None = không giới hạn.
    """

    def __init__(
        self,
        session: McpSession,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = 2,
        backoff_seconds: float = 0.5,
        allowed_project_ids: frozenset[str] | set[str] | None = None,
        provenance_prefix: str = PROVENANCE_PREFIX,
        clock: Callable[[], datetime] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self._session = session
        self._timeout = timeout_seconds
        self._max_retries = max(0, max_retries)
        self._backoff = backoff_seconds
        self._allowed_projects = frozenset(allowed_project_ids) if allowed_project_ids is not None else None
        self._prefix = provenance_prefix
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._sleep = sleep
        self._identifier_cache: dict[str, str] = {}

    # ------------------------------------------------------------------ kết nối live

    @classmethod
    @asynccontextmanager
    async def connect(
        cls,
        *,
        api_key: str | None = None,
        workspace_slug: str | None = None,
        api_host_url: str | None = None,
        command: str = 'npx',
        args: list[str] | None = None,
        **adapter_kwargs: Any,
    ) -> AsyncIterator['PlaneMCPReadAdapter']:
        """Khởi động Official Plane MCP qua stdio. Giá trị lấy từ tham số, nếu không có thì từ env.

        PLANE_API_KEY (fallback PLANE_API_TOKEN như .env.example), PLANE_WORKSPACE_SLUG,
        PLANE_API_HOST_URL (fallback PLANE_API_BASE_URL). Không đọc PLANE_WRITE_TOKEN.
        """
        from mcp import ClientSession  # import lười: test offline không cần mcp
        from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

        key = api_key or os.getenv('PLANE_API_KEY') or os.getenv('PLANE_API_TOKEN')
        slug = workspace_slug or os.getenv('PLANE_WORKSPACE_SLUG')
        host = api_host_url or os.getenv('PLANE_API_HOST_URL') or os.getenv('PLANE_API_BASE_URL')
        if not key or not slug:
            raise PlaneReadError(ErrorCode.AUTH_FAILED, 'thiếu PLANE_API_KEY hoặc PLANE_WORKSPACE_SLUG')
        env = {**get_default_environment(), 'PLANE_API_KEY': key, 'PLANE_WORKSPACE_SLUG': slug}
        if host:
            env['PLANE_API_HOST_URL'] = host
        params = StdioServerParameters(command=command, args=args if args is not None else ['-y', PLANE_MCP_PACKAGE], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield cls(session, **adapter_kwargs)

    # ------------------------------------------------------------------ hạ tầng gọi tool

    def _now(self) -> datetime:
        return self._clock()

    def _provenance(self, tool: str) -> str:
        return f'{self._prefix}:{tool}'

    @staticmethod
    def _call_id() -> str:
        return uuid.uuid4().hex

    def _check_scope(self, project_id: str) -> None:
        if self._allowed_projects is not None and project_id not in self._allowed_projects:
            raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'project_id nằm ngoài phạm vi của actor')

    async def _call_once(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        try:
            result = await asyncio.wait_for(self._session.call_tool(tool_name, arguments), timeout=self._timeout)
        except (asyncio.TimeoutError, TimeoutError):
            raise PlaneReadError(ErrorCode.TIMEOUT, f'{tool_name} quá {self._timeout:g}s') from None
        except PlaneReadError:
            raise
        except Exception as exc:  # lỗi transport/MCP: không đưa message thô (có thể chứa URL/token)
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, f'{tool_name} lỗi transport ({type(exc).__name__})') from None
        is_error, text = _response_text(result)
        # Parse JSON trước: dữ liệu hợp lệ có thể chứa chữ "status code 404" trong description.
        try:
            data = json.loads(text)
        except (TypeError, ValueError):
            data = None
        if not is_error and isinstance(data, (dict, list)):
            return data
        # G08: lỗi HTTP có thể đi kèm is_error=False → đọc mã HTTP trong text.
        code = classify_error_text(text) or ErrorCode.UPSTREAM_ERROR
        raise PlaneReadError(code, f'{tool_name} trả lỗi từ Plane' if is_error or classify_error_text(text)
                             else f'{tool_name} trả dữ liệu không phải JSON')

    async def _invoke(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Cửa duy nhất tới transport: allowlist (G07) → gọi + timeout → retry READ có backoff."""
        if tool_name not in READ_TOOL_ALLOWLIST:
            logger.warning('blocked non-allowlisted Plane MCP tool: %s', tool_name)
            raise ToolNotAllowedError(tool_name)
        args = dict(arguments or {})
        attempt = 0
        while True:
            try:
                return await self._call_once(tool_name, args)
            except PlaneReadError as err:
                if attempt >= self._max_retries or not default_retryable(err.code, is_write=False):
                    raise
                attempt += 1
                logger.info('retry %s attempt=%d code=%s', tool_name, attempt, err.code.value)
                await self._sleep(self._backoff * (2 ** (attempt - 1)))

    async def invoke_tool(self, tool_name: str, arguments: dict[str, Any] | None = None) -> ToolResult[Any]:
        """Entrypoint chung (dispatcher). Tool ngoài allowlist → ERROR SCOPE_VIOLATION, không gọi transport.
        Data trả về đã bỏ email/avatar. Agent nên dùng các contract có kiểu bên dưới."""
        return await self._run(tool_name, lambda: self._raw(tool_name, arguments))

    async def _raw(self, tool_name: str, arguments: dict[str, Any] | None) -> tuple[Any, bool]:
        return redact(await self._invoke(tool_name, arguments)), True

    # ------------------------------------------------------------------ đóng gói ToolResult

    async def _run(self, contract: str, body: Callable[[], Awaitable[tuple[Any, bool]]]) -> ToolResult[Any]:
        call_id = self._call_id()
        try:
            data, complete = await body()
        except _Incomplete:
            return ToolResult(tool_name=contract, call_id=call_id, status='INCOMPLETE', data=None,
                              read_complete=False, error_code=ErrorCode.PAGINATION_INCOMPLETE,
                              provenance=self._provenance(contract), observed_at=self._now())
        except PlaneReadError as err:
            logger.info('read %s failed: %s', contract, err.code.value)
            return ToolResult(tool_name=contract, call_id=call_id, status='ERROR', data=None,
                              read_complete=False, error_code=err.code,
                              provenance=self._provenance(contract), observed_at=self._now())
        if isinstance(data, PaginatedResult):
            complete = data.complete
        return ToolResult(
            tool_name=contract, call_id=call_id,
            status='SUCCESS' if complete else 'INCOMPLETE', data=data, read_complete=complete,
            error_code=None if complete else ErrorCode.PAGINATION_INCOMPLETE,
            provenance=self._provenance(contract), observed_at=self._now(),
        )

    # ------------------------------------------------------------------ tra cứu nội bộ

    async def _project_rows(self) -> tuple[list[dict[str, Any]], bool]:
        rows, complete, _ = extract_page(await self._invoke('get_projects'))
        for r in rows:
            if r.get('id') and r.get('identifier'):
                self._identifier_cache[r['id']] = r['identifier']
        return rows, complete

    async def _project_identifier(self, project_id: str) -> str:
        if project_id not in self._identifier_cache:
            _, complete = await self._project_rows()
            if project_id not in self._identifier_cache:
                if not complete:
                    raise _Incomplete()
                raise PlaneReadError(ErrorCode.NOT_FOUND, 'không tìm thấy project')
        return self._identifier_cache[project_id]

    async def _issue_detail(self, project_id: str, identifier: str, sequence_id: Any) -> dict[str, Any]:
        raw = await self._invoke('get_issue_using_readable_identifier',
                                 {'project_identifier': identifier, 'issue_identifier': str(sequence_id)})
        if not isinstance(raw, dict) or not raw.get('id'):
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'detail work item không hợp lệ')
        if raw.get('project') not in (None, project_id):
            raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'work item thuộc project khác')
        return raw

    def _in_project(self, row: dict[str, Any], project_id: str) -> bool:
        """Loại row ghi rõ thuộc project khác (phòng thủ scope)."""
        owner = row.get('project')
        return owner is None or owner == project_id

    # ------------------------------------------------------------------ 7 read contracts

    async def list_projects(self) -> ToolResult[list[ProjectSummary]]:
        async def body():
            rows, complete = await self._project_rows()
            now, prov = self._now(), self._provenance('get_projects')
            items = [map_project(r, fetched_at=now, provenance=prov) for r in rows
                     if self._allowed_projects is None or r.get('id') in self._allowed_projects]
            return items, complete
        return await self._run('list_projects', body)

    async def list_members(self, project_id: PlaneProjectID) -> ToolResult[list[MemberSummary]]:
        async def body():
            self._check_scope(project_id)
            # G03: Plane MCP chỉ có workspace members; eligible tính theo ADR-001 (is_active and not is_bot).
            rows, complete, _ = extract_page(await self._invoke('get_workspace_members'))
            now = self._now()
            return [map_member(r, project_id=project_id, fetched_at=now) for r in rows], complete
        return await self._run('list_members', body)

    async def _list_refs(self, contract: str, tool: str, kind: str, project_id: str) -> ToolResult[PaginatedResult[PlaneRef]]:
        async def body():
            self._check_scope(project_id)
            rows, complete, cursor = extract_page(await self._invoke(tool, {'project_id': project_id}))
            items = [map_plane_ref(r, project_id=project_id, kind=kind) for r in rows if self._in_project(r, project_id)]
            page = PaginatedResult[PlaneRef](items=items, next_cursor=cursor, complete=complete,
                                             fetched_at=self._now(), provenance=self._provenance(tool))
            return page, complete
        return await self._run(contract, body)

    async def list_states(self, project_id: PlaneProjectID) -> ToolResult[PaginatedResult[PlaneRef]]:
        return await self._list_refs('list_states', 'list_states', 'STATE', project_id)

    async def list_labels(self, project_id: PlaneProjectID) -> ToolResult[PaginatedResult[PlaneRef]]:
        return await self._list_refs('list_labels', 'list_labels', 'LABEL', project_id)

    async def list_cycles(self, project_id: PlaneProjectID) -> ToolResult[PaginatedResult[PlaneRef]]:
        return await self._list_refs('list_cycles', 'list_cycles', 'CYCLE', project_id)

    async def search_work_items(
        self, project_id: PlaneProjectID, *, query: str | None = None, state_id: PlaneStateID | None = None,
        assignee_id: PlaneMemberID | None = None, cycle_id: PlaneCycleID | None = None,
        label_id: PlaneLabelID | None = None, enrich_details: bool = True,
    ) -> ToolResult[PaginatedResult[WorkItemSummary]]:
        async def body():
            self._check_scope(project_id)
            if not enrich_details and (assignee_id or cycle_id or label_id):
                # Row rút gọn (G04) không có assignees/labels/cycle → lọc sẽ cho kết quả sai.
                raise PlaneReadError(ErrorCode.VALIDATION_FAILED,
                                     'lọc assignee/cycle/label cần enrich_details=True')
            rows, complete, cursor = extract_page(await self._invoke('list_project_issues', {'project_id': project_id}))
            rows = [r for r in rows if self._in_project(r, project_id)]
            if enrich_details and rows:
                identifier = await self._project_identifier(project_id)
                rows = [await self._issue_detail(project_id, identifier, r['sequence_id']) for r in rows]
            items = [map_work_item_summary(r, project_id=project_id) for r in rows]
            items = [i for i in items if _matches(i, query=query, state_id=state_id, assignee_id=assignee_id,
                                                  cycle_id=cycle_id, label_id=label_id)]
            page = PaginatedResult[WorkItemSummary](items=items, next_cursor=cursor, complete=complete,
                                                    fetched_at=self._now(),
                                                    provenance=self._provenance('list_project_issues'))
            return page, complete
        return await self._run('search_work_items', body)

    async def get_work_item(self, project_id: PlaneProjectID, work_item_id: PlaneWorkItemID) -> ToolResult[WorkItemDetail]:
        """work_item_id: UUID canonical, hoặc readable "SBX-7" (phải đúng identifier của project).
        NOT_FOUND chỉ khi danh sách đã đọc đủ; đọc thiếu → INCOMPLETE."""
        async def body():
            self._check_scope(project_id)
            identifier = await self._project_identifier(project_id)
            m = _READABLE_ID_RE.match(work_item_id)
            if m:
                if m.group(1).upper() != identifier.upper():
                    raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'readable ID không thuộc project')
                sequence_id = m.group(2)
            else:
                rows, complete, _ = extract_page(await self._invoke('list_project_issues', {'project_id': project_id}))
                match = next((r for r in rows if r.get('id') == work_item_id), None)
                if match is None:
                    if not complete:
                        raise _Incomplete()
                    raise PlaneReadError(ErrorCode.NOT_FOUND, 'không tìm thấy work item')
                sequence_id = match['sequence_id']
            raw = await self._issue_detail(project_id, identifier, sequence_id)
            if not m and raw['id'] != work_item_id:
                raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'detail trả về ID khác ID yêu cầu')
            detail = map_work_item_detail(raw, project_id=project_id,
                                          provenance=self._provenance('get_issue_using_readable_identifier'))
            return detail, True
        return await self._run('get_work_item', body)


def _matches(item: WorkItemSummary, *, query: str | None, state_id: str | None, assignee_id: str | None,
             cycle_id: str | None, label_id: str | None) -> bool:
    if query:
        q = query.casefold()
        if q not in item.title.casefold() and q not in (item.description or '').casefold():
            return False
    if state_id and item.state_id != state_id:
        return False
    if assignee_id and assignee_id not in item.assignee_ids:
        return False
    if cycle_id and item.cycle_id != cycle_id:
        return False
    if label_id and label_id not in item.label_ids:
        return False
    return True


__all__ = [
    'READ_TOOL_ALLOWLIST', 'PLANE_MCP_PACKAGE', 'PlaneReadAdapter', 'PlaneMCPReadAdapter', 'McpSession',
    'PlaneReadError', 'ToolNotAllowedError', 'classify_error_text', 'error_code_for_status', 'extract_page',
    'map_project', 'map_member', 'map_work_item_summary', 'map_work_item_detail', 'map_plane_ref', 'redact',
]
