"""WI-07 R3-B01 (Codex vòng 3): get_work_item trả SUCCESS cho SAI work item khi tra readable ID.

Yêu cầu (SPEC §9.1 get_work_item → item đúng work_item_id; Contracts §3/§12): detail trả về phải được xác minh
CẢ project ownership (H-01) LẪN danh tính issue (sequence_id cho readable ID; id + sequence_id cho UUID). Thiếu
hoặc mâu thuẫn → fail-closed, không SUCCESS/read_complete. Viết TRƯỚC khi sửa. Offline.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

import pytest

from plane.mcp_read_adapter import PlaneMCPReadAdapter
from plane.mock_adapter import DEFAULT_SNAPSHOT, load_fixture
from shared.contracts import ToolResult
from shared.models import ErrorCode

SNAP = load_fixture(DEFAULT_SNAPSHOT)
SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
DEV = '8e609f62-a4ab-4945-b48b-02440cfa0145'
T = 5.0
ROWS = SNAP['project_issues'][SBX]['results']
BY_SEQ = {r['sequence_id']: r['id'] for r in ROWS}
DETAILS = SNAP['issue_details']
ID7, ID6 = BY_SEQ[7], BY_SEQ[6]
DETAIL_TOOL = 'get_issue_using_readable_identifier'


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
        self.calls.append((name, dict(arguments or {})))
        resp = self.responses[name]
        if callable(resp):
            resp = resp(arguments or {})
        return _R([_B(resp if isinstance(resp, str) else json.dumps(resp, ensure_ascii=False))])


def honest(args):
    wid = BY_SEQ.get(int(args['issue_identifier'])) if args['issue_identifier'].isdigit() else None
    return dict(DETAILS[wid]) if wid else 'Request failed: Request failed with status code 404'


def always(detail):
    return lambda _args: dict(detail)


def adapter(detail_fn=honest):
    raw = Raw({'get_projects': SNAP['projects'], 'list_project_issues': SNAP['project_issues'][SBX],
               DETAIL_TOOL: detail_fn})
    return raw, PlaneMCPReadAdapter(raw, allowed_project_ids={SBX, DEV}, actor_projects=lambda _a: {SBX},
                                    trusted_full_list_tools={'get_projects'})


def get(work_item_id, detail_fn=honest, project_id=SBX):
    raw, a = adapter(detail_fn)
    with a:
        res = a.get_work_item(project_id=project_id, work_item_id=work_item_id, timeout_s=T)
    return res, raw


def not_success(res, code=None):
    assert res.status != 'SUCCESS' and not res.read_complete and res.data is None, (res.status, res.error_code)
    if code is not None:
        assert res.error_code == code, res.error_code
    ToolResult.model_validate(res.model_dump())


def detail_calls(raw):
    return [a for n, a in raw.calls if n == DETAIL_TOOL]


# =================================================================== readable ID

def test_readable_id_correct_issue_is_success():
    res, raw = get('SBX-7')
    assert res.status == 'SUCCESS' and res.data.work_item_id == ID7
    assert detail_calls(raw) == [{'project_identifier': 'SBX', 'issue_identifier': '7'}]


def test_codex_probe_readable_id_answered_with_other_issue_same_project():
    """Probe Codex: yêu cầu SBX-7, MCP trả detail của SBX-6 (cùng project, sequence_id=6)."""
    assert DETAILS[ID6]['sequence_id'] == 6 and DETAILS[ID6]['project'] == SBX
    res, _ = get('SBX-7', always(DETAILS[ID6]))
    not_success(res, ErrorCode.UPSTREAM_ERROR)
    assert ID6 not in res.model_dump_json()


def test_readable_id_of_other_project_blocked_before_detail_call():
    res, raw = get('DEV-7')
    not_success(res, ErrorCode.SCOPE_VIOLATION)
    assert detail_calls(raw) == []


def test_readable_id_answered_from_other_project_is_scope_violation():
    res, _ = get('SBX-7', always({**DETAILS[ID7], 'project': DEV}))
    not_success(res, ErrorCode.SCOPE_VIOLATION)


@pytest.mark.parametrize('seq', ['__missing__', None, '7', 7.0, True, 0, -7])
def test_missing_or_invalid_sequence_id_in_detail_fails_closed(seq):
    d = dict(DETAILS[ID7])
    if seq == '__missing__':
        d.pop('sequence_id')
    else:
        d['sequence_id'] = seq
    res, _ = get('SBX-7', always(d))
    not_success(res, ErrorCode.UPSTREAM_ERROR)


# =================================================================== UUID

def test_uuid_lookup_correct_issue_is_success():
    res, raw = get(ID7)
    assert res.status == 'SUCCESS' and res.data.work_item_id == ID7
    assert detail_calls(raw) == [{'project_identifier': 'SBX', 'issue_identifier': '7'}]


def test_uuid_lookup_answered_with_other_issue_fails():
    res, _ = get(ID7, always(DETAILS[ID6]))
    not_success(res, ErrorCode.UPSTREAM_ERROR)


def test_uuid_lookup_same_id_but_conflicting_sequence_fails():
    res, _ = get(ID7, always({**DETAILS[ID7], 'sequence_id': 6}))
    not_success(res, ErrorCode.UPSTREAM_ERROR)


@pytest.mark.parametrize('bad_seq', [None, '7', True, 0])
def test_uuid_lookup_with_invalid_sequence_in_list_row_fails_closed(bad_seq):
    rows = [{**r, 'sequence_id': bad_seq} if r['id'] == ID7 else r for r in ROWS]
    raw = Raw({'get_projects': SNAP['projects'], DETAIL_TOOL: honest,
               'list_project_issues': {'results': rows, 'total_count': len(rows), 'next_page_results': False}})
    with PlaneMCPReadAdapter(raw, allowed_project_ids={SBX}, trusted_full_list_tools={'get_projects'}) as a:
        res = a.get_work_item(project_id=SBX, work_item_id=ID7, timeout_s=T)
    not_success(res, ErrorCode.UPSTREAM_ERROR)


# =================================================================== search (cùng đường _issue_detail)

def test_search_detail_with_conflicting_sequence_fails_closed():
    res = None
    raw = Raw({'get_projects': SNAP['projects'], 'list_project_issues': SNAP['project_issues'][SBX],
               DETAIL_TOOL: lambda a: {**honest(a), 'sequence_id': 999} if a['issue_identifier'] == '7' else honest(a)})
    with PlaneMCPReadAdapter(raw, allowed_project_ids={SBX}, trusted_full_list_tools={'get_projects'}) as a:
        res = a.search_work_items(project_id=SBX, query=None, page_cursor=None, timeout_s=T)
    not_success(res, ErrorCode.UPSTREAM_ERROR)


# =================================================================== ID malformed

@pytest.mark.parametrize('wid', ['SBX-7\n', 'SBX-٧', 'SBX-07', 'SBX-0', 'SBX-', '-7', 'SBX-7-1', ' SBX-7',
                                 'SBX 7', 'SBX-+7', 'SBX-7 ', 'SBX-１'])
def test_malformed_ids_never_resolve_to_an_issue(wid):
    res, raw = get(wid)
    not_success(res)
    assert detail_calls(raw) == [], f'{wid!r} không được tra như readable ID'


@pytest.mark.parametrize('bad', ['', 7, None, ['SBX-7']])
def test_wrong_type_or_empty_id_is_validation_failed(bad):
    res, raw = get(bad)
    not_success(res, ErrorCode.VALIDATION_FAILED)
    assert raw.calls == []


# =================================================================== WI-09 dispatcher (khi có agent/)

def test_wi09_dispatcher_does_not_observe_wrong_issue_as_success():
    tools = pytest.importorskip('agent.tools', reason='agent/ (WI-09) chưa có trên nhánh này')
    doubles = pytest.importorskip('tests.agent_doubles')
    _raw, a = adapter(always(DETAILS[ID6]))
    with a:
        d = tools.ToolDispatcher(plane=a, recommender=None, clock=doubles.FakeClock(), max_attempts=2,
                                 read_timeout_s=T, f03_timeout_s=45.0, retry_backoff_s=0.0)
        out = d.dispatch(tools.DispatchRequest(tool_name='get_work_item',
                                               raw_args={'project_id': SBX, 'work_item_id': 'SBX-7'},
                                               session_user_id='u1', call_id='c1', remaining_agent_ms=60_000,
                                               tool_calls_exhausted=False))
    doubles.assert_plane_read_contract(out.result)
    obs = tools.to_observation(out.result, max_chars=4000)
    assert out.result.status == 'ERROR' and obs.status != 'SUCCESS' and ID6 not in obs.model_dump_json()
