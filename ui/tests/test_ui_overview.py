"""Tests for the overview-to-project flow and upcoming Work Items."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip('streamlit', reason='Cần streamlit để test UI')

from streamlit.testing.v1 import AppTest  # noqa: E402

from shared.models import WorkItemSummary
from ui.demo_backend import ActorContext, WorkItemsView
from ui.project_overview import STATUS, today_clock, upcoming_due
from ui.views import common, project

APP = str(Path(__file__).resolve().parents[1] / 'app.py')
MEMBER = 'demo-user-binh'
MARKETING = 'proj-marketing-demo'
MINISHOP = 'proj-minishop'
TODAY = date(2026, 11, 25)
NOW = datetime(2026, 11, 24, 3, 0, tzinfo=timezone.utc)
OLD_PROJECT_BLOCKS = (
    'Tiến độ dự án',
    'Hoạt động gần đây',
    'Thông tin dự án',
    'Thống kê theo Cycle',
    'Các mốc quan trọng',
    'Đề xuất chờ phê duyệt',
)


@pytest.fixture
def backend():
    common.get_backend.clear()
    value = common.get_backend()
    yield value
    common.get_backend.clear()


def _logged_in_app(actor_id: str = MEMBER) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=30).run()
    next(s for s in at.selectbox if s.label == 'Đăng nhập với vai trò').set_value(actor_id)
    next(b for b in at.button if b.label == 'Vào sandbox').click().run()
    return at


def test_project_button_opens_project_and_back_returns_to_overview(backend):
    at = _logged_in_app()
    button = next(b for b in at.button if b.key == f'tm_proj_open_{MARKETING}')
    button.click().run()

    assert not at.exception
    assert at.session_state['current_project_id'] == MARKETING
    assert at.session_state['page'] == 'project_dashboard'
    assert backend.whoami(at.session_state[common.TOKEN_KEY]).project_id == MARKETING

    next(b for b in at.button if b.label == '← Tất cả dự án').click().run()
    assert not at.exception
    assert at.session_state['page'] == 'overview'
    assert any(e.value == 'Tổng quan dự án' for e in at.title)


def _item(work_item_id: str, due: date | None, group: str, *, project_id: str = 'project-1') -> WorkItemSummary:
    return WorkItemSummary(
        work_item_id=work_item_id, project_id=project_id, title=f'Tác vụ {work_item_id}',
        state_id=group, state_group=group, due_date=due, assignee_ids=[], created_at=NOW, updated_at=NOW,
    )


def _work_items_view(items: list[WorkItemSummary]) -> WorkItemsView:
    actor = ActorContext('actor-1', 'Người dùng', 'project-1', 'Dự án kiểm thử', 'member-1', 'OWNER', 'admin')
    return WorkItemsView(
        actor=actor, items=items, states=[], done_state_ids=frozenset(), members={}, assignable_members=[],
        cycles=[], labels={}, read_complete=True, provenance='test', fetched_at=NOW,
    )


def test_upcoming_due_window_status_and_overdue_order():
    view = _work_items_view([
        _item('late-oldest', TODAY - timedelta(days=5), 'started'),
        _item('late-recent', TODAY - timedelta(days=1), 'backlog'),
        _item('today', TODAY, 'unstarted'),
        _item('tomorrow', TODAY + timedelta(days=1), 'started'),
        _item('last-day', TODAY + timedelta(days=7), 'backlog'),
        _item('outside', TODAY + timedelta(days=8), 'started'),
        _item('completed', TODAY, 'completed'),
        _item('cancelled', TODAY + timedelta(days=1), 'cancelled'),
        _item('undated', None, 'started'),
        _item('other-project', TODAY, 'started', project_id='other'),
    ])

    assert [item.work_item_id for item in upcoming_due(view, 'project-1', TODAY)] == [
        'late-oldest', 'late-recent', 'today', 'tomorrow', 'last-day',
    ]
    assert upcoming_due(view, 'other', TODAY) == []
    with pytest.raises(ValueError, match='days'):
        upcoming_due(view, 'project-1', TODAY, days=-1)


@pytest.mark.parametrize(('offset', 'expected'), [
    (-3, ('Quá 3 ngày', '#DC2626', '#B91C1C')),
    (0, ('Hôm nay', '#D97706', '#92400E')),
    (1, ('Ngày mai', '#D97706', '#92400E')),
    (2, ('27/11', '#94A3B8', '#475569')),
])
def test_due_labels_use_fixed_today(offset, expected):
    assert project.due_label(TODAY + timedelta(days=offset), TODAY) == expected


def test_today_clock_can_be_injected(monkeypatch):
    monkeypatch.setattr('ui.project_overview.business_today', lambda now=None: TODAY)
    assert today_clock() == TODAY


def test_project_keeps_existing_sections_and_adds_due_card(backend, monkeypatch):
    monkeypatch.setattr(project, 'today_clock', lambda: TODAY)
    token = backend.login_sandbox('ms-user-ha', MINISHOP)
    at = AppTest.from_file(APP, default_timeout=30).run()
    next(s for s in at.selectbox if s.label == 'Đăng nhập với vai trò').set_value('ms-user-ha')
    next(b for b in at.button if b.label == 'Vào sandbox').click().run()
    next(s for s in at.selectbox if s.key == common.PROJECT_SELECTOR_KEY).set_value(MINISHOP).run()

    assert not at.exception
    markup = '\n'.join(str(m.value) for m in at.markdown)
    assert all(title in markup for title in OLD_PROJECT_BLOCKS)
    assert 'Sắp đến hạn' in markup
    assert '7 ngày tới, quá hạn xếp đầu' in markup
    assert 'Tổng quan' in markup and 'MiniShop' in markup
    assert 'Tạm dừng' not in markup
    wi = backend.get_work_items_view(token)
    assert upcoming_due(wi, MINISHOP, TODAY)
    assert '← Tất cả dự án' in {b.label for b in at.button}
    assert 'Xem tất cả' in {b.label for b in at.button}


def test_due_item_and_show_all_open_filtered_work_items(backend, monkeypatch):
    monkeypatch.setattr(project, 'today_clock', lambda: TODAY)
    at = _logged_in_app('ms-user-ha')
    next(s for s in at.selectbox if s.key == common.PROJECT_SELECTOR_KEY).set_value(MINISHOP).run()
    item_button = next(b for b in at.button if b.key.startswith('tm_due_open_'))
    item_id = item_button.key.removeprefix('tm_due_open_')
    item_button.click().run()

    assert not at.exception
    assert at.session_state['page'] == 'work_items'
    assert at.session_state[common.WORK_ITEM_SEARCH_KEY] == item_id
    assert any(item_id in str(m.value) for m in at.markdown)

    at = _logged_in_app('ms-user-ha')
    next(s for s in at.selectbox if s.key == common.PROJECT_SELECTOR_KEY).set_value(MINISHOP).run()
    next(b for b in at.button if b.key == 'tm_due_all').click().run()
    assert not at.exception
    assert at.session_state['page'] == 'work_items'
    assert at.session_state[common.UPCOMING_DUE_FILTER_KEY] is True
    assert any('Bộ lọc: Sắp đến hạn' in str(c.value) for c in at.caption)


def test_project_status_label_uses_standard_wording():
    assert STATUS['paused'][0] == 'Chưa bắt đầu'
