"""WI-07 — Mock Plane READ adapter đọc snapshot JSON versioned `fixtures/plane_mock_snapshot_v1.json`.

ĐÂY LÀ MOCK: kết quả không chứng minh kết nối Plane thật và KHÔNG được dùng để đánh PASS cho Gate nào.
Snapshot là dữ liệu TỔNG HỢP (xem trường `provenance` trong file); bằng chứng Gate nằm riêng ở
`fixtures/gate_g01_g10_evidence.json`.

PlaneMockAdapter dùng LẠI toàn bộ logic của PlaneMCPReadAdapter (allowlist, scope, mapping, completeness, lỗi);
chỉ thay MCP session thật bằng session giả trả response thô giống Plane MCP theo 5 mode (Contracts §10 / D06):

- success               dữ liệu snapshot; detail lấy từ `issue_details` (thiếu detail → 404, không tự bịa).
- empty_complete        danh sách rỗng, đọc đầy đủ (envelope total_count=0).
- incomplete_pagination cắt còn tối đa nửa danh sách, next_page_results=True.
- forbidden             text "Request failed with status code 403" với is_error=False (giống G08).
- timeout               session ném TimeoutError → ErrorCode.TIMEOUT.

Membership project: lấy từ `project_members` TỔNG HỢP của snapshot qua `project_member_source` (adapter thật mặc
định KHÔNG có nguồn này → list_members INCOMPLETE cho tới khi G02/G03 xác minh nguồn live).

Tính xác định: clock cố định (captured_at của snapshot) và call_id tuần tự `mock-000001`, …
Phạm vi mặc định của mock: mọi project trong snapshot; mọi actor thấy mọi project (CHỈ dùng cho test offline).
List trần trong snapshot được coi là đủ vì snapshot là toàn bộ "vũ trụ" của mock — adapter thật KHÔNG mặc định vậy.
"""
from __future__ import annotations

import copy
import itertools
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from plane.mcp_read_adapter import BARE_LIST_TOOLS, PlaneMCPReadAdapter

MockMode = Literal['success', 'empty_complete', 'incomplete_pagination', 'forbidden', 'timeout']
MOCK_MODES: tuple[str, ...] = ('success', 'empty_complete', 'incomplete_pagination', 'forbidden', 'timeout')

DEFAULT_SNAPSHOT = Path(__file__).resolve().parents[1] / 'fixtures' / 'plane_mock_snapshot_v1.json'

_PER_PROJECT_KEYS = {
    'list_project_issues': 'project_issues',
    'list_states': 'states',
    'list_labels': 'labels',
    'list_cycles': 'cycles',
}
_NOT_FOUND = 'Request failed: Request failed with status code 404'
_FORBIDDEN = 'Request failed: Request failed with status code 403'


@dataclass
class _Text:
    text: str
    type: str = 'text'


@dataclass
class _CallToolResult:
    content: list[_Text]
    is_error: bool = False


def load_fixture(path: str | Path = DEFAULT_SNAPSHOT) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _rows(raw: Any) -> list[Any]:
    return list(raw) if isinstance(raw, list) else list(raw.get('results', []))


def _envelope(rows: list[Any], *, more: bool, total: int) -> dict[str, Any]:
    return {'results': rows, 'count': len(rows), 'total_count': total, 'next_page_results': more}


class _FixtureMcpSession:
    """MCP session giả (nội bộ): trả response thô giống Official Plane MCP; ghi lời gọi vào list dùng chung."""

    def __init__(self, snapshot: dict[str, Any], mode: str, calls: list[tuple[str, dict[str, Any]]]):
        self._snap = snapshot
        self._mode = mode
        self._calls = calls

    @staticmethod
    def _text(data: Any) -> _CallToolResult:
        return _CallToolResult(content=[_Text(json.dumps(data, ensure_ascii=False))])

    def _list(self, name: str, args: dict[str, Any]) -> Any:
        if name == 'get_projects':
            raw: Any = self._snap['projects']
        elif name == 'get_workspace_members':
            raw = self._snap['workspace_members']
        else:
            raw = self._snap[_PER_PROJECT_KEYS[name]].get(args.get('project_id'))
            if raw is None:
                return None  # project không có trong snapshot → 404
        raw = copy.deepcopy(raw)
        rows = _rows(raw)
        if self._mode == 'empty_complete':
            return _envelope([], more=False, total=0)
        if self._mode == 'incomplete_pagination':
            kept = rows[: len(rows) // 2]
            return _envelope(kept, more=True, total=max(len(rows), len(kept) + 1))
        return raw

    def _detail(self, args: dict[str, Any]) -> _CallToolResult:
        if self._mode == 'empty_complete':
            return _CallToolResult(content=[_Text(_NOT_FOUND)])
        projects = {p['identifier']: p['id'] for p in self._snap['projects']}
        project_id = projects.get(str(args.get('project_identifier', '')).upper())
        issues = _rows(self._snap['project_issues'].get(project_id, {'results': []}))
        row = next((r for r in issues if str(r['sequence_id']) == str(args.get('issue_identifier'))), None)
        detail = self._snap['issue_details'].get(row['id']) if row else None
        if detail is None:
            return _CallToolResult(content=[_Text(_NOT_FOUND)])
        return self._text(copy.deepcopy(detail))

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> _CallToolResult:
        args = dict(arguments or {})
        self._calls.append((name, args))
        if self._mode == 'timeout':
            raise TimeoutError('mock timeout')
        if self._mode == 'forbidden':
            return _CallToolResult(content=[_Text(_FORBIDDEN)])
        if name == 'get_issue_using_readable_identifier':
            return self._detail(args)
        data = self._list(name, args)
        return _CallToolResult(content=[_Text(_NOT_FOUND)]) if data is None else self._text(data)


class PlaneMockAdapter(PlaneMCPReadAdapter):
    """Cùng interface PlaneReadPort; dữ liệu từ snapshot versioned, hành vi theo `mode`."""

    def __init__(self, mode: MockMode = 'success', *, snapshot: dict[str, Any] | None = None,
                 snapshot_path: str | Path = DEFAULT_SNAPSHOT, **adapter_kwargs: Any):
        if mode not in MOCK_MODES:
            raise ValueError(f'mode phải là một trong {MOCK_MODES}')
        snap = copy.deepcopy(snapshot) if snapshot is not None else load_fixture(snapshot_path)
        self.mode = mode
        self.dataset_version: str = snap['dataset_version']
        self._calls: list[tuple[str, dict[str, Any]]] = []
        project_ids = frozenset(p['id'] for p in snap['projects'])
        fixed_now = datetime.fromisoformat(snap['captured_at'].replace('Z', '+00:00'))
        counter = itertools.count(1)
        memberships = {pid: list(ids) for pid, ids in snap.get('project_members', {}).items()}

        async def member_source(project_id: str):
            """Membership TỔNG HỢP từ snapshot (mock). Project không có trong snapshot → None (không biết)."""
            if mode == 'empty_complete':
                return [], True
            ids = memberships.get(project_id)
            return None if ids is None else (ids, True)

        adapter_kwargs.setdefault('allowed_project_ids', project_ids)
        adapter_kwargs.setdefault('actor_projects', lambda _actor: project_ids)
        adapter_kwargs.setdefault('trusted_full_list_tools', BARE_LIST_TOOLS)
        adapter_kwargs.setdefault('project_member_source', member_source)
        adapter_kwargs.setdefault('provenance_prefix', f'mock:{mode}:{self.dataset_version}')
        adapter_kwargs.setdefault('clock', lambda: fixed_now)
        adapter_kwargs.setdefault('call_id_factory', lambda: f'mock-{next(counter):06d}')
        super().__init__(_FixtureMcpSession(snap, mode, self._calls), **adapter_kwargs)

    @property
    def calls(self) -> list[tuple[str, dict[str, Any]]]:
        """Bản sao các lời gọi MCP đã tới session giả (tool bị chặn không bao giờ xuất hiện ở đây)."""
        return list(self._calls)


__all__ = ['PlaneMockAdapter', 'MockMode', 'MOCK_MODES', 'DEFAULT_SNAPSHOT', 'load_fixture']
