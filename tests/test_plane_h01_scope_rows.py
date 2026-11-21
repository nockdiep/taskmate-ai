"""WI-07 H-01 (nghiệm thu Codex): response "complete" chứa row thuộc project khác / thiếu ownership.

Hành vi đúng (Contracts v1.4 §9, §13 F07-SCOPE-001; SPEC §7.2 cross-project leak):
- Row xác định thuộc project khác → ERROR SCOPE_VIOLATION, không data; KHÔNG lọc bỏ rồi giữ complete=True.
- Row thiếu ownership ở tool mà bằng chứng G04 cho thấy luôn có `project` (states/labels/cycles, issue detail)
  → ERROR UPSTREAM_ERROR (không chứng minh được scope), fail-closed.
- Row của `list_project_issues` (G04: row rút gọn không có `project`) chỉ hợp lệ khi detail enrich của CHÍNH row
  đó chứng minh đúng project.
- Error không chứa ID/tên của project/row bên ngoài.
Offline, không gọi Plane.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from plane.mcp_read_adapter import PlaneMCPReadAdapter
from plane.mock_adapter import DEFAULT_SNAPSHOT, load_fixture
from shared.contracts import ToolResult
from shared.errors import default_retryable
from shared.models import ErrorCode, PaginatedResult

SNAP = load_fixture(DEFAULT_SNAPSHOT)
SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
OUTSIDE = 'outside-project-7f3a'
LEAK_ID = 'leak-row-91c2'
LEAK_NAME = 'TOP-SECRET outside row'
T = 5.0
REF_TOOLS = ['list_states', 'list_labels', 'list_cycles']


@dataclass
class _B:
    text: str


@dataclass
class _R:
    content: list
    is_error: bool = False


@dataclass
class Raw:
    responses: dict[str, Any]
    calls: list = field(default_factory=list)

    async def call_tool(self, name, arguments=None):
        self.calls.append(name)
        resp = self.responses[name]
        if callable(resp):
            resp = resp(arguments or {})
        return _R([_B(resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False))])


def adapter(responses):
    return PlaneMCPReadAdapter(Raw(responses), allowed_project_ids={SBX}, actor_projects=lambda _a: {SBX},
                               trusted_full_list_tools={'get_projects'})


def env(rows, *, total=None, more=False):
    return {'results': rows, 'total_count': len(rows) if total is None else total, 'next_page_results': more}


def ref_row(i, project=SBX, **extra):
    row = {'id': f'r{i}', 'name': f'Ref {i}', **extra}
    if project is not ...:
        row['project'] = project
    return row


LEAK_ROW = {'id': LEAK_ID, 'name': LEAK_NAME, 'project': OUTSIDE}


def no_leak(res: ToolResult):
    dumped = res.model_dump_json()
    assert OUTSIDE not in dumped and LEAK_ID not in dumped and LEAK_NAME not in dumped


def is_error(res: ToolResult, code: ErrorCode):
    assert (res.status, res.error_code, res.data, res.read_complete) == ('ERROR', code, None, False)
    ToolResult.model_validate(res.model_dump())
    no_leak(res)


def call_ref(tool, responses):
    with adapter(responses) as a:
        return getattr(a, tool)(project_id=SBX, page_cursor=None, timeout_s=T)


# ---- detail / issue helpers (search_work_items, get_work_item)

ISSUES = SNAP['project_issues'][SBX]
DETAILS = SNAP['issue_details']


def detail_lookup(override: dict[str, dict] | None = None):
    by_seq = {str(r['sequence_id']): r['id'] for r in ISSUES['results']}

    def fn(args):
        wid = by_seq.get(args['issue_identifier'])
        if wid is None:
            return 'Request failed: Request failed with status code 404'
        d = dict(DETAILS[wid])
        d.update((override or {}).get(wid, {}))
        return d
    return fn


def call_search(list_resp, detail_override=None):
    with adapter({'list_project_issues': list_resp, 'get_projects': SNAP['projects'],
                  'get_issue_using_readable_identifier': detail_lookup(detail_override)}) as a:
        return a.search_work_items(project_id=SBX, query=None, page_cursor=None, timeout_s=T)


FIRST = ISSUES['results'][0]


# =================================================================== 1–4. mixed-project response

@pytest.mark.parametrize('tool', REF_TOOLS)
def test_refs_mixed_project_complete_response_is_scope_violation(tool):
    res = call_ref(tool, {tool: env([ref_row(1), LEAK_ROW])})
    is_error(res, ErrorCode.SCOPE_VIOLATION)


@pytest.mark.parametrize('tool', REF_TOOLS)
def test_refs_only_foreign_row_is_not_empty_complete(tool):
    """Probe Codex: results=[{leak, outside}], total_count=1, next_page_results=false."""
    res = call_ref(tool, {tool: env([LEAK_ROW])})
    is_error(res, ErrorCode.SCOPE_VIOLATION)


def test_search_mixed_project_list_row_is_scope_violation():
    row = {**FIRST, 'project': OUTSIDE}
    res = call_search(env([row, *ISSUES['results'][1:]]))
    is_error(res, ErrorCode.SCOPE_VIOLATION)


def test_search_detail_of_foreign_project_is_scope_violation():
    res = call_search(ISSUES, {FIRST['id']: {'project': OUTSIDE, 'name': LEAK_NAME}})
    is_error(res, ErrorCode.SCOPE_VIOLATION)


def test_get_work_item_list_with_foreign_row_cannot_conclude_not_found():
    rows = [*ISSUES['results'], {**FIRST, 'id': LEAK_ID, 'project': OUTSIDE}]
    with adapter({'list_project_issues': env(rows), 'get_projects': SNAP['projects'],
                  'get_issue_using_readable_identifier': detail_lookup()}) as a:
        res = a.get_work_item(project_id=SBX, work_item_id='no-such-uuid', timeout_s=T)
    is_error(res, ErrorCode.SCOPE_VIOLATION)


# =================================================================== 5. thiếu ownership

@pytest.mark.parametrize('tool', REF_TOOLS)
@pytest.mark.parametrize('owner', [..., None, '', 123, {'name': 'x'}])
def test_refs_row_without_verifiable_ownership_fails_closed(tool, owner):
    res = call_ref(tool, {tool: env([ref_row(1), ref_row(2, project=owner)])})
    is_error(res, ErrorCode.UPSTREAM_ERROR)


@pytest.mark.parametrize('owner', [None, '', 42])
def test_search_detail_with_empty_ownership_fails_closed(owner):
    res = call_search(ISSUES, {FIRST['id']: {'project': owner}})
    is_error(res, ErrorCode.UPSTREAM_ERROR)


def test_search_detail_missing_project_key_fails_closed():
    by_seq = {str(r['sequence_id']): r['id'] for r in ISSUES['results']}

    def fn(args):
        d = dict(DETAILS[by_seq[args['issue_identifier']]])
        if d['id'] == FIRST['id']:
            d.pop('project')
        return d
    with adapter({'list_project_issues': ISSUES, 'get_projects': SNAP['projects'],
                  'get_issue_using_readable_identifier': fn}) as a:
        res = a.search_work_items(project_id=SBX, query=None, page_cursor=None, timeout_s=T)
    is_error(res, ErrorCode.UPSTREAM_ERROR)


def test_search_list_rows_without_project_are_proven_by_detail():
    """G04: row list_project_issues không có `project`; ownership chứng minh bằng detail của từng row."""
    assert all('project' not in r for r in ISSUES['results'])
    res = call_search(ISSUES)
    assert res.status == 'SUCCESS' and res.read_complete and len(res.data.items) == len(ISSUES['results'])


@pytest.mark.parametrize('owner', [None, ''])
def test_get_work_item_detail_without_ownership_fails_closed(owner):
    with adapter({'get_projects': SNAP['projects'],
                  'get_issue_using_readable_identifier': {**DETAILS[FIRST['id']], 'project': owner}}) as a:
        res = a.get_work_item(project_id=SBX, work_item_id=f"SBX-{FIRST['sequence_id']}", timeout_s=T)
    is_error(res, ErrorCode.UPSTREAM_ERROR)


# =================================================================== 6. hợp lệ

@pytest.mark.parametrize('tool', REF_TOOLS)
def test_refs_all_rows_in_project_succeed(tool):
    res = call_ref(tool, {tool: env([ref_row(1), ref_row(2), ref_row(3, project={'id': SBX})])})
    assert res.status == 'SUCCESS' and res.read_complete and res.data.complete
    assert [r.id for r in res.data.items] == ['r1', 'r2', 'r3']


# =================================================================== 7. rỗng có bằng chứng

@pytest.mark.parametrize('tool', REF_TOOLS)
def test_refs_truly_empty_complete(tool):
    res = call_ref(tool, {tool: env([], total=0)})
    assert res.status == 'SUCCESS' and res.data.items == [] and res.data.can_conclude_absence()


def test_search_truly_empty_complete():
    res = call_search(env([], total=0))
    assert res.status == 'SUCCESS' and res.data.items == [] and res.data.can_conclude_absence()


# =================================================================== 8. incomplete

@pytest.mark.parametrize('tool', REF_TOOLS)
def test_refs_incomplete_in_project_stays_incomplete(tool):
    res = call_ref(tool, {tool: env([ref_row(1)], total=5, more=True)})
    assert res.status == 'INCOMPLETE' and not res.read_complete and not res.data.can_conclude_absence()


@pytest.mark.parametrize('tool', REF_TOOLS)
def test_refs_incomplete_with_foreign_row_is_still_scope_violation(tool):
    res = call_ref(tool, {tool: env([LEAK_ROW], total=5, more=True)})
    is_error(res, ErrorCode.SCOPE_VIOLATION)


def test_search_incomplete_with_foreign_row_is_scope_violation():
    res = call_search(env([{**FIRST, 'project': OUTSIDE}], total=9, more=True))
    is_error(res, ErrorCode.SCOPE_VIOLATION)


# =================================================================== 9–10. không rò rỉ; consumer không hiểu nhầm

def test_scope_violation_not_retryable_and_never_absence():
    """Dispatcher WI-09 (_should_retry) chỉ retry khi default_retryable; ERROR không có data → không thể là
    'rỗng hoàn chỉnh' (ToolObservation complete=False)."""
    res = call_ref('list_states', {'list_states': env([LEAK_ROW])})
    assert not default_retryable(res.error_code, is_write=False)
    assert not isinstance(res.data, PaginatedResult) and res.read_complete is False


def test_with_real_wi09_dispatcher_when_available():
    tools = pytest.importorskip('agent.tools', reason='agent/ (WI-09) chưa có trên nhánh này')
    doubles = pytest.importorskip('tests.agent_doubles')
    a = adapter({'list_states': env([LEAK_ROW])})
    with a:
        d = tools.ToolDispatcher(plane=a, recommender=None, clock=doubles.FakeClock(), max_attempts=2,
                                 read_timeout_s=T, f03_timeout_s=45.0, retry_backoff_s=0.0)
        out = d.dispatch(tools.DispatchRequest(tool_name='list_states', raw_args={'project_id': SBX},
                                               session_user_id='u1', call_id='c1', remaining_agent_ms=60_000,
                                               tool_calls_exhausted=False))
    doubles.assert_plane_read_contract(out.result)
    obs = tools.to_observation(out.result, max_chars=4000)
    assert out.result.status == 'ERROR' and obs.complete is not True and len(out.attempts) == 1
