"""WI-07 — Script tái kiểm chứng API/MCP Gate, CHỈ ĐỌC (SPEC v7.2 §9.2). Không bao giờ gọi tool ghi.

Chạy (cần token thật — người có quyền quyết định chạy; script KHÔNG in/log secret):
    pip install -r plane/requirements-live.txt
    set PLANE_API_KEY / PLANE_WORKSPACE_SLUG / PLANE_MCP_SERVER_VERSION (+ PLANE_API_HOST_URL nếu cần)
    python -m plane.gate_check --project-identifier SBX --out fixtures/gate_run_<ngày>.json \
        [--expect-projects N --expect-members N] [--skip-invalid-token]

Script chỉ GHI NHẬN quan sát (OBSERVED / NOT_TESTED / ERROR); không tự kết luận PASS. Reviewer đối chiếu với
SPEC §9.2 và cập nhật ADR-001. Đầu ra không chứa email, tên hiển thị hay token (chỉ ID, số đếm, kiểu dữ liệu).

Tool được phép gọi: READ_TOOL_ALLOWLIST + `get_user` (G09). `list_tools` là lệnh discovery của giao thức MCP.
G07 chỉ kiểm tra ở mức dispatcher (gửi tên tool ghi vào AllowlistedSession có bộ ghi giả phía sau): KHÔNG có
yêu cầu ghi nào được gửi tới Plane.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from plane.mcp_read_adapter import (
    READ_TOOL_ALLOWLIST,
    AllowlistedSession,
    PlaneReadError,
    ToolNotAllowedError,
    _response_text,
    classify_error_text,
    stdio_session_factory,
)

GATE_READ_TOOLS: frozenset[str] = READ_TOOL_ALLOWLIST | {'get_user'}
INVALID_TOKEN = 'taskmate-gate-invalid-token'  # cố ý sai, dùng cho G08/401
SCHEMA = 'wi07.gate_run.v1'


async def _json_call(session: AllowlistedSession, tool: str, args: dict[str, Any] | None = None,
                     timeout_s: float = 30.0) -> tuple[Any, str | None]:
    """(data, error_code). Không bao giờ trả text thô của lỗi (có thể chứa URL/thông tin nhạy cảm)."""
    try:
        result = await asyncio.wait_for(session.call_tool(tool, args or {}), timeout_s)
    except ToolNotAllowedError:
        raise
    except (asyncio.TimeoutError, TimeoutError):
        return None, 'TIMEOUT'
    except Exception as exc:  # noqa: BLE001
        return None, f'TRANSPORT:{type(exc).__name__}'
    is_error, text = _response_text(result)
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not is_error and isinstance(data, (dict, list)):
        return data, None
    code = classify_error_text(text)
    return None, code.value if code else 'UNPARSEABLE'


def _shape(raw: Any) -> dict[str, Any]:
    if isinstance(raw, list):
        return {'shape': 'bare_list', 'count': len(raw), 'pagination_meta': None}
    if isinstance(raw, dict) and isinstance(raw.get('results'), list):
        meta = {k: raw.get(k) for k in ('total_count', 'total_results', 'count', 'next_page_results',
                                        'total_pages') if k in raw}
        return {'shape': 'envelope', 'count': len(raw['results']), 'pagination_meta': meta}
    return {'shape': type(raw).__name__, 'count': None, 'pagination_meta': None}


def _rows(raw: Any) -> list[dict[str, Any]]:
    rows = raw if isinstance(raw, list) else (raw or {}).get('results', []) if isinstance(raw, dict) else []
    return [r for r in rows if isinstance(r, dict)]


def _type_names(values: Any) -> list[str]:
    return sorted({type(v).__name__ for v in values}) if isinstance(values, list) else [type(values).__name__]


async def g07_dispatcher_check(tool_names: list[str]) -> dict[str, Any]:
    """Gửi mọi tên tool ngoài allowlist vào AllowlistedSession bọc một bộ ghi giả. Không chạm Plane."""
    reached: list[str] = []

    class _Recorder:
        async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
            reached.append(name)
            raise AssertionError('non-allowlisted tool reached transport')

    guard = AllowlistedSession(_Recorder())
    blocked = 0
    others = sorted(set(tool_names) - READ_TOOL_ALLOWLIST)
    for name in others:
        try:
            await guard.call_tool(name, {})
        except ToolNotAllowedError:
            blocked += 1
    return {'status': 'OBSERVED', 'level': 'dispatcher (offline, no write sent to Plane)',
            'non_allowlisted_count': len(others), 'blocked_count': blocked, 'reached_transport': len(reached)}


async def collect(
    session: AllowlistedSession,
    *,
    list_tools: Callable[[], Awaitable[Any]],
    project_identifier: str,
    server_info: dict[str, Any] | None = None,
    invalid_token_session: Callable[[], Any] | None = None,
    max_details: int = 10,
    expect_projects: int | None = None,
    expect_members: int | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    out: dict[str, Any] = {'schema': SCHEMA, 'run_at': clock().isoformat().replace('+00:00', 'Z'),
                           'mode': 'LIVE_READ_ONLY', 'verdicts': 'NOT_COMPUTED: reviewer quyết định theo SPEC §9.2'}

    # G01 — đã khởi tạo session (hàm này chỉ được gọi sau initialize thành công)
    out['G01'] = {'status': 'OBSERVED', 'connected': True, 'server': dict(server_info or {})}

    # G02 — liệt kê tool thực tế
    listed = await list_tools()
    tools = getattr(listed, 'tools', listed) or []
    names = sorted(getattr(t, 'name', None) or (t.get('name') if isinstance(t, dict) else str(t)) for t in tools)
    schemas = {}
    for t in tools:
        name = getattr(t, 'name', None) or (t.get('name') if isinstance(t, dict) else None)
        if name in READ_TOOL_ALLOWLIST:
            schemas[name] = getattr(t, 'inputSchema', None) or (t.get('inputSchema') if isinstance(t, dict) else None)
    out['G02'] = {'status': 'OBSERVED', 'tool_count': len(names), 'tools': names,
                  'allowlist_missing': sorted(READ_TOOL_ALLOWLIST - set(names)),
                  'allowlist_input_schemas': schemas,
                  'project_member_tool_candidates': [n for n in names if 'member' in n and 'project' in n]}

    # G03 — project + members
    projects, p_err = await _json_call(session, 'get_projects')
    members, m_err = await _json_call(session, 'get_workspace_members')
    g03: dict[str, Any] = {'status': 'OBSERVED' if not (p_err or m_err) else 'ERROR',
                           'projects': {'error': p_err, **_shape(projects)},
                           'workspace_members': {'error': m_err, **_shape(members)},
                           'project_member_source': 'workspace only (no project-member tool in allowlist)'}
    for key, expected, raw in (('projects', expect_projects, projects), ('workspace_members', expect_members, members)):
        g03[key]['expected_count'] = expected
        g03[key]['count_matches_expected'] = None if expected is None or raw is None else len(_rows(raw)) == expected
    out['G03'] = g03

    # G04 — work item list + detail (chỉ ghi kiểu/sự có mặt, không ghi nội dung)
    project = next((p for p in _rows(projects) if str(p.get('identifier', '')).upper() == project_identifier.upper()), None)
    if project is None:
        out['G04'] = {'status': 'NOT_TESTED', 'reason': 'không tìm thấy project_identifier trong get_projects'}
    else:
        issues, i_err = await _json_call(session, 'list_project_issues', {'project_id': project['id']})
        rows = _rows(issues)
        details = []
        for row in rows[:max_details]:
            d, d_err = await _json_call(session, 'get_issue_using_readable_identifier',
                                        {'project_identifier': project['identifier'],
                                         'issue_identifier': str(row.get('sequence_id'))})
            if d_err or not isinstance(d, dict):
                details.append({'id': row.get('id'), 'error': d_err})
                continue
            details.append({
                'id': d.get('id'), 'project_matches': d.get('project') == project['id'],
                'assignee_count': len(d['assignees']) if isinstance(d.get('assignees'), list) else None,
                'assignee_item_types': _type_names(d.get('assignees')),
                'label_count': len(d['labels']) if isinstance(d.get('labels'), list) else None,
                'has': {k: d.get(k) not in (None, '', []) for k in
                        ('state', 'state_group', 'cycle_id', 'target_date', 'completed_at', 'created_at', 'updated_at')},
            })
        out['G04'] = {'status': 'OBSERVED' if not i_err else 'ERROR', 'project_id': project['id'],
                      'list': {'error': i_err, **_shape(issues),
                               'row_keys': sorted({k for r in rows for k in r})},
                      'details_checked': len(details),
                      'details_with_assignees': sum(1 for d in details if d.get('assignee_count')),
                      'details': details}

    # G07 — dispatcher-level, không gửi ghi
    out['G07'] = await g07_dispatcher_check(names)

    # G08 — lỗi thật an toàn (read-only)
    g08: dict[str, Any] = {'status': 'OBSERVED'}
    if project is not None:
        _, nf = await _json_call(session, 'get_issue_using_readable_identifier',
                                 {'project_identifier': project['identifier'], 'issue_identifier': '999999999'})
        g08['not_found'] = nf
    if invalid_token_session is not None:
        try:
            async with invalid_token_session() as bad:
                _, unauth = await _json_call(AllowlistedSession(bad), 'get_projects')
            g08['invalid_token'] = unauth
        except Exception as exc:  # noqa: BLE001
            g08['invalid_token'] = f'STARTUP:{type(exc).__name__}'
    else:
        g08['invalid_token'] = 'NOT_TESTED'
    g08['forbidden_403'] = 'NOT_TESTED: cần project mà token không có quyền'
    g08['rate_limited_429'] = 'NOT_TESTED: không cố ý gây quá tải'
    g08['pagination_continuation'] = ('NOT_SUPPORTED_BY_TOOL_SCHEMA' if not any(
        'cursor' in json.dumps(s or {}) or 'page' in json.dumps(s or {}) for s in schemas.values()) else 'SCHEMA_HAS_PAGING')
    out['G08'] = g08

    # G09 — chủ token
    me, me_err = await _json_call(session, 'get_user')
    owner_id = me.get('id') if isinstance(me, dict) else None
    owner = next((m for m in _rows(members) if m.get('id') == owner_id), None)
    out['G09'] = {'status': 'OBSERVED' if owner_id else 'ERROR', 'error': me_err, 'token_owner_id': owner_id,
                  'owner_workspace_role': (owner or {}).get('role_slug') or (owner or {}).get('role'),
                  'write_capability': 'NOT_TESTED: không thực hiện WRITE (cấm ở Gate đọc)'}

    # G10 — seed feasibility (không lộ tên)
    names_count = Counter(m.get('display_name') for m in _rows(members))
    out['G10'] = {'status': 'OBSERVED' if members is not None else 'ERROR',
                  'current_member_count': len(_rows(members)),
                  'duplicate_display_name_groups': sum(1 for c in names_count.values() if c > 1),
                  'free_plan_seat_limit': 'NOT_TESTED: cần tài liệu gói/billing của workspace',
                  'past_timestamps_settable': 'NOT_TESTED: cần WRITE (G05/F08)',
                  'can_create_duplicate_display_name': 'NOT_TESTED: cần đổi tên tài khoản (thao tác ngoài API đọc)'}

    # G08 timeout phía client — chạy CUỐI: hủy một request đang bay, không dùng session sau đó nữa
    _, to = await _json_call(session, 'get_projects', timeout_s=0.001)
    out['G08']['client_timeout'] = to
    return out


async def _main_async(args: argparse.Namespace) -> dict[str, Any]:
    server_info: dict[str, Any] = {}
    factory = stdio_session_factory(server_info=server_info)
    bad_factory = None if args.skip_invalid_token else stdio_session_factory(api_key=INVALID_TOKEN)
    async with factory() as raw:
        guard = AllowlistedSession(raw, allowlist=GATE_READ_TOOLS)
        return await collect(guard, list_tools=raw.list_tools, project_identifier=args.project_identifier,
                             server_info=server_info, invalid_token_session=bad_factory,
                             max_details=args.max_details, expect_projects=args.expect_projects,
                             expect_members=args.expect_members)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description='WI-07 read-only API/MCP Gate check')
    p.add_argument('--project-identifier', required=True)
    p.add_argument('--out', help='file JSON đầu ra (mặc định stdout)')
    p.add_argument('--max-details', type=int, default=10)
    p.add_argument('--expect-projects', type=int, help='số project đếm thủ công trên Plane UI (G03)')
    p.add_argument('--expect-members', type=int, help='số workspace member đếm thủ công trên Plane UI (G03)')
    p.add_argument('--skip-invalid-token', action='store_true', help='bỏ thử 401 bằng token sai')
    args = p.parse_args(argv)
    try:
        result = asyncio.run(_main_async(args))
    except (PlaneReadError, ValueError) as err:  # message đã an toàn, không chứa secret
        print(f'gate_check: {err}', file=sys.stderr)
        return 2
    text = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, 'w', encoding='utf-8') as f:
            f.write(text + '\n')
    else:
        print(text)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
