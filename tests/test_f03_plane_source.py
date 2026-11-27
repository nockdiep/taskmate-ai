"""F03 đọc dữ liệu qua PlaneReadPort (SPEC v7.2 §5.2, §5.3, §9.1) — offline với PlaneMockAdapter (MOCK, không phải
bằng chứng Gate). Không sửa fixture; biến thể dữ liệu (state_group, lỗi membership) dựng bằng wrapper ở mức test.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone

import pytest

from f03.agent_adapter import F03RecommenderAdapter
from f03.plane_source import build_workload, load_store_from_plane, read_all_pages
from f03.recommend import F03Store, recommend_assignees
from f03.seed_f03 import SCHEMA_SQL
from plane.mock_adapter import PlaneMockAdapter
from shared.contracts import ToolResult
from shared.models import ErrorCode, PaginatedResult, RecommendAssigneesInput, WorkItemDraft

P = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
NOW = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)          # 2026-11-23 10:00 Asia/Ho_Chi_Minh
M1, M2, M3, BOT, M5 = ('9fe4ed1e-ca35-4e32-908e-47a17e6aad96', 'fd14a82b-8b78-491b-a8f3-2b90666b4a40',
                       '94b48640-ecd9-4cbd-ba5e-fcc17faa15e7', '95e13251-2e55-475f-be8e-b534abfda3af',
                       'bf4d48e5-667b-4bd1-89c5-c90b3f79f6b3')


@pytest.fixture
def plane():
    with PlaneMockAdapter('success') as adapter:
        yield adapter


class _Wrap:
    """PlaneReadPort bọc mock: ghi đè từng method để dựng biến thể dữ liệu ở mức test (không đổi fixture)."""

    def __init__(self, inner, **overrides):
        self._inner = inner
        self._over = overrides

    def __getattr__(self, name):
        if name in self._over:
            return self._over[name]
        return getattr(self._inner, name)


def _with_groups(inner, groups: dict[str, str | None], dues: dict[str, str] | None = None):
    """search_work_items của mock nhưng gán state_group/due_date theo work_item_id (biến thể test)."""
    def search(**kw):
        res = inner.search_work_items(**kw)
        items = [i.model_copy(update={'state_group': groups.get(i.work_item_id, i.state_group),
                                      **({'due_date': date.fromisoformat(dues[i.work_item_id])}
                                         if dues and i.work_item_id in dues else {})})
                 for i in res.data.items]
        return res.model_copy(update={'data': res.data.model_copy(update={'items': items})})
    return _Wrap(inner, search_work_items=search)


def _ids(plane_obj, title_prefix):
    res = plane_obj.search_work_items(project_id=P, query=None, page_cursor=None, timeout_s=5)
    return {i.title: i.work_item_id for i in res.data.items}


def _req(**draft):
    return RecommendAssigneesInput(action_id='a1', project_id=P, request_id='q1',
                                   work_item_draft=WorkItemDraft(title=draft.pop('title', 'Thử Cycle mới'), **draft))


# ------------------------------------------------------------------ membership


def test_complete_project_members_become_f03_members_with_ids_and_provenance(plane):
    store = load_store_from_plane(plane, P, now=NOW, timeout_s=5)
    assert store.source == 'plane' and store.snapshot_path is None and store.project_id == P
    assert set(store.members) == {M1, M2, M3, BOT, M5}                       # đúng list_members của project
    assert store.members[BOT]['eligible'] is False                            # bot không eligible (adapter)
    assert all(m['project_id'] == P for m in store.members.values())
    assert len(store.work_items) == 7 and store.snapshot_version == 'plane-read-v1'
    assert store.work_item_meta['03a045bc-f4d6-4820-8f52-4eb22bec0da3']['state_group'] == 'backlog'


def test_incomplete_membership_gives_no_eligible_members_never_workspace_members(plane):
    def members(**kw):  # như MCP live khi chưa có project_member_source: INCOMPLETE, không data
        return ToolResult[PaginatedResult](tool_name='list_members', call_id='c', status='INCOMPLETE', data=None,
                                           read_complete=False, error_code=ErrorCode.PAGINATION_INCOMPLETE,
                                           observed_at=NOW)
    store = load_store_from_plane(_Wrap(plane, list_members=members), P, now=NOW, timeout_s=5)
    assert store.members == {} and store.data_complete is False
    assert any('list_members chua doc du (PAGINATION_INCOMPLETE)' in l for l in store.limitations)
    rec = recommend_assignees(_req(), store=store, llm_mode='mock')
    assert rec.eligible_member_ids == [] and rec.candidates == [] and rec.data_complete is False
    assert any('list_members chua doc du' in l for l in rec.limitations)


def test_member_from_other_project_fails_closed(plane):
    def members(**kw):
        res = plane.list_members(**kw)
        bad = [res.data.items[0].model_copy(update={'project_id': 'other-project'}), *res.data.items[1:]]
        return res.model_copy(update={'data': res.data.model_copy(update={'items': bad})})
    store = load_store_from_plane(_Wrap(plane, list_members=members), P, now=NOW, timeout_s=5)
    assert store.members == {} and store.data_complete is False
    assert any('khong thuoc project' in l for l in store.limitations)


def test_member_read_error_keeps_error_code(plane):
    def members(**kw):
        return ToolResult[PaginatedResult](tool_name='list_members', call_id='c', status='ERROR',
                                           read_complete=False, error_code=ErrorCode.FORBIDDEN, observed_at=NOW)
    store = load_store_from_plane(_Wrap(plane, list_members=members), P, now=NOW, timeout_s=5)
    assert store.members == {} and any('(FORBIDDEN)' in l for l in store.limitations)


def test_members_and_work_items_are_read_concurrently_with_identical_store(plane):
    """P1-5: list_members và search_work_items độc lập → đọc song song. Barrier(2) chỉ qua được khi CẢ HAI lời gọi đang
    chạy cùng lúc; đọc tuần tự → BrokenBarrierError. Store dựng ra giống hệt bản đọc bình thường."""
    import threading
    barrier = threading.Barrier(2, timeout=5)

    def meet(fn):
        def call(**kw):
            barrier.wait()
            return fn(**kw)
        return call
    store = load_store_from_plane(_Wrap(plane, list_members=meet(plane.list_members),
                                        search_work_items=meet(plane.search_work_items)), P, now=NOW, timeout_s=5)
    ref = load_store_from_plane(plane, P, now=NOW, timeout_s=5)
    assert (store.members, store.work_items, store.workload_by_member, store.limitations, store.data_complete) == \
        (ref.members, ref.work_items, ref.workload_by_member, ref.limitations, ref.data_complete)


def test_member_error_and_item_incompleteness_keep_limitation_order_when_parallel():
    """Hai nguồn lỗi cùng lúc: limitation vẫn theo thứ tự cũ (members trước, Work Item sau)."""
    with PlaneMockAdapter('incomplete_pagination') as inc:
        def members(**kw):
            return ToolResult[PaginatedResult](tool_name='list_members', call_id='c', status='ERROR',
                                               read_complete=False, error_code=ErrorCode.FORBIDDEN, observed_at=NOW)
        store = load_store_from_plane(_Wrap(inc, list_members=members), P, now=NOW, timeout_s=5)
    lims = store.limitations
    first_member = next(i for i, l in enumerate(lims) if 'list_members chua doc du (FORBIDDEN)' in l)
    first_items = next(i for i, l in enumerate(lims) if l.startswith('search_work_items chua doc du'))
    assert first_member < first_items and store.members == {} and store.data_complete is False


# ------------------------------------------------------------------ pagination


def test_incomplete_pagination_marks_data_incomplete_and_keeps_only_real_items():
    with PlaneMockAdapter('incomplete_pagination') as inc:
        store = load_store_from_plane(inc, P, now=NOW, timeout_s=5)
    assert store.members == {}                                                # thiếu trang → không có eligible
    assert 0 < len(store.work_items) < 7                                      # chỉ item THẬT đã đọc
    assert store.data_complete is False
    assert any(l.startswith('search_work_items chua doc du') for l in store.limitations)


def test_read_all_pages_follows_cursor_and_requires_final_success():
    from shared.models import WorkItemSummary
    item = WorkItemSummary(work_item_id='w', project_id=P, title='t', created_at=NOW, updated_at=NOW)

    def page(items, nxt, status='SUCCESS'):
        complete = nxt is None and status == 'SUCCESS'
        status = 'SUCCESS' if complete else 'INCOMPLETE'      # trang còn cursor = INCOMPLETE (invariant ToolResult)
        return ToolResult[PaginatedResult](
            tool_name='search_work_items', call_id='c', status=status, read_complete=complete, observed_at=NOW,
            error_code=None if complete else ErrorCode.PAGINATION_INCOMPLETE,
            data=PaginatedResult(items=items, next_cursor=nxt, complete=complete, fetched_at=NOW, provenance='MOCK'))
    pages = {None: page([item], '2'), '2': page([item.model_copy(update={'work_item_id': 'w2'})], None)}
    items, complete, err, _ = read_all_pages(lambda c: pages[c])
    assert [i.work_item_id for i in items] == ['w', 'w2'] and complete and err is None
    pages['2'] = page([], None, status='INCOMPLETE')
    _, complete, err, _ = read_all_pages(lambda c: pages[c])
    assert complete is False and err == 'PAGINATION_INCOMPLETE'
    _, complete, err, _ = read_all_pages(lambda c: page([item], 'loop'), max_pages=3)
    assert complete is False and err == 'PAGINATION_INCOMPLETE'              # cursor không dừng → không đủ


# ------------------------------------------------------------------ workload theo state_group (§5.3)


def test_missing_state_group_is_not_counted_and_reported(plane):
    """Mock: các item được giao đều thiếu state_group → không tính workload, không suy đoán."""
    store = load_store_from_plane(plane, P, now=NOW, timeout_s=5)
    assert store.workload_by_member[M1] == {'open_count': 0, 'overdue_count': 0, 'due_soon_count': 0,
                                            'as_of': '2026-11-23T03:00:00Z'}
    assert store.data_complete is False
    assert any('khong co state_group' in l for l in store.limitations)


def test_workload_counts_open_overdue_due_soon_and_completed_from_state_group(plane):
    ids = _ids(plane, '')
    groups = {ids['Thử đổi State và Label']: 'started',                  # M1, M2
              ids['Thử gán người và hạn chót']: 'unstarted',             # M1, hạn 2026-11-30 → sắp đến hạn (≤7 ngày)
              ids['Thử Cycle']: 'completed',                             # M3
              ids['Thử tạo Work Item cơ bản']: 'cancelled'}              # M2
    dues = {ids['Thử đổi State và Label']: '2026-11-20'}                  # quá hạn (VN 23/11)
    store = load_store_from_plane(_with_groups(plane, groups, dues), P, now=NOW, timeout_s=5)
    wl = store.workload_by_member
    assert (wl[M1]['open_count'], wl[M1]['overdue_count'], wl[M1]['due_soon_count']) == (2, 1, 1)
    assert (wl[M2]['open_count'], wl[M2]['overdue_count']) == (1, 1)            # cancelled không tính mở
    assert wl[M3]['open_count'] == 0 and store.workload_extra[M3]['completed_count'] == 1
    assert not any('khong co state_group' in l for l in store.limitations)


def test_build_workload_does_not_infer_from_state_id():
    items = {'a': {'work_item_id': 'a', 'assignee_ids': ['m'], 'state_group': None, 'state_id': 'Done',
                   'due_date': '2026-01-01'},
             'b': {'work_item_id': 'b', 'assignee_ids': ['m'], 'state_group': 'backlog', 'state_id': 'x',
                   'due_date': None}}
    wl, extra, unknown = build_workload({'m': {}}, items, now=NOW)
    assert wl['m']['open_count'] == 1 and wl['m']['overdue_count'] == 0 and unknown == 1
    assert extra['m']['completed_count'] == 0                                  # 'Done' trong state_id không được dùng


# ------------------------------------------------------------------ skill profiles (SQLite hiện có)


def _skill_db(tmp_path, rows):
    db = tmp_path / 'skills.sqlite3'
    conn = sqlite3.connect(db)
    conn.executescript(SCHEMA_SQL)
    for r in rows:
        conn.execute('INSERT INTO skill_profiles (skill_id, member_id, display_name, role, project_id, skill, level, '
                     'evidence_json, provenance, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)', r)
    conn.commit()
    conn.close()
    return db


def test_skill_profiles_read_from_sqlite_only_for_project_members(plane, tmp_path):
    db = _skill_db(tmp_path, [
        ('sk-1', M1, 'member_1', 'member', P, 'Python', 'ADVANCED', json.dumps([{'excerpt': 'API'}]), 'self_reported',
         '2026-11-01T00:00:00Z'),
        ('sk-x', 'not-in-project', 'x', 'member', P, 'Go', 'BASIC', '[]', 'seed_demo', '2026-11-01T00:00:00Z'),
        ('sk-o', M1, 'member_1', 'member', 'other-project', 'Java', 'BASIC', '[]', 'seed_demo', '2026-11-01T00:00:00Z'),
    ])
    store = load_store_from_plane(plane, P, now=NOW, timeout_s=5, skill_db_path=db)
    assert list(store.skill_profiles) == [M1]
    assert [p['skill_id'] for p in store.skill_profiles[M1]] == ['sk-1']
    assert store.skill_profiles[M1][0]['provenance'] == 'self_reported'   # seed_demo bị loại ở Live (B3)


def test_missing_skill_store_is_limitation_not_fabricated(plane, tmp_path):
    store = load_store_from_plane(plane, P, now=NOW, timeout_s=5, skill_db_path=tmp_path / 'none.sqlite3')
    assert store.skill_profiles == {} and store.data_complete is False
    assert any('ho so ky nang' in l for l in store.limitations)


# ------------------------------------------------------------------ end-to-end F03 (ranking/verifier giữ nguyên)


def test_recommend_from_plane_evaluates_project_members_and_cites_only_plane_items(plane, tmp_path, monkeypatch):
    ids = _ids(plane, '')
    groups = {wid: 'started' for wid in ids.values()}
    db = _skill_db(tmp_path, [
                                        ('sk-1', M3, 'member_3', 'member', P, 'Cycle', 'ADVANCED', '[]',
                                         'seed_demo', '2026-11-01T00:00:00Z')])
    import f03.recommend as recommend_module
    real_retrieve = recommend_module._fts_retrieve
    calls = []

    def tracked_retrieve(*args, **kwargs):
        calls.append((args, kwargs))
        return real_retrieve(*args, **kwargs)

    monkeypatch.setattr(recommend_module, '_fts_retrieve', tracked_retrieve)
    adapter = F03RecommenderAdapter(plane=_with_groups(plane, groups), llm_mode='mock', now=lambda: NOW,
                                    skill_db_path=db)
    res = adapter.recommend_assignees(_req(title='Kiểm thử Cycle cho sprint'), timeout_s=30)
    # Retrieval chưa đồng bộ từ Plane (§5.8) → adapter báo INCOMPLETE trung thực, vẫn kèm Recommendation, không lỗi.
    assert res.status == 'INCOMPLETE' and res.read_complete is False and res.error_code is None
    rec = res.data
    assert rec.project_id == P and set(rec.eligible_member_ids) == {M1, M2, M3, M5}   # bot bị loại
    assert set(rec.evaluated_member_ids) == set(rec.eligible_member_ids)
    assert len(calls) == len(rec.evaluated_member_ids)                 # mỗi eligible member đều qua RAG retrieval
    assert all(call[1]['expected_hashes'] is not None for call in calls)  # đối chiếu nội dung Plane hiện tại
    for c in rec.candidates:
        for wid in c.evidence_work_item_ids:
            assert wid in ids.values()                                         # chỉ Work Item thật từ Plane
    assert not any('seed_demo (MiniShop' in l for l in rec.limitations)       # không còn nhãn snapshot
    assert rec.retrieval_coverage.read_complete is False                      # kho FTS chưa có đủ history live


# ------------------------------------------------------------------ tên hiển thị ứng viên (Full name Plane)


VI_NAMES = {M1: 'Võ Thanh Tùng', M2: 'Ngọc Diệp Hoàng', M3: 'Linh Trần', M5: 'Trần Quốc Hưng'}
USERNAMES = {M1: 'ngcmnhh1011', M2: 'dieptramchitri2004', M3: 'tranlinhpxhn', M5: 'chuyendethuctemis'}


def _with_names(inner, full_names: dict[str, str | None]):
    """list_members như Plane live: display_name = username, full_name = first_name + last_name (có thể thiếu)."""
    def members(**kw):
        res = inner.list_members(**kw)
        items = [m.model_copy(update={'display_name': USERNAMES.get(m.member_id, m.display_name),
                                      'full_name': full_names.get(m.member_id, m.full_name)})
                 for m in res.data.items]
        return res.model_copy(update={'data': res.data.model_copy(update={'items': items})})
    return _Wrap(inner, list_members=members)


def _rec_with_names(plane, full_names, tmp_path):
    ids = _ids(plane, '')
    src = _with_groups(_with_names(plane, full_names), {wid: 'started' for wid in ids.values()})
    db = _skill_db(tmp_path, [(f'sk-{i}', mid, USERNAMES[mid], 'member', P, 'Cycle', 'ADVANCED', '[]', 'seed_demo',
                               '2026-11-01T00:00:00Z') for i, mid in enumerate(VI_NAMES)])
    store = load_store_from_plane(src, P, now=NOW, timeout_s=5, skill_db_path=db)
    rec = recommend_assignees(_req(title='Kiểm thử Cycle cho sprint'), store=store, llm_mode='mock')
    assert rec.candidates, 'cần ít nhất 1 ứng viên để kiểm tra tên hiển thị'
    return rec


def test_candidates_show_vietnamese_full_name_not_plane_username(plane, tmp_path):
    rec = _rec_with_names(plane, VI_NAMES, tmp_path)
    for c in rec.candidates:
        assert c.display_name == VI_NAMES[c.member_id]                     # Full name tiếng Việt, giữ dấu
        assert c.display_name != USERNAMES[c.member_id]
        assert c.member_id in VI_NAMES                                     # member_id Plane giữ nguyên
    assert not any('Full name' in l for l in rec.limitations)             # không fallback → không cảnh báo


def test_candidate_falls_back_to_username_only_when_plane_has_no_full_name(plane, tmp_path):
    rec = _rec_with_names(plane, {mid: None for mid in VI_NAMES}, tmp_path)
    for c in rec.candidates:
        assert c.display_name == USERNAMES[c.member_id] and c.member_id in VI_NAMES
        assert any('Plane không cung cấp Full name' in l and c.member_id in l and 'username' in l
                   for l in rec.limitations)                               # fallback được báo rõ


def test_snapshot_store_construction_unchanged():
    """Đường snapshot cũ: F03Store dựng như trước (không truyền trường mới) vẫn hợp lệ, mặc định source='snapshot'."""
    from pathlib import Path
    s = F03Store(project_id=P, members={}, member_meta={}, skill_profiles={}, work_items={}, work_item_meta={},
                 workload_by_member={}, workload_extra={}, unassigned_pool={}, snapshot_at='2026-11-19T00:00:00Z',
                 snapshot_version='v', db_path=Path('x'), persist_dir=Path('y'), snapshot_path=Path('z'))
    assert (s.source, s.data_complete, s.limitations) == ('snapshot', True, [])
