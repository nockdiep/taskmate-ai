"""Liệt kê các project Plane Cloud trong workspace và (tùy chọn) sinh danh bạ actor nhiều project cho TaskMate UI.

CHỈ ĐỌC: dùng credential READ (PLANE_API_KEY / PLANE_API_TOKEN), không gọi endpoint ghi nào.

Ví dụ (PowerShell, từ thư mục gốc repo):
    .venv\\Scripts\\python.exe -m scripts.discover_plane_projects
    .venv\\Scripts\\python.exe -m scripts.discover_plane_projects --actors C:\\path\\actors.json --write C:\\path\\actors.multi.json
    .venv\\Scripts\\python.exe -m scripts.discover_plane_projects --only <project-id> <project-id> --write ...

Kết quả:
- Bảng project (ID, identifier, tên) và với mỗi actor trong danh bạ: actor có phải thành viên project hay không.
- Dòng gợi ý `TASKMATE_PLANE_PROJECT_IDS=...` để dán vào .env.
- `--write`: file actors định dạng v2 (mỗi actor có danh sách `projects` = những project mà Plane member của họ thuộc về,
  `project_names` lấy từ Plane). File gốc không bị sửa; nếu ghi đè đúng file gốc, bản cũ được lưu `.bak`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
from pathlib import Path
from typing import Any
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from shared.config import WRITE_TOKEN_ENV, load_dotenv  # noqa: E402

MAX_PAGES = 20


def _host() -> str:
    host = (os.environ.get('PLANE_API_HOST_URL') or os.environ.get('PLANE_API_BASE_URL') or 'https://api.plane.so')
    return host.rstrip('/')


def _rows(page: Any) -> tuple[list[dict], str | None]:
    """Hỗ trợ cả list trần và trang {results, next_cursor, next_page_results}."""
    if isinstance(page, list):
        return [r for r in page if isinstance(r, dict)], None
    if isinstance(page, dict) and isinstance(page.get('results'), list):
        more, cursor = page.get('next_page_results'), page.get('next_cursor')
        return [r for r in page['results'] if isinstance(r, dict)], (cursor if more is True else None)
    raise ValueError('Phản hồi danh sách project không đúng định dạng')


async def list_projects(*, workspace: str, api_key: str, host: str) -> list[dict]:
    import httpx

    url = f'{host}/api/v1/workspaces/{workspace}/projects/'
    params: dict[str, str] = {'per_page': '100'}
    out: list[dict] = []
    seen: set[str] = set()
    async with httpx.AsyncClient(headers={'X-Api-Key': api_key}, follow_redirects=False, timeout=10.0) as client:
        for _ in range(MAX_PAGES):
            response = await client.get(url, params=params)
            if response.status_code != 200:
                raise RuntimeError(f'Plane trả HTTP {response.status_code} khi liệt kê project')
            rows, cursor = _rows(response.json())
            for row in rows:
                pid = str(row.get('id') or '')
                if pid and pid not in seen:
                    seen.add(pid)
                    out.append({'project_id': str(UUID(pid)), 'identifier': row.get('identifier') or '',
                                'name': (row.get('name') or pid).strip(), 'archived': bool(row.get('archived_at'))})
            if not cursor:
                return out
            params['cursor'] = cursor
    raise RuntimeError('Quá nhiều trang project; không chứng minh được danh sách đủ')


async def project_rosters(project_ids: list[str], *, workspace: str, api_key: str) -> dict[str, set[str] | None]:
    from plane.project_membership import CloudProjectMembership

    roster = CloudProjectMembership(workspace_slug=workspace, api_key=api_key)
    results = await asyncio.gather(*(roster(pid) for pid in project_ids))
    return {pid: (res[0] if res and res[1] else None) for pid, res in zip(project_ids, results)}


def build_actor_file(directory: dict, projects: list[dict], rosters: dict[str, set[str] | None]) -> dict:
    """Danh bạ v2: mỗi actor (gộp theo actor_id) có `projects` = project mà Plane member của họ là thành viên."""
    by_actor: dict[str, dict] = {}
    role_override: dict[tuple[str, str], str] = {}
    for raw in directory.get('actors', []):
        actor = by_actor.setdefault(raw['actor_id'], {
            'actor_id': raw['actor_id'], 'display_name': raw['display_name'],
            'plane_member_id': raw['plane_member_id'], 'taskmate_role': raw.get('taskmate_role') or 'MEMBER',
        })
        if raw['plane_member_id'] != actor['plane_member_id']:
            raise ValueError(f'actor {raw["actor_id"]} có nhiều plane_member_id khác nhau')
        entries = [raw] if 'project_id' in raw else [
            e if isinstance(e, dict) else {'project_id': e} for e in (raw.get('projects') or []) if e != '*']
        for e in entries:
            if e.get('taskmate_role'):
                role_override[(raw['actor_id'], e['project_id'])] = e['taskmate_role']
    names = dict(directory.get('project_names') or {})
    for p in projects:
        names[p['project_id']] = p['name']
    actors = []
    for actor in by_actor.values():
        member = actor['plane_member_id']
        entries = []
        for p in projects:
            roster = rosters.get(p['project_id'])
            if roster is None or member not in roster:
                continue
            override = role_override.get((actor['actor_id'], p['project_id']))
            entries.append({'project_id': p['project_id'], 'taskmate_role': override} if override and
                           override != actor['taskmate_role'] else p['project_id'])
        if entries:
            actors.append({**actor, 'projects': entries})
    return {'format': 'taskmate-actors-v2', 'project_names': {p['project_id']: names[p['project_id']]
                                                              for p in projects}, 'actors': actors}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--actors', default=None,
                        help='Danh bạ actor hiện có (mặc định TASKMATE_UI_ACTORS_FILE)')
    parser.add_argument('--only', nargs='+', default=None, help='Chỉ lấy các project ID này')
    parser.add_argument('--include-archived', action='store_true', help='Giữ cả project đã lưu trữ')
    parser.add_argument('--write', default=None, help='Ghi danh bạ actor v2 ra file này')
    args = parser.parse_args(argv)

    load_dotenv()
    if WRITE_TOKEN_ENV in os.environ or os.environ.get('TASKMATE_PROCESS_ROLE') == 'executor':
        parser.error('Chạy script trong process KHÔNG có credential ghi của F08')
    workspace = os.environ.get('PLANE_WORKSPACE_SLUG') or ''
    api_key = os.environ.get('PLANE_API_KEY') or os.environ.get('PLANE_API_TOKEN') or ''
    if not re.fullmatch(r'[a-zA-Z0-9_-]+', workspace):
        parser.error('Thiếu hoặc sai PLANE_WORKSPACE_SLUG')
    if not api_key:
        parser.error('Thiếu credential READ (PLANE_API_KEY hoặc PLANE_API_TOKEN)')

    projects = asyncio.run(list_projects(workspace=workspace, api_key=api_key, host=_host()))
    if not args.include_archived:
        projects = [p for p in projects if not p['archived']]
    if args.only:
        wanted = {str(UUID(x)) for x in args.only}
        projects = [p for p in projects if p['project_id'] in wanted]
    if not projects:
        print('Không tìm thấy project nào.')
        return 1
    rosters = asyncio.run(project_rosters([p['project_id'] for p in projects], workspace=workspace, api_key=api_key))

    actor_path = args.actors or os.environ.get('TASKMATE_UI_ACTORS_FILE')
    directory: dict = {}
    if actor_path:
        directory = json.loads(Path(actor_path.strip('"')).read_text(encoding='utf-8'))
    actors = {a['actor_id']: a for a in directory.get('actors', [])}

    print(f'{len(projects)} project trong workspace:')
    for p in projects:
        roster = rosters[p['project_id']]
        members = 'không đọc được roster' if roster is None else f'{len(roster)} thành viên'
        in_project = [aid for aid, a in actors.items() if roster and a['plane_member_id'] in roster]
        print(f'  - {p["project_id"]}  [{p["identifier"]}] {p["name"]} · {members}'
              + (f' · actor: {", ".join(in_project)}' if actors else ''))
    print('\nDán vào .env:')
    print('TASKMATE_PLANE_PROJECT_IDS=' + ','.join(p['project_id'] for p in projects))

    if args.write:
        if not directory:
            parser.error('--write cần danh bạ actor hiện có (--actors hoặc TASKMATE_UI_ACTORS_FILE)')
        out = build_actor_file(directory, projects, rosters)
        target = Path(args.write.strip('"'))
        if actor_path and target.resolve() == Path(actor_path.strip('"')).resolve():
            shutil.copyfile(target, target.with_suffix(target.suffix + '.bak'))
        target.write_text(json.dumps(out, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print(f'\nĐã ghi danh bạ v2 ({len(out["actors"])} actor) vào {target}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
