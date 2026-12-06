"""Sidebar (theo bản redesign): nút ☰ đóng/mở, thương hiệu, bộ chọn phạm vi dự án, nhóm LÀM VIỆC / THEO DÕI,
Cài đặt + người dùng + đăng xuất ở đáy.

Workspace mode (Phase 1B):
- Bộ chọn: "Tất cả dự án" (phạm vi GIAO DIỆN — không có token dự án, không phải project ID) + các dự án thật member
  được phép (list_my_projects). Chọn dự án → common.open_project → backend select_project (kiểm tra quyền, dùng lại
  phiên đã mở). Chọn "Tất cả dự án" → common.open_all_scope (bỏ token dự án khỏi trình duyệt, phiên server giữ nguyên).
- Không có nút "Đổi dự án" riêng: dropdown đảm nhận.
Chế độ một project / demo: không có bộ chọn (phiên gắn một dự án) — hiển thị tên dự án; nút "Đổi actor / Đăng xuất".
"""
from __future__ import annotations

import streamlit as st
import time

from ui.demo_backend import ActorContext, BackendError
from ui.views import common
from ui.views.ui_kit import esc, html, initials

SIDEBAR_OPEN_KEY = 'sidebar_open'
TOGGLE_KEY = 'sb_menu_toggle'
OPEN_KEY = 'sb_menu_open'
LOGOUT_LABEL = 'Đổi actor / Đăng xuất'
WORKSPACE_LOGOUT_LABEL = 'Đăng xuất'
SWITCH_LABEL = 'Đổi dự án'          # giữ hằng số cho tương thích import; workspace mode không còn nút này
ROLE_LABEL = {'OWNER': 'Owner', 'MEMBER': 'Member', 'AUTHORIZED_ROLE': 'Authorized role'}
SCOPE_LABEL = {'WORKSPACE_OWNER': 'Workspace Owner', 'PROJECT_ADMIN': 'Project Admin'}
"""Nhãn phạm vi MVP (khớp ui.agent_backend.SCOPE_LABEL). 'OWNER' nội bộ là mức phê duyệt F07, KHÔNG phải nhãn
Workspace Owner: workspace mode luôn hiển thị theo phạm vi (scope) backend trả."""


def role_label(obj) -> str:
    """Nhãn vai trò hiển thị của ActorContext / MemberOption / MyProject: phạm vi (Workspace Owner / Project Admin)
    nếu backend trả; không có (chế độ sandbox cũ) → tên vai trò TaskMate nội bộ."""
    scope = getattr(obj, 'scope', None)
    if scope in SCOPE_LABEL:
        return SCOPE_LABEL[scope]
    role = getattr(obj, 'taskmate_role', None) or getattr(obj, 'role', None)
    if role is None:
        return ''
    return ROLE_LABEL.get(role.value, role.value)
ALL_KEY = ''                         # giá trị widget cho "Tất cả dự án" — chỉ ở UI, không truyền đi đâu

# (id trang, nhãn, icon Material Symbols). Trang không đăng ký (vd. chưa hỗ trợ) tự ẩn khỏi menu.
GROUPS: list[tuple[str, list[tuple[str, str, str]]]] = [
    ('Làm việc', [('chat', 'AI Workspace', 'chat_bubble'), ('work_items', 'Work Items', 'list_alt'),
                  ('review', 'Phê duyệt', 'fact_check')]),
    ('Theo dõi', [('dashboard', 'Dashboard', 'dashboard'), ('alerts', 'Cảnh báo', 'notifications'),
                  ('personnel', 'Nhân sự', 'groups'),
                  ('history', 'Lịch sử', 'history'), ('trace', 'Trace & Audit', 'shield')]),
]
BOTTOM = [('settings', 'Cài đặt', 'settings')]
PARENT = {'proposal': 'review'}       # trang ẩn khỏi menu → mục cha được đánh dấu đang chọn


def is_open() -> bool:
    return bool(st.session_state.get(SIDEBAR_OPEN_KEY, True))


def toggle_sidebar() -> None:
    st.session_state[SIDEBAR_OPEN_KEY] = not is_open()


def active_key(current_page: str | None) -> str | None:
    return PARENT.get(current_page or '', current_page)


def pending_count(backend, token: str | None) -> int | None:
    """Cache ngắn hạn cho badge hiển thị số đề xuất chờ duyệt."""
    helper = getattr(backend, 'pending_review_count', None)

    if not callable(helper) or not token:
        return None

    cache_key = 'tm_sidebar_pending_cache'
    cache = st.session_state.get(cache_key)
    now = time.monotonic()

    if (
        isinstance(cache, dict)
        and cache.get('token') == token
        and now - cache.get('at', 0) < 10
    ):
        return cache['count']

    try:
        count = int(helper(token))
    except BackendError:
        st.session_state.pop(cache_key, None)
        return None

    st.session_state[cache_key] = {
        'token': token,
        'at': time.monotonic(),
        'count': count,
    }

    return count

def _on_scope_change() -> None:
    st.session_state['tm_scope_request'] = st.session_state.get(common.PROJECT_SELECTOR_KEY)


def _handle_scope_request(actor: ActorContext | None) -> None:
    """Thực hiện lựa chọn ở bộ chọn (ghi bởi callback) TRƯỚC khi vẽ widget."""
    if 'tm_scope_request' not in st.session_state:
        return
    req = st.session_state.pop('tm_scope_request')
    current = actor.project_id if actor is not None else ALL_KEY
    if req == current:
        return
    if req == ALL_KEY:
        common.open_all_scope()
    else:
        common.open_project(req)


def _scope_selector(actor: ActorContext | None) -> None:
    try:
        projects = list(common.my_projects_view().projects)
    except BackendError:
        projects = []
    names = {ALL_KEY: common.ALL_SCOPE_LABEL, **{p.project_id: p.name for p in projects}}
    if actor is not None and actor.project_id not in names:
        names[actor.project_id] = actor.project_name
    st.session_state[common.PROJECT_SELECTOR_KEY] = actor.project_id if actor is not None else ALL_KEY
    with st.container(key='tm_sb_project'):
        st.selectbox('Dự án', list(names), format_func=names.get, key=common.PROJECT_SELECTOR_KEY,
                     on_change=_on_scope_change)


def _current_project(actor: ActorContext) -> None:
    with st.container(key='tm_sb_project'):
        html(f'<div class="tm-sb-label">Dự án</div><div class="tm-sb-project notranslate" translate="no" title="{esc(actor.project_name)}">'
             f'{esc(actor.project_name)}</div>')


def _item(page_id: str, label: str, icon_name: str, current: str | None, pages: dict, badge: int | None = None) -> None:
    page = pages.get(page_id)
    if page is None:
        return
    badge_html = f'<span class="tm-sb-badge">{badge}</span>' if badge else ''
    if page_id == current:
        html(f'<div class="tm-sb-item--active" aria-current="page"><span class="tm-sb-item__icon">{icon_name}</span>'
             f'<span class="tm-sb-item__label">{esc(label)}</span>{badge_html}</div>')
        return
    with st.container(key=f'nav_{page_id}'):
        st.page_link(page, label=label, icon=f':material/{icon_name}:')
        if badge_html:
            html(f'<span class="tm-sb-badge tm-sb-badge--overlay">{badge}</span>')


def _user_card(name: str, meta: str) -> None:
    html(f'<div class="tm-sb-user"><span class="tm-sb-user__avatar">{initials(name)}</span><div>'
         f'<div class="tm-sb-user__name notranslate" translate="no" title="{esc(name)}">{esc(name)}</div>'
         f'<div class="tm-sb-user__role" title="{esc(meta)}">{esc(meta)}</div></div></div>')


def render_closed_toggle() -> None:
    st.markdown('<style>section[data-testid="stSidebar"]{display:none !important;}</style>', unsafe_allow_html=True)
    st.button('☰', key=OPEN_KEY, on_click=toggle_sidebar, help='Mở menu')


def render_sidebar(actor: ActorContext | None, current_page: str | None, *, member=None, mode_box=None) -> None:
    """Sidebar cho người đã đăng nhập. Workspace mode: `member` (MemberOption) + `actor` (None ở 'Tất cả dự án')."""
    workspace = common.is_workspace_mode()
    if workspace:
        _handle_scope_request(actor)
    if not is_open():
        render_closed_toggle()
        return
    pages = common.pages()
    current = active_key(current_page)
    badge = pending_count(common.get_backend(), common.token())
    with st.sidebar:
        with st.container(key='tm_sb_top'):
            toggle, brand = st.columns([0.22, 0.78], vertical_alignment='center', gap='small')
            with toggle:
                st.button('☰', key=TOGGLE_KEY, on_click=toggle_sidebar, type='tertiary', help='Đóng menu')
            with brand:
                html('<div class="tm-sb-brand"><span class="tm-sb-brand__logo">TM</span><span>TaskMate AI</span></div>')
        if workspace:
            _scope_selector(actor)
        elif actor is not None:
            _current_project(actor)
        for group, items in GROUPS:
            visible = [it for it in items if it[0] in pages]
            if not visible:
                continue
            html(f'<div class="tm-sb-group">{esc(group)}</div>')
            for page_id, label, icon_name in visible:
                _item(page_id, label, icon_name, current, pages, badge=badge if page_id == 'review' else None)
        with st.container(key='tm_sb_bottom'):
            html('<div class="tm-sb-divider"></div>')
            for page_id, label, icon_name in BOTTOM:
                _item(page_id, label, icon_name, current, pages)
            if actor is not None:
                _user_card(actor.display_name, f'{role_label(actor)} · Plane {actor.plane_role}')
            elif member is not None:
                _user_card(member.full_name, common.ALL_SCOPE_LABEL)
            if workspace:
                if st.button(WORKSPACE_LOGOUT_LABEL, icon=':material/logout:', width='stretch', key='sb_logout'):
                    common.logout_member()
            elif st.button(LOGOUT_LABEL, icon=':material/logout:', width='stretch', key='sb_logout'):
                common.logout()
            if mode_box is not None:
                mode_box()
