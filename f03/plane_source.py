# -*- coding: utf-8 -*-
"""F03 — dung F03Store tu PlaneReadPort (SPEC v7.2 §5.2, §5.3, §9.1) thay cho snapshot seed.

Nguon (§5.2):
- Plane project members  -> list_members(project_id): CHI dung khi doc DU moi trang va dung project; thieu/sai
  -> KHONG co eligible member (khong thay bang workspace members, khong bia), data_complete=false + limitation.
- Historical/Current Work Items (Plane) -> search_work_items(project_id, query=None) doc du moi trang;
  thieu trang -> van dung item THAT da doc (bang chung) nhung data_complete=false + limitation.
- Workload (§5.3, cung dinh nghia seed WI-08): open = state_group backlog/unstarted/started; overdue/due_soon
  theo D27 (is_due_date_in_past / is_due_soon, cua so 7 ngay). Item thieu state_group -> KHONG tinh vao
  workload (khong suy doan tu ten/ID state) + limitation + data_complete=false.
- Skill profiles (SQLite, co provenance) -> bang `skill_profiles` hien co (seed_f03.SCHEMA_SQL), doc read-only;
  khong co -> limitation (F03 chi dua tren lich su Work Item).
- Professional role (SQLite `member_professional_profiles`) -> ngữ cảnh tùy chọn do Taskmate quản lý; không thay thế
  kỹ năng/bằng chứng và không được xếp hạng như bằng chứng năng lực độc lập.
- RAG: index Chroma/FTS hien chi dong bo tu snapshot -> store.snapshot_path=None; recommend._retrieve bao
  "chua dong bo tu Plane (§5.8)" va dung fallback cau truc tren Work Item doc tu Plane.
Khong ghi Plane. Khong import agent/ (PlaneReadPort khop theo cau truc).
"""
from __future__ import annotations

import json
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from shared.models import MemberSummary, PaginatedResult, WorkItemSummary, is_due_date_in_past
from validator.context import InMemoryPlaneSnapshot

from .recommend import F03Store
from .skill_db import workspace_scope_from_env
from .seed_f03 import DUE_SOON_WINDOW_DAYS, is_due_soon

OPEN_GROUPS = frozenset({'backlog', 'unstarted', 'started'})
DONE_GROUPS = frozenset({'completed', 'cancelled'})
MAX_PAGES = 20
PLANE_SOURCE_VERSION = 'plane-read-v1'


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def read_all_pages(call, *, max_pages: int = MAX_PAGES,
                   deadline: float | None = None) -> tuple[list[Any], bool, str | None, list[datetime]]:
    """Doc theo next_cursor. Tra (items, complete, error_code, observed_at[]). complete CHI khi trang cuoi
    SUCCESS + read_complete va khong con cursor (§9.1: completeness/provenance; INCOMPLETE khong phai 'rong').

    deadline (time.monotonic, B1): MOI trang chi duoc dung phan thoi gian CON LAI chung (call nhan timeout_s);
    het han truoc trang tiep -> dung, INCOMPLETE/TIMEOUT (khong de tung trang tu dung het timeout rieng)."""
    items: list[Any] = []
    observed: list[datetime] = []
    cursor: str | None = None
    cursors: set[str] = set()
    seen: set[str] = set()
    for _ in range(max_pages):
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return items, False, 'TIMEOUT', observed
            res = call(cursor, remaining)
        else:
            res = call(cursor)
        observed.append(res.observed_at)
        if res.status == 'ERROR' or res.data is None:
            code = res.error_code.value if res.error_code else 'UPSTREAM_ERROR'
            return items, False, code, observed
        page_ids = [getattr(row, 'work_item_id', None) or getattr(row, 'member_id', None) for row in res.data.items]
        if None in page_ids or seen.intersection(page_ids) or len(set(page_ids)) != len(page_ids):
            return items, False, 'PAGINATION_INCOMPLETE', observed
        seen.update(page_ids)
        items.extend(res.data.items)
        cursor = res.data.next_cursor
        if cursor is None:
            complete = res.status == 'SUCCESS' and res.read_complete
            code = None if complete else (res.error_code.value if res.error_code else 'PAGINATION_INCOMPLETE')
            return items, complete, code, observed
        if cursor in cursors or not cursor:
            return items, False, 'PAGINATION_INCOMPLETE', observed
        cursors.add(cursor)
    return items, False, 'PAGINATION_INCOMPLETE', observed


def _effective_skill_rows(conn: sqlite3.Connection, project_id: str, workspace_id: str) -> list[dict[str, Any]]:
    from .skill_import import normalize_skill_name, project_skill_id

    conn.row_factory = sqlite3.Row
    local_rows = [dict(row) for row in conn.execute(
        'SELECT skill_id, member_id, project_id, skill, level, evidence_json, provenance, updated_at '
        'FROM skill_profiles WHERE project_id = ?', (project_id,)).fetchall()]
    tables = {row[0] for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
        "('workspace_skill_profiles', 'project_skill_overrides')").fetchall()}
    shared_rows = []
    if 'workspace_skill_profiles' in tables:
        shared_rows = [dict(row) for row in conn.execute(
            """SELECT member_id, skill_key, skill, level, evidence_json, provenance, updated_at
               FROM workspace_skill_profiles WHERE workspace_id=?""",
            (workspace_id,),
        ).fetchall()]
    overrides = {}
    if 'project_skill_overrides' in tables:
        overrides = {
            (row['member_id'], row['skill_key']): (row['action'], row['skill_id'])
            for row in conn.execute(
                """SELECT member_id, skill_key, action, skill_id FROM project_skill_overrides
                   WHERE workspace_id=? AND project_id=?""",
                (workspace_id, project_id),
            ).fetchall()
        }

    local_by_id = {row['skill_id']: row for row in local_rows if row['provenance'] != 'seed_demo'}
    local_by_key = {}
    for row in local_rows:
        if row['provenance'] != 'seed_demo':
            local_by_key.setdefault((row['member_id'], normalize_skill_name(row['skill'])), row)
    shared_keys = {(row['member_id'], row['skill_key']) for row in shared_rows}
    effective = []
    for base in shared_rows:
        key = (base['member_id'], base['skill_key'])
        override = overrides.get(key)
        if override and override[0] == 'hidden':
            continue
        if override and override[0] == 'override':
            local = local_by_id.get(override[1])
            if local and local['member_id'] == base['member_id'] and local['project_id'] == project_id:
                effective.append(local)
            continue
        local = local_by_key.get(key)
        if local:
            effective.append(local)
            continue
        effective.append({
            'skill_id': project_skill_id(project_id, base['member_id'], base['skill']),
            'member_id': base['member_id'], 'project_id': project_id, 'skill': base['skill'],
            'level': base['level'], 'evidence_json': base['evidence_json'],
            'provenance': base['provenance'], 'updated_at': base['updated_at'],
        })
    for row in local_rows:
        key = (row['member_id'], normalize_skill_name(row['skill']))
        if key not in shared_keys:
            effective.append(row)
    return effective


def _load_skill_profiles(db_path: Path | None, project_id: str, member_ids: set[str]
                         ) -> tuple[dict[str, list[dict]], str | None]:
    """Bang skill_profiles (SQLite, co provenance) — read-only; chi member cua project. Tra (profiles, limitation)."""
    if db_path is None or not Path(db_path).is_file():
        return {}, 'Chua co kho ho so ky nang (SQLite skill_profiles) — F03 chi dua tren lich su Work Item (§5.2).'
    try:
        conn = sqlite3.connect(f'file:{Path(db_path).as_posix()}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = _effective_skill_rows(conn, project_id, workspace_scope_from_env())
        finally:
            conn.close()
    except sqlite3.Error:
        return {}, 'Khong doc duoc kho ho so ky nang (SQLite skill_profiles) — F03 chi dua tren lich su Work Item.'
    profiles: dict[str, list[dict]] = {}
    seed_rows = 0
    for row in rows:
        sid, mid, pid = row['skill_id'], row['member_id'], row['project_id']
        skill, level, ev_json, prov, updated = (row['skill'], row['level'], row['evidence_json'],
                                                 row['provenance'], row['updated_at'])
        if mid not in member_ids:
            continue
        if str(prov or '').strip().lower() == 'seed_demo':
            seed_rows += 1        # Live (nguon Plane) khong bao gio dung ho so seed/demo (B3)
            continue
        try:
            evidence = json.loads(ev_json or '[]')
        except json.JSONDecodeError:
            evidence = []
        profiles.setdefault(mid, []).append({'skill_id': sid, 'member_id': mid, 'project_id': pid, 'skill': skill,
                                             'level': level, 'evidence': evidence if isinstance(evidence, list) else [],
                                             'provenance': prov, 'updated_at': updated})
    seed_note = (f' Da bo {seed_rows} ban ghi provenance seed_demo (khong dung trong Live).' if seed_rows else '')
    if not profiles:
        return {}, ('Kho ho so ky nang khong co ban ghi cho member cua project nay — F03 chi dua tren lich su '
                    'Work Item.' + seed_note)
    return profiles, (seed_note.strip() or None)


def _load_professional_profiles(db_path: Path | None, project_id: str, member_ids: set[str]
                                ) -> tuple[dict[str, dict], str | None]:
    """Optional Taskmate-managed job-role context; never substitutes for skill or work-item evidence."""
    if db_path is None or not Path(db_path).is_file():
        return {}, None
    try:
        conn = sqlite3.connect(f'file:{Path(db_path).as_posix()}?mode=ro', uri=True)
        conn.row_factory = sqlite3.Row
        try:
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                "('member_professional_profiles', 'workspace_member_professional_profiles')").fetchall()}
            project_rows = conn.execute(
                'SELECT member_id, project_id, professional_role, provenance '
                'FROM member_professional_profiles WHERE project_id = ?', (project_id,)).fetchall() \
                if 'member_professional_profiles' in tables else []
            workspace_rows = conn.execute(
                'SELECT member_id, professional_role, provenance FROM workspace_member_professional_profiles '
                'WHERE workspace_id = ?', (workspace_scope_from_env(),)).fetchall() \
                if 'workspace_member_professional_profiles' in tables else []
        finally:
            conn.close()
    except sqlite3.Error:
        return {}, 'Không đọc được hồ sơ vai trò chuyên môn trong SQLite; F03 sẽ chỉ dùng kỹ năng và lịch sử Work Item.'
    profiles = {}
    for row in workspace_rows:
        member_id, role, provenance = row['member_id'], row['professional_role'], row['provenance']
        if member_id in member_ids and role:
            if provenance not in {'self_reported', 'verified'}:
                return {}, 'Hồ sơ vai trò chuyên môn có nguồn không hợp lệ; F03 bỏ qua phần vai trò.'
            profiles[member_id] = {'professional_role': role, 'professional_role_provenance': provenance}
    for member_id, row_project_id, role, provenance in project_rows:
        if member_id in member_ids and row_project_id == project_id and role:
            if provenance not in {'self_reported', 'verified'}:
                return {}, 'Hồ sơ vai trò chuyên môn có nguồn không hợp lệ; F03 bỏ qua phần vai trò.'
            profiles[member_id] = {'professional_role': role, 'professional_role_provenance': provenance}
    return profiles, None


def load_skill_profile_models(db_path: Path | None, project_id: str) -> list:
    """Kho skill profile phía server (cùng bảng SQLite F03 đọc) dưới dạng shared.models.SkillProfile — nguồn sự thật
    cho F07 verify_recommendation (§5.7: skill ref tồn tại, đúng member/project, provenance). Read-only.
    Không có kho → []. Bản ghi không hợp lệ schema bị bỏ qua (skill ref trỏ tới nó → F07 reject, fail closed)."""
    from pydantic import ValidationError

    from shared.models import SkillProfile
    if db_path is None or not Path(db_path).is_file():
        return []
    try:
        conn = sqlite3.connect(f'file:{Path(db_path).as_posix()}?mode=ro', uri=True)
        try:
            rows = _effective_skill_rows(conn, project_id, workspace_scope_from_env())
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out = []
    for row in rows:
        try:
            evidence = json.loads(row['evidence_json'] or '[]')
            out.append(SkillProfile.model_validate({
                'skill_id': row['skill_id'], 'member_id': row['member_id'], 'project_id': row['project_id'],
                'skill': row['skill'], 'level': row['level'],
                'evidence': evidence if isinstance(evidence, list) else [], 'updated_at': row['updated_at'],
                'provenance': row['provenance']}))
        except (ValidationError, json.JSONDecodeError, TypeError):
            continue
    return out


def _as_date(value: Any) -> date | None:
    if value in (None, ''):
        return None
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def build_workload(members: dict[str, dict], work_items: dict[str, dict], *, now: datetime
                   ) -> tuple[dict[str, dict], dict[str, dict], int]:
    """§5.3 — dem bang code tu state_group (khong suy doan khi thieu).
    Tra (workload, workload_extra, so Work Item duoc giao nhung thieu state_group)."""
    workload: dict[str, dict] = {}
    extra: dict[str, dict] = {}
    unknown_ids: set[str] = set()
    as_of = _iso_z(now)
    for mid in members:
        mine = [it for it in work_items.values() if mid in (it.get('assignee_ids') or [])]
        known = [it for it in mine if it.get('state_group') is not None]
        unknown_ids.update(it['work_item_id'] for it in mine if it.get('state_group') is None)
        open_items = [it for it in known if it['state_group'] in OPEN_GROUPS]
        dues = [(it, _as_date(it.get('due_date'))) for it in open_items]
        workload[mid] = {
            'open_count': len(open_items),
            'overdue_count': sum(1 for _, d in dues if d is not None and is_due_date_in_past(d, now=now)),
            'due_soon_count': sum(1 for _, d in dues if d is not None and is_due_soon(d, now=now)),
            'as_of': as_of,
        }
        # B4: phan ra CHI tu du lieu Plane co that (state_group, priority, due_date). Khong co capacity/effort/gio
        # con lai -> khong co truong do (khong bia). So luong viec khong phai muc qua tai.
        priorities: dict[str, int] = {}
        for it in open_items:
            key = str(it.get('priority') or 'none')
            priorities[key] = priorities.get(key, 0) + 1
        open_dues = [d for _, d in dues if d is not None]
        extra[mid] = {
            'completed_count': sum(1 for it in known if it['state_group'] == 'completed'),
            'in_progress_count': sum(1 for it in known if it['state_group'] == 'started'),
            'not_started_count': sum(1 for it in known if it['state_group'] in ('backlog', 'unstarted')),
            'unknown_state_count': sum(1 for it in mine if it.get('state_group') is None),
            'open_priority_counts': dict(sorted(priorities.items())),
            'nearest_open_due_date': min(open_dues).isoformat() if open_dues else None,
        }
    return workload, extra, len(unknown_ids)


def load_store_from_plane(plane, project_id: str, *, now: datetime, timeout_s: float,
                          skill_db_path: Path | None = None, persist_dir: Path | None = None,
                          deadline: float | None = None, cache_scope: str | None = None) -> F03Store:
    """Dung F03Store cho MOT project tu PlaneReadPort. Khong nem loi khi doc thieu: ghi limitation/data_complete.

    deadline (time.monotonic, B1): neu co, moi trang doc chi nhan min(timeout_s, thoi gian con lai chung) — hai luong
    doc song song va cac trang tiep theo KHONG tu dung lai toan bo timeout_s."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now phai co mui gio')
    limitations: list[str] = []
    data_complete = True

    def _t(remaining: float | None) -> float:
        return timeout_s if remaining is None else max(0.001, min(timeout_s, remaining))

    def read_items(cursor, remaining=None):
        kwargs = dict(project_id=project_id, query=None, page_cursor=cursor, timeout_s=_t(remaining))
        scope = getattr(plane, 'read_snapshot_scope', None)
        if cache_scope and callable(scope):
            with scope(cache_scope):
                return plane.search_work_items(**kwargs)
        return plane.search_work_items(**kwargs)

    # Hai lan doc Plane DOC LAP (members / Work Items) chay song song; ket qua van xu ly theo dung thu tu cu ben duoi
    # (limitation, data_complete khong doi). Loi cua mot ben van noi len nhu khi doc tuan tu.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='f03-plane-read') as pool:
        members_job = pool.submit(read_all_pages, lambda c, r=None: plane.list_members(
            project_id=project_id, page_cursor=c, timeout_s=_t(r)), deadline=deadline)
        items_job = pool.submit(read_all_pages, read_items, deadline=deadline)
        raw_members, members_complete, m_err, obs_m = members_job.result()
        raw_items, items_complete, w_err, obs_w = items_job.result()

    # --- Members (§5.2, §9.1): chi khi DU + dung project ---
    members: dict[str, dict] = {}
    if not members_complete:
        data_complete = False
        limitations.append(f'list_members chua doc du ({m_err}) — khong co danh sach eligible member dang tin cay; '
                           'khong thay bang workspace members, khong danh gia ung vien.')
    elif any(m.project_id != project_id for m in raw_members):
        data_complete = False
        members_complete, m_err, raw_members = False, 'SCOPE_VIOLATION', []
        limitations.append('list_members tra member khong thuoc project — bo toan bo danh sach (fail closed).')
    else:
        members = {m.member_id: m.model_dump(mode='json') for m in raw_members}

    # --- Work Items (§5.2): doc du moi trang, khong loc ---
    work_items: dict[str, dict] = {}
    for it in raw_items:
        if it.project_id != project_id:
            continue  # khong dung du lieu project khac
        work_items[it.work_item_id] = it.model_dump(mode='json')
    if not items_complete:
        data_complete = False
        limitations.append(f'search_work_items chua doc du ({w_err}) — lich su/workload chi tinh tren '
                           f'{len(work_items)} Work Item da doc.')
    if len(work_items) != len(raw_items):
        data_complete = False
        items_complete, w_err = False, 'SCOPE_VIOLATION'
        raw_items = [it for it in raw_items if it.project_id == project_id]
        limitations.append('search_work_items tra Work Item khong thuoc project — da loai.')

    # --- Workload theo state_group (§5.3) ---
    workload, extra, unknown = build_workload(members, work_items, now=now)
    if unknown:
        data_complete = False
        limitations.append(f'{unknown} Work Item duoc giao khong co state_group — khong tinh vao workload '
                           '(khong suy doan trang thai tu ten/ID state); workload la can duoi.')
    if members:
        limitations.append('Plane khong cung cap gio con lai (remaining_hours) — khong dung chi so nay.')

    # --- Skill profiles (SQLite, co provenance) ---
    profiles, sk_lim = _load_skill_profiles(skill_db_path, project_id, set(members))
    professional_profiles, professional_limitation = _load_professional_profiles(
        skill_db_path, project_id, set(members))
    member_meta = {mid: professional_profiles[mid] for mid in professional_profiles}
    if professional_limitation:
        limitations.append(professional_limitation)
    if sk_lim and members:
        limitations.append(sk_lim)
        data_complete = False
    skill_store = ('ok' if profiles else
                   'missing' if skill_db_path is None or not Path(skill_db_path).is_file() else
                   'error' if sk_lim and sk_lim.startswith('Khong doc duoc') else 'empty')
    read_status = {
        'members_complete': bool(members_complete), 'members_error': m_err,
        'members_read': len(raw_members), 'eligible_members': sum(1 for m in members.values() if m.get('eligible')),
        'work_items_complete': bool(items_complete), 'work_items_error': w_err,
        'work_items_read': len(work_items), 'skill_store': skill_store,
    }

    observed = [o for o in (*obs_m, *obs_w) if o is not None]
    snapshot_at = _iso_z(max(observed) if observed else now)
    return F03Store(
        project_id=project_id, members=members, member_meta=member_meta, skill_profiles=profiles,
        work_items=work_items,
        work_item_meta={wid: {'state_group': it.get('state_group')} for wid, it in work_items.items()},
        workload_by_member=workload, workload_extra=extra, unassigned_pool={},
        snapshot_at=snapshot_at, snapshot_version=PLANE_SOURCE_VERSION,
        db_path=Path(skill_db_path) if skill_db_path else Path(''),
        persist_dir=Path(persist_dir) if persist_dir else Path(''),
        snapshot_path=None, source='plane', data_complete=data_complete,
        verification_snapshot=InMemoryPlaneSnapshot(project_id,
            members=PaginatedResult[MemberSummary](items=raw_members, complete=members_complete, fetched_at=snapshot_at),
            work_items=PaginatedResult[WorkItemSummary](items=raw_items, complete=items_complete, fetched_at=snapshot_at)),
        limitations=list(dict.fromkeys(limitations)), read_status=read_status)


__all__ = ['load_store_from_plane', 'load_skill_profile_models', 'read_all_pages', 'build_workload', 'OPEN_GROUPS',
           'DUE_SOON_WINDOW_DAYS']
