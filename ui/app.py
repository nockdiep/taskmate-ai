"""TaskMate AI — Streamlit UI demo (Nhánh 4): Dashboard / AI Workspace / Phê duyệt / Work Items / Trace & Audit /
Cài đặt demo, nối service MOCK.

Chạy từ thư mục gốc repo:
    streamlit run ui/app.py

Mô phỏng cho demo: phiên đăng nhập giả lập + Agent/F03/F07/Executor/Plane MOCK (ui/services).
KHÔNG phải xác thực/RBAC production, không ghi Plane thật.
"""
from __future__ import annotations

import sys
from pathlib import Path

# `streamlit run ui/app.py` chỉ thêm thư mục ui/ vào sys.path; thêm gốc repo để import shared/ và ui/.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import streamlit as st  # noqa: E402

from ui.components.theme import inject_theme  # noqa: E402
from ui.views import (  # noqa: E402
    alerts,
    chat,
    common,
    dashboard,
    history,
    layout,
    login,
    personnel,
    proposal,
    review,
    settings,
    trace,
    work_items,
    work_item_templates,
)

st.set_page_config(page_title='TaskMate AI', page_icon='✨', layout='wide', initial_sidebar_state='expanded')
inject_theme()   # CSS hiện có (giữ nguyên font) + CSS redesign (màu, sidebar, thành phần mới)

_RENDER = {
    'dashboard': dashboard.render, 'chat': chat.render, 'review': review.render,
    'personnel': personnel.render,
    'work_items': work_items.render, 'work_item_templates': work_item_templates.render,
    'trace': trace.render, 'settings': settings.render,
}


def _register_pages() -> tuple[dict, object, str | None]:
    pages = {key: st.Page(_RENDER[key], title=title, icon=f':material/{icon}:', url_path=key,
                          default=(key == 'dashboard'))
             for key, title, icon in layout.NAV}
    # Trang chỉ đăng ký khi backend hỗ trợ (backend demo không có hội thoại bền → không hiện menu).
    backend = common.get_backend()
    if callable(getattr(backend, 'list_conversations', None)):
        pages['history'] = st.Page(history.render, title='Lịch sử', icon=':material/history:', url_path='history')
    if getattr(backend, 'alerts_enabled', False) and common.is_workspace_mode():   # V3.2 (TASKMATE_PROACTIVE_ENABLED)
        pages['alerts'] = st.Page(alerts.render, title='Cảnh báo', icon=':material/notifications:', url_path='alerts')
    # Trang chi tiết đề xuất: có trong navigation (điều hướng thật, giữ session) nhưng không hiện trên menu.
    pages['proposal'] = st.Page(proposal.render, title='Chi tiết đề xuất', icon=':material/description:',
                                url_path='proposal')
    common.set_pages(pages)  # registry theo phiên (st.session_state), không dùng biến module chung
    nav = st.navigation(list(pages.values()), position='hidden')
    current = next((k for k, p in pages.items() if p.title == nav.title), None)
    return pages, nav, current


# Workspace mode: đăng nhập member → Dashboard (phạm vi "Tất cả dự án" = chưa có token dự án) → chọn dự án ở sidebar.
# Chế độ cũ (actor + project cố định) giữ nguyên.
workspace = common.is_workspace_mode()
member = common.current_member() if workspace else None
actor = common.current_actor() if (member is not None or not workspace) else None
if workspace and actor is not None and actor.plane_member_id != member.member_id:
    common.clear_ui_session()   # phiên project không thuộc member đang đăng nhập: không dùng
    actor = None
if workspace and member is None:
    common.set_pages({})
    layout.render_login_sidebar()
    nav = st.navigation([st.Page(login.render_member, title='Đăng nhập', icon=':material/login:', url_path='login')],
                        position='hidden')
elif workspace:
    _, nav, current = _register_pages()
    layout.render_sidebar(actor, current, member=member)
elif actor is None:
    common.set_pages({})
    layout.render_login_sidebar()
    nav = st.navigation([st.Page(login.render, title='Đăng nhập sandbox', icon=':material/login:', url_path='login')],
                        position='hidden')
else:
    _, nav, current = _register_pages()
    layout.render_sidebar(actor, current)

nav.run()
