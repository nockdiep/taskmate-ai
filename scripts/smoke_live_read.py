"""Read-only Live smoke for Plane READ (no LLM, no write token, no Agent run).

Checks REST project discovery, the MCP completeness guard, REST work-item paging, snapshot reuse within one
run|actor scope (Agent -> F03), get_work_item served from that snapshot, and the F03 store read status.
Prints counts/timings/completeness only - never titles, descriptions or member names.

    python scripts/smoke_live_read.py --project-id <uuid>            # prints the plan, makes no call
    python scripts/smoke_live_read.py --project-id <uuid> --confirm-live

Needs the same env as the UI live mode: PLANE_API_KEY, PLANE_WORKSPACE_SLUG, PLANE_MCP_SERVER_VERSION
(optional PLANE_API_HOST_URL). PLANE_WRITE_TOKEN is never read.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REST_DISCOVERY_STEP = 'REST v2 project discovery (Plane Cloud)'
STEPS = ('MCP list_projects (scope and completeness guard)', 'list_members (all pages)',
         'search_work_items (all pages, scoped)',
         'search_work_items again in same scope (expect snapshot reuse)', 'get_work_item in scope (expect reuse)',
         'F03 load_store_from_plane with same scope + deadline')


def _pages(call):
    cursor, n, pages, status = None, 0, 0, None
    while True:
        res = call(cursor)
        pages += 1
        status = (res.status, res.read_complete, res.error_code.value if res.error_code else None)
        if res.data is None:
            return n, pages, status, []
        n += len(res.data.items)
        cursor = res.data.next_cursor
        if not cursor or pages >= 50:
            return n, pages, status, res.data.items


def run(project_id: str, timeout_s: float) -> dict:
    from f03.plane_source import load_store_from_plane
    from plane.mcp_read_adapter import PlaneMCPReadAdapter, resolve_live_config
    from plane.workspace_discovery import CloudWorkspaceProjects
    from shared.models import ErrorCode

    report: dict = {'project_id': project_id, 'steps': []}

    def step(name, fn):
        t0 = time.monotonic()
        try:
            out = fn()
            if 'last' in out:
                ok = out['last'][:2] == ('SUCCESS', True)
            elif 'read_status' in out:
                ok = all(out['read_status'].get(k) is True for k in ('members_complete', 'work_items_complete'))
            else:
                ok = out.get('status') == 'SUCCESS' and out.get('complete') is True
            if 'scope_matches' in out:
                ok = out['scope_matches'] and (ok or out.get('expected_incomplete') is True)
            report['steps'].append({'step': name, 'ok': ok, 'ms': round((time.monotonic() - t0) * 1000), **out})
        except Exception as exc:  # noqa: BLE001 - smoke reports, never hides
            report['steps'].append({'step': name, 'ok': False, 'ms': round((time.monotonic() - t0) * 1000),
                                    'error': type(exc).__name__})

    cfg = resolve_live_config()
    rest_verified = False
    if cfg.get('host', 'https://api.plane.so').rstrip('/').lower() == 'https://api.plane.so':
        def rest_projects():
            projects = CloudWorkspaceProjects(workspace_slug=cfg['slug'], api_key=cfg['key'], timeout_s=timeout_s)()
            return {'status': 'SUCCESS' if projects is not None else 'ERROR', 'complete': projects is not None,
                    'count': len(projects) if projects is not None else None,
                    'scope_matches': any(project.project_id == project_id for project in (projects or []))}

        step(REST_DISCOVERY_STEP, rest_projects)
        rest_verified = report['steps'][-1]['ok']
        if not rest_verified:
            return report

    t_connect = time.monotonic()
    with PlaneMCPReadAdapter.connect(allowed_project_ids=[project_id], actor_projects=lambda _: [project_id]) as plane:
        report['connect_ms'] = round((time.monotonic() - t_connect) * 1000)
        scope = f'smoke-{int(time.time())}|smoke-actor'

        def projects():
            res = plane.list_projects(actor_scope='smoke-actor', timeout_s=timeout_s)
            page = res.data
            matches = page is not None and [project.project_id for project in page.items] == [project_id]
            expected_incomplete = (rest_verified and matches and res.status == 'INCOMPLETE'
                                   and res.error_code == ErrorCode.PAGINATION_INCOMPLETE
                                   and not res.read_complete and not page.complete and page.next_cursor is None)
            return {'status': res.status, 'complete': res.read_complete,
                    'count': len(page.items) if page is not None else None, 'scope_matches': matches,
                    'error_code': res.error_code.value if res.error_code else None,
                    'expected_incomplete': expected_incomplete}

        def members():
            n, pages, status, _ = _pages(lambda c: plane.list_members(project_id=project_id, page_cursor=c,
                                                                      timeout_s=timeout_s))
            return {'count': n, 'pages': pages, 'last': status}

        first: dict = {}

        def items():
            with plane.read_snapshot_scope(scope):
                n, pages, status, last = _pages(lambda c: plane.search_work_items(
                    project_id=project_id, query=None, page_cursor=c, timeout_s=timeout_s))
            first['id'] = last[0].work_item_id if last else None
            return {'count': n, 'pages': pages, 'last': status}

        def get_one():
            if not first.get('id'):
                return {'skipped': 'no work item'}
            with plane.read_snapshot_scope(scope):
                res = plane.get_work_item(project_id=project_id, work_item_id=first['id'], timeout_s=timeout_s)
            return {'status': res.status, 'complete': res.read_complete}

        def f03_store():
            store = load_store_from_plane(plane, project_id, now=datetime.now(timezone.utc), timeout_s=timeout_s,
                                          deadline=time.monotonic() + timeout_s, cache_scope=scope)
            return {'read_status': dict(store.read_status or {}), 'limitations': len(store.limitations)}

        step(STEPS[0], projects)
        step(STEPS[1], members)
        step(STEPS[2], items)
        step(STEPS[3], items)
        a, b = report['steps'][-2:]
        step(STEPS[4], get_one)
        step(STEPS[5], f03_store)
    report['snapshot_reuse_faster'] = bool(a.get('ok') and b.get('ok') and b['ms'] < a['ms'])
    return report


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--project-id', required=True)
    p.add_argument('--timeout-s', type=float, default=20.0, help='per-call budget in seconds')
    p.add_argument('--confirm-live', action='store_true', help='actually call Plane (read only)')
    args = p.parse_args(argv)
    if not args.confirm_live:
        steps = (REST_DISCOVERY_STEP, *STEPS)
        print('DRY RUN - no Plane call. Steps:\n' + '\n'.join(f'  {i + 1}. {s}' for i, s in enumerate(steps)))
        return 0
    report = run(args.project_id, args.timeout_s)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if all(s['ok'] for s in report['steps']) else 1


if __name__ == '__main__':
    raise SystemExit(main())
