"""Khung giao diện dùng chung cho các trang: registry trang, header trang, sidebar trang đăng nhập.

Sidebar của người đã đăng nhập nằm ở ui/components/sidebar.py; header trang dùng ui/components/ui_kit.page_header.
Điều hướng: `st.navigation(position='hidden')` + `st.page_link` (giữ session_state, không reload trang).
"""
from __future__ import annotations

from typing import Iterable

import streamlit as st

from ui.components import sidebar as _sidebar
from ui.components import ui_kit as kit
from ui.demo_backend import ActorContext
from ui.views import common
from ui.views import ui_kit as ui

# Registry trang (key, tiêu đề, icon). Thứ tự hiển thị trên menu do components/sidebar.GROUPS quyết định.
NAV: list[tuple[str, str, str]] = [
    ('dashboard', 'Tổng quan', 'dashboard'),
    ('work_items', 'Work Items', 'list_alt'),
    ('review', 'Phê duyệt', 'fact_check'),
    ('reports', 'Báo cáo', 'monitoring'),
    ('history', 'Lịch sử', 'history'),
    ('trace', 'Trace & Audit', 'shield'),
    ('settings', 'Cài đặt', 'settings'),
]
WORKSPACE = ('chat', 'AI Workspace', 'chat_bubble')
LOGOUT_LABEL = _sidebar.LOGOUT_LABEL
ROLE_LABEL = _sidebar.ROLE_LABEL


def _brand() -> None:
    ui.html('<div class="tm-sb-brand"><span class="tm-sb-brand__logo">TM</span><span>TaskMate AI</span></div>')


def mode_info() -> tuple[str, str]:
    """(tiêu đề, nội dung HTML đã escape) mô tả chế độ chạy hiện tại."""
    if common.backend_mode() == 'agent':
        info = getattr(common.get_backend(), 'wiring_info', dict)()
        title = 'Chế độ: Agent runtime'
        body = (f'LLM: {ui.esc(info.get("llm", "?"))}. Plane READ: {ui.esc(info.get("plane_read", "?"))}. '
                f'Plane WRITE: {ui.esc(info.get("plane_write", "?"))}. Đăng nhập giả lập.')
    else:
        title = 'Chế độ: Demo (Mock)'
        body = ('Dữ liệu mô phỏng, chưa kết nối Plane thật. Agent, F03, F07, F08 '
                'đều là mock; đăng nhập giả lập, không phải RBAC production.')
    return title, body


def _demo_box() -> None:
    title, body = mode_info()
    ui.html('<div class="tm-demo-box"><div class="tm-demo-box__title">'
            f'{ui.icon("info", size=16, color="#FFFFFF")}<span>{title}</span></div>'
            f'<div class="tm-demo-box__body">{body}</div></div>')


def render_login_sidebar() -> None:
    with st.sidebar:
        _brand()
        _demo_box()


def render_sidebar(actor: ActorContext, current_key: str | None) -> None:
    _sidebar.render_sidebar(actor, current_key)


def page_header(actor: ActorContext | None, title: str, subtitle: str | None = None, *,
                icon_name: str | None = None, badge_html: str = '', actions: Iterable[dict] | None = None,
                breadcrumb: Iterable[str] | None = None) -> None:
    """Tiêu đề trang dùng chung (đúng một st.title). Dự án và người dùng nằm ở sidebar."""
    del actor  # danh tính hiển thị ở sidebar; giữ tham số để các trang không phải đổi chữ ký gọi
    kit.page_header(title, subtitle, actions=actions, breadcrumb=breadcrumb, icon_name=icon_name,
                    badge_html=badge_html)
