"""Khung ứng dụng: sidebar mới (☰ đóng/mở, mục đang chọn, badge Phê duyệt) và theme dùng chung."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip('streamlit', reason='Cần streamlit để test UI')

from streamlit.testing.v1 import AppTest  # noqa: E402

from ui.components import sidebar  # noqa: E402
from ui.components.ui_kit import WORK_ITEM_STATUS, work_item_status  # noqa: E402
from ui.views import common  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / 'app.py')
P = 'proj-taskmate-demo'
OWNER = 'demo-user-an'
TIMEOUT = 30
_BADGE = re.compile(r'tm-sb-badge[^"]*">(\d+)<')


@pytest.fixture
def backend():
    common.get_backend.clear()
    b = common.get_backend()
    yield b
    common.get_backend.clear()


def _logged_in_app() -> AppTest:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    next(s for s in at.selectbox if s.label == 'Đăng nhập với vai trò').set_value(OWNER)
    next(b for b in at.button if b.label == 'Vào sandbox').click()
    return at.run()


def _render_sidebar(current_page: str) -> None:
    from ui.components import sidebar as sb
    from ui.views import common as cm
    sb.render_sidebar(cm.current_actor(), current_page)


def _sidebar_view(token: str, current_page: str) -> AppTest:
    at = AppTest.from_function(_render_sidebar, args=(current_page,), default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    return at.run()


def _sidebar_html(at: AppTest) -> str:
    return ' '.join(str(m.value) for m in at.sidebar.markdown)


def test_hamburger_toggles_sidebar_open_state(backend):
    at = _logged_in_app()
    assert not at.exception
    # Mặc định mở: chưa có khóa (hoặc True).
    assert sidebar.SIDEBAR_OPEN_KEY not in at.session_state or at.session_state[sidebar.SIDEBAR_OPEN_KEY] is True
    toggle = next(b for b in at.sidebar.button if b.key == sidebar.TOGGLE_KEY)
    assert toggle.label == '☰'
    toggle.click().run()
    assert at.session_state[sidebar.SIDEBAR_OPEN_KEY] is False
    assert not at.sidebar.button                                     # sidebar đóng: không vẽ gì trong sidebar
    reopen = next(b for b in at.button if b.key == sidebar.OPEN_KEY)  # ☰ ở vùng nội dung để mở lại
    assert reopen.label == '☰'
    assert any(sidebar.CLOSED_SIDEBAR_CSS in str(m.value) for m in at.markdown)
    reopen.click().run()
    assert at.session_state[sidebar.SIDEBAR_OPEN_KEY] is True
    assert any(b.key == sidebar.TOGGLE_KEY for b in at.sidebar.button)


@pytest.mark.parametrize('page,label', [('review', 'Phê duyệt'), ('dashboard', 'Tổng quan'), ('chat', 'AI Workspace'),
                                        ('history', 'Lịch sử'), ('proposal', 'Phê duyệt'), ('project', 'Tổng quan')])
def test_active_item_matches_current_page(backend, page, label):
    at = _sidebar_view(backend.login_sandbox(OWNER, P), page)
    assert not at.exception
    active = re.findall(r'aria-current="page">.*?tm-sb-item__label">([^<]*)<', _sidebar_html(at))
    assert active == [label]                                         # đúng MỘT mục đang chọn


def test_review_badge_equals_pending_proposals(backend):
    token = backend.login_sandbox(OWNER, P)

    def expected() -> int:
        rv = backend.get_review_view(token)
        return sum(1 for g in rv.groups if g.review.status == 'PENDING'
                   for av in g.actions if av.action.status.value == 'PENDING_REVIEW')

    before = expected()
    assert before > 0
    assert [int(n) for n in _BADGE.findall(_sidebar_html(_sidebar_view(token, 'dashboard')))] == [before]
    backend.send_chat(token, 'Tạo task chuẩn bị slide demo, giao cho Chi, ưu tiên cao, hạn 28/11')
    assert expected() == before + 1
    assert [int(n) for n in _BADGE.findall(_sidebar_html(_sidebar_view(token, 'dashboard')))] == [before + 1]


def test_sidebar_has_groups_settings_and_user_card(backend):
    at = _sidebar_view(backend.login_sandbox(OWNER, P), 'dashboard')
    side = _sidebar_html(at)
    assert 'Làm việc' in side and 'Theo dõi' in side and 'tm-sb-user' in side
    assert any(s.key == common.PROJECT_SELECTOR_KEY for s in at.sidebar.selectbox)
    assert at.sidebar.selectbox[0].value == sidebar.ALL_PROJECTS     # Tổng quan = "Tất cả dự án"
    assert not re.search('[\U0001F300-\U0001FAFF☀-⛿✀-➿]', side)   # không emoji


def test_work_item_status_mapping_has_no_paused_label():
    labels = [label for label, _ in WORK_ITEM_STATUS.values()]
    assert labels == ['Chưa bắt đầu', 'Đang làm', 'Đang review', 'Hoàn thành', 'Quá hạn']
    from datetime import date
    today = date(2026, 11, 24)
    assert work_item_status('started', 'In Progress', None, today) == 'in_progress'
    assert work_item_status('started', 'In Review', None, today) == 'in_review'
    assert work_item_status('unstarted', 'Todo', date(2026, 11, 20), today) == 'overdue'
    assert work_item_status('completed', 'Done', date(2026, 11, 20), today) == 'done'
    assert work_item_status('cancelled', 'Cancelled', None, today) is None
