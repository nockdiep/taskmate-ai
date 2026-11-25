"""Tổng hợp tình trạng dự án cho Dashboard / trang chi tiết dự án (chỉ đọc, không gọi Plane).

Đầu vào là `WorkItemsView` (ảnh đọc READ của một project). Không bịa dữ liệu Plane không có:
- Trạng thái dự án SUY RA từ state group của Work Item (Plane không có trạng thái "tạm dừng" cho project);
- Thời hạn dự án = due date muộn nhất của Work Item chưa hủy (Plane cycle trong contract không mang ngày);
- Xu hướng tiến độ chỉ vẽ từ ảnh chụp do TaskMate tự lưu mỗi ngày (`ProjectHistoryStore`).
"""
from __future__ import annotations

import os
import sqlite3
import threading
import unicodedata
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from shared.models import BUSINESS_TIMEZONE, WorkItemSummary
from ui.demo_backend.service import WorkItemsView

GROUPS = ('completed', 'started', 'unstarted', 'backlog', 'cancelled')
GROUP_LABEL = {'completed': 'Hoàn thành', 'started': 'Đang thực hiện', 'unstarted': 'Chưa bắt đầu',
               'backlog': 'Backlog', 'cancelled': 'Đã hủy'}
GROUP_COLOR = {'completed': '#22A06B', 'started': '#2563EB', 'unstarted': '#93C5FD', 'backlog': '#F59E0B',
               'cancelled': '#CBD5E1'}
OPEN_GROUPS = ('backlog', 'unstarted', 'started')

# Trạng thái dự án (suy ra) → (nhãn, tone badge)
STATUS = {
    'in_progress': ('Đang thực hiện', 'blue'),
    'done': ('Đã hoàn thành', 'green'),
    'paused': ('Chưa bắt đầu', 'gray'),
    'not_started': ('Chưa bắt đầu', 'gray'),
    'cancelled': ('Đã hủy', 'gray'),
    'empty': ('Chưa có công việc', 'gray'),
    'unknown': ('Chưa xác định', 'violet'),
}
STATUS_RULES = ('Đang thực hiện: có Work Item ở nhóm started, hoặc đã có việc hoàn thành và còn việc Todo. '
                'Chưa bắt đầu: không có việc đang làm và mọi việc còn mở đều nằm ở Backlog. '
                'Đã hoàn thành: mọi Work Item đã xong/hủy và có ít nhất một việc hoàn thành.')

# Tên state phổ biến → group (chỉ dùng khi nguồn READ không mang state_group, vd. Plane MOCK của bản demo).
_NAME_GROUP = {
    'backlog': 'backlog', 'todo': 'unstarted', 'to do': 'unstarted', 'unstarted': 'unstarted', 'open': 'unstarted',
    'in progress': 'started', 'doing': 'started', 'in review': 'started', 'review': 'started', 'started': 'started',
    'done': 'completed', 'completed': 'completed', 'closed': 'completed',
    'cancelled': 'cancelled', 'canceled': 'cancelled',
}


def _norm(text: str) -> str:
    return ' '.join(unicodedata.normalize('NFKC', text or '').lower().replace('-', ' ').replace('_', ' ').split())


def business_today(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(BUSINESS_TIMEZONE).date()


def today_clock() -> date:
    """Ngày hiện tại theo múi giờ nghiệp vụ; tách riêng để UI có thể thay clock khi kiểm thử."""
    return business_today()


def item_group(item: WorkItemSummary, state_names: dict[str, str], view: WorkItemsView) -> str | None:
    """Nhóm trạng thái của một Work Item; None nếu không xác định được (KHÔNG đoán open/closed)."""
    if item.state_group:
        return item.state_group
    name = _norm(state_names.get(item.state_id or '', ''))
    if name in _NAME_GROUP:
        return _NAME_GROUP[name]
    if view.done_states_known and item.state_id in view.done_state_ids:
        return 'completed'
    return None


def upcoming_due(view: WorkItemsView, project_id: str, today: date, days: int = 7) -> list[WorkItemSummary]:
    """Work Item còn mở, có hạn không muộn hơn `today + days`; quá hạn xếp trước theo hạn cũ nhất."""
    if days < 0:
        raise ValueError('days phải lớn hơn hoặc bằng 0')
    if view.actor.project_id != project_id:
        return []
    cutoff = today + timedelta(days=days)
    state_names = dict(view.states)
    items = [
        item for item in view.items
        if item.project_id == project_id
        and item.due_date is not None
        and item.due_date <= cutoff
        and item_group(item, state_names, view) in OPEN_GROUPS
    ]
    return sorted(items, key=lambda item: (item.due_date, item.title.casefold(), item.work_item_id))


@dataclass(frozen=True)
class CycleStat:
    cycle_id: str
    name: str
    total: int
    completed: int

    @property
    def ratio(self) -> float:
        return self.completed / self.total if self.total else 0.0


@dataclass(frozen=True)
class DueItem:
    work_item_id: str
    title: str
    due_date: date
    days_left: int
    group: str | None


@dataclass(frozen=True)
class MemberLoad:
    member_id: str
    name: str
    open_count: int
    overdue: int
    completed: int


@dataclass(frozen=True)
class ProjectOverview:
    project_id: str
    name: str
    total: int
    counts: dict[str, int]
    unknown: int
    progress: float | None          # 0..1 (hoàn thành / tổng không tính việc hủy); None khi không có dữ liệu
    status: str
    deadline: date | None
    next_due: date | None
    overdue: int
    read_complete: bool
    provenance: str
    fetched_at: datetime
    today: date
    cycles: list[CycleStat] = field(default_factory=list)
    upcoming: list[DueItem] = field(default_factory=list)
    members: list[MemberLoad] = field(default_factory=list)
    groups: dict[str, str | None] = field(default_factory=dict)   # work_item_id -> group

    @property
    def status_label(self) -> str:
        return STATUS[self.status][0]

    @property
    def status_tone(self) -> str:
        return STATUS[self.status][1]

    @property
    def open_count(self) -> int:
        return sum(self.counts[g] for g in OPEN_GROUPS)

    @property
    def percent(self) -> int:
        return round((self.progress or 0.0) * 100)

    @property
    def days_to_deadline(self) -> int | None:
        return (self.deadline - self.today).days if self.deadline else None


def project_status(counts: dict[str, int], total: int, unknown: int) -> str:
    if total == 0:
        return 'empty'
    if unknown == total:
        return 'unknown'
    open_ = counts['backlog'] + counts['unstarted'] + counts['started']
    if counts['started']:
        return 'in_progress'
    if open_ == 0 and unknown == 0:
        return 'done' if counts['completed'] else 'cancelled'
    if open_ and counts['backlog'] == open_:
        return 'paused'
    if counts['completed']:
        return 'in_progress'
    return 'not_started' if open_ else 'unknown'


def build_overview(view: WorkItemsView, *, today: date | None = None) -> ProjectOverview:
    today = today or business_today()
    state_names = dict(view.states)
    counts = {g: 0 for g in GROUPS}
    unknown = 0
    groups: dict[str, str | None] = {}
    for item in view.items:
        g = item_group(item, state_names, view)
        groups[item.work_item_id] = g
        if g is None:
            unknown += 1
        else:
            counts[g] += 1
    total = len(view.items)
    denom = total - counts['cancelled']
    progress = counts['completed'] / denom if denom > 0 else None

    def is_open(item: WorkItemSummary) -> bool:
        return groups[item.work_item_id] in OPEN_GROUPS

    live_items = [i for i in view.items if groups[i.work_item_id] != 'cancelled']
    dues = [i.due_date for i in live_items if i.due_date]
    open_dues = sorted((i for i in view.items if is_open(i) and i.due_date), key=lambda i: i.due_date)
    upcoming = [DueItem(i.work_item_id, i.title, i.due_date, (i.due_date - today).days, groups[i.work_item_id])
                for i in open_dues]

    cycle_names = dict(view.cycles)
    per_cycle: dict[str, list[int]] = {}
    for item in live_items:
        if item.cycle_id:
            bucket = per_cycle.setdefault(item.cycle_id, [0, 0])
            bucket[0] += 1
            bucket[1] += groups[item.work_item_id] == 'completed'
    order = {cid: n for n, (cid, _) in enumerate(view.cycles)}
    cycles = [CycleStat(cid, cycle_names.get(cid, cid), t, c)
              for cid, (t, c) in sorted(per_cycle.items(), key=lambda kv: (order.get(kv[0], 1 << 30), kv[0]))]

    loads: dict[str, list[int]] = {}
    for item in live_items:
        for m in item.assignee_ids:
            row = loads.setdefault(m, [0, 0, 0])
            if is_open(item):
                row[0] += 1
                row[1] += bool(item.due_date and item.due_date < today)
            elif groups[item.work_item_id] == 'completed':
                row[2] += 1
    members = sorted((MemberLoad(m, view.members.get(m, m), *row) for m, row in loads.items()),
                     key=lambda x: (-x.open_count, x.name))

    return ProjectOverview(
        project_id=view.actor.project_id, name=view.actor.project_name, total=total, counts=counts, unknown=unknown,
        progress=progress, status=project_status(counts, total, unknown), deadline=max(dues) if dues else None,
        next_due=next((d.due_date for d in upcoming if d.days_left >= 0), None),
        overdue=sum(1 for d in upcoming if d.days_left < 0), read_complete=view.read_complete,
        provenance=view.provenance, fetched_at=view.fetched_at, today=today, cycles=cycles, upcoming=upcoming,
        members=members, groups=groups)


def portfolio_counts(overviews: Iterable[ProjectOverview]) -> dict[str, int]:
    out = {k: 0 for k in STATUS}
    for o in overviews:
        out[o.status] += 1
    return out


# ----------------------------------------------------------------------------- lịch sử tiến độ (snapshot hằng ngày)

@dataclass(frozen=True)
class ProgressPoint:
    day: date
    total: int
    completed: int

    @property
    def ratio(self) -> float:
        return self.completed / self.total if self.total else 0.0


class ProjectHistoryStore:
    """Ảnh chụp tiến độ mỗi ngày/project (SQLite cục bộ). Best-effort: lỗi I/O không làm hỏng trang."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=2.0)
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            conn.execute('CREATE TABLE IF NOT EXISTS project_progress (project_id TEXT NOT NULL, day TEXT NOT NULL, '
                         'total INTEGER NOT NULL, completed INTEGER NOT NULL, cancelled INTEGER NOT NULL, '
                         'PRIMARY KEY (project_id, day))')
            self._ready = True
        return conn

    def record(self, overviews: Iterable[ProjectOverview]) -> None:
        """Chỉ ghi ảnh đọc ĐẦY ĐỦ (read_complete) — ảnh thiếu trang không được dùng để vẽ xu hướng."""
        rows = [(o.project_id, o.today.isoformat(), o.total, o.counts['completed'], o.counts['cancelled'])
                for o in overviews if o.read_complete and o.unknown == 0]
        if not rows:
            return
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with closing(self._connect()) as conn, conn:
                    conn.executemany('INSERT INTO project_progress VALUES (?, ?, ?, ?, ?) ON CONFLICT(project_id, day) '
                                     'DO UPDATE SET total=excluded.total, completed=excluded.completed, '
                                     'cancelled=excluded.cancelled', rows)
        except (sqlite3.Error, OSError):
            return

    def series(self, project_ids: Iterable[str], *, days: int = 30, today: date | None = None) -> list[ProgressPoint]:
        """Tổng (theo ngày) của các project được chọn; chỉ ngày mà MỌI project đều có ảnh chụp."""
        ids = sorted(set(project_ids))
        if not ids:
            return []
        start = (today or business_today()) - timedelta(days=days - 1)
        marks = ','.join('?' * len(ids))
        try:
            with self._lock, closing(self._connect()) as conn:
                rows = conn.execute(
                    f'SELECT day, SUM(total - cancelled), SUM(completed), COUNT(*) FROM project_progress '
                    f'WHERE project_id IN ({marks}) AND day >= ? GROUP BY day ORDER BY day',
                    [*ids, start.isoformat()]).fetchall()
        except (sqlite3.Error, OSError):
            return []
        return [ProgressPoint(date.fromisoformat(day), int(total), int(done))
                for day, total, done, n in rows if n == len(ids)]


_STORES: dict[str, ProjectHistoryStore] = {}
_STORES_LOCK = threading.Lock()


def history_store() -> ProjectHistoryStore | None:
    """Kho lịch sử dùng chung trong process. TASKMATE_UI_HISTORY=off để tắt (vd. khi chạy test)."""
    if (os.getenv('TASKMATE_UI_HISTORY') or 'on').strip().lower() in {'off', '0', 'false', 'no'}:
        return None
    path = str(Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent') / 'project_history.sqlite3')
    with _STORES_LOCK:
        return _STORES.setdefault(path, ProjectHistoryStore(path))
