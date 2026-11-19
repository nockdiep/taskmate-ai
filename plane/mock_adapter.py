"""WI-07 — Mock Plane READ adapter đọc snapshot `fixtures/gate_g01_g10_evidence.json`.

PlaneMockAdapter dùng LẠI toàn bộ logic của PlaneMCPReadAdapter (allowlist, mapping, phân trang, lỗi);
chỉ thay MCP session thật bằng `FixtureMcpSession`, trả response thô giống Plane MCP theo 5 mode
(Contracts §10 / D06):

- success               dữ liệu fixture; get_issue_using_readable_identifier trả G04_issue_detail_sample
                        cho item trùng ID, các item khác tổng hợp từ row rút gọn (assignees/labels rỗng).
- empty_complete        danh sách rỗng, đọc đầy đủ.
- incomplete_pagination cắt còn tối đa nửa danh sách, next_page_results=True + next_cursor.
- forbidden             text "Request failed with status code 403" với is_error=False (giống G08).
- timeout               session ném TimeoutError → ErrorCode.TIMEOUT.

Fixture chứa email thật của workspace; adapter không bao giờ đưa email ra DTO (map_member/redact).
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from plane.mcp_read_adapter import READ_TOOL_ALLOWLIST, PlaneMCPReadAdapter

MockMode = Literal['success', 'empty_complete', 'incomplete_pagination', 'forbidden', 'timeout']
MOCK_MODES: tuple[str, ...] = ('success', 'empty_complete', 'incomplete_pagination', 'forbidden', 'timeout')

DEFAULT_FIXTURE = Path(__file__).resolve().parents[1] / 'fixtures' / 'gate_g01_g10_evidence.json'
MOCK_CURSOR = 'mock-cursor:page-2'

_LIST_KEYS = {
    'get_projects': 'G03_projects',
    'get_workspace_members': 'G03_members',
    'list_project_issues': 'G04_list_project_issues',
    'list_states': 'G04_list_states',
    'list_labels': 'G04_list_labels',
    'list_cycles': 'G04_list_cycles',
}


@dataclass
class _Text:
    text: str
    type: str = 'text'


@dataclass
class _CallToolResult:
    content: list[_Text]
    is_error: bool = False


def load_fixture(path: str | Path = DEFAULT_FIXTURE) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding='utf-8'))


def _rows(raw: Any) -> list[Any]:
    return raw if isinstance(raw, list) else list(raw.get('results', []))


def _with_rows(raw: Any, rows: list[Any], *, more: bool, total: int) -> Any:
    """Giữ đúng hình dạng response gốc (list trần hoặc envelope) với rows mới."""
    if isinstance(raw, list) and not more:
        return rows
    env = copy.deepcopy(raw) if isinstance(raw, dict) else {}
    env['results'] = rows
    env['count'] = len(rows)
    env['total_count'] = total
    env['next_page_results'] = more
    env['next_cursor'] = MOCK_CURSOR if more else env.get('next_cursor')
    return env


def _detail_from_row(row: dict[str, Any], project_id: str) -> dict[str, Any]:
    """Detail tổng hợp từ row rút gọn — không bịa assignee/label/cycle/due date."""
    state = row.get('state')
    priority = row.get('priority')
    return {
        'id': row['id'], 'name': row['name'], 'sequence_id': row['sequence_id'],
        'state': state.get('id') if isinstance(state, dict) else state,
        'priority': priority.get('id') if isinstance(priority, dict) else priority,
        'assignees': [], 'labels': [], 'cycle_id': None, 'target_date': None,
        'description_stripped': '', 'project': project_id,
        'created_at': row['created_at'], 'updated_at': row['updated_at'],
    }


@dataclass
class FixtureMcpSession:
    """MCP session giả: trả response thô giống Official Plane MCP. Ghi lại mọi lời gọi."""

    fixture: dict[str, Any]
    mode: MockMode = 'success'
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def _text(self, data: Any) -> _CallToolResult:
        return _CallToolResult(content=[_Text(json.dumps(data, ensure_ascii=False))])

    def _list(self, tool: str) -> Any:
        raw = copy.deepcopy(self.fixture[_LIST_KEYS[tool]])
        rows = _rows(raw)
        if self.mode == 'empty_complete':
            return _with_rows(raw, [], more=False, total=0)
        if self.mode == 'incomplete_pagination':
            kept = rows[: len(rows) // 2]
            return _with_rows(raw, kept, more=True, total=max(len(rows), len(kept) + 1))
        return raw

    def _detail(self, arguments: dict[str, Any]) -> _CallToolResult:
        projects = {p['identifier']: p['id'] for p in self.fixture['G03_projects']}
        project_id = projects.get(str(arguments.get('project_identifier', '')).upper())
        issues = _rows(self.fixture['G04_list_project_issues'])
        row = next((r for r in issues if str(r['sequence_id']) == str(arguments.get('issue_identifier'))), None)
        if project_id is None or row is None or self.mode == 'empty_complete':
            return _CallToolResult(content=[_Text('Request failed: Request failed with status code 404')])
        sample = self.fixture.get('G04_issue_detail_sample') or {}
        if sample.get('id') == row['id']:
            return self._text(copy.deepcopy(sample))
        return self._text(_detail_from_row(row, project_id))

    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> _CallToolResult:
        if name not in READ_TOOL_ALLOWLIST:
            # Lớp phòng thủ thứ hai: adapter phải chặn trước khi tới đây.
            raise AssertionError(f'non-allowlisted tool reached transport: {name}')
        args = dict(arguments or {})
        self.calls.append((name, args))
        if self.mode == 'timeout':
            raise TimeoutError(f'mock timeout: {name}')
        if self.mode == 'forbidden':
            return _CallToolResult(content=[_Text('Request failed: Request failed with status code 403')])
        if name == 'get_issue_using_readable_identifier':
            return self._detail(args)
        return self._text(self._list(name))


class PlaneMockAdapter(PlaneMCPReadAdapter):
    """Cùng interface PlaneReadAdapter; dữ liệu từ fixture Gate, hành vi theo `mode`."""

    def __init__(self, mode: MockMode = 'success', *, fixture: dict[str, Any] | None = None,
                 fixture_path: str | Path = DEFAULT_FIXTURE, **adapter_kwargs: Any):
        if mode not in MOCK_MODES:
            raise ValueError(f'mode phải là một trong {MOCK_MODES}')
        self.mode = mode
        self.session = FixtureMcpSession(fixture if fixture is not None else load_fixture(fixture_path), mode)
        adapter_kwargs.setdefault('max_retries', 0)
        adapter_kwargs.setdefault('provenance_prefix', f'mock:{mode}')
        super().__init__(self.session, **adapter_kwargs)

    @property
    def calls(self) -> list[tuple[str, dict[str, Any]]]:
        return self.session.calls


__all__ = ['PlaneMockAdapter', 'FixtureMcpSession', 'MockMode', 'MOCK_MODES', 'MOCK_CURSOR', 'load_fixture',
           'DEFAULT_FIXTURE']
