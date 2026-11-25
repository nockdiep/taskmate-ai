"""Sidebar mới: nền xanh đậm, nút ☰ đóng/mở, bộ chọn dự án, nhóm LÀM VIỆC / THEO DÕI, Cài đặt + người dùng ở đáy.

Trạng thái đóng/mở: st.session_state["sidebar_open"] (mặc định True), đổi bằng on_click callback.
Mục điều hướng là st.page_link bọc trong st.container(key="nav_<id>") → CSS `.st-key-nav_<id>` chỉ áp trong sidebar.
Mục đang chọn vẽ bằng HTML (aria-current="page"). Badge Phê duyệt lấy từ backend (helper chỉ đọc).
"""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import ActorContext, BackendError
from ui.views import common
from ui.views.ui_kit import esc, html, initials

from .theme import CLOSED_SIDEBAR_CSS

SIDEBAR_OPEN_KEY = 'sidebar_open'
SCOPE_REQUEST_KEY = 'tm_scope_request'
ALL_PROJECTS = '__all__'
ALL_PROJECTS_LABEL = 'Tất cả dự án'
LOGOUT_LABEL = 'Đổi actor / Đăng xuất'
TOGGLE_KEY = 'tm_menu_toggle'
OPEN_KEY = 'tm_menu_open'

# (id trang, nhãn, icon Material Symbols)
GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ('Làm việc', [('chat', 'AI Workspace', 'chat_bubble'), ('work_items', 'Work Items', 'list_alt'),
                  ('review', 'Phê duyệt', 'fact_check')]),
    ('Theo dõi', [('dashboard', 'Tổng quan', 'dashboard'), ('reports', 'Báo cáo', 'monitoring'),
                  ('history', 'Lịch sử', 'history'), ('trace', 'Trace & Audit', 'shield')]),
]
BOTTOM = [('settings', 'Cài đặt', 'settings')]
# Trang ẩn khỏi menu → mục cha được đánh dấu đang chọn.
PARENT = {'proposal': 'review', 'project': 'dashboard', 'result': 'history'}
ROLE_LABEL = {'OWNER': 'Trưởng nhóm', 'MEMBER': 'Thành viên', 'AUTHORIZED_ROLE': 'Người được ủy quyền'}

_ARIA_JS = """<script>
(function () {
  if (window.__tmMenuAria) { window.__tmMenuAria(); return; }
  const apply = () => {
    document.querySelectorAll('.st-key-tm_menu_toggle button').forEach(b => b.setAttribute('aria-label', 'Đóng menu'));
    document.querySelectorAll('.st-key-tm_menu_open button').forEach(b => b.setAttribute('aria-label', 'Mở menu'));
  };
  window.__tmMenuAria = apply;
  apply();
  new MutationObserver(apply).observe(document.body, {childList: true, subtree: true});
})();
</script>"""


def is_open() -> bool:
    return bool(st.session_state.get(SIDEBAR_OPEN_KEY, True))


def toggle_sidebar() -> None:
    st.session_state[SIDEBAR_OPEN_KEY] = not is_open()


def active_key(current_page: str | None) -> str | None:
    return PARENT.get(current_page or '', current_page)


def pending_count(backend, token: str | None) -> int:
    """Số đề xuất đang chờ duyệt (badge). Ưu tiên helper chỉ đọc; backend cũ → đếm từ review view."""
    try:
        helper = getattr(backend, 'pending_review_count', None)
        if callable(helper):
            return int(helper(token))
        rv = backend.get_review_view(token)
        return sum(1 for g in rv.groups if g.review.status == 'PENDING'
                   for av in g.actions if av.action.status.value == 'PENDING_REVIEW')
    except BackendError:
        return 0


def _on_scope_change() -> None:
    st.session_state[SCOPE_REQUEST_KEY] = st.session_state.get(common.PROJECT_SELECTOR_KEY)


def _handle_scope_request(actor: ActorContext, current_page: str | None) -> None:
    """Thực hiện lựa chọn ở bộ chọn dự án (ghi bởi callback) TRƯỚC khi vẽ widget."""
    req = st.session_state.pop(SCOPE_REQUEST_KEY, None)
    if not req:
        return
    if req == ALL_PROJECTS:
        if current_page != 'dashboard':
            common.go('dashboard')
        return
    if req != actor.project_id:
        common.switch_project(req, goto='project' if current_page == 'dashboard' else None)
    elif current_page == 'dashboard':
        common.go('project')


def _project_selector(actor: ActorContext, current_page: str | None) -> None:
    try:
        projects = common.get_backend().list_accessible_projects(common.token())
    except BackendError:
        projects = []
    names = {ALL_PROJECTS: ALL_PROJECTS_LABEL, **{p.project_id: p.name for p in projects}}
    names.setdefault(actor.project_id, actor.project_name)
    expected = ALL_PROJECTS if current_page == 'dashboard' else actor.project_id
    # Giá trị luôn khớp trang đang xem; chỉ thay đổi do người dùng chọn (callback).
    st.session_state[common.PROJECT_SELECTOR_KEY] = expected
    with st.container(key='tm_sb_project'):
        st.selectbox('Dự án', list(names), format_func=names.get, key=common.PROJECT_SELECTOR_KEY,
                     on_change=_on_scope_change)


def _item(page_id: str, label: str, icon_name: str, current: str | None, pages: dict, badge: int | None = None) -> None:
    badge_html = f'<span class="tm-sb-badge">{badge}</span>' if badge else ''
    if page_id == current:
        html(f'<div class="tm-sb-item--active" aria-current="page"><span class="tm-sb-item__icon">{icon_name}</span>'
             f'<span class="tm-sb-item__label">{esc(label)}</span>{badge_html}</div>')
        return
    page = pages.get(page_id)
    with st.container(key=f'nav_{page_id}'):
        if page is not None:
            st.page_link(page, label=label, icon=f':material/{icon_name}:')
        if badge_html:
            html(f'<span class="tm-sb-badge tm-sb-badge--overlay">{badge}</span>')


def _user_card(actor: ActorContext) -> None:
    role = ROLE_LABEL.get(actor.taskmate_role.value, actor.taskmate_role.value)
    html(f'<div class="tm-sb-user"><span class="tm-sb-user__avatar">{initials(actor.display_name)}</span><div>'
         f'<div class="tm-sb-user__name" title="{esc(actor.display_name)}">{esc(actor.display_name)}</div>'
         f'<div class="tm-sb-user__role">{esc(role)}</div></div></div>')


def render_closed_toggle() -> None:
    """Khi sidebar đóng: ẩn sidebar bằng CSS và hiện ☰ ở góc trái trên vùng nội dung."""
    st.markdown(f'<style>{CLOSED_SIDEBAR_CSS}</style>', unsafe_allow_html=True)
    st.button('☰', key=OPEN_KEY, on_click=toggle_sidebar, help='Mở menu')
    st.html(_ARIA_JS, unsafe_allow_javascript=True)


def render_sidebar(actor: ActorContext, current_page: str | None) -> None:
    """Vẽ sidebar cho người đã đăng nhập (hoặc nút ☰ mở lại nếu đang đóng)."""
    _handle_scope_request(actor, current_page)
    if not is_open():
        render_closed_toggle()
        return
    pages = common.pages()
    current = active_key(current_page)
    badge = pending_count(common.get_backend(), common.token())
    with st.sidebar:
        top_toggle, brand = st.columns([0.2, 0.8], vertical_alignment='center', gap='small')
        with top_toggle:
            st.button('☰', key=TOGGLE_KEY, on_click=toggle_sidebar, type='tertiary', help='Đóng menu')
        with brand:
            html('<div class="tm-sb-brand"><span class="tm-sb-brand__logo">TM</span><span>TaskMate AI</span></div>')
        st.html(_ARIA_JS, unsafe_allow_javascript=True)
        _project_selector(actor, current_page)
        for group, items in GROUPS:
            html(f'<div class="tm-sb-group">{esc(group)}</div>')
            for page_id, label, icon_name in items:
                _item(page_id, label, icon_name, current, pages, badge=badge if page_id == 'review' else None)
        with st.container(key='tm_sb_bottom'):
            html('<div class="tm-sb-divider"></div>')
            for page_id, label, icon_name in BOTTOM:
                _item(page_id, label, icon_name, current, pages)
            _user_card(actor)
            if st.button(LOGOUT_LABEL, icon=':material/logout:', width='stretch', key='tm_logout'):
                common.logout()
