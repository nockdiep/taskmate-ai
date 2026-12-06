"""V3.2 §6 — Local read model, Background Sync, CachedPlaneRead (Plane giả; không gọi Plane thật)."""
from __future__ import annotations

from datetime import timedelta

import pytest

from shared.models import ErrorCode
from sync.read_adapter import CachedPlaneRead
from sync.service import SyncService, backoff_for
from sync.store import SyncStore
from tests.agent_doubles import FakeClock, FakePlaneRead

WS = 'ws-test'
P = 'proj-web'


@pytest.fixture
def env(tmp_path):
    clock = FakeClock()
    plane = FakePlaneRead(clock, page_size=2)                 # nhiều trang → kiểm tra pagination
    store = SyncStore(tmp_path / 'sync.sqlite3')
    published = []
    svc = SyncService(store, plane, workspace=WS, project_ids=lambda: [P], now=clock.now,
                      on_published=lambda pid, gen: published.append((pid, gen)))
    yield clock, plane, store, svc, published
    store.close()


def test_full_sync_paginates_and_publishes_atomically(env):
    clock, plane, store, svc, published = env
    out = svc.sync_project(P, mode='FULL')
    assert out.status == 'PUBLISHED' and published == [(P, out.generation_id)]
    items, info = store.entities(WS, P, 'WORK_ITEM')
    live = plane.search_work_items(project_id=P, query=None, page_cursor=None, timeout_s=1)
    total = len(plane.data['work_items'][P]) if isinstance(plane.data.get('work_items'), dict) else None
    assert info['generation_id'] == out.generation_id and len(items) == out.entity_counts['WORK_ITEM'] > 2
    assert total is None or len(items) == total
    assert live.status in ('SUCCESS', 'INCOMPLETE')                # page_size=2 → service đã tự đọc các trang
    assert set(out.entity_counts) == {'MEMBER', 'WORK_ITEM', 'STATE', 'CYCLE', 'LABEL'}


def test_incomplete_read_keeps_old_snapshot_and_backs_off(env):
    clock, plane, store, svc, _ = env
    first = svc.sync_project(P, mode='FULL')
    plane.errors['list_members'] = [ErrorCode.TIMEOUT] * 4
    clock.advance(400)
    second = svc.sync_project(P, mode='FAST')
    assert second.status == 'FAILED' and second.error_code == 'INCOMPLETE_MEMBER'
    assert store.snapshot_info(WS, P)['generation_id'] == first.generation_id   # snapshot cũ vẫn active
    head = store.head(WS, P)
    assert head['failures'] == 1 and head['last_error_code'] == 'INCOMPLETE_MEMBER'
    assert svc.due(P, clock.now()) is None                                       # đang backoff 30s
    clock.advance(backoff_for(0) + 1)
    assert svc.due(P, clock.now()) in ('FAST', 'FULL')


def test_fast_sync_carries_over_static_kinds_and_full_after_reconcile_window(env):
    clock, plane, store, svc, _ = env
    svc.sync_project(P, mode='FULL')
    assert svc.due(P, clock.now()) is None
    clock.advance(301)
    assert svc.due(P, clock.now()) == 'FAST'
    fast = svc.sync_project(P, mode='FAST')
    assert fast.status == 'PUBLISHED' and set(fast.entity_counts) == {'MEMBER', 'WORK_ITEM'}
    states, _ = store.entities(WS, P, 'STATE')
    assert states                                                                # chép từ generation trước
    clock.advance(901)
    assert svc.due(P, clock.now()) == 'FULL'
    gens = [g['status'] for g in store.generations(WS, P)]
    assert gens.count('PUBLISHED') <= 2


def test_due_fast_sync_refreshes_items_after_full_metadata_failure(env):
    clock, plane, store, svc, published = env
    initial = svc.sync_project(P)
    assert initial.status == 'PUBLISHED'
    last_full = store.head(WS, P)['last_full_at']
    work_items = plane.data['work_items'][P]
    work_items.append({**work_items[0], 'work_item_id': 'new-item'})
    clock.advance(901)
    plane.errors['list_states'] = [ErrorCode.TIMEOUT] * 4
    [failed] = svc.run_cycle()
    assert (failed.mode, failed.error_code) == ('FULL', 'INCOMPLETE_STATE')
    assert svc.run_cycle() == [] and len(published) == 1
    clock.advance(backoff_for(0) + 1)
    [fresh] = svc.run_cycle()
    assert fresh.mode == 'FAST' and fresh.status == 'PUBLISHED'
    rows, _ = store.entities(WS, P, 'WORK_ITEM')
    assert any(row['work_item_id'] == 'new-item' for row in rows)
    assert published[-1] == (P, fresh.generation_id)
    assert store.head(WS, P)['last_full_at'] == last_full
    assert svc.due(P, clock.now()) == 'FULL'


def test_lease_fencing_blocks_second_worker(env):
    clock, plane, store, svc, _ = env
    other = SyncService(store, plane, workspace=WS, project_ids=lambda: [P], now=clock.now)
    assert svc.run_cycle()                                                       # svc giữ lease
    assert other.run_cycle() == []                                               # worker thứ 2 không chạy song song
    clock.advance(200)                                                           # lease hết hạn (TTL 120s)
    token = store.claim_lease(WS, 'sync', other.owner_id, clock.now(), 120)
    assert token == 2 and not store.lease_valid(WS, 'sync', svc.owner_id, 1, clock.now())


def test_interactive_busy_defers_sync(env):
    clock, plane, store, svc, _ = env
    svc.interactive_busy = lambda: True
    outs = svc.run_cycle()
    assert outs and all(o.status == 'SKIPPED' and o.error_code == 'INTERACTIVE_BUSY' for o in outs)
    assert plane.calls == []


def test_gateway_modes(env):
    clock, plane, store, svc, _ = env
    gw = CachedPlaneRead(plane, store, workspace=WS, now=clock.now)
    local = gw.with_mode('LOCAL')
    miss = local.list_members(project_id=P, timeout_s=5)
    assert miss.status == 'INCOMPLETE' and not miss.read_complete               # chưa có snapshot → abstain
    n0 = len(plane.calls)
    live = gw.list_members(project_id=P, timeout_s=5)                            # PREFER_LOCAL → live fallback
    assert len(plane.calls) == n0 + 1 and live.provenance != 'local_snapshot'
    svc.sync_project(P, mode='FULL')
    n1 = len(plane.calls)
    hit = gw.search_work_items(project_id=P, timeout_s=5)
    assert hit.status == 'SUCCESS' and hit.read_complete and hit.data.complete
    assert str(hit.provenance).startswith('local_snapshot') and len(plane.calls) == n1   # không gọi Plane
    title = hit.data.items[0].title
    q = gw.search_work_items(project_id=P, query=title[:5].upper(), timeout_s=5)
    assert q.data.items and all(title[:5].casefold() in i.title.casefold() or
                                title[:5].casefold() in (i.description or '').casefold() for i in q.data.items)
    gw.get_work_item(project_id=P, work_item_id=hit.data.items[0].work_item_id, timeout_s=5)
    gw.list_projects(actor_scope='u', timeout_s=5)
    assert len(plane.calls) == n1 + 2                                            # detail + projects luôn live
    clock.advance(601)                                                           # stale
    stale = gw.with_mode('LOCAL').list_members(project_id=P, timeout_s=5)
    assert stale.status == 'INCOMPLETE'
    assert gw.with_mode('LIVE_REQUIRED').list_states(project_id=P, timeout_s=5).provenance != 'local_snapshot'
    assert gw.stats['hit'] >= 2 and gw.stats['stale'] >= 1


def test_publish_rejects_non_staging_generation(tmp_path):
    store = SyncStore(tmp_path / 's.sqlite3')
    clock = FakeClock()
    gen = store.begin(WS, P, 'FULL', clock.now())
    store.publish(WS, P, gen, clock.now() + timedelta(seconds=1), page_count=1, full=True)
    with pytest.raises(ValueError):
        store.publish(WS, P, gen, clock.now(), page_count=1, full=True)
    with pytest.raises(ValueError):
        store.stage(WS, P, gen, 'MEMBER', [('m', '{}')], clock.now())
    store.close()


def test_expired_worker_cannot_publish(env, monkeypatch):
    clock, plane, store, svc, published = env
    original_stage = store.stage
    stolen = False

    def stage_and_steal(*args, **kwargs):
        nonlocal stolen
        result = original_stage(*args, **kwargs)
        if not stolen:
            stolen = True
            clock.advance(121)
            token = store.claim_lease(
                WS, 'sync', 'new-worker', clock.now(), 120
            )
            assert token is not None
        return result

    monkeypatch.setattr(store, 'stage', stage_and_steal)
    svc.run_cycle()

    assert store.snapshot_info(WS, P) is None
    assert published == []



def test_snapshot_generation_metadata_consistency(env):
    clock, plane, store, svc, _ = env

    first = svc.sync_project(P, mode='FULL')
    clock.advance(301)
    second = svc.sync_project(P, mode='FAST')

    items, info = store.entities(
        WS, P, 'WORK_ITEM',
        generation_id=first.generation_id
    )

    assert items
    assert info['generation_id'] == first.generation_id
    assert info['mode'] == 'FULL'
    assert store.snapshot_info(WS, P)['generation_id'] == second.generation_id



def test_fast_sync_preserves_static_data_timestamp(env):
    clock, plane, store, svc, _ = env

    svc.sync_project(P, mode='FULL')
    _, before = store.entities(WS, P, 'STATE')

    clock.advance(301)
    svc.sync_project(P, mode='FAST')

    _, after = store.entities(WS, P, 'STATE')
    _, members = store.entities(WS, P, 'MEMBER')

    assert after['observed_at'] == before['observed_at']
    assert members['observed_at'] > before['observed_at']



def test_fail_cannot_delete_published_snapshot(env):
    clock, plane, store, svc, _ = env

    out = svc.sync_project(P, mode='FULL')
    assert out.status == 'PUBLISHED'

    before, info_before = store.entities(
        WS, P, 'WORK_ITEM'
    )
    head_before = store.head(WS, P)

    assert before
    assert info_before is not None

    store.fail(
        WS, P, out.generation_id,
        info_before['observed_at'],
        error_code='LATE_FAILURE',
        backoff_s=30
    )

    after, info_after = store.entities(
        WS, P, 'WORK_ITEM'
    )

    assert after == before
    assert info_after == info_before
    assert store.head(WS, P) == head_before



def test_expired_worker_cannot_update_failure_head(env, monkeypatch):
    from runtime.wiring import PlaneReadSnapshotBridge
    from types import SimpleNamespace

    clock, plane, store, svc, _ = env

    first = svc.sync_project(P, mode='FULL')
    assert first.status == 'PUBLISHED'

    clock.advance(301)
    before = store.head(WS, P)

    def expired_read(self):
        clock.advance(121)
        token = store.claim_lease(
            WS, 'sync', 'new-worker', svc.now(), 120
        )
        assert token is not None
        return SimpleNamespace(complete=False)

    monkeypatch.setattr(
        PlaneReadSnapshotBridge,
        'list_members',
        expired_read
    )

    svc.run_cycle()

    assert store.head(WS, P) == before



def test_lease_token_increases_after_release(env):
    clock, plane, store, svc, _ = env

    first = store.claim_lease(
        WS, 'sync', 'worker-a', clock.now(), 120
    )

    store.release_lease(WS, 'sync', 'worker-a')

    second = store.claim_lease(
        WS, 'sync', 'worker-a', clock.now(), 120
    )

    assert second > first
    assert not store.lease_valid(
        WS, 'sync', 'worker-a', first, clock.now()
    )


def test_expired_lease_same_owner_gets_new_token(env):
    clock, plane, store, svc, _ = env

    first = store.claim_lease(
        WS, 'sync', 'worker-a', clock.now(), 120
    )

    clock.advance(121)

    second = store.claim_lease(
        WS, 'sync', 'worker-a', clock.now(), 120
    )

    assert second > first
    assert not store.lease_valid(
        WS, 'sync', 'worker-a', first, clock.now()
    )



def test_publish_keeps_active_generation_on_timestamp_tie(env):
    clock, plane, store, svc, _ = env

    now = clock.now()

    for _ in range(4):
        gen = store.begin(WS, P, 'FULL', now)

        store.stage(
            WS, P, gen, 'MEMBER',
            [('m1', '{}')], now
        )

        store.publish(
            WS, P, gen, now,
            page_count=1, full=True
        )

        info = store.snapshot_info(WS, P)

        assert info is not None
        assert info['generation_id'] == gen

        items, _ = store.entities(WS, P, 'MEMBER')
        assert items == [{}]

        generations = store.generations(WS, P)
        assert sum(
            g['status'] == 'PUBLISHED'
            for g in generations
        ) <= 2



def test_publish_rechecks_current_lease_time(env):
    clock, plane, store, svc, _ = env

    old_time = clock.now()
    token = store.claim_lease(
        WS, 'sync', svc.owner_id, old_time, 120
    )

    gen = store.begin(
        WS, P, 'FULL', old_time
    )

    clock.advance(121)

    with pytest.raises(ValueError, match='LEASE_LOST'):
        store.publish(
            WS, P, gen, old_time,
            page_count=1,
            full=True,
            owner_id=svc.owner_id,
            fencing_token=token,
            clock=clock.now
        )

    assert store.snapshot_info(WS, P) is None



def test_abandoned_staging_recovered_on_next_sync(env):
    clock, plane, store, svc, _ = env

    first = svc.sync_project(P, mode='FULL')
    assert first.status == 'PUBLISHED'

    abandoned = store.begin(WS, P, 'FULL', clock.now())
    store.stage(
        WS, P, abandoned, 'MEMBER',
        [('abandoned-member', '{}')], clock.now()
    )

    clock.advance(121)
    second = svc.sync_project(P, mode='FULL')
    assert second.status == 'PUBLISHED'

    gens = {
        g['generation_id']: g
        for g in store.generations(WS, P)
    }

    assert gens[abandoned]['status'] == 'FAILED'
    assert gens[first.generation_id]['status'] == 'PUBLISHED'
    assert store.snapshot_info(WS, P)['generation_id'] == second.generation_id


def test_carry_over_rolls_back_partial_copy(env):
    clock, plane, store, svc, _ = env

    first = svc.sync_project(P, mode='FULL')
    assert first.status == 'PUBLISHED'

    gen = store.begin(WS, P, 'FAST', clock.now())

    assert not store.carry_over(
        WS, P, gen, ('STATE', 'UNKNOWN_KIND')
    )

    assert store.carry_over(
        WS, P, gen, ('STATE',)
    )

    assert store.snapshot_info(WS, P)['generation_id'] == first.generation_id



def test_cache_rejects_future_timestamp(env):
    clock, plane, store, svc, _ = env
    assert svc.sync_project(P).status == 'PUBLISHED'

    gw = CachedPlaneRead(
        plane, store, workspace=WS,
        mode='LOCAL',
        now=lambda: clock.now() - timedelta(seconds=60)
    )

    result = gw.list_members(project_id=P, timeout_s=5)
    assert result.status == 'INCOMPLETE'
    assert not result.read_complete


def test_local_cursor_never_calls_plane(env):
    clock, plane, store, svc, _ = env

    gw = CachedPlaneRead(
        plane, store, workspace=WS,
        mode='LOCAL', now=clock.now
    )

    before = len(plane.calls)

    result = gw.list_members(
        project_id=P,
        page_cursor='test-cursor',
        timeout_s=5
    )

    assert result.status == 'INCOMPLETE'
    assert len(plane.calls) == before


def test_sync_stop_keeps_lease_while_thread_alive(env):
    from sync.service import SyncWorker
    from unittest.mock import Mock

    clock, plane, store, svc, _ = env

    token = store.claim_lease(
        WS, 'sync', svc.owner_id, clock.now(), 120
    )

    worker = SyncWorker(svc)
    worker._thread = Mock()
    worker._thread.is_alive.return_value = True

    assert worker.stop(timeout=0) is False
    assert store.lease_valid(
        WS, 'sync', svc.owner_id, token, clock.now()
    )

    worker._thread.is_alive.return_value = False

    assert worker.stop(timeout=0) is True
    assert not store.lease_valid(
        WS, 'sync', svc.owner_id, token, clock.now()
    )


def test_runtime_does_not_close_stores_while_worker_alive():
    from runtime.v3 import V3Services
    from unittest.mock import Mock

    worker = Mock()
    worker.stop.return_value = False

    store = Mock()
    alerts = Mock()

    v3 = V3Services(
        workspace=WS,
        sync_worker=worker,
        sync_store=store,
        alerts=alerts
    )

    with pytest.raises(
        RuntimeError, match='V3_WORKERS_STILL_RUNNING'
    ):
        v3.close()

    store.close.assert_not_called()
    alerts.close.assert_not_called()
    assert not v3.flags.get('_closed')

    worker.stop.return_value = True
    v3.close()

    store.close.assert_called_once()
    alerts.close.assert_called_once()



def test_sync_project_defers_when_chat_busy(env):
    clock, plane, store, svc, _ = env
    svc.interactive_busy = lambda: True

    before = len(plane.calls)
    result = svc.sync_project(P)

    assert result.status == 'SKIPPED'
    assert result.error_code == 'INTERACTIVE_BUSY'
    assert len(plane.calls) == before
    assert store.snapshot_info(WS, P) is None
