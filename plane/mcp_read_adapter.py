"""WI-07 — Plane READ adapter qua Official Plane MCP (Phương án A: ĐỀ XUẤT, chờ Gate — ADR-001, docs/08_TEST_RESULTS.md).

Hiện thực `PlaneReadPort` của WI-09 (agent/ports.py): 7 method ĐỒNG BỘ, tham số keyword-only, trả
`ToolResult` (shared/contracts.py) với DTO dùng chung (shared/models.py, Contracts §12). Lỗi dự kiến luôn là
ToolResult(status=ERROR, error_code=...), không ném exception ra ngoài.

Luồng: Agent (thread bất kỳ) → PlaneMCPReadAdapter (sync) → event loop riêng (thread daemon) → AllowlistedSession
(chặn mọi tool ngoài READ_TOOL_ALLOWLIST) → MCP session (stdio, `@makeplane/plane-mcp-server@<version ghim>`).

Ràng buộc (SPEC v7.2 §3.1, §7.2, §9, §9.1; Contracts §3, §9, §12; review WI-07 Giai đoạn 1):
- ĐÚNG 1 lần thử cho mỗi lời gọi; retry do dispatcher WI-09 quản lý (port: "mỗi lời gọi thử ĐÚNG 1 lần").
- timeout_s là deadline của TOÀN BỘ lời gọi (gồm enrich), kiểm tra ở ranh giới sync và ngay trước khi trả; không
  bao giờ trả SUCCESS sau deadline. Lời gọi quá hạn bị hủy; transport bỏ qua cancel vẫn giữ suất inflight
  (max_inflight) tới khi thực sự dừng → số lời gọi chạy ngầm có giới hạn (H-02). Python không dừng cưỡng bức được
  coroutine không hợp tác: đó là giới hạn được ghi trong ADR-001.
- Metadata phân trang được validate (kiểu, ≥ 0, nhất quán với số row); mâu thuẫn → UPSTREAM_ERROR (H-03).
- Row trùng ID: giống hệt → gộp; khác nội dung → UPSTREAM_ERROR (M-01).
- Không phát hành cursor: input schema của mọi MCP read tool (bằng chứng G02) không nhận cursor, nên không có cách
  đọc trang tiếp. Đọc thiếu → INCOMPLETE, next_cursor=None. page_cursor khác None → VALIDATION_FAILED.
- Chỉ coi là đọc đủ khi CÓ bằng chứng: envelope có total_count/next_page_results khớp; list trần chỉ được tin là
  đủ khi tool nằm trong `trusted_full_list_tools` (cấu hình sau khi Gate G03 xác minh) — mặc định rỗng.
- list_members chỉ trả member được `project_member_source` xác minh thuộc project (hồ sơ lấy từ workspace,
  role="workspace:<role>"). Plane Cloud dùng REST v2; thiếu nguồn hoặc đọc thiếu → INCOMPLETE (H-04).
- Scope fail-closed: allowed_project_ids bắt buộc; list_projects lọc theo actor_projects(actor_scope).
- API key READ dùng cho MCP và REST membership phía server; không log, không đưa vào ToolResult.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import itertools
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from datetime import date, datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Iterator, Protocol

from plane import telemetry
from plane.read_failure import ReadFailure, data_failure
from plane.project_membership import CloudProjectMembership
from plane.work_item_list import CloudWorkItemList
from shared.contracts import ToolResult
from shared.models import (
    ErrorCode,
    MemberSummary,
    PaginatedResult,
    PlaneRef,
    Priority,
    ProjectSummary,
    ToolBudget,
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

BARE_LIST_TOOLS: frozenset[str] = frozenset({'get_projects', 'get_workspace_members'})
"""Tool mà bằng chứng G03 cho thấy trả list trần (không có metadata phân trang)."""

PLANE_MCP_PACKAGE = '@makeplane/plane-mcp-server'
PROVENANCE_PREFIX = 'plane-mcp'
DEFAULT_ENRICH_CONCURRENCY = 4
DEFAULT_MAX_INFLIGHT = 8
"""Lời gọi LOGIC (1 method PlaneReadPort) còn chạy trên loop, gồm lời gọi đã TIMEOUT mà transport chưa dừng."""
DEFAULT_MAX_TRANSPORT_CALLS = 8
PROFILE_SHARE_S = 10.0   # cửa sổ dùng chung hồ sơ workspace trong một lượt xử lý (TASKMATE_PROFILE_SHARE_S, 0 = tắt)
"""M-03: lời gọi MCP `call_tool` THÔ đồng thời trên session (một search có thể fan-out enrich_concurrency lời gọi)."""
DEFAULT_AUTHZ_WORKERS = 2
DEFAULT_CLOSE_TIMEOUT_S = 2.0
MAX_TIMEOUT_S: float = float(ToolBudget.model_fields['max_run_seconds'].default)
"""L-02: trần timeout_s cấp ứng dụng = ngân sách thời gian một run Agent (SPEC §3.2: 60s; giá trị mặc định
`ToolBudget.max_run_seconds` trong shared/models.py — chỉ ĐỌC, không sửa shared). Một lời gọi đọc không thể dài hơn
cả run của Agent."""

_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar('plane_read_deadline', default=None)
"""H-05: deadline (time.monotonic) của lời gọi logic, có hiệu lực trong task và các task con (TaskGroup)."""

_SNAPSHOT_SCOPE: contextvars.ContextVar[str | None] = contextvars.ContextVar('plane_snapshot_scope', default=None)

_STATUS_RE = re.compile(r'status code (\d{3})', re.IGNORECASE)
_REQUEST_FAILED_RE = re.compile(r'^\s*(request failed|error\b)', re.IGNORECASE)
_READABLE_ID_RE = re.compile(r'([A-Za-z0-9]+)-([1-9][0-9]*)', re.ASCII)
"""Readable ID dạng chuẩn "SBX-7", dùng với fullmatch: chỉ chữ số ASCII, không số 0 đầu, không ký tự thừa
(xuống dòng, khoảng trắng, chữ số Unicode). Chuỗi khác → tra như UUID (không khớp → NOT_FOUND/INCOMPLETE)."""
_VERSION_RE = re.compile(r'^\d+\.\d+\.\d+([-.+][0-9A-Za-z.-]+)?$')
_PLANE_ROLE_BY_NUMBER = {20: 'admin', 15: 'member', 5: 'guest'}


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
        super().__init__(ErrorCode.SCOPE_VIOLATION, 'tool không nằm trong allowlist READ')
        self.tool_name = tool_name


def _sequence_number(value: Any) -> int:
    """sequence_id của work item: int dương (không bool/str/float). Sai → UPSTREAM_ERROR (dữ liệu upstream)."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'sequence_id của work item không hợp lệ')
    return value


def _check_text(value: Any, name: str) -> None:
    """L-01: tham số của caller sai kiểu/rỗng → VALIDATION_FAILED (không phải lỗi upstream)."""
    if not isinstance(value, str) or not value:
        raise PlaneReadError(ErrorCode.VALIDATION_FAILED, f'{name} phải là chuỗi không rỗng')


class _Incomplete(Exception):
    """Đọc thiếu khi tra cứu nội bộ (vd. resolve work_item_id) → ToolResult INCOMPLETE, không kết luận vắng.
    failure (tùy chọn): nguyên nhân an toàn (plane.read_failure.ReadFailure) để tầng trên retry đúng."""

    def __init__(self, failure: Any = None):
        super().__init__()
        self.failure = failure


# ============================================================================ transport có allowlist (G07, H7)

class McpSession(Protocol):
    """Phần tối thiểu của mcp.ClientSession mà adapter dùng."""

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any: ...


class _SessionConnection:
    """Each stdio context is entered and exited by the same task (AnyIO cancel scopes)."""

    def __init__(self, factory):
        self.factory = factory
        self.lock = asyncio.Lock()
        self.session = None
        self.owner = None
        self.release = asyncio.Event()

    async def open(self):
        async with self.lock:
            if self.session is not None:
                return self.session
            await self._close()
            ready = asyncio.get_running_loop().create_future()
            self.release = asyncio.Event()

            async def own():
                try:
                    async with self.factory() as session:
                        self.session = session
                        ready.set_result(session)
                        await self.release.wait()
                except Exception as exc:
                    if not ready.done():
                        ready.set_exception(exc)
                finally:
                    self.session = None
                    if not ready.done():
                        ready.cancel()

            self.owner = asyncio.create_task(own())
            try:
                return await ready
            except asyncio.CancelledError:
                self.owner.cancel()
                await self._close()
                raise

    async def _close(self):
        self.release.set()
        if self.owner is not None:
            await asyncio.gather(self.owner, return_exceptions=True)
            self.owner = None

    async def close(self):
        async with self.lock:
            await self._close()

    async def call_tool(self, name, arguments=None):
        from anyio import BrokenResourceError, ClosedResourceError, EndOfStream

        for attempt in range(2):
            session = await self.open()
            try:
                return await session.call_tool(name, arguments)
            except Exception as exc:
                disconnected = isinstance(exc, (ConnectionError, EOFError, BrokenResourceError, ClosedResourceError,
                                                EndOfStream))
                if not disconnected:
                    from mcp.shared.exceptions import McpError
                    from mcp.types import CONNECTION_CLOSED
                    if not isinstance(exc, McpError) or exc.error.code != CONNECTION_CLOSED:
                        raise
                async with self.lock:
                    if session is self.session:
                        await self._close()
                if attempt:
                    raise


class AllowlistedSession:
    """Lớp bọc DUY NHẤT mà adapter giữ. Session thô chỉ nằm trong closure, không phải thuộc tính.

    Giới hạn (residual risk, ADR-001): trong cùng process Python, code cố ý dùng introspection (closure cell) vẫn
    lấy được session thô; ranh giới cứng là process/credential (SPEC §9) — token Plane không phân quyền READ (G09).
    """

    __slots__ = ('_dispatch', '_allowlist')

    def __init__(self, raw: McpSession, *, allowlist: frozenset[str] = READ_TOOL_ALLOWLIST):
        async def dispatch(name: str, arguments: dict[str, Any]) -> Any:
            return await raw.call_tool(name, arguments)

        self._dispatch = dispatch
        self._allowlist = frozenset(allowlist)

    @property
    def allowlist(self) -> frozenset[str]:
        return self._allowlist

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        if name not in self._allowlist:
            logger.warning('blocked non-allowlisted Plane MCP tool')
            raise ToolNotAllowedError(name)
        return await self._dispatch(name, dict(arguments or {}))


def _response_text(result: Any) -> tuple[bool, str]:
    """Lấy (is_error, text) từ CallToolResult (mcp: is_error hoặc isError)."""
    is_error = bool(getattr(result, 'is_error', None) or getattr(result, 'isError', None))
    parts: list[str] = []
    for block in getattr(result, 'content', None) or []:
        text = getattr(block, 'text', None)
        if text is None and isinstance(block, dict):
            text = block.get('text')
        if text:
            parts.append(text)
    return is_error, '\n'.join(parts)


# ============================================================================ mapping thô → DTO

def _id_of(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get('id')
    return value if isinstance(value, str) and value else None


def _ids_of(values: Any) -> list[str]:
    if values is None:
        return []
    if not isinstance(values, list):
        raise ValueError('danh sách ID không hợp lệ')
    ids = [_id_of(v) for v in values]
    if any(i is None for i in ids):
        raise ValueError('phần tử ID không hợp lệ')  # không âm thầm bỏ assignee/label
    return ids  # type: ignore[return-value]


def _priority(value: Any) -> Priority | None:
    if isinstance(value, dict):
        value = value.get('id') or value.get('key')
    return Priority(value) if value is not None else None  # giá trị lạ → ValueError → UPSTREAM_ERROR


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
    """Workspace member ĐÃ được nguồn membership xác minh thuộc `project_id` → MemberSummary (H-04).

    Chỉ gọi hàm này cho member đã xác minh; hồ sơ (tên, trạng thái) lấy từ workspace. eligible = active và không
    phải bot (ADR-001 G03). role là role WORKSPACE (role theo project chưa có nguồn) → tiền tố "workspace:".
    """
    raw_role = raw.get('role_slug') or _PLANE_ROLE_BY_NUMBER.get(raw.get('role'), str(raw.get('role') or 'unknown'))
    name_parts = (raw.get('first_name'), raw.get('last_name'))
    full_name = ' '.join(part.strip() for part in name_parts if isinstance(part, str) and part.strip())
    username = raw.get('display_name')
    display = (username.strip() if isinstance(username, str) else '') or full_name or raw['id']
    active = raw.get('is_active') is True
    return MemberSummary(
        member_id=raw['id'], project_id=project_id, display_name=display, full_name=full_name or None,
        status='active' if active else 'inactive', role=f'workspace:{raw_role}',
        eligible=active and raw.get('is_bot') is False, fetched_at=fetched_at,
    )


def _work_item_fields(raw: dict[str, Any], *, project_id: str) -> dict[str, Any]:
    cycle = raw.get('cycle_id', raw.get('cycle'))
    return {
        'work_item_id': raw['id'],
        'external_source': raw.get('external_source'),
        'external_id': raw.get('external_id'),
        'project_id': project_id,
        'title': raw['name'],
        'description': _description(raw),
        'assignee_ids': _ids_of(raw.get('assignees')),
        'assignees_known': raw.get('assignees') is not None,   # WI-01: thiếu/null ≠ [] đã xác nhận
        'state_id': _id_of(raw.get('state')),
        'cycle_id': _id_of(cycle),
        'label_ids': _ids_of(raw.get('labels')),
        'priority': _priority(raw.get('priority')),
        'due_date': _due_date(raw.get('target_date')),
        'created_at': raw['created_at'],
        'updated_at': raw['updated_at'],
        # G04: detail MCP mang `state_group` (vd. "backlog"); thiếu/null → None. Giá trị ngoài 5 nhóm đã xác minh →
        # lỗi validate → UPSTREAM_ERROR (như priority: không âm thầm đổi/bỏ dữ liệu trạng thái).
        'state_group': _state_group(raw.get('state_group')),
    }


def _state_group(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, dict):  # phòng khi server trả object state đầy đủ
        value = value.get('group')
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('state_group không hợp lệ')
    return value


def map_work_item_summary(raw: dict[str, Any], *, project_id: str) -> WorkItemSummary:
    return WorkItemSummary(**_work_item_fields(raw, project_id=project_id))


def map_work_item_detail(raw: dict[str, Any], *, project_id: str, provenance: str) -> WorkItemDetail:
    return WorkItemDetail(**_work_item_fields(raw, project_id=project_id), provenance=provenance)


def map_plane_ref(raw: dict[str, Any], *, project_id: str, kind: str) -> PlaneRef:
    return PlaneRef(id=raw['id'], project_id=project_id, name=raw['name'], kind=kind)


def _bad_meta() -> PlaneReadError:
    return PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'metadata phân trang không hợp lệ hoặc mâu thuẫn')


def _meta_count(raw: dict[str, Any], key: str) -> int | None:
    if raw.get(key) is None:
        return None
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise _bad_meta()
    return value


def extract_page(raw: Any, *, trusted_bare_list: bool = False) -> tuple[list[Any], bool]:
    """(rows, complete). complete=True CHỈ khi metadata hợp lệ, nhất quán và chứng minh đã đọc hết (H-03).

    - list trần: đủ chỉ khi được cấu hình tin cậy (bằng chứng Gate G03).
    - envelope: total_count/total_results/count phải là int ≥ 0 (không bool); next_page_results là bool/null;
      total_count == total_results nếu có cả hai; count == số row. Đủ ⇔ có total VÀ số row == total VÀ
      next_page_results không phải True. Thiếu total → không chứng minh được → INCOMPLETE (không ERROR).
      Mâu thuẫn (row > total; row < total mà next_page_results=False; row == total mà next_page_results=True)
      → UPSTREAM_ERROR: response không đáng tin, không được dùng để kết luận rỗng/NOT_FOUND.
    """
    if isinstance(raw, list):
        return raw, trusted_bare_list
    if not isinstance(raw, dict) or not isinstance(raw.get('results'), list):
        raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'response MCP không có dạng danh sách mong đợi')
    rows = raw['results']
    n = len(rows)
    total_count, total_results, count = (_meta_count(raw, k) for k in ('total_count', 'total_results', 'count'))
    more = raw.get('next_page_results')
    if more is not None and not isinstance(more, bool):
        raise _bad_meta()
    if total_count is not None and total_results is not None and total_count != total_results:
        raise _bad_meta()
    if count is not None and count != n:
        raise _bad_meta()
    total = total_count if total_count is not None else total_results
    if total is None:
        return rows, False
    if n > total or (n < total and more is False) or (n == total and more is True):
        raise _bad_meta()
    return rows, n == total


def dedupe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """M-01: mỗi row phải có `id` chuỗi không rỗng. Trùng ID với nội dung GIỐNG HỆT → giữ một bản;
    trùng ID nhưng KHÁC nội dung → UPSTREAM_ERROR (không hợp nhất âm thầm hai bản ghi khác nhau)."""
    seen: dict[str, dict[str, Any]] = {}
    out: list[dict[str, Any]] = []
    for row in rows:
        rid = row.get('id')
        if not isinstance(rid, str) or not rid:
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'row thiếu ID hợp lệ')
        prev = seen.get(rid)
        if prev is None:
            seen[rid] = row
            out.append(row)
        elif prev != row:
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'trùng ID nhưng nội dung mâu thuẫn')
    return out


def _first_error(group: BaseExceptionGroup) -> BaseException:
    """Giữ mã lỗi gốc (vd. RATE_LIMITED) thay vì gộp thành lỗi chung."""
    leaves: list[BaseException] = []
    stack: list[BaseException] = [group]
    while stack:
        e = stack.pop(0)
        if isinstance(e, BaseExceptionGroup):
            stack.extend(e.exceptions)
        else:
            leaves.append(e)
    for e in leaves:
        if isinstance(e, PlaneReadError):
            return e
    return leaves[0] if leaves else PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'lỗi enrich')


# ============================================================================ event loop riêng (sync facade)

class _LoopThread:
    """Event loop chạy trên thread daemon riêng; mọi coroutine của MCP session chạy ở đây.

    H-06: CHÍNH thread của loop đóng loop sau khi `loop.stop()` (shutdown_asyncgens → close), nên việc dọn dẹp
    xảy ra cả khi stop được yêu cầu từ bên trong loop (khi task muộn cuối cùng kết thúc). Chủ sở hữu chỉ được
    yêu cầu dừng khi không còn task đang chạy.
    """

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run, name='plane-mcp-loop', daemon=True)
        self._thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_forever()
        finally:
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                logger.info('shutdown_asyncgens failed')
            finally:
                self.loop.close()

    def submit(self, coro: Awaitable[Any]) -> concurrent.futures.Future:
        return asyncio.run_coroutine_threadsafe(coro, self.loop)  # type: ignore[arg-type]

    def call_soon(self, fn: Callable[..., Any], *args: Any) -> bool:
        """Lên lịch fn trên loop; False nếu loop đã đóng."""
        try:
            self.loop.call_soon_threadsafe(fn, *args)
            return True
        except RuntimeError:
            return False

    def request_stop(self) -> None:
        self.call_soon(self.loop.stop)

    def thread_alive(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float) -> bool:
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)
        return not self._thread.is_alive()


class _AuthzRunner:
    """H-05: chạy resolver phân quyền ĐỒNG BỘ (có thể block) ngoài thread của caller và ngoài event loop.

    Bị giới hạn: tối đa `workers` thread daemon cùng lúc; đầy → từ chối ngay (không xếp hàng vô hạn, không sinh
    thread không kiểm soát). Thread đang chạy giữ suất tới khi resolver trả về (Python không dừng cưỡng bức được),
    nhưng kết quả muộn bị bỏ và KHÔNG mở transport (caller đã TIMEOUT).
    """

    def __init__(self, workers: int):
        self._sem = threading.BoundedSemaphore(workers)
        self._lock = threading.Lock()
        self._running = 0

    @property
    def running(self) -> int:
        with self._lock:
            return self._running

    def submit(self, fn: Callable[[str], Iterable[str]], arg: str) -> concurrent.futures.Future:
        if not self._sem.acquire(blocking=False):
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'kiểm tra quyền đang bận')
        fut: concurrent.futures.Future = concurrent.futures.Future()
        with self._lock:
            self._running += 1

        def run() -> None:
            try:
                if fut.set_running_or_notify_cancel():
                    try:
                        value = frozenset(fn(arg))
                    except BaseException as exc:  # noqa: BLE001
                        fut.set_exception(exc)
                    else:
                        fut.set_result(value)
            finally:
                with self._lock:
                    self._running -= 1
                self._sem.release()

        threading.Thread(target=run, name='plane-authz', daemon=True).start()
        return fut


# ============================================================================ adapter

ActorProjects = Callable[[str], Iterable[str]]
REST_WORK_ITEMS = 'rest-v1-issues'
"""Nhãn provenance của Work Item đọc qua work_item_source (Plane Cloud REST v1, plane.work_item_list)."""
ProjectMemberSource = Callable[[str], Awaitable['tuple[Iterable[str], bool] | None']]
WorkItemSource = Callable[[str], Awaitable['tuple[list[dict[str, Any]], bool] | None']]
"""Danh sách Work Item ĐẦY ĐỦ trường detail của MỘT project (Plane Cloud REST, plane.work_item_list). None → INCOMPLETE."""
"""project_id → (member_ids đã xác minh thuộc project, complete) hoặc None nếu không có dữ liệu cho project đó.
Chạy trên event loop của adapter; Plane Cloud dùng danh sách project member REST v2 (GM-01)."""


class PlaneMCPReadAdapter:
    """Hiện thực PlaneReadPort (WI-09). Thread-safe: có thể gọi đồng thời từ nhiều thread.

    - Live: `with PlaneMCPReadAdapter.connect(allowed_project_ids=..., actor_projects=...) as adapter: ...`
    - Test: `with PlaneMCPReadAdapter(fake_async_session, allowed_project_ids=...) as adapter: ...`

    Tham số:
    - allowed_project_ids (bắt buộc, không rỗng): phạm vi project của deployment; project khác → SCOPE_VIOLATION.
      Có thể là callable() → tập project_id, đọc lại mỗi lời gọi (workspace mode); lỗi/rỗng → mọi project bị chặn.
    - actor_projects: actor_scope (session_user_id) → project actor được phép. Thiếu → list_projects fail-closed.
    - trusted_full_list_tools: tool trả list trần đã được Gate xác minh là trả đủ (mặc định rỗng → INCOMPLETE).
    - project_member_source: nguồn membership PROJECT đã xác minh. None (mặc định) → list_members INCOMPLETE,
      không trả workspace member như project member (H-04).
    - work_item_source: danh sách Work Item đủ trường detail (Plane Cloud REST). Có → search_work_items/get_work_item
      đọc từ đây (1 lời gọi, cycle_id đúng); ownership từng row vẫn qua _verify_ownership(owner_required=True), map
      bằng map_work_item_*; None trả về → INCOMPLETE. None (mặc định, host không phải Cloud) → đường MCP như cũ.
    - max_inflight: số lời gọi LOGIC tối đa còn chạy trên loop, GỒM lời gọi đã quá hạn mà transport chưa dừng
      (H-02). Đầy → lời gọi mới bị từ chối ngay (UPSTREAM_ERROR).
    - max_transport_calls: số lời gọi MCP THÔ đồng thời tối đa trên session (M-03) — giới hạn thực tế ở tầng
      transport, áp dụng chung cho mọi lời gọi logic và fan-out enrich; chờ suất vẫn tôn trọng deadline.
    - authz_workers: số thread daemon tối đa chạy `actor_projects` (đồng bộ, có thể block) cùng lúc (H-05).
    - max_timeout_s: trần timeout_s (L-02), mặc định MAX_TIMEOUT_S = ngân sách run Agent 60s.
    - close_timeout_s: thời gian chờ task bị hủy kết thúc khi close().
    """

    def __init__(
        self,
        session: McpSession,
        *,
        allowed_project_ids: Iterable[str] | Callable[[], Iterable[str]],
        actor_projects: ActorProjects | None = None,
        trusted_full_list_tools: Iterable[str] = (),
        project_member_source: ProjectMemberSource | None = None,
        work_item_source: WorkItemSource | None = None,
        enrich_concurrency: int = DEFAULT_ENRICH_CONCURRENCY,
        max_inflight: int = DEFAULT_MAX_INFLIGHT,
        max_transport_calls: int = DEFAULT_MAX_TRANSPORT_CALLS,
        authz_workers: int = DEFAULT_AUTHZ_WORKERS,
        max_timeout_s: float = MAX_TIMEOUT_S,
        close_timeout_s: float = DEFAULT_CLOSE_TIMEOUT_S,
        provenance_prefix: str = PROVENANCE_PREFIX,
        clock: Callable[[], datetime] | None = None,
        call_id_factory: Callable[[], str] | None = None,
        _loop: _LoopThread | None = None,
    ):
        for name, value in (('max_inflight', max_inflight), ('max_transport_calls', max_transport_calls),
                            ('authz_workers', authz_workers)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f'{name} phải là số nguyên >= 1')
        if isinstance(max_timeout_s, bool) or not isinstance(max_timeout_s, (int, float)) \
                or not 0 < max_timeout_s <= threading.TIMEOUT_MAX:
            raise ValueError('max_timeout_s ngoài giới hạn')
        # Workspace mode: phạm vi là callable đọc lại MỖI lời gọi (danh bạ phiên có thể thêm/bớt project khi chạy).
        # Callable lỗi / trả rỗng / sai kiểu → phạm vi rỗng → mọi project bị SCOPE_VIOLATION (fail closed).
        self._allowed_source: Callable[[], Iterable[str]] | None = None
        if callable(allowed_project_ids):
            self._allowed_source = allowed_project_ids
            allowed = frozenset()
        else:
            allowed = frozenset(allowed_project_ids)
            if not allowed or not all(isinstance(p, str) and p for p in allowed):
                raise ValueError('allowed_project_ids phải là tập project_id không rỗng')
        trusted = frozenset(trusted_full_list_tools)
        if not trusted <= BARE_LIST_TOOLS:
            raise ValueError(f'trusted_full_list_tools chỉ nhận {sorted(BARE_LIST_TOOLS)}')
        if enrich_concurrency < 1:
            raise ValueError('enrich_concurrency >= 1')
        # Luôn bọc lại bằng allowlist READ, kể cả khi nhận AllowlistedSession có allowlist rộng hơn.
        self._transport = AllowlistedSession(session)
        self._fixed_allowed = allowed
        self._actor_projects = actor_projects
        self._trusted = trusted
        self._member_source = project_member_source
        self._work_item_source = work_item_source
        self._enrich_concurrency = enrich_concurrency
        self._max_inflight = max_inflight
        self._transport_slots = asyncio.Semaphore(max_transport_calls)  # gắn loop khi dùng lần đầu (3.10+)
        self._authz = _AuthzRunner(authz_workers)
        self._max_timeout_s = float(max_timeout_s)
        self._close_timeout_s = close_timeout_s
        self._prefix = provenance_prefix
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._call_id = call_id_factory or (lambda: uuid.uuid4().hex)
        self._lock = threading.Lock()
        # Dùng chung hồ sơ workspace (MCP get_workspace_members) trong cùng LƯỢT xử lý (đăng nhập / Dashboard / mở dự án
        # diễn ra trong vài giây): lời gọi này lấy TOÀN BỘ thành viên workspace và chạy ở MỌI lần đọc roster (đo live:
        # 1–5,6s, chiếm phần lớn thời gian). Chỉ dùng lại kết quả THÀNH CÔNG còn trong cửa sổ; không bao giờ chờ lời gọi
        # của người khác (single-flight trước đây làm tăng INCOMPLETE). Roster dự án vẫn đọc MỚI mỗi lần; kiểm active/bot
        # vẫn chạy trên hồ sơ; roster có member chưa có trong hồ sơ đã lưu → đọc hồ sơ mới. 0 = tắt.
        self._profile_share_s = max(0.0, float(os.getenv('TASKMATE_PROFILE_SHARE_S') or PROFILE_SHARE_S))
        self._profiles: tuple[float, list[dict[str, Any]], bool] | None = None
        self._inflight = 0
        self._closing = False
        self._closed_event = threading.Event()
        self._tasks: set[asyncio.Task] = set()  # chỉ đọc/ghi trên thread của loop
        self._idle_callbacks: list[Callable[[], None]] = []  # chạy trên loop, đúng một lần, khi đóng và hết task
        self._idle_fired = False  # chỉ đọc/ghi trên thread của loop
        self._owns_loop = _loop is None
        self._loop = _loop or _LoopThread()
        self._identifier_cache: dict[str, str] = {}
        self._work_item_snapshots: OrderedDict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = OrderedDict()

    @contextmanager
    def read_snapshot_scope(self, scope: str):
        """An Agent run may reuse its own complete project read. Validation and write read-back stay fresh."""
        token = _SNAPSHOT_SCOPE.set(scope)
        try:
            yield
        finally:
            _SNAPSHOT_SCOPE.reset(token)

    # ------------------------------------------------------------------ vòng đời

    @property
    def inflight_count(self) -> int:
        """Số lời gọi còn chạy trên loop (gồm lời gọi đã trả TIMEOUT nhưng transport chưa dừng)."""
        with self._lock:
            return self._inflight

    def close(self) -> None:
        """Idempotent, an toàn khi gọi đồng thời (H-06).

        Từ chối lời gọi mới, hủy mọi task, chờ tối đa close_timeout_s. Khi KHÔNG còn task: chạy idle callback (vd.
        connect() đóng session) rồi dừng loop; thread của loop tự đóng loop. Còn task không chịu dừng: KHÔNG đóng
        loop/session (task vẫn dùng transport) — việc dọn dẹp tự chạy khi task muộn cuối cùng kết thúc.
        """
        with self._lock:
            first = not self._closing
            self._closing = True
        if not first:
            self._closed_event.wait(self._close_timeout_s + 5)
            return
        try:
            self._drain()
            self._loop.call_soon(self._maybe_idle)
            if self.inflight_count:
                logger.warning('close: %d lời gọi chưa dừng; dọn loop/session khi chúng kết thúc', self.inflight_count)
            elif self._owns_loop:
                self._loop.join(5)
        finally:
            self._closed_event.set()

    def _maybe_idle(self) -> None:
        """Chạy TRÊN loop: khi adapter đang đóng và không còn lời gọi nào → idle callbacks + dừng loop (nếu sở hữu)."""
        if self._idle_fired or not self._closing:
            return
        with self._lock:
            if self._inflight:
                return
        self._idle_fired = True
        for callback in self._idle_callbacks:
            try:
                callback()
            except Exception:  # noqa: BLE001
                logger.warning('idle callback failed')
        if self._owns_loop:
            self._loop.loop.stop()

    def _drain(self) -> None:
        async def cancel_all() -> None:
            tasks = list(self._tasks)
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.wait(tasks, timeout=self._close_timeout_s)

        try:
            asyncio.run_coroutine_threadsafe(cancel_all(), self._loop.loop).result(timeout=self._close_timeout_s + 1)
        except Exception:  # noqa: BLE001 — loop đã dừng/đóng hoặc quá hạn: không che lỗi chính
            logger.info('close: drain không hoàn tất')

    def __enter__(self) -> 'PlaneMCPReadAdapter':
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    @classmethod
    @contextmanager
    def connect(
        cls,
        *,
        allowed_project_ids: Iterable[str] | Callable[[], Iterable[str]],
        server_version: str | None = None,
        api_key: str | None = None,
        workspace_slug: str | None = None,
        api_host_url: str | None = None,
        command: str = 'npx',
        session_factory: Callable[[], Any] | None = None,
        startup_timeout_s: float = 60.0,
        **adapter_kwargs: Any,
    ) -> Iterator['PlaneMCPReadAdapter']:
        """Khởi động Official Plane MCP qua stdio trên event loop riêng; đóng khi thoát `with`.

        Biến môi trường (khi không truyền tham số): PLANE_API_KEY (fallback PLANE_API_TOKEN), PLANE_WORKSPACE_SLUG,
        PLANE_API_HOST_URL (fallback PLANE_API_BASE_URL), PLANE_MCP_SERVER_VERSION (BẮT BUỘC: ghim phiên bản npm để
        mapping G02 có phiên bản). Không đọc PLANE_WRITE_TOKEN. `session_factory` chỉ dùng cho test.
        """
        if session_factory is None:
            cfg = resolve_live_config(server_version=server_version, api_key=api_key, workspace_slug=workspace_slug,
                                      api_host_url=api_host_url)
            is_cloud = cfg.get('host', 'https://api.plane.so').rstrip('/').lower() == 'https://api.plane.so'
            if 'project_member_source' not in adapter_kwargs and is_cloud:
                adapter_kwargs['project_member_source'] = CloudProjectMembership(workspace_slug=cfg['slug'],
                                                                                 api_key=cfg['key'])
            if 'work_item_source' not in adapter_kwargs and is_cloud:
                adapter_kwargs['work_item_source'] = CloudWorkItemList(workspace_slug=cfg['slug'], api_key=cfg['key'])
            session_factory = stdio_session_factory(
                server_version=cfg['version'], api_key=cfg['key'], workspace_slug=cfg['slug'],
                api_host_url=cfg.get('host'), command=command)
        loop = _LoopThread()
        ready: concurrent.futures.Future = concurrent.futures.Future()
        stop_holder: dict[str, asyncio.Event] = {}

        async def hold() -> None:
            stop = asyncio.Event()
            stop_holder['stop'] = stop
            connection = _SessionConnection(session_factory)
            try:
                await connection.open()
                ready.set_result(connection)
                await stop.wait()
            except BaseException as exc:  # noqa: BLE001 — chuyển lỗi khởi động về thread gọi
                if not ready.done():
                    ready.set_exception(PlaneReadError(ErrorCode.UPSTREAM_ERROR,
                                                       f'không khởi động được MCP ({type(exc).__name__})'))
                if not isinstance(exc, Exception):
                    raise
            finally:
                await connection.close()
                asyncio.get_running_loop().call_soon(asyncio.get_running_loop().stop)  # session đã đóng → dọn loop

        holder = loop.submit(hold())
        adapter: PlaneMCPReadAdapter | None = None

        def release_session() -> None:  # chạy trên loop
            if 'stop' in stop_holder:
                stop_holder['stop'].set()

        try:
            try:
                session = ready.result(timeout=startup_timeout_s)
            except concurrent.futures.TimeoutError:
                holder.cancel()  # unwind session_factory even if __aenter__ is still waiting
                raise PlaneReadError(ErrorCode.TIMEOUT, 'khởi động MCP quá hạn') from None
            adapter = cls(session, allowed_project_ids=allowed_project_ids, _loop=loop, **adapter_kwargs)
            adapter._idle_callbacks.append(release_session)  # H-06: đóng session CHỈ khi không còn lời gọi nào
            yield adapter
        finally:
            if adapter is not None:
                adapter.close()  # hủy lời gọi; nếu hết task → release_session → hold đóng session → loop dừng
            else:
                loop.call_soon(release_session)
            if adapter is None or adapter.inflight_count == 0:
                try:
                    holder.result(timeout=10)
                except BaseException:  # noqa: BLE001 — lỗi đóng session không che lỗi chính
                    logger.info('MCP session close error suppressed')
                loop.join(5)
            else:
                logger.warning('connect: còn lời gọi chưa dừng; session/loop sẽ đóng khi chúng kết thúc')

    # ------------------------------------------------------------------ hạ tầng

    @property
    def _allowed(self) -> frozenset[str]:
        """Phạm vi project hiện tại. Cố định (mặc định) hoặc đọc lại từ callable; lỗi → rỗng (fail closed)."""
        if self._allowed_source is None:
            return self._fixed_allowed
        try:
            ids = frozenset(self._allowed_source())
        except Exception:  # noqa: BLE001 — không tra được phạm vi = không có phạm vi
            return frozenset()
        return ids if all(isinstance(p, str) and p for p in ids) else frozenset()

    def _now(self) -> datetime:
        return self._clock()

    def _provenance(self, tool: str) -> str:
        return f'{self._prefix}:{tool}'

    def _check_project(self, project_id: Any, page_cursor: Any = None) -> None:
        """Validation (L-01) → cursor → authorization (scope). Lỗi kiểu của caller là VALIDATION_FAILED."""
        _check_text(project_id, 'project_id')
        self._check_cursor(page_cursor)
        if project_id not in self._allowed:
            raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'project_id nằm ngoài phạm vi')

    @staticmethod
    def _check_cursor(page_cursor: str | None) -> None:
        if page_cursor is not None:
            raise PlaneReadError(ErrorCode.VALIDATION_FAILED,
                                 'adapter không phát hành cursor; MCP read tool không hỗ trợ đọc trang tiếp')

    def _check_timeout(self, timeout_s: float) -> None:
        """L-02: 0 < timeout_s ≤ max_timeout_s (mặc định 60s = ngân sách run Agent)."""
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) \
                or not math.isfinite(timeout_s) or timeout_s <= 0 or timeout_s > self._max_timeout_s:
            raise PlaneReadError(ErrorCode.VALIDATION_FAILED, 'timeout_s phải là số dương không vượt trần cho phép')

    @staticmethod
    def _deadline_passed() -> bool:
        deadline = _DEADLINE.get()
        return deadline is not None and time.monotonic() >= deadline

    async def _call(self, tool_name: str, arguments: dict[str, Any] | None = None) -> Any:
        """Một lời gọi MCP (không retry). Trả JSON đã parse hoặc ném PlaneReadError.

        H-05: kiểm tra deadline NGAY TRƯỚC khi chạm transport (kể cả khi bước trước bỏ qua cancel).
        M-03: chiếm một suất `max_transport_calls` trong suốt lời gọi thô; chờ suất bị hủy theo deadline.
        """
        if self._deadline_passed():
            raise PlaneReadError(ErrorCode.TIMEOUT, 'quá deadline trước khi gọi transport')
        waited = time.monotonic()
        try:
            async with self._transport_slots:
                telemetry.record('mcp_slot_wait', (time.monotonic() - waited) * 1000, detail=tool_name)
                if self._deadline_passed():
                    raise PlaneReadError(ErrorCode.TIMEOUT, 'quá deadline trước khi gọi transport')
                result = await self._transport.call_tool(tool_name, arguments)
        except PlaneReadError:
            raise
        except (asyncio.TimeoutError, TimeoutError):
            raise PlaneReadError(ErrorCode.TIMEOUT, 'MCP quá hạn') from None
        except Exception as exc:  # lỗi transport: không đưa message thô (có thể chứa URL/token)
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, f'lỗi transport ({type(exc).__name__})') from None
        is_error, text = _response_text(result)
        try:  # parse JSON trước: dữ liệu hợp lệ có thể chứa chữ "status code 404"
            data = json.loads(text)
        except (TypeError, ValueError):
            data = None
        if not is_error and isinstance(data, (dict, list)):
            return data
        raise PlaneReadError(classify_error_text(text) or ErrorCode.UPSTREAM_ERROR, 'Plane trả lỗi')

    def _start(self, body: Callable[[], Awaitable[Any]],
               deadline: float) -> tuple[concurrent.futures.Future, Callable[[], None]]:
        """Tạo task trên loop và giữ một suất inflight cho tới khi task THỰC SỰ kết thúc (H-02).

        Trả (outcome, abandon). abandon() = người gọi bỏ kết quả + yêu cầu hủy task; task không chịu dừng vẫn giữ
        suất → số transport chạy ngầm không vượt max_inflight. Exception của task luôn được lấy ra (không có
        "exception never retrieved"); set kết quả cho outcome đã bị hủy được bỏ qua an toàn.
        """
        with self._lock:
            if self._closing:
                raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'adapter đã đóng')
            if self._inflight >= self._max_inflight:
                raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'quá số lời gọi đang chạy')
            self._inflight += 1
        outcome: concurrent.futures.Future = concurrent.futures.Future()
        holder: dict[str, asyncio.Task] = {}

        def release() -> None:
            with self._lock:
                self._inflight -= 1

        def settle(method: Callable[..., None], value: Any) -> None:
            try:
                method(value)
            except concurrent.futures.InvalidStateError:
                pass  # người gọi đã bỏ (abandon) — kết quả muộn bị loại

        def on_done(task: asyncio.Task) -> None:
            self._tasks.discard(task)
            release()
            try:
                if task.cancelled():
                    settle(outcome.set_exception, PlaneReadError(
                        ErrorCode.UPSTREAM_ERROR if self._closing else ErrorCode.TIMEOUT, 'lời gọi bị hủy'))
                    return
                exc = task.exception()
                if exc is not None:
                    settle(outcome.set_exception, exc)
                else:
                    settle(outcome.set_result, task.result())
            finally:
                self._maybe_idle()  # H-06: task muộn cuối cùng xong → dọn session/loop nếu đang đóng

        def refuse(error: PlaneReadError) -> None:
            release()
            settle(outcome.set_exception, error)
            self._maybe_idle()

        def start() -> None:
            if outcome.cancelled() or self._closing:
                refuse(PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'adapter đã đóng'))
                return
            if time.monotonic() >= deadline:  # H-05: không khởi động gì sau deadline
                refuse(PlaneReadError(ErrorCode.TIMEOUT, 'quá deadline trước khi khởi động'))
                return
            context = contextvars.copy_context()
            context.run(_DEADLINE.set, deadline)
            try:
                task = self._loop.loop.create_task(body(), context=context)
            except BaseException as exc:  # noqa: BLE001
                refuse(exc if isinstance(exc, PlaneReadError) else PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'lỗi khởi động'))
                return
            holder['task'] = task
            self._tasks.add(task)
            task.add_done_callback(on_done)

        def abandon() -> None:
            outcome.cancel()

            def cancel_task() -> None:
                task = holder.get('task')
                if task is not None:
                    task.cancel()
            try:
                self._loop.loop.call_soon_threadsafe(cancel_task)
            except RuntimeError:
                pass

        try:
            self._loop.loop.call_soon_threadsafe(start)
        except RuntimeError:  # loop đã đóng
            release()
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'adapter đã đóng') from None
        return outcome, abandon

    def _execute(self, contract: str, timeout_s: float, pre: Callable[[], None],
                 body: Callable[[], Awaitable[tuple[Any, bool]]]) -> ToolResult[Any]:
        """Chạy body trên loop riêng; MỌI lỗi → ToolResult ERROR có mã (H5).

        Deadline (H-02) = monotonic lúc vào + timeout_s, kiểm tra ở ranh giới sync: chờ kết quả tối đa tới deadline,
        quá hạn → abandon + TIMEOUT ngay (không chờ transport); kết quả về sau deadline bị loại; kiểm tra lại
        deadline ngay trước khi trả. Không dựa vào asyncio.wait_for (task bỏ qua cancel vẫn có thể trả muộn).
        """
        call_id = self._call_id()
        try:
            self._check_timeout(timeout_s)
            deadline = time.monotonic() + timeout_s
            pre()  # chỉ kiểm tra rẻ, không block: kiểu, cursor, scope tĩnh (H-05: resolver chạy trong body)
            if time.monotonic() >= deadline:
                raise PlaneReadError(ErrorCode.TIMEOUT, f'{contract}: quá deadline trước khi khởi động')
            outcome, abandon = self._start(body, deadline)
            try:
                data, complete = outcome.result(timeout=max(0.0, deadline - time.monotonic()))
            except concurrent.futures.CancelledError:
                raise PlaneReadError(ErrorCode.TIMEOUT, f'{contract} bị hủy') from None
            except TimeoutError:  # concurrent.futures.TimeoutError là alias (3.11+); body không ném TimeoutError thô
                abandon()           # (_call đã chuyển thành PlaneReadError) → đây luôn là hết deadline
                raise PlaneReadError(ErrorCode.TIMEOUT, f'{contract} quá {timeout_s:g}s') from None
            if time.monotonic() > deadline:
                raise PlaneReadError(ErrorCode.TIMEOUT, f'{contract}: kết quả đến sau deadline')
            if isinstance(data, PaginatedResult):
                complete = data.complete
            result = ToolResult(
                tool_name=contract, call_id=call_id,
                status='SUCCESS' if complete else 'INCOMPLETE', data=data, read_complete=complete,
                error_code=None if complete else ErrorCode.PAGINATION_INCOMPLETE,
                provenance=self._provenance(contract), observed_at=self._now())
            if time.monotonic() > deadline:
                raise PlaneReadError(ErrorCode.TIMEOUT, f'{contract}: quá deadline khi hoàn tất')
            return result
        except _Incomplete as inc:
            f = inc.failure
            return ToolResult(tool_name=contract, call_id=call_id, status='INCOMPLETE', data=None,
                              read_complete=False, error_code=ErrorCode.PAGINATION_INCOMPLETE,
                              failure_reason=getattr(f, 'reason', None), cause_code=getattr(f, 'code', None),
                              retry_after_s=getattr(f, 'retry_after_s', None),
                              provenance=self._provenance(contract), observed_at=self._now())
        except PlaneReadError as err:
            code = err.code
        except Exception as exc:  # noqa: BLE001 — mapping/validation/bug → fail-closed, không lộ giá trị thô
            logger.warning('read %s failed: %s', contract, type(exc).__name__)
            code = ErrorCode.UPSTREAM_ERROR
        # WARNING (trước là INFO): TIMEOUT/RATE_LIMITED của list_members làm roster "chưa xác minh" → fail closed; vận
        # hành cần thấy được. Chỉ tên contract + mã lỗi chuẩn hóa, không dữ liệu.
        logger.warning('read %s failed: %s', contract, code.value)
        return ToolResult(tool_name=contract, call_id=call_id, status='ERROR', data=None, read_complete=False,
                          error_code=code, failure_reason=code.value.lower(), cause_code=code,
                          provenance=self._provenance(contract), observed_at=self._now())

    def _page(self, items: list[Any], complete: bool, tool: str) -> tuple[PaginatedResult[Any], bool]:
        page = PaginatedResult[Any](items=items, next_cursor=None, complete=complete,
                                    fetched_at=self._now(), provenance=self._provenance(tool))
        return page, complete

    async def _rows(self, tool: str, arguments: dict[str, Any] | None = None) -> tuple[list[Any], bool]:
        rows, complete = extract_page(await self._call(tool, arguments), trusted_bare_list=tool in self._trusted)
        if not all(isinstance(r, dict) for r in rows):
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'row không hợp lệ')
        return dedupe_rows(rows), complete

    async def _authorize(self, actor_scope: str) -> frozenset[str]:
        """actor_projects(actor_scope) ∩ allowed_project_ids. Resolver lỗi → SCOPE_VIOLATION (không tự cấp quyền);
        quá deadline → task bị hủy (TIMEOUT), kết quả resolver muộn bị bỏ, không mở transport."""
        future = self._authz.submit(self._actor_projects, actor_scope)  # type: ignore[arg-type]
        try:
            ids = await asyncio.wrap_future(future)
        except asyncio.CancelledError:
            future.cancel()
            raise
        except Exception:  # noqa: BLE001
            raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'không tra được phạm vi actor') from None
        if not all(isinstance(i, str) for i in ids):
            raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'phạm vi actor không hợp lệ')
        return ids & self._allowed

    # ------------------------------------------------------------------ tra cứu nội bộ

    async def _rest_rows(self, project_id: str) -> list[dict[str, Any]]:
        """Toàn bộ Work Item của project từ work_item_source (Plane Cloud REST), đã xác minh ownership TỪNG row.

        Fail-closed: nguồn trả None / không đủ → INCOMPLETE (không data); kết quả sai kiểu → UPSTREAM_ERROR; row thiếu
        `project` → UPSTREAM_ERROR, row project khác → SCOPE_VIOLATION (_verify_ownership, owner_required=True: row REST
        luôn mang `project`, khác row rút gọn của MCP list)."""
        if self._deadline_passed():
            raise PlaneReadError(ErrorCode.TIMEOUT, 'quá deadline trước khi gọi nguồn Work Item')
        scope = _SNAPSHOT_SCOPE.get()
        key = (scope, project_id) if scope else None
        if key is not None:
            hit = self._work_item_snapshots.get(key)
            if hit and time.monotonic() < hit[0]:
                return hit[1]
            self._work_item_snapshots.pop(key, None)
        async with self._transport_slots:
            listed = await self._work_item_source(project_id)  # type: ignore[misc]
        if listed is None:
            raise _Incomplete()
        if not (isinstance(listed, tuple) and len(listed) == 2 and isinstance(listed[1], bool)):
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'nguồn Work Item trả dữ liệu không hợp lệ')
        rows, complete = list(listed[0]), listed[1]
        if not complete:
            raise _Incomplete()
        if not all(isinstance(r, dict) for r in rows):
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'row không hợp lệ')
        self._verify_ownership(rows, project_id, owner_required=True)
        if key is not None and not self._deadline_passed():
            for row in rows:
                map_work_item_summary(row, project_id=project_id)
            self._work_item_snapshots[key] = (time.monotonic() + 30.0, rows)
            if len(self._work_item_snapshots) > 32:
                self._work_item_snapshots.popitem(last=False)
        return rows

    async def _project_rows(self) -> tuple[list[dict[str, Any]], bool]:
        rows, complete = await self._rows('get_projects')
        for r in rows:
            if isinstance(r.get('id'), str) and isinstance(r.get('identifier'), str):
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
        """Detail của ĐÚNG work item yêu cầu (R3-B01): xác minh project ownership (H-01) VÀ danh tính —
        `sequence_id` của detail phải bằng số đã yêu cầu (bằng chứng G04: detail luôn có sequence_id kiểu int).
        Thiếu/sai kiểu/khác → UPSTREAM_ERROR (upstream trả dữ liệu không chứng minh được là item đã hỏi)."""
        expected = _sequence_number(sequence_id)
        raw = await self._call('get_issue_using_readable_identifier',
                               {'project_identifier': identifier, 'issue_identifier': str(expected)})
        if not isinstance(raw, dict) or not raw.get('id'):
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'detail work item không hợp lệ')
        self._verify_ownership([raw], project_id, owner_required=True)
        if _sequence_number(raw.get('sequence_id')) != expected:
            raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'detail không phải work item đã yêu cầu')
        return raw

    @staticmethod
    def _verify_ownership(rows: list[dict[str, Any]], project_id: str, *, owner_required: bool) -> None:
        """H-01: xác minh project của TỪNG row trước khi kết luận completeness. Không bao giờ lọc bỏ row.

        - Row ghi project khác → SCOPE_VIOLATION (Contracts v1.4 §13 F07-SCOPE-001: ID sai project), cả lời gọi
          lỗi, không trả data → không thể thành "rỗng hoàn chỉnh"; message không chứa ID/tên bên ngoài.
        - Thiếu/không đọc được ownership: nếu `owner_required` (tool mà bằng chứng G04 cho thấy row luôn có
          `project`: states/labels/cycles, issue detail) → UPSTREAM_ERROR (response không chứng minh được scope).
          Nếu không bắt buộc (row rút gọn của list_project_issues, G04 không có `project`), row CHỈ hợp lệ khi
          bước sau chứng minh ownership bằng detail của chính row đó (search_work_items/get_work_item).
        """
        for row in rows:
            owner = row.get('project')
            if owner is None or owner == '':
                if owner_required:
                    raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'response không chứng minh được project của row')
                continue
            owner_id = _id_of(owner)
            if owner_id is None:
                raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'project của row không hợp lệ')
            if owner_id != project_id:
                raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'response chứa dữ liệu ngoài project yêu cầu')

    # ------------------------------------------------------------------ 7 read contracts (PlaneReadPort)

    def list_projects(self, *, actor_scope: str, page_cursor: str | None = None,
                      timeout_s: float) -> ToolResult[PaginatedResult[ProjectSummary]]:
        def pre() -> None:  # chỉ kiểm tra rẻ, không gọi resolver (H-05)
            if not isinstance(actor_scope, str):
                raise PlaneReadError(ErrorCode.VALIDATION_FAILED, 'actor_scope phải là chuỗi')
            self._check_cursor(page_cursor)
            if not actor_scope or self._actor_projects is None:
                raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'chưa xác định được phạm vi actor')

        async def body():
            # Phân quyền TRƯỚC mọi transport, trong deadline; resolver đồng bộ chạy trên thread được giới hạn.
            scope_ids = await self._authorize(actor_scope)
            rows, complete = await self._project_rows()
            now, prov = self._now(), self._provenance('get_projects')
            items = [map_project(r, fetched_at=now, provenance=prov) for r in rows]
            return self._page([p for p in items if p.project_id in scope_ids], complete, 'get_projects')

        return self._execute('list_projects', timeout_s, pre, body)

    def list_members(self, *, project_id: str, page_cursor: str | None = None,
                     timeout_s: float) -> ToolResult[PaginatedResult[MemberSummary]]:
        """Member của PROJECT (H-04): chỉ member được `project_member_source` xác minh; hồ sơ lấy từ workspace.
        Không có nguồn membership → INCOMPLETE không data: không bao giờ trả workspace
        member như danh sách project member, kể cả khi workspace list được tin là đủ."""
        def pre() -> None:
            self._check_project(project_id, page_cursor)
            if self._member_source is None:
                raise _Incomplete()  # trước transport: không có bằng chứng membership

        async def body():
            fetch = getattr(self._member_source, 'fetch', None)
            if callable(fetch):                       # nguồn có nguyên nhân lỗi (REST v2): giữ nguyên nhân
                membership, failure = await fetch(project_id)
            else:
                membership, failure = await self._member_source(project_id), None  # type: ignore[misc]
            if membership is None:
                raise _Incomplete(failure)
            if not (isinstance(membership, tuple) and len(membership) == 2 and isinstance(membership[1], bool)):
                raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'nguồn membership trả dữ liệu không hợp lệ')
            ids_raw, membership_complete = membership
            ids = list(ids_raw)
            if not all(isinstance(i, str) and i for i in ids):
                raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'nguồn membership trả ID không hợp lệ')
            member_ids = set(ids)
            cloud_roster = isinstance(self._member_source, CloudProjectMembership)
            try:
                rows, workspace_complete = await self._workspace_profiles(member_ids, project_id)
            except PlaneReadError as err:
                if cloud_roster:
                    logger.warning('list_members incomplete project=%s reason=workspace_members_%s',
                                   project_id, err.code.value)
                    raise _Incomplete(ReadFailure(f'workspace_members_{err.code.value.lower()}', err.code)) from None
                raise
            by_id = {r['id']: r for r in rows}
            missing = member_ids - by_id.keys()
            if cloud_roster:
                if missing or any(not isinstance(by_id[mid].get(key), bool)
                                  for mid in member_ids for key in ('is_active', 'is_bot')):
                    reason = 'profile_missing' if missing else 'profile_flags_missing'
                    logger.warning('list_members incomplete project=%s reason=%s', project_id, reason)
                    raise _Incomplete(data_failure(reason))
            if missing and workspace_complete:
                raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'member của project không có trong workspace')
            now = self._now()
            items = [map_member(r, project_id=project_id, fetched_at=now) for r in rows if r['id'] in member_ids]
            if cloud_roster:
                # F08 writes through v1. Its assignees must have an assignable project role.
                items = [m.model_copy(update={
                    'role': f'project:{ids_raw[m.member_id]}',
                    'eligible': m.eligible and ids_raw[m.member_id] in ('admin', 'contributor'),
                }) for m in items]
            # An exhausted Cloud roster is authoritative for this project. The workspace lookup only has
            # to supply every profile on that roster; its bare list remains untrusted for workspace enumeration.
            complete = membership_complete and not missing and (workspace_complete or cloud_roster)
            tool = 'get_workspace_members+rest-v2-project-members' if cloud_roster else 'get_workspace_members'
            return self._page(items, complete, tool)

        return self._execute('list_members', timeout_s, pre, body)

    def workspace_member_roles(self, *, timeout_s: float) -> ToolResult[dict[str, str]]:
        """member_id → role_slug WORKSPACE (MCP get_workspace_members, đã xác minh Live: 'owner' | 'admin' | 'member' |
        'guest'), chỉ member active và không phải bot. Dùng để nhận diện Workspace Owner (role_slug == 'owner'); KHÔNG
        dùng để liệt kê thành viên dự án (H-04). Dòng thiếu role_slug dạng chuỗi bị bỏ qua (không suy từ số 20, vì
        admin và owner cùng 20) → không ai được coi là Owner khi thiếu bằng chứng (fail closed). Dùng chung cửa sổ hồ
        sơ workspace với list_members (PROFILE_SHARE_S)."""
        def pre() -> None:
            return None

        async def body():
            rows, complete = await self._workspace_profiles(set(), 'workspace')
            roles: dict[str, str] = {}
            for r in rows:
                slug = r.get('role_slug')
                if (isinstance(r.get('id'), str) and r.get('is_active') is True and r.get('is_bot') is False
                        and isinstance(slug, str) and slug):
                    roles[r['id']] = slug          # nguyên văn: giá trị lạ ('Owner', ' owner') không khớp → fail closed
            return roles, complete

        return self._execute('workspace_member_roles', timeout_s, pre, body)

    async def _workspace_profiles(self, member_ids: set[str], project_id: str) -> tuple[list[dict[str, Any]], bool]:
        """Hồ sơ workspace cho list_members: kết quả THÀNH CÔNG gần nhất nếu còn trong cửa sổ dùng chung VÀ phủ đủ
        mọi member của roster vừa đọc với cờ is_active/is_bot hợp lệ; ngược lại gọi MCP (không chờ ai). Tuổi dữ liệu
        tính từ LÚC BẮT ĐẦU lời gọi đã lưu (thận trọng)."""
        share = self._profile_share_s
        if share > 0:
            with self._lock:
                cached = self._profiles
            if cached is not None and time.monotonic() - cached[0] < share:
                by_id = {r.get('id'): r for r in cached[1]}
                if all(mid in by_id and isinstance(by_id[mid].get('is_active'), bool)
                       and isinstance(by_id[mid].get('is_bot'), bool) for mid in member_ids):
                    telemetry.record('mcp_profile_share_hit', 0, detail=str(project_id)[:8])
                    return cached[1], cached[2]
        started = time.monotonic()
        with telemetry.timed('mcp_profile_join', detail=str(project_id)[:8]) as t:
            try:
                rows, complete = await self._rows('get_workspace_members')
            except PlaneReadError:
                t.ok = False
                raise
        if share > 0:
            with self._lock:
                if self._profiles is None or self._profiles[0] <= started:
                    self._profiles = (started, rows, complete)
        return rows, complete

    def _list_refs(self, contract: str, kind: str, project_id: str, page_cursor: str | None,
                   timeout_s: float) -> ToolResult[PaginatedResult[PlaneRef]]:
        def pre() -> None:
            self._check_project(project_id, page_cursor)

        async def body():
            rows, complete = await self._rows(contract, {'project_id': project_id})
            self._verify_ownership(rows, project_id, owner_required=True)
            items = [map_plane_ref(r, project_id=project_id, kind=kind) for r in rows]
            return self._page(items, complete, contract)

        return self._execute(contract, timeout_s, pre, body)

    def list_states(self, *, project_id: str, page_cursor: str | None = None,
                    timeout_s: float) -> ToolResult[PaginatedResult[PlaneRef]]:
        return self._list_refs('list_states', 'STATE', project_id, page_cursor, timeout_s)

    def list_labels(self, *, project_id: str, page_cursor: str | None = None,
                    timeout_s: float) -> ToolResult[PaginatedResult[PlaneRef]]:
        return self._list_refs('list_labels', 'LABEL', project_id, page_cursor, timeout_s)

    def list_cycles(self, *, project_id: str, page_cursor: str | None = None,
                    timeout_s: float) -> ToolResult[PaginatedResult[PlaneRef]]:
        return self._list_refs('list_cycles', 'CYCLE', project_id, page_cursor, timeout_s)

    def search_work_items(self, *, project_id: str, query: str | None = None, page_cursor: str | None = None,
                          timeout_s: float) -> ToolResult[PaginatedResult[WorkItemSummary]]:
        """Liệt kê item của project, enrich detail (assignee/label/cycle/description chỉ có ở detail — G04),
        rồi lọc `query` trên title + description. Một detail lỗi → cả lời gọi lỗi (không trả dữ liệu thiếu)."""
        def pre() -> None:
            if query is not None and not isinstance(query, str):
                raise PlaneReadError(ErrorCode.VALIDATION_FAILED, 'query phải là chuỗi hoặc null')
            self._check_project(project_id, page_cursor)

        async def body():
            if self._work_item_source is not None:   # Plane Cloud REST: 1 lời gọi, row đủ trường detail
                items = [map_work_item_summary(r, project_id=project_id) for r in await self._rest_rows(project_id)]
                if query:
                    q = query.casefold()
                    items = [i for i in items if q in i.title.casefold() or q in (i.description or '').casefold()]
                return self._page(items, True, REST_WORK_ITEMS)
            rows, complete = await self._rows('list_project_issues', {'project_id': project_id})
            # Row rút gọn (G04) không có `project`: ownership chứng minh bằng detail của từng row (_issue_detail).
            self._verify_ownership(rows, project_id, owner_required=False)
            details: list[dict[str, Any]] = []
            if rows:
                identifier = await self._project_identifier(project_id)
                sem = asyncio.Semaphore(self._enrich_concurrency)

                async def one(row: dict[str, Any]) -> dict[str, Any]:
                    async with sem:
                        d = await self._issue_detail(project_id, identifier, row['sequence_id'])
                    if d['id'] != row['id']:
                        raise PlaneReadError(ErrorCode.UPSTREAM_ERROR, 'detail trả về ID khác row')
                    return d

                try:  # TaskGroup: một detail lỗi → hủy các lời gọi còn lại
                    async with asyncio.TaskGroup() as tg:
                        tasks = [tg.create_task(one(r)) for r in rows]
                except BaseExceptionGroup as group:
                    raise _first_error(group) from None
                details = [t.result() for t in tasks]
            items = [map_work_item_summary(d, project_id=project_id) for d in details]
            if query:
                q = query.casefold()
                items = [i for i in items if q in i.title.casefold() or q in (i.description or '').casefold()]
            return self._page(items, complete, 'list_project_issues')

        return self._execute('search_work_items', timeout_s, pre, body)

    def get_work_item(self, *, project_id: str, work_item_id: str, timeout_s: float) -> ToolResult[WorkItemDetail]:
        """work_item_id: UUID canonical, hoặc readable "SBX-7" (phải đúng identifier của project).
        NOT_FOUND chỉ khi danh sách đã đọc đủ; đọc thiếu → INCOMPLETE (Contracts §12)."""
        def pre() -> None:
            _check_text(work_item_id, 'work_item_id')
            self._check_project(project_id)

        async def body():
            m = _READABLE_ID_RE.fullmatch(work_item_id)
            if m:
                identifier = await self._project_identifier(project_id)
                if m.group(1).upper() != identifier.upper():
                    raise PlaneReadError(ErrorCode.SCOPE_VIOLATION, 'readable ID không thuộc project')
                sequence_id = int(m.group(2))
            if self._work_item_source is not None:   # cùng nguồn với search_work_items → cycle_id nhất quán
                rows = await self._rest_rows(project_id)
                match = next((r for r in rows if (_sequence_number(r.get('sequence_id')) == sequence_id if m
                                                  else r.get('id') == work_item_id)), None)
                if match is None:   # _rest_rows chỉ trả danh sách đã đọc ĐỦ → NOT_FOUND có căn cứ (Contracts §12)
                    raise PlaneReadError(ErrorCode.NOT_FOUND, 'không tìm thấy work item')
                return map_work_item_detail(match, project_id=project_id,
                                            provenance=self._provenance(REST_WORK_ITEMS)), True
            if not m:
                identifier = await self._project_identifier(project_id)
                rows, complete = await self._rows('list_project_issues', {'project_id': project_id})
                # Danh sách lẫn project khác không đủ tin cậy để kết luận NOT_FOUND (H-01).
                self._verify_ownership(rows, project_id, owner_required=False)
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

        return self._execute('get_work_item', timeout_s, pre, body)


# ============================================================================ live transport (stdio)

def resolve_live_config(*, server_version: str | None = None, api_key: str | None = None,
                        workspace_slug: str | None = None, api_host_url: str | None = None) -> dict[str, str]:
    """Đọc cấu hình live; lỗi cấu hình ném ValueError/PlaneReadError với message KHÔNG chứa giá trị secret."""
    version = server_version or os.getenv('PLANE_MCP_SERVER_VERSION')
    if not version or not _VERSION_RE.match(version):
        raise ValueError('cần PLANE_MCP_SERVER_VERSION dạng semver (ghim phiên bản MCP server, G02)')
    key = api_key or os.getenv('PLANE_API_KEY') or os.getenv('PLANE_API_TOKEN')
    slug = workspace_slug or os.getenv('PLANE_WORKSPACE_SLUG')
    if not key or not slug:
        raise PlaneReadError(ErrorCode.AUTH_FAILED, 'thiếu PLANE_API_KEY/PLANE_API_TOKEN hoặc PLANE_WORKSPACE_SLUG')
    cfg = {'version': version, 'key': key, 'slug': slug}
    host = api_host_url or os.getenv('PLANE_API_HOST_URL') or os.getenv('PLANE_API_BASE_URL')
    if host:
        cfg['host'] = host
    return cfg


def stdio_session_factory(*, command: str = 'npx', server_info: dict[str, Any] | None = None,
                          **config: Any) -> Callable[[], Any]:
    """Factory mở ClientSession stdio tới `@makeplane/plane-mcp-server@<version>`. Cấu hình được kiểm tra NGAY."""
    cfg = resolve_live_config(**config)

    @asynccontextmanager
    async def factory() -> AsyncIterator[Any]:
        from mcp import ClientSession  # import lười: test offline không cần mcp (plane/requirements-live.txt)
        from mcp.client.stdio import StdioServerParameters, get_default_environment, stdio_client

        env = {**get_default_environment(), 'PLANE_API_KEY': cfg['key'], 'PLANE_WORKSPACE_SLUG': cfg['slug']}
        if 'host' in cfg:
            env['PLANE_API_HOST_URL'] = cfg['host']
        params = StdioServerParameters(command=command, args=['-y', f"{PLANE_MCP_PACKAGE}@{cfg['version']}"], env=env)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                if server_info is not None:
                    info = getattr(init, 'serverInfo', None) or getattr(init, 'server_info', None)
                    server_info.update({'package': f"{PLANE_MCP_PACKAGE}@{cfg['version']}",
                                        'name': getattr(info, 'name', None), 'version': getattr(info, 'version', None)})
                yield session

    return factory


__all__ = [
    'READ_TOOL_ALLOWLIST', 'BARE_LIST_TOOLS', 'PLANE_MCP_PACKAGE', 'PlaneMCPReadAdapter', 'AllowlistedSession',
    'McpSession', 'PlaneReadError', 'ToolNotAllowedError', 'classify_error_text', 'error_code_for_status',
    'extract_page', 'dedupe_rows', 'ProjectMemberSource', 'WorkItemSource', 'REST_WORK_ITEMS', 'map_project', 'map_member', 'map_work_item_summary', 'map_work_item_detail', 'map_plane_ref',
    'resolve_live_config', 'stdio_session_factory',
]
