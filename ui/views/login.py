"""Trang chọn người dùng — ĐĂNG NHẬP GIẢ LẬP (danh bạ cấu hình, không phải xác thực production).

Người dùng chỉ chọn TÀI KHOẢN. Dự án không chọn ở đây: sau khi vào, phiên mở dự án đầu tiên mà tài khoản tham gia và
Dashboard liệt kê mọi dự án của tài khoản đó (đổi dự án ở góc trên bên phải hoặc nút "Xem chi tiết").
"""
from __future__ import annotations

from dataclasses import dataclass, field

import streamlit as st

from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

ACTOR_LABEL = 'Đăng nhập với vai trò'


@dataclass
class LoginUser:
    actor_id: str
    display_name: str
    roles: list[str] = field(default_factory=list)           # vai trò TaskMate theo từng project (không trùng)
    projects: list[tuple[str, str]] = field(default_factory=list)   # (project_id, tên) theo thứ tự danh bạ

    @property
    def default_project(self) -> str:
        return self.projects[0][0]


def login_users(options) -> list[LoginUser]:
    """Gộp lựa chọn đăng nhập (theo project) thành danh sách tài khoản, giữ thứ tự xuất hiện."""
    users: dict[str, LoginUser] = {}
    for opt in options:
        for actor_id, name, role in opt.actors:
            u = users.setdefault(actor_id, LoginUser(actor_id, name))
            if role.value not in u.roles:
                u.roles.append(role.value)
            u.projects.append((opt.project.project_id, opt.project.name))
    return list(users.values())


def _label(u: LoginUser) -> str:
    n = len(u.projects)
    return f'{u.display_name} — {"/".join(u.roles)} · {n} dự án  ({u.actor_id})'


def render() -> None:
    backend = common.get_backend()
    _, mid, _ = st.columns([1, 2.2, 1])
    with mid:
        live_agent = common.backend_mode() == 'agent' and bool(getattr(backend, 'plane_live', False))
        layout.page_header(None, 'TaskMate AI' if live_agent else 'TaskMate AI — Demo sandbox',
                           'Chọn tài khoản được cấu hình để bắt đầu.' if live_agent else
                           'Chọn tài khoản để bắt đầu phiên sandbox (dữ liệu mô phỏng).')
        if live_agent:
            st.warning('**Đăng nhập bằng mapping cấu hình, không phải xác thực người dùng.** '
                       'Chỉ chọn tài khoản được cấu hình trong danh bạ TaskMate.')
        else:
            st.warning('**Mô phỏng đăng nhập cho demo.** Chọn tài khoản để tạo phiên phía server. '
                       'Đây KHÔNG phải xác thực hay RBAC production: không mật khẩu, không IdP, dữ liệu mock.')
        flash = st.session_state.pop(common.FLASH_KEY, None)
        if flash:
            st.info(flash)

        try:
            users = login_users(backend.list_login_options())
        except BackendError as e:
            common.handle_error(e)
            return
        if not users:
            st.error('Không có tài khoản nào được cấu hình.')
            return

        with ui.card('login'):
            ui.html(ui.card_head('Vào TaskMate' if live_agent else 'Vào sandbox', 'user'))
            by_actor = {u.actor_id: u for u in users}
            actor_id = st.selectbox(ACTOR_LABEL, list(by_actor), format_func=lambda aid: _label(by_actor[aid]))
            user = by_actor[actor_id]
            names = ', '.join(name for _, name in user.projects)
            st.caption(f'Dự án tham gia: {common.md_inline(names)}')

            if st.button('Vào TaskMate' if live_agent else 'Vào sandbox', type='primary', width='stretch'):
                try:
                    # Điểm duy nhất UI gửi actor_id: để CHỌN danh tính. Backend kiểm tra membership của project
                    # mặc định, tự xây ActorContext và chỉ trả lại token opaque.
                    new_token = backend.login_sandbox(actor_id, user.default_project)
                    common.clear_ui_session()  # không mang state UI của phiên trước sang tài khoản mới
                    st.session_state[common.TOKEN_KEY] = new_token
                    st.rerun()
                except BackendError as e:
                    common.handle_error(e)

        with st.expander('Danh tính hoạt động thế nào trong demo?', icon=':material/help:'):
            st.markdown(
                '1. Bạn chọn tài khoản → backend kiểm tra tài khoản có membership trong dự án (Plane members).\n'
                '2. Backend tạo phiên phía server và trả một **session token ngẫu nhiên**; UI chỉ giữ token này.\n'
                '3. Mọi lệnh sau đó (đọc review, gửi quyết định) chỉ gửi token; backend tự tra actor/project/vai trò.\n'
                '4. Đổi dự án = backend tạo phiên mới cho đúng tài khoản trong dự án đó (vai trò có thể khác nhau).\n'
                '5. Production: thay bước 1 bằng xác thực thật; F07/F06 kiểm tra quyền TaskMate ∩ Plane thật.')
