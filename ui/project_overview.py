"""Tổng hợp tình trạng dự án cho Dashboard (CHỈ ĐỌC, không gọi Plane, không ghi gì).

Đầu vào là `WorkItemsView` đã đọc qua adapter READ của đúng một project. Không bịa dữ liệu:
- Nhóm trạng thái lấy từ `state_group` của Work Item (hoặc tập state "done" đã biết); không đoán theo tên state —
  không xác định được → đếm riêng là "không xác định", không quy về nhóm nào;
- Trạng thái dự án SUY RA từ các nhóm đó (Plane không có trạng thái dự án trong contract);
- Thời hạn dự án = due date muộn nhất của Work Item chưa hủy;
- Đọc thiếu (`read_complete=False`) được giữ nguyên trong kết quả để UI ghi rõ mức độ đầy đủ;
- Không lưu ảnh chụp tiến độ, không vẽ xu hướng (chưa có dữ liệu lịch sử thật).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Iterable

from shared.models import BUSINESS_TIMEZONE, WorkItemSummary
from ui.demo_backend.service import WorkItemsView

GROUPS = ('completed', 'started', 'unstarted', 'backlog', 'cancelled')
GROUP_LABEL = {'completed': 'Hoàn thành', 'started': 'Đang thực hiện', 'unstarted': 'Chưa bắt đầu',
               'backlog': 'Backlog', 'cancelled': 'Đã hủy'}
GROUP_COLOR = {'completed': '#22A06B', 'started': '#2563EB', 'unstarted': '#93C5FD', 'backlog': '#F59E0B',
               'cancelled': '#CBD5E1'}
UNKNOWN_COLOR = '#A78BFA'
OPEN_GROUPS = ('backlog', 'unstarted', 'started')

# Trạng thái dự án (suy ra) → (nhãn, tone badge của ui.views.ui_kit)
STATUS = {
    'in_progress': ('Đang thực hiện', 'blue'),
    'done': ('Đã hoàn thành', 'green'),
    'paused': ('Chưa bắt đầu', 'gray'),
    'not_started': ('Chưa bắt đầu', 'gray'),
    'cancelled': ('Đã hủy', 'gray'),
    'empty': ('Chưa có công việc', 'gray'),
    'unknown': ('Chưa xác định', 'violet'),
}
STATUS_RULES = ('Đang thực hiện: có Work Item ở nhóm started, hoặc đã có việc hoàn thành và còn việc chưa xong. '
                'Chưa bắt đầu: không có việc đang làm và mọi việc còn mở đều ở Backlog/Todo. '
                'Đã hoàn thành: mọi Work Item đã xong/hủy và có ít nhất một việc hoàn thành.')


def business_today(now: datetime | None = None) -> date:
    return (now or datetime.now(timezone.utc)).astimezone(BUSINESS_TIMEZONE).date()


def item_group(item: WorkItemSummary, view: WorkItemsView) -> str | None:
    """Nhóm trạng thái của một Work Item; None nếu không xác định được (KHÔNG đoán open/closed)."""
    if item.state_group in GROUPS:
        return item.state_group
    if view.done_states_known and item.state_id in view.done_state_ids:
        return 'completed'
    return None


@dataclass(frozen=True)
class CycleStat:
    cycle_id: str
    name: str
    total: int
    completed: int


@dataclass(frozen=True)
class DueItem:
    work_item_id: str
    title: str
    due_date: date
    days_left: int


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
    progress: float | None          # hoàn thành / (tổng − hủy); None khi không xác định được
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
    def data_state(self) -> str:
        """COMPLETE | PARTIAL | UNAVAILABLE | EMPTY — cùng quy ước với Dashboard dự án."""
        if not self.read_complete:
            return 'UNAVAILABLE' if self.total == 0 else 'PARTIAL'
        return 'EMPTY' if self.total == 0 else 'COMPLETE'


def project_status(counts: dict[str, int], total: int, unknown: int) -> str:
    if total == 0:
        return 'empty'
    if unknown:
        return 'unknown' if unknown == total else _known_status(counts, partial=True)
    return _known_status(counts, partial=False)


def _known_status(counts: dict[str, int], *, partial: bool) -> str:
    open_ = counts['backlog'] + counts['unstarted'] + counts['started']
    if counts['started']:
        return 'in_progress'
    if open_ == 0:
        if partial:
            return 'unknown'              # còn việc không xác định → không kết luận "đã hoàn thành"
        return 'done' if counts['completed'] else 'cancelled'
    if counts['completed']:
        return 'in_progress'
    return 'not_started'


# Bộ lọc Work Items khi bấm thẻ thống kê Dashboard: CÙNG định nghĩa với build_overview (item_group + hạn so với hôm nay)
# trên CÙNG bản đọc → số trên thẻ khớp số dòng sau khi lọc. 'open'/'closed'/'unassigned' giữ cho liên kết cũ.
SCOPE_LABELS = {
    'all': 'Tất cả công việc', 'completed': 'Hoàn thành', 'started': 'Đang thực hiện', 'cancelled': 'Đã hủy',
    'overdue': 'Đang mở và quá hạn', 'unstarted': 'Chưa bắt đầu', 'backlog': 'Backlog',
    'open': 'Đang mở', 'closed': 'Hoàn thành', 'unassigned': 'Đang mở và chưa phân công',
}


def scope_matches(item: WorkItemSummary, scope: str, view: WorkItemsView, today: date) -> bool:
    """Work Item có thuộc phạm vi thẻ thống kê không. Nhóm trạng thái không xác định → không thuộc phạm vi nhóm nào
    (như build_overview không đếm vào nhóm nào), chỉ thuộc 'all'."""
    if scope in ('all', '') or scope not in SCOPE_LABELS:
        return True
    group = item_group(item, view)
    # Nguồn chỉ biết tập state "đã xong" (done_states_known, không có state_group): không thuộc tập đó = chắc chắn
    # chưa xong → tính là đang mở (như logic lọc trước đây); không biết gì → không kết luận đang mở.
    is_open = group in OPEN_GROUPS or (group is None and view.done_states_known)
    if scope in GROUPS:
        return group == scope
    if scope == 'closed':
        return group == 'completed'
    if scope == 'open':
        return is_open
    if scope == 'overdue':
        return is_open and item.due_date is not None and item.due_date < today
    if scope == 'unassigned':
        return is_open and not item.assignee_ids
    return True


def build_overview(view: WorkItemsView, *, today: date | None = None) -> ProjectOverview:
    today = today or business_today()
    project_id = view.actor.project_id
    items = [i for i in view.items if i.project_id == project_id]   # chỉ Work Item của đúng project
    counts = {g: 0 for g in GROUPS}
    unknown = 0
    groups: dict[str, str | None] = {}
    for item in items:
        g = item_group(item, view)
        groups[item.work_item_id] = g
        if g is None:
            unknown += 1
        else:
            counts[g] += 1
    total = len(items)
    denom = total - counts['cancelled']
    progress = counts['completed'] / denom if denom > 0 and unknown == 0 and view.read_complete else None

    live_items = [i for i in items if groups[i.work_item_id] != 'cancelled']
    dues = [i.due_date for i in live_items if i.due_date]
    open_dues = sorted((i for i in items if groups[i.work_item_id] in OPEN_GROUPS and i.due_date),
                       key=lambda i: (i.due_date, i.title.casefold(), i.work_item_id))
    upcoming = [DueItem(i.work_item_id, i.title, i.due_date, (i.due_date - today).days) for i in open_dues]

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
            if groups[item.work_item_id] in OPEN_GROUPS:
                row[0] += 1
                row[1] += bool(item.due_date and item.due_date < today)
            elif groups[item.work_item_id] == 'completed':
                row[2] += 1
    members = sorted((MemberLoad(m, view.members.get(m, m), *row) for m, row in loads.items()),
                     key=lambda x: (-x.open_count, x.name))

    return ProjectOverview(
        project_id=project_id, name=view.actor.project_name, total=total, counts=counts, unknown=unknown,
        progress=progress, status=project_status(counts, total, unknown), deadline=max(dues) if dues else None,
        next_due=next((d.due_date for d in upcoming if d.days_left >= 0), None),
        overdue=sum(1 for d in upcoming if d.days_left < 0), read_complete=view.read_complete,
        provenance=view.provenance, fetched_at=view.fetched_at, today=today, cycles=cycles, upcoming=upcoming,
        members=members)


def upcoming_due(overview: ProjectOverview, days: int = 7) -> list[DueItem]:
    """Việc còn mở có hạn ≤ hôm nay + `days` (gồm cả việc đã quá hạn), hạn cũ nhất trước."""
    if days < 0:
        raise ValueError('days phải lớn hơn hoặc bằng 0')
    cutoff = overview.today + timedelta(days=days)
    return [d for d in overview.upcoming if d.due_date <= cutoff]


def portfolio_counts(overviews: Iterable[ProjectOverview]) -> dict[str, int]:
    out = {k: 0 for k in STATUS}
    for o in overviews:
        out[o.status] += 1
    return out


__all__ = ['GROUPS', 'GROUP_LABEL', 'GROUP_COLOR', 'UNKNOWN_COLOR', 'OPEN_GROUPS', 'STATUS', 'STATUS_RULES',
           'business_today', 'item_group', 'CycleStat', 'DueItem', 'MemberLoad', 'ProjectOverview', 'project_status',
           'build_overview', 'upcoming_due', 'portfolio_counts']
