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
- RAG: index Chroma/FTS hien chi dong bo tu snapshot -> store.snapshot_path=None; recommend._retrieve bao
  "chua dong bo tu Plane (§5.8)" va dung fallback cau truc tren Work Item doc tu Plane.
Khong ghi Plane. Khong import agent/ (PlaneReadPort khop theo cau truc).
"""
from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from shared.models import MemberSummary, PaginatedResult, WorkItemSummary, is_due_date_in_past
from validator.context import InMemoryPlaneSnapshot

from .recommend import F03Store
from .seed_f03 import DUE_SOON_WINDOW_DAYS, is_due_soon

OPEN_GROUPS = frozenset({'backlog', 'unstarted', 'started'})
DONE_GROUPS = frozenset({'completed', 'cancelled'})
MAX_PAGES = 20
PLANE_SOURCE_VERSION = 'plane-read-v1'


def _iso_z(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def read_all_pages(call, *, max_pages: int = MAX_PAGES) -> tuple[list[Any], bool, str | None, list[datetime]]:
    """Doc theo next_cursor. Tra (items, complete, error_code, observed_at[]). complete CHI khi trang cuoi
    SUCCESS + read_complete va khong con cursor (§9.1: completeness/provenance; INCOMPLETE khong phai 'rong')."""
    items: list[Any] = []
    observed: list[datetime] = []
    cursor: str | None = None
    for _ in range(max_pages):
        res = call(cursor)
        observed.append(res.observed_at)
        if res.status == 'ERROR' or res.data is None:
            code = res.error_code.value if res.error_code else 'UPSTREAM_ERROR'
            return items, False, code, observed
        items.extend(res.data.items)
        cursor = res.data.next_cursor
        if cursor is None:
            complete = res.status == 'SUCCESS' and res.read_complete
            code = None if complete else (res.error_code.value if res.error_code else 'PAGINATION_INCOMPLETE')
            return items, complete, code, observed
    return items, False, 'PAGINATION_INCOMPLETE', observed


def _load_skill_profiles(db_path: Path | None, project_id: str, member_ids: set[str]
                         ) -> tuple[dict[str, list[dict]], str | None]:
    """Bang skill_profiles (SQLite, co provenance) — read-only; chi member cua project. Tra (profiles, limitation)."""
    if db_path is None or not Path(db_path).is_file():
        return {}, 'Chua co kho ho so ky nang (SQLite skill_profiles) — F03 chi dua tren lich su Work Item (§5.2).'
    try:
        conn = sqlite3.connect(f'file:{Path(db_path).as_posix()}?mode=ro', uri=True)
        try:
            rows = conn.execute(
                'SELECT skill_id, member_id, project_id, skill, level, evidence_json, provenance, updated_at '
                'FROM skill_profiles WHERE project_id = ?', (project_id,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return {}, 'Khong doc duoc kho ho so ky nang (SQLite skill_profiles) — F03 chi dua tren lich su Work Item.'
    profiles: dict[str, list[dict]] = {}
    for sid, mid, pid, skill, level, ev_json, prov, updated in rows:
        if mid not in member_ids:
            continue
        try:
            evidence = json.loads(ev_json or '[]')
        except json.JSONDecodeError:
            evidence = []
        profiles.setdefault(mid, []).append({'skill_id': sid, 'member_id': mid, 'project_id': pid, 'skill': skill,
                                             'level': level, 'evidence': evidence if isinstance(evidence, list) else [],
                                             'provenance': prov, 'updated_at': updated})
    if not profiles:
        return {}, 'Kho ho so ky nang khong co ban ghi cho member cua project nay — F03 chi dua tren lich su Work Item.'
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
            rows = conn.execute(
                'SELECT skill_id, member_id, project_id, skill, level, evidence_json, provenance, updated_at '
                'FROM skill_profiles WHERE project_id = ?', (project_id,)).fetchall()
        finally:
            conn.close()
    except sqlite3.Error:
        return []
    out = []
    for sid, mid, pid, skill, level, ev_json, prov, updated in rows:
        try:
            evidence = json.loads(ev_json or '[]')
            out.append(SkillProfile.model_validate({
                'skill_id': sid, 'member_id': mid, 'project_id': pid, 'skill': skill, 'level': level,
                'evidence': evidence if isinstance(evidence, list) else [], 'updated_at': updated,
                'provenance': prov}))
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
        extra[mid] = {'completed_count': sum(1 for it in known if it['state_group'] == 'completed')}
    return workload, extra, len(unknown_ids)


def load_store_from_plane(plane, project_id: str, *, now: datetime, timeout_s: float,
                          skill_db_path: Path | None = None, persist_dir: Path | None = None) -> F03Store:
    """Dung F03Store cho MOT project tu PlaneReadPort. Khong nem loi khi doc thieu: ghi limitation/data_complete."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now phai co mui gio')
    limitations: list[str] = []
    data_complete = True

    # Hai lan doc Plane DOC LAP (members / Work Items) chay song song; ket qua van xu ly theo dung thu tu cu ben duoi
    # (limitation, data_complete khong doi). Loi cua mot ben van noi len nhu khi doc tuan tu.
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix='f03-plane-read') as pool:
        members_job = pool.submit(read_all_pages, lambda c: plane.list_members(
            project_id=project_id, page_cursor=c, timeout_s=timeout_s))
        items_job = pool.submit(read_all_pages, lambda c: plane.search_work_items(
            project_id=project_id, query=None, page_cursor=c, timeout_s=timeout_s))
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
    if sk_lim and members:
        limitations.append(sk_lim)
        data_complete = False

    observed = [o for o in (*obs_m, *obs_w) if o is not None]
    snapshot_at = _iso_z(max(observed) if observed else now)
    return F03Store(
        project_id=project_id, members=members, member_meta={}, skill_profiles=profiles,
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
        limitations=list(dict.fromkeys(limitations)))


__all__ = ['load_store_from_plane', 'load_skill_profile_models', 'read_all_pages', 'build_workload', 'OPEN_GROUPS',
           'DUE_SOON_WINDOW_DAYS']
