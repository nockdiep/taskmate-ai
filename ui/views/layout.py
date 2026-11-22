"""Khung giao diện dùng chung: sidebar (logo, menu, phiên, hộp Demo Mock) và header trang (tiêu đề, dự án, tài khoản).

Mọi trang dùng cùng sidebar + header → khi chuyển trang chỉ nội dung chính thay đổi.
Điều hướng: `st.navigation(position='hidden')` + `st.page_link` (giữ session_state, không reload trang).
"""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import ActorContext
from ui.views import common
from ui.views import ui_kit as ui

# (key trang, tiêu đề menu, icon Material Symbols — kiểu outline)
NAV: list[tuple[str, str, str]] = [
    ('dashboard', 'Dashboard', 'home'),
    ('chat', 'AI Workspace', 'chat'),
    ('review', 'Phê duyệt', 'check_circle'),
    ('work_items', 'Work Items', 'stacks'),
    ('trace', 'Trace & Audit', 'vital_signs'),
    ('settings', 'Cài đặt demo', 'settings'),
]
# Trang ẩn khỏi menu → mục menu cha được đánh dấu đang chọn.
PARENT = {'proposal': 'chat'}
LOGOUT_LABEL = 'Đổi actor / Đăng xuất'
ROLE_LABEL = {'OWNER': 'Owner', 'MEMBER': 'Member', 'AUTHORIZED_ROLE': 'Authorized role'}


def _brand() -> None:
    ui.html(f'<div class="tm-brand"><div class="tm-brand__logo">{ui.LOGO_SVG}</div><div>'
            '<div class="tm-brand__name">TaskMate AI</div><span class="tm-brand__tag">v7.2 · Prototype</span>'
            '</div></div>')


def _demo_box() -> None:
    if common.backend_mode() == 'agent':
        info = getattr(common.get_backend(), 'wiring_info', dict)()
        title = 'Chế độ: Agent runtime'
        body = (f'Agent LangGraph, F07, F06 chạy thật. LLM: {ui.esc(info.get("llm", "?"))}. '
                f'Plane READ: {ui.esc(info.get("plane_read", "?"))}. F08 chưa nối trong UI (G07) — '
                'duyệt xong dừng ở APPROVED, không ghi Plane. Đăng nhập giả lập.')
    else:
        title = 'Chế độ: Demo (Mock)'
        body = ('Dữ liệu mô phỏng, chưa kết nối Plane thật. Agent, F03, F07, F08 '
                'đều là mock; đăng nhập giả lập, không phải RBAC production.')
    ui.html('<div class="tm-demo-box"><div class="tm-demo-box__title">'
            f'{ui.icon("info", size=18, color="#FFFFFF")}<span>{title}</span></div>'
            f'<div class="tm-demo-box__body">{body}</div></div>')


def render_login_sidebar() -> None:
    with st.sidebar:
        _brand()
        _demo_box()


def render_sidebar(actor: ActorContext, current_key: str | None) -> None:
    with st.sidebar:
        _brand()
        pages = common.pages()
        parent = PARENT.get(current_key or '')
        for key, title, icon_name in NAV:
            if key == current_key:
                ui.html(f'<div class="tm-nav-active" aria-current="page"><span class="tm-mi">{icon_name}</span>'
                        f'<span>{ui.esc(title)}</span></div>')
            elif key == parent and key in pages:
                # Đang ở trang con (vd. chi tiết đề xuất): mục cha vẫn là link thật, tô như mục đang chọn.
                with st.container(key='tm_nav_parent'):
                    st.page_link(pages[key], label=title, icon=f':material/{icon_name}:')
            elif key in pages:
                st.page_link(pages[key], label=title, icon=f':material/{icon_name}:')
        ui.html('<div class="tm-side-sep"></div>')
        role = ROLE_LABEL.get(actor.taskmate_role.value, actor.taskmate_role.value)
        meta = f'{role} · Plane {actor.plane_role}'
        ui.html(f'<div class="tm-side-user"><span class="tm-avatar">{ui.icon("user", size=20)}</span>'
                f'<div class="tm-side-user__text">'
                f'<div class="tm-side-user__name" title="{ui.esc(actor.display_name)}">{ui.esc(actor.display_name)}</div>'
                f'<div class="tm-side-user__meta" title="{ui.esc(meta)}">{ui.esc(meta)}</div>'
                f'<div class="tm-side-user__meta" title="{ui.esc(actor.actor_id)}">{ui.esc(actor.actor_id)}</div>'
                f'</div></div>')
        if st.button(LOGOUT_LABEL, icon=':material/logout:', width='stretch'):
            common.logout()
        _demo_box()


def page_header(actor: ActorContext | None, title: str, subtitle: str | None = None) -> None:
    """Tiêu đề trang (st.title) + bộ chọn dự án + tài khoản ở góc phải — giống nhau trên mọi màn hình."""
    if actor is None:
        st.title(title)
        if subtitle:
            ui.html(f'<div class="tm-subtitle">{ui.esc(subtitle)}</div>')
        return
    with st.container(key='tm_header'):
        _header_columns(actor, title, subtitle)
    ui.html('<div class="tm-header-gap"></div>')


def _header_columns(actor: ActorContext, title: str, subtitle: str | None) -> None:
    left, mid, right = st.columns([6.0, 2.5, 1.8], vertical_alignment='center')
    with left:
        st.title(title)
        if subtitle:
            ui.html(f'<div class="tm-subtitle">{ui.esc(subtitle)}</div>')
    with mid:
        name = actor.project_name if len(actor.project_name) <= 26 else actor.project_name[:25] + '…'
        with st.popover(f'Dự án: {common.md_inline(name)}', icon=':material/folder:', width='stretch'):
            ui.html(ui.kv([('Dự án', ui.esc(actor.project_name)), ('project_id', ui.esc(actor.project_id)),
                           ('Vai trò TaskMate', ui.esc(actor.taskmate_role.value)),
                           ('Vai trò Plane', ui.esc(actor.plane_role))]))
            st.caption('Phiên sandbox gắn với MỘT dự án. Muốn đổi dự án: đăng nhập lại (chọn actor + project).')
            if st.button('Đăng nhập lại với dự án khác', icon=':material/swap_horiz:', width='stretch'):
                common.logout()
    with right:
        role = ROLE_LABEL.get(actor.taskmate_role.value, actor.taskmate_role.value)
        ui.html(f'<div class="tm-user-chip"><span class="tm-avatar">{ui.icon("user", size=22)}</span><div>'
                f'<div class="tm-user-chip__name">{ui.esc(actor.display_name)}</div>'
                f'<div class="tm-user-chip__role">{ui.esc(role)}</div></div></div>')
