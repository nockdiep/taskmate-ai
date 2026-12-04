"""F03 — Giai đoạn B: Plane READ có cache theo run (B1), index Live FTS + Chroma (B2), import hồ sơ kỹ năng (B3),
workload (B4). Offline: Plane giả trong bộ nhớ, embedder giả tất định, SQLite/Chroma thật trong thư mục tạm.
Một test xuyên ngôn ngữ dùng model e5 thật CHỈ khi bật TASKMATE_TEST_E5=1 (tải model ~1 phút, không gọi mạng)."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from f03 import agent_adapter as adapter_mod
from f03.agent_adapter import F03RecommenderAdapter
from f03.index_sync import DELETED, LiveIndex
from f03.llm_client import MockRanker
from f03.plane_source import load_store_from_plane
from f03.recommend import load_store, recommend_assignees
from f03.skill_import import import_skill_profiles, stable_skill_id
from shared.contracts import ToolResult
from shared.models import (ErrorCode, MemberSummary, PaginatedResult, RecommendAssigneesInput, WorkItemDraft,
                           WorkItemSummary)

P = str(uuid.UUID(int=0x1111))
P2 = str(uuid.UUID(int=0x2222))
M1, M2, M3 = (str(uuid.UUID(int=0xA000 + i)) for i in (1, 2, 3))
T0 = datetime(2026, 11, 24, 2, 0, tzinfo=timezone.utc)


def wid(n: int) -> str:
    return str(uuid.UUID(int=0xB000 + n))


# ================================================================== Plane giả (READ, trong bộ nhớ)


class FakePlane:
    """PlaneReadPort tối thiểu cho F03: list_members + search_work_items (1 trang), sửa dữ liệu giữa các lần đọc."""

    def __init__(self, project_id=P):
        self.project_id = project_id
        self.members = {m: dict(member_id=m, project_id=project_id, display_name=f'user{i}', status='active',
                                role='workspace:member', eligible=True) for i, m in enumerate((M1, M2, M3), 1)}
        self.items: dict[str, dict] = {}
        self.calls = {'list_members': 0, 'search_work_items': 0}
        self.timeouts: list[float] = []
        self.fail_items: list[ErrorCode] = []      # lỗi trả lần lượt cho search_work_items
        self.incomplete_items = False
        self.now = T0

    def add(self, n, title, desc, assignees, group='completed', priority='medium', due=None):
        self.items[wid(n)] = dict(work_item_id=wid(n), project_id=self.project_id, title=title, description=desc,
                                  assignee_ids=list(assignees), state_group=group, priority=priority,
                                  due_date=due, created_at=T0 - timedelta(days=30), updated_at=T0 - timedelta(days=n))

    def list_members(self, *, project_id, page_cursor=None, timeout_s):
        self.calls['list_members'] += 1
        self.timeouts.append(timeout_s)
        items = [MemberSummary.model_validate({**m, 'fetched_at': self.now}) for m in self.members.values()]
        return ToolResult(tool_name='list_members', call_id='c', status='SUCCESS', read_complete=True,
                          data=PaginatedResult[MemberSummary](items=items, complete=True, fetched_at=self.now),
                          observed_at=self.now)

    def search_work_items(self, *, project_id, query=None, page_cursor=None, timeout_s):
        self.calls['search_work_items'] += 1
        self.timeouts.append(timeout_s)
        if self.fail_items:
            code = self.fail_items.pop(0)
            return ToolResult(tool_name='search_work_items', call_id='c', status='ERROR', read_complete=False,
                              error_code=code, observed_at=self.now)
        items = [WorkItemSummary.model_validate(it) for it in self.items.values()]
        complete = not self.incomplete_items
        return ToolResult(tool_name='search_work_items', call_id='c', status='SUCCESS' if complete else 'INCOMPLETE',
                          read_complete=complete, error_code=None if complete else ErrorCode.PAGINATION_INCOMPLETE,
                          data=PaginatedResult[WorkItemSummary](items=items, complete=complete, fetched_at=self.now),
                          observed_at=self.now)


def _plane():
    p = FakePlane()
    p.add(1, 'User Login & Authentication', 'JWT login and role-based access', [M1])
    p.add(2, 'Design Database Schema', 'Users, Products, Orders tables', [M2])
    p.add(3, 'Develop Admin Dashboard', 'Admin dashboard with sales charts', [M3])
    p.add(4, 'Đăng nhập bằng Google', 'Tích hợp OAuth đăng nhập', [M1], group='started')
    return p


def _store(plane, **kw):
    return load_store_from_plane(plane, P, now=plane.now, timeout_s=5, **kw)


# ================================================================== embedder giả tất định (bag-of-words)


class FakeEmbedder:
    name = 'fake-bow-v1'

    def __init__(self, ready=True, load_delay=0.0, gate: threading.Event | None = None):
        self._ready = ready
        self.load_delay = load_delay
        self.gate = gate
        self.loads = 0

    def ready(self):
        return self._ready

    def load(self):
        self.loads += 1
        if self.gate is not None:
            self.gate.wait(5)
        time.sleep(self.load_delay)
        self._ready = True

    def embed(self, texts, *, is_query):
        out = []
        for t in texts:
            v = [0.0] * 64
            for w in re.findall(r'\w+', t.casefold()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 64] += 1.0
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


@pytest.fixture
def index(tmp_path):
    return LiveIndex(tmp_path / 'f03', embedder=FakeEmbedder())


def _deadline(s=30.0):
    return time.monotonic() + s


def _expected(store, member):
    from f03.fts_fallback import item_source_hash
    return {w: item_source_hash(it) for w, it in store.work_items.items() if member in it['assignee_ids']}


def _retrieve(index, store, member, query, top_k=5):
    return index.retrieve(P, member, query, expected_hashes=_expected(store, member), top_k=top_k)


def _ids(res):
    return [e['work_item_id'] for e in res['evidence']]


# ================================================================== B2 — đồng bộ tăng dần


def test_initial_sync_then_noop(index):
    plane = _plane()
    r1 = index.sync(_store(plane), deadline=_deadline())
    assert (r1.status, r1.fts, r1.chroma, r1.upserted, r1.pending) == ('COMPLETE', 'OK', 'OK', 4, 0)
    plane.now += timedelta(minutes=1)
    r2 = index.sync(_store(plane), deadline=_deadline())
    assert (r2.status, r2.upserted, r2.deleted) == ('COMPLETE', 0, 0)
    assert index.project_status(P)['indexed'] == 4


def test_new_and_edited_item_are_reindexed_and_old_content_never_returned(index):
    plane = _plane()
    index.sync(_store(plane), deadline=_deadline())
    plane.now += timedelta(minutes=1)
    plane.add(5, 'Payment Gateway', 'Stripe integration', [M1])
    plane.items[wid(1)]['title'] = 'Refresh token rotation'
    store = _store(plane)
    res = index.sync(store, deadline=_deadline())
    assert (res.status, res.upserted) == ('COMPLETE', 2)
    got = _retrieve(index, store, M1, 'Refresh token rotation')
    assert wid(1) in _ids(got)
    assert all(e['title'] != 'User Login & Authentication' for e in got['evidence'])   # nội dung cũ không còn


def test_reassigned_item_moves_between_members(index):
    plane = _plane()
    index.sync(_store(plane), deadline=_deadline())
    plane.now += timedelta(minutes=1)
    plane.items[wid(2)]['assignee_ids'] = [M3]
    store = _store(plane)
    assert index.sync(store, deadline=_deadline()).upserted == 1
    assert wid(2) not in _ids(_retrieve(index, store, M2, 'Database Schema'))     # assignee cũ không còn thấy
    assert wid(2) in _ids(_retrieve(index, store, M3, 'Database Schema'))


def test_stale_assignee_in_index_is_rejected_even_before_resync(index):
    plane = _plane()
    index.sync(_store(plane), deadline=_deadline())
    plane.items[wid(2)]['assignee_ids'] = [M3]           # Plane đổi, index CHƯA đồng bộ
    store = _store(plane)
    assert wid(2) not in _ids(_retrieve(index, store, M2, 'Database Schema'))
    m3 = _retrieve(index, store, M3, 'Database Schema')
    assert wid(2) not in _ids(m3) and m3['completeness']['complete'] is False     # thiếu → không báo đủ


def test_deleted_item_removed_only_with_complete_read(index):
    plane = _plane()
    index.sync(_store(plane), deadline=_deadline())
    plane.now += timedelta(minutes=1)
    del plane.items[wid(3)]
    plane.incomplete_items = True
    partial = index.sync(_store(plane), deadline=_deadline())
    assert partial.status == 'PARTIAL' and partial.deletions_deferred and partial.deleted == 0
    plane.incomplete_items = False
    plane.now += timedelta(minutes=1)
    full = index.sync(_store(plane), deadline=_deadline())
    assert (full.status, full.deleted) == ('COMPLETE', 1)
    conn = sqlite3.connect(index.db_path)
    assert conn.execute('SELECT COUNT(*) FROM work_item_evidence WHERE work_item_id=?', (wid(3),)).fetchone()[0] == 0
    assert conn.execute('SELECT COUNT(*) FROM index_items WHERE work_item_id=?', (wid(3),)).fetchone()[0] == 0
    from f03.index_sync import _client
    from f03.rag_index import COLLECTION_NAME
    coll = _client(index.chroma_dir).get_collection(COLLECTION_NAME)
    assert not [m for m in coll.get(include=['metadatas'])['metadatas'] if m['work_item_id'] == wid(3)]


def test_older_snapshot_never_overwrites_newer(index):
    plane = _plane()
    old = _store(plane)
    plane.now += timedelta(minutes=5)
    plane.items[wid(1)]['title'] = 'Newer title'
    new = _store(plane)
    assert index.sync(new, deadline=_deadline()).fts == 'OK'
    stale = index.sync(old, deadline=_deadline())
    assert stale.fts == 'SKIPPED_STALE_SNAPSHOT' and stale.status == 'PARTIAL'
    conn = sqlite3.connect(index.db_path)
    assert conn.execute('SELECT title FROM work_item_evidence WHERE work_item_id=?', (wid(1),)).fetchone()[0] \
        == 'Newer title'


def test_seed_snapshot_store_is_never_indexed(index, tmp_path):
    from tests.test_f03_pr3_fixes import seed_synthetic
    paths = seed_synthetic(tmp_path / 'seed')
    store = load_store(paths['snapshot'], paths['db'], paths['persist'])
    res = index.sync(store, deadline=_deadline())
    assert (res.status, res.reason) == ('SKIPPED', 'not_plane_source')
    assert index.project_status(store.project_id)['indexed'] == 0


def test_tampered_fts_row_is_dropped_and_not_complete(index):
    plane = _plane()
    store = _store(plane)
    index.sync(store, deadline=_deadline())
    conn = sqlite3.connect(index.db_path)
    conn.execute("UPDATE work_item_evidence SET title='JWT hacked' WHERE work_item_id=?", (wid(1),))
    conn.commit()
    conn.close()
    semantic_off = LiveIndex(index.index_dir, semantic=False)
    res = _retrieve(semantic_off, store, M1, 'JWT login')
    assert wid(1) not in _ids(res) and res['completeness']['complete'] is False


# ================================================================== B2 — Chroma lỗi / rỗng / chưa sẵn sàng


def test_chroma_failure_keeps_fts_committed_and_retrieval_falls_back(index, monkeypatch):
    def boom(self):
        raise RuntimeError('chroma down')
    monkeypatch.setattr(LiveIndex, '_collection', boom)
    store = _store(_plane())
    res = index.sync(store, deadline=_deadline())
    assert (res.fts, res.chroma, res.status) == ('OK', 'FAILED', 'PARTIAL')
    got = _retrieve(index, store, M1, 'JWT login')
    assert wid(1) in _ids(got) and got['source_counts']['fts'] >= 1
    assert any('ngu nghia loi' in l for l in got['limitations'])


def test_semantic_zero_results_still_returns_fts_hits(index):
    store = _store(_plane())
    index.sync(store, deadline=_deadline())
    got = _retrieve(index, store, M1, 'JWT')            # 1 từ: tương đồng BoW thấp hơn sàn → semantic 0
    assert wid(1) in _ids(got)
    assert got['source_counts']['fts'] >= 1


def test_model_not_ready_defers_chroma_to_single_background_worker(tmp_path):
    gate = threading.Event()
    emb = FakeEmbedder(ready=False, gate=gate)
    index = LiveIndex(tmp_path / 'f03', embedder=emb)
    store = _store(_plane())
    t0 = time.perf_counter()
    res = index.sync(store, deadline=_deadline())
    assert time.perf_counter() - t0 < 2.0                 # request KHÔNG chờ tải model
    assert (res.fts, res.chroma, res.status, res.pending) == ('OK', 'DEFERRED', 'PARTIAL', 4)
    assert index.schedule_background(P) is False          # worker đang chạy → không tạo worker thứ hai
    got = _retrieve(index, store, M1, 'JWT login')
    assert wid(1) in _ids(got) and any('chua san sang' in l for l in got['limitations'])
    gate.set()
    assert index.wait_background(10)
    assert emb.loads == 1 and index.project_status(P)['chroma_pending'] == 0
    assert _retrieve(index, store, M1, 'JWT login')['backend'] == 'hybrid'


def test_warm_up_starts_before_first_f03_request_and_is_single_flight(tmp_path):
    gate = threading.Event()
    emb = FakeEmbedder(ready=False, gate=gate)
    index = LiveIndex(tmp_path / 'f03', embedder=emb)
    assert index.model_readiness() == 'NOT_STARTED'
    assert index.warm_up() is True
    assert index.model_readiness() == 'LOADING'
    assert index.warm_up() is False                 # Streamlit rerun/factory reuse khong tao worker thu hai
    gate.set()
    assert index.wait_background(10)
    assert emb.loads == 1 and index.model_readiness() == 'READY'


def test_warm_up_disabled_does_not_start_worker(tmp_path):
    index = LiveIndex(tmp_path / 'f03', semantic=False)
    assert index.warm_up() is False
    assert index.model_readiness() == 'DISABLED' and index._worker is None


def test_warm_up_failure_has_safe_diagnostic_and_distinct_index_status(tmp_path, caplog):
    class Broken(FakeEmbedder):
        def load(self):
            raise RuntimeError('secret-token-must-not-be-logged')

    index = LiveIndex(tmp_path / 'f03', embedder=Broken(ready=False))
    with caplog.at_level('WARNING'):
        assert index.warm_up() is True
        assert index.wait_background(10)
    status = index.project_status(P)
    assert status['model_readiness'] == 'ERROR'
    assert status['background_error'] == 'model_load:RuntimeError'
    assert 'secret-token' not in caplog.text
    assert status.get('status') is None              # model readiness != index completeness


def test_concurrent_syncs_do_not_corrupt_index(index):
    plane = _plane()
    for n in range(5, 25):
        plane.add(n, f'Task {n}', f'desc {n}', [M1 if n % 2 else M2])
    store = _store(plane)
    results, errors = [], []

    def run():
        try:
            results.append(index.sync(store, deadline=_deadline(20)))
        except Exception as exc:  # pragma: no cover
            errors.append(exc)
    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors and len(results) == 4
    assert all(r.status in ('COMPLETE', 'SKIPPED_BUSY') for r in results)
    assert sum(r.upserted for r in results) == 24         # mỗi item chỉ được ghi đúng một lần
    conn = sqlite3.connect(index.db_path)
    assert conn.execute('SELECT COUNT(*) FROM work_item_evidence_fts').fetchone()[0] == 24
    assert index.project_status(P) | {} and index.project_status(P)['chroma_pending'] == 0


def test_sync_respects_deadline(index):
    res = index.sync(_store(_plane()), deadline=time.monotonic() - 1)
    assert (res.status, res.reason) == ('SKIPPED', 'no_budget')


# ================================================================== B1 — Plane READ: cache theo run, retry, deadline


def _req(rid='q1', title='Xây dựng API đăng nhập JWT'):
    return RecommendAssigneesInput(action_id='a', project_id=P, request_id=rid,
                                   work_item_draft=WorkItemDraft(title=title))


def _adapter(plane, index=None):
    return F03RecommenderAdapter(plane=plane, llm_client=MockRanker(), now=lambda: plane.now, live_index=index)


def test_cache_reused_only_within_same_run_actor_and_project():
    plane = _plane()
    a = _adapter(plane)
    a.recommend_assignees_scoped(_req('r1'), timeout_s=30, cache_scope='run-1|actor-1')
    a.recommend_assignees_scoped(_req('r2'), timeout_s=30, cache_scope='run-1|actor-1')
    assert plane.calls['search_work_items'] == 1                      # cùng run + actor → dùng lại
    assert a.pop_diagnostic('r2')['plane_read']['source'] == 'cache'
    a.recommend_assignees_scoped(_req('r3'), timeout_s=30, cache_scope='run-2|actor-1')
    a.recommend_assignees_scoped(_req('r4'), timeout_s=30, cache_scope='run-1|actor-2')
    a.recommend_assignees(_req('r5'), timeout_s=30)                   # không có phạm vi → không cache
    assert plane.calls['search_work_items'] == 4
    assert a.pop_diagnostic('r3')['plane_read']['source'] == 'fresh'


def test_cache_key_includes_project():
    plane, other = _plane(), FakePlane(P2)
    other.add(1, 'Other project item', 'x', [M1])

    class Router:
        def list_members(self, **kw):
            return (plane if kw['project_id'] == P else other).list_members(**kw)

        def search_work_items(self, **kw):
            return (plane if kw['project_id'] == P else other).search_work_items(**kw)
    a = F03RecommenderAdapter(plane=Router(), llm_client=MockRanker(), now=lambda: plane.now)
    a.recommend_assignees_scoped(_req('a'), timeout_s=30, cache_scope='run|actor')
    req2 = RecommendAssigneesInput(action_id='a', project_id=P2, request_id='b',
                                   work_item_draft=WorkItemDraft(title='Other'))
    a.recommend_assignees_scoped(req2, timeout_s=30, cache_scope='run|actor')
    assert plane.calls['search_work_items'] == 1 and other.calls['search_work_items'] == 1


def test_incomplete_read_is_never_cached():
    plane = _plane()
    plane.incomplete_items = True
    a = _adapter(plane)
    a.recommend_assignees_scoped(_req('r1'), timeout_s=30, cache_scope='run|actor')
    a.recommend_assignees_scoped(_req('r2'), timeout_s=30, cache_scope='run|actor')
    assert a.pop_diagnostic('r2')['plane_read']['source'] == 'fresh'


def test_expired_cache_is_not_reused():
    plane = _plane()
    a = _adapter(plane)
    a.recommend_assignees_scoped(_req('r1'), timeout_s=30, cache_scope='run|actor')
    # Lam cu chinh entry cua instance thay vi monkeypatch module global. Mot so test
    # full-suite reload f03.agent_adapter, nen module object import luc collect co the
    # khong con la globals ma method cua class dang dung.
    with a._cache_lock:
        key, (store, _) = next(iter(a._cache.items()))
        a._cache[key] = (store, time.monotonic() - 61.0)
    a.recommend_assignees_scoped(_req('r2'), timeout_s=30, cache_scope='run|actor')
    assert plane.calls['search_work_items'] == 2


def test_cache_ttl_never_exceeds_stage_b_limit():
    from f03.agent_adapter import CACHE_MAX_AGE_S

    assert 0 < CACHE_MAX_AGE_S <= 60.0


def test_recoverable_read_error_retried_once():
    plane = _plane()
    plane.fail_items = [ErrorCode.TIMEOUT]
    a = _adapter(plane)
    # Đọc lại chỉ khi còn đủ cho lần đọc lại + phần dự trữ của ranker (READ_RETRY_MIN_S + RANKER_RESERVE_S).
    res = a.recommend_assignees(_req('r1'), timeout_s=45)
    diag = a.pop_diagnostic('r1')
    assert diag['plane_read']['read_attempts'] == 2 and diag['plane_read']['work_items_complete'] is True
    assert res.data is not None and res.data.candidates


def test_forbidden_read_not_retried_and_no_fake_ranking():
    plane = _plane()
    plane.fail_items = [ErrorCode.FORBIDDEN, ErrorCode.FORBIDDEN]
    a = _adapter(plane)
    res = a.recommend_assignees(_req('r1'), timeout_s=30)
    diag = a.pop_diagnostic('r1')
    assert diag['plane_read']['read_attempts'] == 1 and plane.calls['search_work_items'] == 1
    assert res.data.candidates == [] and diag['ranking_status'] == 'NO_RANKING_WORK_ITEMS_UNREADABLE'


def test_page_reads_share_one_deadline():
    plane = _plane()
    deadline = time.monotonic() + 2.0
    store = load_store_from_plane(plane, P, now=plane.now, timeout_s=30, deadline=deadline)
    assert store.read_status['work_items_complete'] is True
    assert max(plane.timeouts) <= 2.0                                   # không trang nào nhận timeout 30s
    plane2 = _plane()
    expired = load_store_from_plane(plane2, P, now=plane2.now, timeout_s=30, deadline=time.monotonic() - 1)
    assert expired.read_status['work_items_error'] == 'TIMEOUT' and plane2.calls['search_work_items'] == 0


def test_index_sync_never_eats_ranker_reserve(tmp_path):
    plane = _plane()
    index = LiveIndex(tmp_path / 'f03', embedder=FakeEmbedder())
    a = _adapter(plane, index)
    a.recommend_assignees(_req('r1'), timeout_s=adapter_mod.RANKER_RESERVE_S - 5)   # không đủ dự trữ cho ranker
    diag = a.pop_diagnostic('r1')
    assert diag['index']['status'] == 'SKIPPED' and diag['index']['reason'] == 'no_budget_reserved_for_ranker'


def test_adapter_end_to_end_with_live_index_history_without_skill_profiles(tmp_path):
    plane = _plane()
    index = LiveIndex(tmp_path / 'f03', embedder=FakeEmbedder())
    a = F03RecommenderAdapter(plane=plane, llm_client=MockRanker(), now=lambda: plane.now, live_index=index,
                              skill_db_path=index.db_path)
    res = a.recommend_assignees(_req('r1', 'JWT login authentication'), timeout_s=40)
    rec = res.data
    diag = a.pop_diagnostic('r1')
    assert rec.candidates and all(not c.skill_evidence_refs for c in rec.candidates)   # không có hồ sơ: vẫn đề xuất
    assert diag['index']['status'] == 'COMPLETE' and diag['plane_read']['skill_store'] == 'empty'
    assert rec.retrieval_coverage.source_counts.get('fts', 0) + rec.retrieval_coverage.source_counts['rag'] >= 1
    assert not any('seed_demo' in l for l in rec.limitations)


# ================================================================== B3 — import hồ sơ kỹ năng


def _doc(**over):
    prof = {'member_id': M1, 'skill': 'REST API', 'level': 'ADVANCED', 'provenance': 'verified',
            'updated_at': '2026-11-20T00:00:00Z',
            'evidence': [{'kind': 'PLANE_WORK_ITEM', 'source_id': wid(1), 'provenance': 'manager',
                          'captured_at': '2026-11-20T00:00:00Z'}]}
    return {'schema': 'taskmate.f03.skill_profiles/v1', 'project_id': P, 'profiles': [{**prof, **over}]}


def _rows(db):
    conn = sqlite3.connect(db)
    try:
        return conn.execute('SELECT skill_id, member_id, project_id, provenance FROM skill_profiles '
                            'ORDER BY skill_id').fetchall()
    finally:
        conn.close()


def test_import_valid_then_reimport_without_duplicates(tmp_path):
    db, plane = tmp_path / 'f03.sqlite3', _plane()
    r1 = import_skill_profiles(_doc(), db_path=db, plane=plane)
    r2 = import_skill_profiles(_doc(level='EXPERT'), db_path=db, plane=plane)
    assert r1.ok and r2.ok and r1.written == 1
    rows = _rows(db)
    assert rows == [(stable_skill_id(M1, 'REST API'), M1, P, 'verified')]       # upsert, không trùng
    store = _store(plane, skill_db_path=db)
    assert store.skill_profiles[M1][0]['level'] == 'EXPERT'


def test_dry_run_never_writes(tmp_path):
    db = tmp_path / 'f03.sqlite3'
    report = import_skill_profiles(_doc(), db_path=db, plane=_plane(), dry_run=True)
    assert report.ok and report.written == 0 and not db.exists()


@pytest.mark.parametrize('over,needle', [
    ({'member_id': 'member_1'}, 'UUID'),
    ({'member_id': str(uuid.UUID(int=0xDEAD))}, 'khong thuoc project'),
    ({'provenance': 'seed_demo'}, 'seed_demo'),
    ({'level': 'GURU'}, 'SkillProfile'),
    ({'evidence': [{'kind': 'PLANE_WORK_ITEM', 'source_id': wid(2), 'provenance': 'x',
                    'captured_at': '2026-11-20T00:00:00Z'}]}, 'khong duoc giao'),
    ({'evidence': [{'kind': 'PLANE_WORK_ITEM', 'source_id': wid(99), 'provenance': 'x',
                    'captured_at': '2026-11-20T00:00:00Z'}]}, 'khong ton tai'),
    ({'evidence': [{'kind': 'OTHER', 'source_id': 'cert-1', 'provenance': 'x',
                    'captured_at': '2026-11-20T00:00:00Z'}]}, 'excerpt'),
])
def test_invalid_record_rejects_whole_file_and_keeps_existing(tmp_path, over, needle):
    db, plane = tmp_path / 'f03.sqlite3', _plane()
    assert import_skill_profiles(_doc(), db_path=db, plane=plane).ok
    bad = _doc()
    bad['profiles'].append({**_doc()['profiles'][0], 'skill': 'Kubernetes', **over})
    report = import_skill_profiles(bad, db_path=db, plane=plane)
    assert not report.ok and any(needle in e for e in report.errors), report.errors
    assert _rows(db) == [(stable_skill_id(M1, 'REST API'), M1, P, 'verified')]     # hồ sơ hợp lệ cũ giữ nguyên


def test_incomplete_plane_read_blocks_import(tmp_path):
    plane = _plane()
    plane.incomplete_items = True
    report = import_skill_profiles(_doc(), db_path=tmp_path / 'x.sqlite3', plane=plane)
    assert not report.ok and any('Work Item' in e for e in report.errors)


def test_replace_project_requires_confirmation_and_is_atomic(tmp_path):
    db, plane = tmp_path / 'f03.sqlite3', _plane()
    import_skill_profiles(_doc(), db_path=db, plane=plane)
    import_skill_profiles(_doc(skill='SQL', member_id=M2,
                               evidence=[{'kind': 'PLANE_WORK_ITEM', 'source_id': wid(2), 'provenance': 'm',
                                          'captured_at': '2026-11-20T00:00:00Z'}]), db_path=db, plane=plane)
    no = import_skill_profiles(_doc(skill='Go'), db_path=db, plane=plane, replace_project=True)
    assert not no.ok and len(_rows(db)) == 2
    ok = import_skill_profiles(_doc(skill='Go'), db_path=db, plane=plane, replace_project=True, confirm_project=P)
    assert ok.ok and ok.replaced_deleted == 2
    assert [r[0] for r in _rows(db)] == [stable_skill_id(M1, 'Go')]


def test_duplicate_skill_in_file_rejected(tmp_path):
    doc = _doc()
    doc['profiles'].append(dict(doc['profiles'][0], skill='rest  api'))
    report = import_skill_profiles(doc, db_path=tmp_path / 'f03.sqlite3', plane=_plane())
    assert not report.ok and any('trung' in e for e in report.errors)


def test_seed_demo_rows_in_db_are_ignored_in_live(tmp_path):
    db, plane = tmp_path / 'f03.sqlite3', _plane()
    import_skill_profiles(_doc(), db_path=db, plane=plane)
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO skill_profiles (skill_id, member_id, display_name, role, project_id, skill, level, "
                 "evidence_json, provenance, updated_at) VALUES ('sk-seed', ?, 'x', 'r', ?, 'Seed', 'EXPERT', '[]', "
                 "'seed_demo', '2026-11-01T00:00:00Z')", (M2, P))
    conn.commit()
    conn.close()
    store = _store(plane, skill_db_path=db)
    assert M2 not in store.skill_profiles and any('seed_demo' in l for l in store.limitations)


def test_template_file_matches_import_schema():
    from pathlib import Path
    tpl = json.loads((Path(__file__).resolve().parents[1] / 'docs' / 'templates'
                      / 'f03_skill_profiles.template.json').read_text(encoding='utf-8'))
    assert tpl['schema'] == 'taskmate.f03.skill_profiles/v1'
    assert set(tpl['profiles'][0]) == {'skill_id', 'member_id', 'skill', 'level', 'provenance', 'updated_at',
                                       'evidence'}


# ================================================================== B4 — workload chỉ từ dữ liệu có thật


def test_workload_breakdown_from_plane_without_invented_hours():
    plane = _plane()
    plane.add(5, 'Urgent fix', 'x', [M1], group='started', priority='urgent',
              due=(T0 + timedelta(days=2)).date())
    plane.add(6, 'Backlog item', 'y', [M1], group='backlog', priority='high')
    plane.add(7, 'Unknown state', 'z', [M1], group=None)
    store = _store(plane)
    extra = store.workload_extra[M1]
    assert extra['in_progress_count'] == 2 and extra['not_started_count'] == 1
    assert extra['unknown_state_count'] == 1
    assert extra['open_priority_counts'] == {'high': 1, 'medium': 1, 'urgent': 1}
    assert extra['nearest_open_due_date'] == (T0 + timedelta(days=2)).date().isoformat()
    assert 'remaining_hours' not in extra and 'capacity' not in extra
    from f03.recommend import build_member_bundle
    bundle, _, _ = build_member_bundle(store, P, store.members[M1], 'x', 3, 'fts')
    assert bundle.workload['unknown_state_count'] == 1 and bundle.remaining_hours is None


# ================================================================== Agent truyền phạm vi cache (run + actor)


def test_dispatcher_passes_cache_scope_only_to_scoped_recommender():
    from agent.tools import DispatchRequest, ToolDispatcher
    from tests.agent_doubles import FakeClock, FakePlaneRead, FakeRecommender

    clock = FakeClock()

    class Scoped(FakeRecommender):
        scopes = []

        def recommend_assignees_scoped(self, request, *, timeout_s, cache_scope):
            self.scopes.append(cache_scope)
            return self.recommend_assignees(request, timeout_s=timeout_s)
    rec = Scoped(clock)
    d = ToolDispatcher(plane=FakePlaneRead(clock), recommender=rec, clock=clock, max_attempts=1, read_timeout_s=5,
                       f03_timeout_s=45, retry_backoff_s=0)
    from shared.models import RecommendAssigneesInput as RI

    def build(args):
        return RI(action_id='a', project_id=args.project_id, request_id='q', work_item_draft=WorkItemDraft(title='t'))
    d.dispatch(DispatchRequest(tool_name='recommend_assignees', raw_args={'project_id': 'proj-web'},
                               session_user_id='u', call_id='c1', remaining_agent_ms=30000,
                               tool_calls_exhausted=False, cache_scope='run-1|u'), build_f03_input=build)
    assert Scoped.scopes == ['run-1|u']


# ================================================================== xuyên ngôn ngữ Việt → Anh (model e5 thật, tùy chọn)


@pytest.mark.skipif(os.getenv('TASKMATE_TEST_E5') != '1', reason='đặt TASKMATE_TEST_E5=1 để chạy với model e5 thật')
def test_cross_lingual_vietnamese_query_finds_english_history_with_real_e5(tmp_path, monkeypatch):
    monkeypatch.setenv('HF_HUB_OFFLINE', '1')
    from f03.index_sync import E5Embedder
    plane = FakePlane()
    plane.add(1, 'User Login & Authentication', 'JWT login and role-based access', [M1])
    plane.add(2, 'Develop Product Listing', 'Frontend product list page', [M1])
    plane.add(3, 'Develop Admin Dashboard', 'Admin dashboard with sales charts', [M1])
    plane.add(4, 'Integration Testing', 'End-to-end integration tests for checkout', [M1])
    emb = E5Embedder()
    emb.load()
    index = LiveIndex(tmp_path / 'f03', embedder=emb)
    store = _store(plane)
    assert index.sync(store, deadline=_deadline(120)).status == 'COMPLETE'
    # Tiếng Việt thuần, không dùng token tiếng Anh trong tài liệu (API/JWT/login/access)
    # để ca này đo semantic xuyên ngôn ngữ thay vì vô tình được FTS bắt trước.
    got = index.retrieve(P, M1, 'Xây dựng chức năng xác thực người dùng, đăng nhập và phân quyền',
                         expected_hashes=_expected(store, M1),
                         top_k=2)
    semantic = [e for e in got['evidence'] if e['source'] == 'semantic']
    assert semantic and semantic[0]['work_item_id'] == wid(1)
