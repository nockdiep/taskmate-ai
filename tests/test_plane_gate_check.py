"""WI-07: kiểm tra offline script Gate read-only (plane/gate_check.py). Không gọi Plane.

Chỉ kiểm tra rằng script: chỉ gọi tool đọc, không xuất PII/secret, không tự kết luận PASS.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import pytest

import plane.gate_check as gate_check
from plane.gate_check import GATE_READ_TOOLS, collect, g07_dispatcher_check, main
from plane.mcp_read_adapter import READ_TOOL_ALLOWLIST, AllowlistedSession
from plane.mock_adapter import DEFAULT_SNAPSHOT, load_fixture

SNAP = load_fixture(DEFAULT_SNAPSHOT)
SBX = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
ALL_TOOLS = sorted(READ_TOOL_ALLOWLIST | {'get_user', 'create_issue', 'update_issue', 'delete_issue'})


@dataclass
class _B:
    text: str


@dataclass
class _R:
    content: list
    is_error: bool = False


@dataclass
class Raw:
    calls: list = field(default_factory=list)
    unauthorized: bool = False

    async def call_tool(self, name, arguments=None):
        self.calls.append(name)
        if self.unauthorized:
            return _R([_B('Request failed with status code 401')])
        a = arguments or {}
        if name == 'get_projects':
            data: Any = SNAP['projects']
        elif name == 'get_workspace_members':
            data = SNAP['workspace_members']
        elif name == 'list_project_issues':
            data = SNAP['project_issues'][a['project_id']]
        elif name == 'get_issue_using_readable_identifier':
            row = next((r for r in SNAP['project_issues'][SBX]['results']
                        if str(r['sequence_id']) == a['issue_identifier']), None)
            if row is None:
                return _R([_B('Request failed: Request failed with status code 404')])
            data = SNAP['issue_details'][row['id']]
        elif name == 'get_user':
            data = {'id': SNAP['workspace_members'][0]['id'], 'display_name': 'member_1', 'email': 'x@example.com'}
        else:
            raise AssertionError(f'unexpected tool {name}')
        return _R([_B(json.dumps(data, ensure_ascii=False))])


async def _list_tools():
    return [{'name': n, 'inputSchema': {'type': 'object', 'properties': {'project_id': {'type': 'string'}}}}
            for n in ALL_TOOLS]


def run_collect(**kw):
    raw = Raw()

    @asynccontextmanager
    async def bad():
        yield Raw(unauthorized=True)

    out = asyncio.run(collect(AllowlistedSession(raw, allowlist=GATE_READ_TOOLS), list_tools=_list_tools,
                              project_identifier='SBX', invalid_token_session=bad,
                              clock=lambda: datetime(2026, 11, 20, tzinfo=timezone.utc), **kw))
    return out, raw


def test_gate_check_calls_only_read_tools_and_never_writes():
    _, raw = run_collect()
    assert set(raw.calls) <= GATE_READ_TOOLS
    assert not any(c.startswith(('create', 'update', 'delete', 'add', 'transfer')) for c in raw.calls)


def test_gate_check_output_has_no_pii_or_verdict():
    out, _ = run_collect(expect_members=6)
    text = json.dumps(out, ensure_ascii=False)
    assert '@' not in text and 'member_1' not in text and 'PASS' not in text
    assert out['G03']['workspace_members']['count_matches_expected'] is True
    assert out['G03']['workspace_members']['shape'] == 'bare_list'


def test_gate_check_records_errors_and_untested_items():
    out, _ = run_collect()
    assert out['G08']['not_found'] == 'NOT_FOUND'
    assert out['G08']['invalid_token'] == 'AUTH_FAILED'
    assert out['G08']['pagination_continuation'] == 'NOT_SUPPORTED_BY_TOOL_SCHEMA'
    assert out['G10']['past_timestamps_settable'].startswith('NOT_TESTED')
    assert out['G09']['write_capability'].startswith('NOT_TESTED')
    assert out['G07'] == {'status': 'OBSERVED', 'level': 'dispatcher (offline, no write sent to Plane)',
                          'non_allowlisted_count': 4, 'blocked_count': 4, 'reached_transport': 0}
    assert out['G04']['details_checked'] == 7 and out['G04']['details_with_assignees'] >= 1


def test_g07_dispatcher_check_never_reaches_transport():
    res = asyncio.run(g07_dispatcher_check(['create_issue', 'delete_project', 'get_projects']))
    assert res['blocked_count'] == 2 and res['reached_transport'] == 0


def test_main_without_config_fails_safely(monkeypatch, capsys):
    for k in ('PLANE_MCP_SERVER_VERSION', 'PLANE_API_KEY', 'PLANE_API_TOKEN', 'PLANE_WORKSPACE_SLUG'):
        monkeypatch.delenv(k, raising=False)
    assert main(['--project-identifier', 'SBX']) == 2
    assert 'PLANE_MCP_SERVER_VERSION' in capsys.readouterr().err


def test_main_never_echoes_api_key(monkeypatch, capsys):
    monkeypatch.setenv('PLANE_MCP_SERVER_VERSION', 'not-a-version')
    monkeypatch.setenv('PLANE_API_KEY', 'plane_api_SECRET123')
    assert main(['--project-identifier', 'SBX']) == 2
    captured = capsys.readouterr()
    assert 'SECRET123' not in captured.err + captured.out


def test_gate_keeps_collected_result_if_stdio_close_only_reports_broken_resource(monkeypatch):
    from types import SimpleNamespace

    import anyio

    class FakeSession:
        async def list_tools(self):
            return []

    @asynccontextmanager
    async def close_with_broken_resource():
        yield FakeSession()
        raise ExceptionGroup('stdio close', [anyio.BrokenResourceError()])

    async def collect_result(*_args, **_kwargs):
        return {'G01': {'status': 'OBSERVED'}}

    monkeypatch.setattr(gate_check, 'stdio_session_factory', lambda **_kwargs: close_with_broken_resource)
    monkeypatch.setattr(gate_check, 'collect', collect_result)
    args = SimpleNamespace(skip_invalid_token=True, project_identifier='SBX', max_details=10,
                           expect_projects=None, expect_members=None, forbidden_project_id=None,
                           rate_limit_probe=None)

    result = asyncio.run(gate_check._main_async(args))

    assert result == {'G01': {'status': 'OBSERVED'},
                      'stdio_shutdown_warning': 'BROKEN_RESOURCE_AFTER_GATE_COLLECTION'}


# ============================================================================ WI-18 — probe G08 opt-in (403 / 429)

from plane.gate_check import RATE_LIMIT_PROBE_MAX  # noqa: E402

FORBIDDEN_PID = 'project-without-access'


@dataclass
class ProbeRaw(Raw):
    """Raw + list_states của project không có quyền → 403; get_user → 429 kể từ lần gọi thứ `limit_after + 1`."""
    limit_after: int | None = None
    user_error: str | None = None
    user_calls: int = 0

    async def call_tool(self, name, arguments=None):
        if name == 'list_states' and (arguments or {}).get('project_id') == FORBIDDEN_PID:
            self.calls.append(name)
            return _R([_B('Request failed: Request failed with status code 403')])
        if name == 'get_user':
            self.user_calls += 1
            if self.user_error is not None and self.user_calls > 1:  # lần 1 là G09
                self.calls.append(name)
                return _R([_B(self.user_error)])
            if self.limit_after is not None and self.user_calls > self.limit_after:
                self.calls.append(name)
                return _R([_B('Request failed: Request failed with status code 429')])
        return await super().call_tool(name, arguments)


def run_probe(raw: ProbeRaw, **kw):
    return asyncio.run(collect(AllowlistedSession(raw, allowlist=GATE_READ_TOOLS), list_tools=_list_tools,
                               project_identifier='SBX', clock=lambda: datetime(2026, 11, 20, tzinfo=timezone.utc),
                               **kw))


def test_wi18_probes_are_off_by_default():
    out, raw = run_collect()
    assert out['G08']['forbidden_403'].startswith('NOT_TESTED')
    assert out['G08']['rate_limited_429'].startswith('NOT_TESTED')
    assert raw.calls.count('get_user') == 1 and 'list_states' not in raw.calls


def test_wi18_forbidden_probe_records_403_only():
    raw = ProbeRaw()
    out = run_probe(raw, forbidden_project_id=FORBIDDEN_PID)
    assert out['G08']['forbidden_403'] == {'status': 'OBSERVED', 'tool': 'list_states', 'error': 'FORBIDDEN',
                                           'unexpected_data': False}
    assert raw.calls.count('list_states') == 1


def test_wi18_rate_limit_probe_stops_at_first_429():
    raw = ProbeRaw(limit_after=3)  # G09 dùng lần 1; probe gửi lần 2,3 OK, lần 4 → 429
    out = run_probe(raw, rate_limit_probe=10)
    probe = out['G08']['rate_limited_429']
    assert probe['stop_reason'] == 'RATE_LIMITED' and probe['first_429_at'] == 3 and probe['requests_sent'] == 3
    assert raw.user_calls == 4  # dừng NGAY ở 429 đầu tiên, không gửi thêm


def test_wi18_rate_limit_probe_respects_requested_limit_without_429():
    raw = ProbeRaw()
    out = run_probe(raw, rate_limit_probe=5)
    probe = out['G08']['rate_limited_429']
    assert probe == {'status': 'OBSERVED', 'tool': 'get_user', 'max_requests': 5, 'requests_sent': 5,
                     'first_429_at': None, 'stop_reason': 'LIMIT_REACHED_NO_429', 'other_error': None}
    assert raw.user_calls == 6


def test_wi18_rate_limit_probe_stops_on_other_error():
    raw = ProbeRaw(user_error='Request failed with status code 401')
    out = run_probe(raw, rate_limit_probe=10)
    probe = out['G08']['rate_limited_429']
    assert probe['stop_reason'] == 'OTHER_ERROR' and probe['other_error'] == 'AUTH_FAILED'
    assert probe['requests_sent'] == 1


@pytest.mark.parametrize('bad', [0, -1, RATE_LIMIT_PROBE_MAX + 1, True, 2.5, '5'])
def test_wi18_rate_limit_probe_has_hard_cap(bad):
    with pytest.raises(ValueError):
        run_probe(ProbeRaw(), rate_limit_probe=bad)


def test_wi18_cli_rejects_probe_above_cap(capsys):
    with pytest.raises(SystemExit) as exc:
        main(['--project-identifier', 'SBX', '--rate-limit-probe', str(RATE_LIMIT_PROBE_MAX + 1)])
    assert exc.value.code == 2


# ============================================================================ schema tool: mcp < 2 (inputSchema) và mcp >= 2 (input_schema)

from plane.gate_check import _tool_input_schema  # noqa: E402

_SCHEMA = {'type': 'object', 'properties': {'project_id': {'type': 'string'}}}


@dataclass
class ToolV2:
    """Giống mcp.types.Tool của mcp 2.x: thuộc tính `input_schema` (alias JSON "inputSchema"), không có `inputSchema`."""
    name: str
    input_schema: dict | None


@dataclass
class ToolV1:
    """Giống mcp.types.Tool của mcp 1.x: thuộc tính `inputSchema`."""
    name: str
    inputSchema: dict | None


def collect_with_tools(tools):
    async def list_tools():
        return tools
    return asyncio.run(collect(AllowlistedSession(Raw(), allowlist=GATE_READ_TOOLS), list_tools=list_tools,
                               project_identifier='SBX',
                               clock=lambda: datetime(2026, 11, 21, tzinfo=timezone.utc)))


def test_gate_check_reads_input_schema_of_mcp2_tool_objects():
    assert not hasattr(ToolV2('x', _SCHEMA), 'inputSchema')  # đúng tình huống gây schema=null ở gate run 2026-11-21
    out = collect_with_tools([ToolV2(n, _SCHEMA) for n in ALL_TOOLS])
    assert out['G02']['allowlist_input_schemas'] == {n: _SCHEMA for n in READ_TOOL_ALLOWLIST}
    assert out['G08']['pagination_continuation'] == 'NOT_SUPPORTED_BY_TOOL_SCHEMA'


@pytest.mark.parametrize('tool', [ToolV1('t', _SCHEMA), ToolV2('t', _SCHEMA), {'name': 't', 'inputSchema': _SCHEMA},
                                  {'name': 't', 'input_schema': _SCHEMA}],
                         ids=['mcp1-object', 'mcp2-object', 'json-dict', 'snake-dict'])
def test_tool_input_schema_is_version_compatible(tool):
    assert _tool_input_schema(tool) == _SCHEMA


def test_missing_schema_is_reported_as_null_and_keeps_team_pagination_format():
    """Schema thiếu vẫn hiện `null` ở G02 (để reviewer thấy); G08 giữ format chung của nhóm."""
    out = collect_with_tools([ToolV2(n, None) for n in ALL_TOOLS])
    assert all(v is None for v in out['G02']['allowlist_input_schemas'].values())
    assert out['G08']['pagination_continuation'] == 'NOT_SUPPORTED_BY_TOOL_SCHEMA'
