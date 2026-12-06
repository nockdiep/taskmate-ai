"""Background Sync (V3.2 §6): Plane READ → validate → SQLite generation → publish nguyên tử.

- FAST (mặc định mỗi 300s): đọc lại MEMBER + WORK_ITEM đầy đủ; STATE/CYCLE/LABEL chép từ generation đang active.
- FULL (mỗi 900s, hoặc khi chưa có snapshot): đọc lại mọi kind. Vì generation mới luôn được dựng từ lần đọc ĐẦY ĐỦ,
  entity bị xóa trên Plane chỉ biến mất khi nguồn đầy đủ xác nhận vắng mặt; đọc thiếu trang → FAILED, giữ snapshot cũ.
- Tối đa `concurrency` (3) project song song; một project chỉ sync một lần tại một thời điểm.
- Lỗi → backoff 30s → 300s (lũy thừa 2). Ưu tiên chat: khi `interactive_busy()` đúng, không khởi động project mới.
- Lease theo workspace (fencing): hai worker cùng workspace không chạy song song.
- Không gọi mạng trong transaction SQLite. Chỉ dùng PlaneReadPort (READ), không có credential ghi.
"""
from __future__ import annotations

import logging
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from sync.store import SyncStore

logger = logging.getLogger(__name__)

POLL_S = 60.0
FULL_RECONCILE_S = 900.0
CONCURRENCY = 3
BACKOFF_MIN_S = 30.0
BACKOFF_MAX_S = 300.0
LEASE_TTL_S = 120.0
FAST_KINDS = ('MEMBER', 'WORK_ITEM')
CARRY_KINDS = ('STATE', 'CYCLE', 'LABEL')
FULL_ONLY_ERRORS = {f'INCOMPLETE_{kind}' for kind in CARRY_KINDS}
_READERS = {'MEMBER': 'list_members', 'WORK_ITEM': 'search_work_items', 'STATE': 'list_states',
            'CYCLE': 'list_cycles', 'LABEL': 'list_labels'}
_ID = {'MEMBER': 'member_id', 'WORK_ITEM': 'work_item_id'}


@dataclass
class SyncOutcome:
    project_id: str
    status: str                     # PUBLISHED | FAILED | SKIPPED
    mode: str
    generation_id: str | None = None
    duration_ms: int = 0
    entity_counts: dict[str, int] = field(default_factory=dict)
    error_code: str | None = None


def backoff_for(failures: int) -> float:
    return min(BACKOFF_MAX_S, BACKOFF_MIN_S * (2 ** max(0, failures)))


class SyncService:
    def __init__(self, store: SyncStore, plane: Any, *, workspace: str, project_ids: Callable[[], Iterable[str]],
                 now: Callable[[], datetime] | None = None, poll_s: float = POLL_S,
                 full_reconcile_s: float = FULL_RECONCILE_S, concurrency: int = CONCURRENCY,
                 read_timeout_s: float = 20.0, interactive_busy: Callable[[], bool] | None = None,
                 on_published: Callable[[str, str], None] | None = None):
        self.store = store
        self.plane = plane
        self.workspace = workspace
        self.project_ids = project_ids
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.poll_s = poll_s
        self.full_reconcile_s = full_reconcile_s
        self.concurrency = max(1, min(CONCURRENCY, concurrency))
        self.read_timeout_s = read_timeout_s
        self.interactive_busy = interactive_busy or (lambda: False)
        self.on_published = on_published
        self.owner_id = f'sync-{uuid.uuid4().hex[:12]}'
        self._running: set[str] = set()
        self._guard = threading.Lock()
        self.metrics: dict[str, Any] = {'cycles': 0, 'published': 0, 'failed': 0, 'skipped_busy': 0, 'last': []}

    # ------------------------------------------------------------------ một project

    def sync_project(self, project_id: str, *,
                     mode: str = 'FULL',
                     fencing_token: int | None = None) -> SyncOutcome:
        from runtime.wiring import PlaneReadSnapshotBridge

        with self._guard:
            if project_id in self._running:
                return SyncOutcome(project_id, 'SKIPPED', mode, error_code='ALREADY_RUNNING')
            self._running.add(project_id)
        t0 = time.monotonic()
        gen = None
        try:
            if self.interactive_busy():
                return SyncOutcome(
                    project_id, 'SKIPPED', mode,
                    error_code='INTERACTIVE_BUSY'
                )
            if fencing_token is None:
                fencing_token = self.store.claim_lease(
                    self.workspace, 'sync', self.owner_id,
                    self.now(), LEASE_TTL_S
                )
                if fencing_token is None:
                    return SyncOutcome(
                        project_id, 'SKIPPED', mode,
                        error_code='LEASE_BUSY'
                    )
            fence = dict(
                owner_id=self.owner_id,
                fencing_token=fencing_token,
                clock=self.now
            )
            head = self.store.head(self.workspace, project_id) or {}
            if mode == 'FAST' and not head.get('active_generation_id'):
                mode = 'FULL'
            kinds = list(_READERS) if mode == 'FULL' else list(FAST_KINDS)
            bridge = PlaneReadSnapshotBridge(self.plane, project_id, timeout_s=self.read_timeout_s)
            pages: dict[str, Any] = {}
            for kind in kinds:                       # đọc mạng TRƯỚC, không trong transaction
                page = getattr(bridge, _READERS[kind])()
                if not page.complete:
                    return self._fail(project_id, mode, t0, f'INCOMPLETE_{kind}', head, fence=fence)
                pages[kind] = page
            now = self.now()
            gen = self.store.begin(self.workspace, project_id, mode, now, **fence)
            counts: dict[str, int] = {}
            for kind, page in pages.items():
                id_field = _ID.get(kind, 'id')
                rows = []
                for item in page.items:
                    if getattr(item, 'project_id', project_id) != project_id:
                        self.store.fail(self.workspace, project_id, gen, now, error_code='SCOPE_MISMATCH',
                                        backoff_s=backoff_for(int(head.get('failures') or 0)), **fence)
                        return SyncOutcome(project_id, 'FAILED', mode, gen, error_code='SCOPE_MISMATCH')
                    rows.append((getattr(item, id_field), item.model_dump_json()))
                if len({r[0] for r in rows}) != len(rows):
                    self.store.fail(self.workspace, project_id, gen, now, error_code=f'DUPLICATE_{kind}',
                                    backoff_s=backoff_for(int(head.get('failures') or 0)), **fence)
                    return SyncOutcome(project_id, 'FAILED', mode, gen, error_code=f'DUPLICATE_{kind}')
                counts[kind] = self.store.stage(self.workspace, project_id, gen, kind, rows, page.fetched_at)
            if mode == 'FAST' and not self.store.carry_over(self.workspace, project_id, gen, CARRY_KINDS):
                self.store.fail(self.workspace, project_id, gen, now, error_code='NO_BASE_SNAPSHOT', backoff_s=0, **fence)
                return SyncOutcome(project_id, 'FAILED', mode, gen, error_code='NO_BASE_SNAPSHOT')
            try:
                self.store.publish(
                    self.workspace, project_id, gen, self.now(),
                    page_count=len(pages),
                    full=mode == 'FULL',
                    owner_id=self.owner_id if fencing_token is not None else None,
                    fencing_token=fencing_token,
                    clock=self.now
                )
            except ValueError as exc:
                if str(exc) != 'LEASE_LOST':
                    raise
                return SyncOutcome(
                    project_id, 'SKIPPED', mode, gen,
                    error_code='LEASE_LOST'
                )
            self.metrics['published'] += 1
            out = SyncOutcome(project_id, 'PUBLISHED', mode, gen, int((time.monotonic() - t0) * 1000), counts)
            if self.on_published is not None:
                try:
                    self.on_published(project_id, gen)
                except Exception:  # noqa: BLE001 — listener lỗi không làm hỏng snapshot đã publish
                    logger.exception('on_published listener failed')
            return out
        except Exception as exc:  # noqa: BLE001 — lỗi đọc: giữ snapshot cũ, backoff
            if isinstance(exc, ValueError) and str(exc) == 'LEASE_LOST':
                return SyncOutcome(
                    project_id, 'SKIPPED', mode,
                    error_code='LEASE_LOST'
                )
            logger.warning('sync %s failed: %s', project_id, type(exc).__name__)
            if fencing_token is None:
                return SyncOutcome(
                    project_id, 'FAILED', mode,
                    error_code=type(exc).__name__.upper()[:40]
                )
            try:
                return self._fail(
                    project_id, mode, t0,
                    type(exc).__name__.upper()[:40],
                    self.store.head(self.workspace, project_id) or {},
                    fence=dict(
                        owner_id=self.owner_id,
                        fencing_token=fencing_token,
                        clock=self.now
                    )
                )
            except ValueError as lease_exc:
                if str(lease_exc) != 'LEASE_LOST':
                    raise
                return SyncOutcome(
                    project_id, 'SKIPPED', mode,
                    error_code='LEASE_LOST'
                )
        finally:
            try:
                if gen is not None:
                    self.store.discard_staging(
                        self.workspace, project_id, gen, self.now()
                    )
            except Exception:
                logger.exception('staging cleanup failed')
            finally:
                with self._guard:
                    self._running.discard(project_id)

    def _fail(self, project_id: str, mode: str, t0: float, code: str, head: dict, *, fence: dict) -> SyncOutcome:
        now = self.now()
        gen = self.store.begin(self.workspace, project_id, mode, now, **fence)
        self.store.fail(self.workspace, project_id, gen, now, error_code=code,
                        backoff_s=backoff_for(int(head.get('failures') or 0)), **fence)
        self.metrics['failed'] += 1
        return SyncOutcome(project_id, 'FAILED', mode, gen, int((time.monotonic() - t0) * 1000), error_code=code)

    # ------------------------------------------------------------------ chu kỳ

    def due(self, project_id: str, now: datetime) -> str | None:
        """'FULL' | 'FAST' nếu tới hạn, None nếu chưa (hoặc đang backoff)."""
        head = self.store.head(self.workspace, project_id)
        if not head or not head.get('active_generation_id'):
            nxt = head.get('next_attempt_at') if head else None
            return 'FULL' if not nxt or datetime.fromisoformat(nxt) <= now else None
        if head.get('next_attempt_at') and datetime.fromisoformat(head['next_attempt_at']) > now:
            return None
        last = head.get('last_success_at')
        fast_due = not last or (now - datetime.fromisoformat(last)).total_seconds() >= self.poll_s
        # After backoff, a static metadata failure must not keep delaying already-due Work Items.
        # FAST still verifies both dynamic kinds and leaves last_full_at due for reconciliation.
        if fast_due and head.get('last_error_code') in FULL_ONLY_ERRORS:
            return 'FAST'
        last_full = head.get('last_full_at')
        if not last_full or (now - datetime.fromisoformat(last_full)).total_seconds() >= self.full_reconcile_s:
            return 'FULL'
        if fast_due:
            return 'FAST'
        return None

    def run_cycle(self) -> list[SyncOutcome]:
        now = self.now()
        token = self.store.claim_lease(self.workspace, 'sync', self.owner_id, now, LEASE_TTL_S)
        if token is None:
            return []
        self.metrics['cycles'] += 1
        work = [(pid, mode) for pid in sorted(set(self.project_ids())) if (mode := self.due(pid, now))]
        if not work:
            return []
        if self.interactive_busy():
            self.metrics['skipped_busy'] += 1
            return [SyncOutcome(pid, 'SKIPPED', mode, error_code='INTERACTIVE_BUSY') for pid, mode in work]
        with ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix='plane-sync') as pool:
             outs = list(pool.map(
                lambda w: self.sync_project(
                    w[0], mode=w[1], fencing_token=token
                ),
                work
            ))
        if not self.store.lease_valid(self.workspace, 'sync', self.owner_id, token, self.now()):
            logger.warning('sync lease lost during cycle (fencing %s)', token)
        self.metrics['last'] = [o.__dict__ for o in outs]
        return outs


class SyncWorker:
    """Thread nền chạy SyncService.run_cycle theo chu kỳ (tick ngắn để phản ứng nhanh với backoff/due)."""

    def __init__(self, service: SyncService, *, tick_s: float = 15.0):
        self.service = service
        self.tick_s = tick_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._loop, name='taskmate-sync', daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.service.run_cycle()
            except Exception:  # noqa: BLE001
                logger.exception('sync cycle failed')
            self._stop.wait(self.tick_s)

    def stop(self, timeout: float = 5.0) -> bool:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                return False
        self.service.store.release_lease(
            self.service.workspace, 'sync', self.service.owner_id
        )
        return True
