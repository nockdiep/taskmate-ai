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
