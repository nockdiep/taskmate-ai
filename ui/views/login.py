"""Trang chọn actor/project — ĐĂNG NHẬP GIẢ LẬP cho demo."""
from __future__ import annotations

import streamlit as st

from shared.models import ErrorCode
from ui.demo_backend import BackendError
from ui.components.sidebar import role_label
from ui.views import common, layout
from ui.views import ui_kit as ui


def render() -> None:
    _, mid, _ = st.columns([1, 2.2, 1])
    with mid:
        layout.page_header(None, 'TaskMate AI — Demo sandbox', icon_name='user')
        st.warning('**Mô phỏng đăng nhập cho demo.** Chọn actor và project để tạo phiên phía server. '
                   'Đây KHÔNG phải xác thực hay RBAC production: không mật khẩu, không IdP, dữ liệu mock.')
        flash = st.session_state.pop(common.FLASH_KEY, None)
        if flash:
            st.info(flash)

        backend = common.get_backend()
        try:
            options = backend.list_login_options()
        except BackendError as e:
            common.handle_error(e)
            return
        if not options:
            st.error('Mock không có project nào.')
            return

        with ui.card('login'):
            ui.html(ui.card_head('Vào sandbox', 'user'))
            by_project = {o.project.project_id: o for o in options}
            project_id = st.selectbox('Project', list(by_project),
                                      format_func=lambda pid: f'{by_project[pid].project.name}  ({pid})')
            opt = by_project[project_id]
            if not opt.actors:
                st.info('Project này chưa có actor demo.')
                return
            by_actor = {a[0]: a for a in opt.actors}
            actor_id = st.selectbox('Đăng nhập với vai trò', list(by_actor),
                                    format_func=lambda aid: f'{by_actor[aid][1]} — {by_actor[aid][2].value}  ({aid})')

            if st.button('Vào sandbox', type='primary', width='stretch'):
                try:
                    # Điểm duy nhất UI gửi actor_id: để CHỌN danh tính demo. Backend kiểm tra membership,
                    # tự xây ActorContext và chỉ trả lại token opaque.
                    new_token = backend.login_sandbox(actor_id, project_id)
                    common.clear_ui_session()  # không mang state UI của phiên trước sang actor/project mới
                    st.session_state[common.TOKEN_KEY] = new_token
                    st.rerun()
                except BackendError as e:
                    common.handle_error(e)

        _identity_help()


LOGIN_LIST_KEY = '_workspace_login_members'
LOGIN_ERROR_KEY = '_workspace_login_error'
LOGIN_LIST_TTL_S = 300.0
"""Danh sách thành viên ĐẦY ĐỦ (mọi roster đọc đủ) giữ tối đa 5 phút — chỉ để hiển thị lựa chọn."""
LOGIN_LIST_PARTIAL_TTL_S = 20.0
"""Danh sách CHƯA đầy đủ (có roster lỗi/thiếu) chỉ giữ rất ngắn: lần dựng trang sau đọc lại, không lưu vô thời hạn."""


def _login_list(backend, *, force: bool = False):
    """Danh sách hiển thị (không cấp quyền: bấm Đăng nhập luôn xác minh lại roster Plane mới)."""
    import time
    cached = st.session_state.get(LOGIN_LIST_KEY)
    if not force and isinstance(cached, dict):
        ttl = LOGIN_LIST_TTL_S if cached['view'].names_verified else LOGIN_LIST_PARTIAL_TTL_S
        if time.monotonic() - cached['at'] < ttl:
            return cached['view']
    st.session_state.pop(LOGIN_LIST_KEY, None)
    view = backend.list_login_members()
    if view.members:
        st.session_state[LOGIN_LIST_KEY] = {'view': view, 'at': time.monotonic()}
    return view


def render_member() -> None:
    """Workspace mode (bản redesign): chỉ chọn thành viên (Full name) rồi vào thẳng Dashboard 'Tất cả dự án'.
    Thông điệp phản ánh ĐÚNG nguồn danh tính: Plane (PlaneRoleDirectory) hoặc danh bạ phiên (ActorDirectory).

    Đăng nhập chỉ CẤP PHIÊN (backend.login_member); Dashboard tổng hợp tải SAU khi chuyển trang. Lỗi → form vẫn còn,
    hiển thị nguyên nhân (429/timeout/token/dữ liệu thiếu) và người dùng bấm lại để thử, không cần tải lại trình duyệt."""
    backend = common.get_backend()
    login_panel = st.empty()
    _, mid, _ = login_panel.container().columns([1, 2.2, 1])
    with mid:
        layout.page_header(None, 'TaskMate AI', icon_name='user')
        refresh = st.button('Làm mới danh sách thành viên')
        try:
            view = _login_list(backend, force=refresh)
        except BackendError as e:
            common.handle_error(e)
            return
        plane = view.source == 'plane'
        st.warning('**Đăng nhập sandbox, không phải xác thực production** (không mật khẩu, không IdP). '
                   + ('Danh sách thành viên và quyền theo từng dự án đọc trực tiếp từ Plane.' if plane else
                      'Danh sách thành viên lấy từ danh bạ phiên đã cấu hình.'))
        flash = st.session_state.pop(common.FLASH_KEY, None)
        if flash:
            st.info(flash)
        if not view.members:
            if plane:
                st.error('Không đọc được danh sách dự án / thành viên từ Plane, nên chưa có thành viên nào để đăng '
                         'nhập. Bấm "Làm mới danh sách thành viên" để thử lại. Không cần khai báo danh bạ thủ công.'
                         + (f' Chi tiết: {common.md_inline(view.error)}' if view.error else ''))
            else:
                st.error('Danh bạ phiên chưa có thành viên nào (hoặc không đọc được danh bạ).'
                         + (f' Chi tiết: {common.md_inline(view.error)}' if view.error else ''))
            return
        with ui.card('login'):
            ui.html(ui.card_head('Vào TaskMate', 'user'))
            by_id = {m.member_id: m for m in view.members}
            member_id = st.selectbox('Thành viên', list(by_id), format_func=lambda mid_: member_label(by_id[mid_]))
            if not view.names_verified:
                st.caption('Một số dự án chưa đọc đủ dữ liệu thành viên trên Plane — danh sách có thể chưa đầy đủ.'
                           if plane else 'Một số tên chưa đọc được từ Plane — đang hiển thị tên trong danh bạ phiên.')
            status = st.empty()                # trạng thái/lỗi NẰM TRONG form: không thay thế container đang vẽ
            last = st.session_state.get(LOGIN_ERROR_KEY)
            if last and last.get('member_id') == member_id:
                _show_login_error(status, last)
            label = 'Thử lại' if last and last.get('member_id') == member_id else 'Đăng nhập'
            if st.button(label, type='primary', width='stretch'):
                status.info('Đang xác minh quyền truy cập trên Plane…')
                try:
                    new_token = backend.login_member(member_id)
                except BackendError as e:
                    if e.error.code == ErrorCode.AUTH_FAILED:
                        common.handle_error(e)
                        return
                    st.session_state[LOGIN_ERROR_KEY] = {'member_id': member_id, 'code': e.error.code.value,
                                                         'message': e.error.safe_message,
                                                         'details': dict(e.error.details or {})}
                    _show_login_error(status, st.session_state[LOGIN_ERROR_KEY])
                    st.rerun()                 # vẽ lại form với nút "Thử lại" (không cần tải lại trình duyệt)
                    return
                st.session_state.pop(LOGIN_ERROR_KEY, None)
                st.session_state.pop(LOGIN_LIST_KEY, None)
                common.clear_member_session()
                st.session_state[common.MEMBER_TOKEN_KEY] = new_token
                login_panel.empty()            # gỡ form trước khi chuyển trang; Dashboard tải dữ liệu SAU đăng nhập
                st.rerun()
        _identity_help(workspace=True)


def member_label(option) -> str:
    """'Họ tên (Workspace Owner)' / 'Họ tên (Project Admin)' theo phạm vi backend trả; không có vai trò → chỉ họ
    tên. Chỉ là nhãn: đăng nhập và mở dự án vẫn xác minh quyền trên Plane như cũ."""
    label = role_label(option)
    return f'{option.full_name} ({label})' if label else option.full_name


def _show_login_error(slot, err: dict) -> None:
    details = err.get('details') or {}
    wait = details.get('retry_after_s')
    hint = (f' Có thể thử lại sau khoảng {int(wait + 0.999)} giây.' if wait else
            ' Bấm "Thử lại" để xác minh lại.' if details.get('cause') not in ('AUTH_FAILED', 'FORBIDDEN') else '')
    slot.error(f"**Đăng nhập chưa thành công.** {err.get('message')}{hint}")


def _identity_help(workspace: bool = False) -> None:
    first = ('1. Chỉ **Workspace Owner** (quản lý mọi dự án mình tham gia trên Plane) và **Project Admin** (chỉ dự án '
             'mình là Admin) được đăng nhập; Member/Guest không đăng nhập nhưng dữ liệu của họ vẫn được AI phân tích. '
             'Khi chọn một dự án, backend kiểm tra lại quyền trong dự án đó (roster Plane đọc đầy đủ) rồi mới mở.\n'
             if workspace else
             '1. Bạn chọn actor + project → backend kiểm tra actor có membership trong project (mock Plane members).\n')
    with st.expander('Danh tính hoạt động thế nào trong demo?', icon=':material/help:'):
        st.markdown(
            first +
            '2. Backend tạo phiên phía server và trả một **session token ngẫu nhiên**; UI chỉ giữ token này.\n'
            '3. Mọi lệnh sau đó (đọc review, gửi quyết định) chỉ gửi token; backend tự tra actor/project/vai trò.\n'
            '4. Body quyết định (`ReviewDecisionInput`) **không có** `actor_id`; gửi kèm sẽ bị từ chối '
            '(`extra=forbid`).\n'
            '5. Production: thay bước 1 bằng xác thực thật; F07/F06 kiểm tra quyền TaskMate ∩ Plane thật.')
