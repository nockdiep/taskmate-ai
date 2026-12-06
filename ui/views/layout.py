"""Khung giao diện dùng chung: registry trang, sidebar (ui/components/sidebar.py), header trang, sidebar đăng nhập.

Mọi trang dùng cùng sidebar + header → khi chuyển trang chỉ nội dung chính thay đổi. Dự án + người dùng hiển thị ở
sidebar (bộ chọn dự án ở workspace mode). Điều hướng: `st.navigation(position='hidden')` + `st.page_link`.
"""
from __future__ import annotations

from typing import Iterable

import streamlit as st

from ui.components import sidebar as _sidebar
from ui.components import ui_kit as kit
from ui.demo_backend import ActorContext
from ui.views import common
from ui.views import ui_kit as ui

# Registry trang (key, tiêu đề, icon). Thứ tự hiển thị trên menu do ui/components/sidebar.GROUPS quyết định.
NAV: list[tuple[str, str, str]] = [
    ('dashboard', 'Dashboard', 'dashboard'),
    ('personnel', 'Nhân sự', 'groups'),
    ('chat', 'AI Workspace', 'chat_bubble'),
    ('review', 'Phê duyệt', 'fact_check'),
    ('work_items', 'Work Items', 'list_alt'),
    ('work_item_templates', 'Work Item Templates', 'library_books'),
    ('trace', 'Trace & Audit', 'shield'),
    ('settings', 'Cài đặt', 'settings'),
]
PARENT = _sidebar.PARENT
LOGOUT_LABEL = _sidebar.LOGOUT_LABEL
SWITCH_LABEL = _sidebar.SWITCH_LABEL
WORKSPACE_LOGOUT_LABEL = _sidebar.WORKSPACE_LOGOUT_LABEL
ROLE_LABEL = _sidebar.ROLE_LABEL


def _brand() -> None:
    ui.html('<div class="tm-sb-brand"><span class="tm-sb-brand__logo">TM</span><span>TaskMate AI</span></div>')


def _demo_box() -> None:
    if common.backend_mode() == 'agent':
        title = 'Chế độ: Agent runtime'
        body = 'Plane Live' if common.is_live_plane() else 'Plane Mock'
    else:
        title = 'Chế độ: Demo (Mock)'
        body = 'Dữ liệu dự án mô phỏng.'
    ui.html('<div class="tm-demo-box"><div class="tm-demo-box__title">'
            f'{ui.icon("info", size=18, color="#FFFFFF")}<span>{title}</span></div>'
            f'<div class="tm-demo-box__body">{body}</div></div>')


def render_login_sidebar() -> None:
    with st.sidebar:
        _brand()
        _demo_box()


def render_sidebar(actor: ActorContext | None, current_key: str | None, *, member=None) -> None:
    _sidebar.render_sidebar(actor, current_key, member=member, mode_box=_demo_box)


def render_member_sidebar(member) -> None:
    """Workspace mode, trước khi chọn dự án: thương hiệu + thành viên đang đăng nhập + đăng xuất."""
    with st.sidebar:
        _brand()
        ui.html(f'<div class="tm-sb-user"><span class="tm-sb-user__avatar">{ui.initials(member.full_name)}</span>'
                f'<div><div class="tm-sb-user__name" title="{ui.esc(member.full_name)}">{ui.esc(member.full_name)}</div>'
                f'<div class="tm-sb-user__role">Chưa chọn dự án</div></div></div>')
        if st.button(WORKSPACE_LOGOUT_LABEL, icon=':material/logout:', width='stretch'):
            common.logout_member()
        _demo_box()


def page_header(actor: ActorContext | None, title: str, subtitle: str | None = None, *,
                icon_name: str | None = None, badge_html: str = '', actions: Iterable[dict] | None = None,
                breadcrumb: Iterable[str] | None = None, icon_tone: str | None = None) -> None:
    """Tiêu đề trang dùng chung (đúng một st.title). Dự án và người dùng hiển thị ở sidebar."""
    del actor  # danh tính hiển thị ở sidebar; giữ tham số để các trang không phải đổi chữ ký gọi
    kit.page_header(title, subtitle, actions=actions, breadcrumb=breadcrumb, icon_name=icon_name,
                    badge_html=badge_html, icon_tone=icon_tone)
