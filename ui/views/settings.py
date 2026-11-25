"""Cài đặt demo — chế độ Mock, trạng thái Plane, schema version, API Gate chưa xác minh, kịch bản mô phỏng lỗi,
phiên sandbox và reset.

Trạng thái Gate lấy theo docs/03 + docs/06: P01–P07 / G01–G10 = PENDING GATE cho tới khi có bằng chứng test thật.
Trang này KHÔNG đánh dấu PASS cho mục nào chưa có bằng chứng.
"""
from __future__ import annotations

import streamlit as st

from shared.models import SCHEMA_VERSION
from ui.components import ui_kit as kit
from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

# docs/03_DEPENDENCIES_RISKS_GATES.md — chưa có bằng chứng test → PENDING GATE.
GATES = [
    ('G01–G04', 'Auth, tool discovery, READ, history', 'Plane', 'READ mock có provenance; FastMCP/REST qua ADR'),
    ('G05–G06', 'Create / update / cycle (WRITE)', 'Plane', 'F08 mock adapter — demo ghi rõ MOCK'),
    ('G07 / G09', 'Isolation / scope credential', 'Plane + Validator', 'Không bật live WRITE khi chưa PASS'),
    ('G08', '401 / 403 / 429 / timeout', 'Plane + Validator', 'Read-back / đối soát, NEEDS_MANUAL_CHECK'),
    ('G10', 'Seat, history timestamps (dữ liệu F03)', 'Plane + F03', 'Seed demo + limitations, không tuyên bố data_complete'),
    ('P01–P07', 'Gate tích hợp Plane theo D0', 'Leader + các nhánh', 'Dùng mock adapter, gắn nhãn MOCK'),
]
# Kịch bản lỗi có trong mock (ui/services) và được kiểm bằng test tự động (ui/tests). Chưa có nút kích hoạt trên UI.
SCENARIOS = [
    ('Timeout khi CREATE', 'Plane MOCK `fail_next_writes=CREATE_TIMEOUT`', 'Đối soát theo client_ref; không xác định '
     '→ UNKNOWN_RESULT / NEEDS_MANUAL_CHECK, không retry mù'),
    ('Lỗi bước gắn Cycle', 'Plane MOCK `fail_next_writes=ATTACH_CYCLE`', 'PARTIAL_SUCCESS, giữ Plane ID, không tạo lại (D18)'),
    ('Đọc thiếu trang', 'Plane MOCK `incomplete_reads`', 'Agent dừng READ_FAILED; F07 READ-001 là chốt cuối'),
    ('Giao cho guest / ngoài phạm vi', 'Chat: “Giao cho Lan …” (MiniShop)', 'F07-SCOPE-001 chặn, không tạo review'),
    ('Giả mạo actor_id', 'Nút “Gửi request giả mạo” ở Phê duyệt', 'VALIDATION_FAILED (extra=forbid), actor từ session'),
    ('Hash / revision cũ', 'Duyệt sau khi phiên khác EDIT', 'APPROVAL_INVALID / form cũ không duyệt revision mới'),
    ('Gửi trùng submission_id', 'Bấm lại / gửi lại request', 'ALREADY_PROCESSED hoặc CONFLICT (D25)'),
    ('Review hết hạn 24h', 'TTL D20', 'EXPIRED — cần review mới, không ghi'),
]


def _status_cards(wi, actor) -> None:
    if common.backend_mode() == 'agent':
        info = common.get_backend().wiring_info()
        live = info.get('plane_read', '').startswith('LIVE')
        mode_card = ('Chế độ', 'AGENT', 'blue', 'bot', 'Agent LangGraph + F07 + F06 thật (ui.agent_backend).')
        plane_card = ('Kết nối Plane', 'LIVE (chưa xác minh)' if live else 'MOCK', 'orange', 'link',
                      info.get('plane_read', '?'))
    else:
        mode_card = ('Chế độ', 'MOCK', 'violet', 'database',
                     'Agent F05, F03, F07, F08 và Plane đều là mock trong ui/services.')
        plane_card = ('Kết nối Plane', 'Chưa kết nối', 'orange', 'link', 'Plane MOCK in-memory — không gọi Plane Cloud.')
    cards = [
        (mode_card[0], mode_card[1], 'primary', mode_card[4]),
        (plane_card[0], plane_card[1], 'warning', plane_card[4]),
        ('Phiên bản schema', SCHEMA_VERSION, 'neutral', 'Hợp đồng dữ liệu đang dùng'),
        ('Dữ liệu đọc', 'Đủ' if wi.read_complete else 'Thiếu',
         'success' if wi.read_complete else 'warning',
         f'{len(wi.items)} Work Item · {len(wi.members)} thành viên · {len(wi.cycles)} Sprint'),
    ]
    with st.container(key='tm_settings_kpis'):
        for col, (label, value, tone, hint) in zip(st.columns(4, gap='medium'), cards):
            with col:
                kit.kpi_card(label, value, tone=tone, hint=hint)


def _reset_card(actor) -> None:
    """Reset dùng chung cho cả project: chỉ OWNER/AUTHORIZED_ROLE, phải xác nhận, báo rõ phạm vi."""
    with kit.section_card('Dữ liệu demo', 'Tác vụ quản lý phiên sandbox.', key='settings_reset'):
        with st.popover('ⓘ Phạm vi reset', icon=':material/info:'):
            st.markdown('Reset tác động đến dữ liệu demo của toàn dự án, gồm đề xuất, phê duyệt và Work Item giả lập. '
                        'Trace và audit được giữ lại; không ảnh hưởng phiên đăng nhập hoặc dự án khác.')
        try:
            scope = common.get_backend().describe_reset(common.token())
        except BackendError as e:
            common.handle_error(e)
            return
        st.caption(f'Dự án hiện tại: **{common.md_code(actor.project_id)}** · '
                   f'{scope.other_active_sessions} phiên khác đang mở dự án.')
        if not scope.allowed:
            st.caption(f'Yêu cầu quyền: {scope.reason}')
            return
        confirmed = st.checkbox('Tôi hiểu reset ảnh hưởng mọi phiên của project', key='tm_reset_confirm')
        if st.button('Reset dữ liệu demo', disabled=not confirmed, icon=':material/restart_alt:',
                     type='primary', key='tm_settings_reset_button'):
            try:
                res = common.get_backend().reset_project(common.token())
                st.session_state.pop('tm_last_review_response', None)
                st.session_state.pop('tm_reset_confirm', None)
                st.toast(f'Đã reset sandbox (lần {res.epoch}); {res.other_active_sessions} phiên khác bị ảnh hưởng.')
                st.rerun()
            except BackendError as e:
                common.handle_error(e)


def render() -> None:
    actor = common.require_actor()
    layout.page_header(
        actor, 'Cài đặt', 'Trạng thái kết nối và cấu hình phiên hiện tại.',
        actions=[
            {'label': 'AI Workspace', 'key': 'tm_settings_workspace', 'type': 'primary',
             'page': 'chat', 'icon': 'chat'},
            {'label': 'ⓘ', 'key': 'tm_settings_info', 'icon': 'info',
             'popover': 'Trang này hiển thị trạng thái runtime và các cổng kiểm tra; hiện chưa có thiết lập cá nhân '
                        'có thể chỉnh sửa để lưu. Reset dữ liệu demo là tác vụ riêng, cần xác nhận và quyền phù hợp.'},
        ],
    )
    try:
        wi = common.get_backend().get_work_items_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    _status_cards(wi, actor)

    with st.container(key='tm_stack_set'):
        _settings_columns(wi, actor)


def _settings_columns(wi, actor) -> None:
    left, right = st.columns([1.6, 1], gap='medium')
    with left:
        with kit.section_card('Cổng kiểm tra', 'Các mục chưa có bằng chứng kiểm thử live.', key='settings_gates'):
            with st.popover('ⓘ Ý nghĩa trạng thái', icon=':material/info:'):
                st.markdown('Các cổng vẫn ở trạng thái chờ cho tới khi có bằng chứng kiểm thử thực tế. MOCK không được '
                            'coi là xác nhận tích hợp Plane live.')
            rows = [[f'<b style="white-space:nowrap">{ui.esc(g)}</b>', ui.esc(desc), ui.esc(owner),
                     kit.status_badge('Chờ xác minh', 'warning'), f'<span class="tm-cell-muted">{ui.esc(fallback)}</span>']
                    for g, desc, owner, fallback in GATES]
            with st.expander('Xem danh sách cổng và phương án dự phòng'):
                ui.html(ui.table(['Gate', 'Nội dung', 'Nhánh', 'Trạng thái', 'Phương án khi chưa đạt'], rows))
        with kit.section_card('Kịch bản kiểm thử', 'Các tình huống mô phỏng được bao phủ trong bộ test.',
                              key='settings_scenarios'):
            with st.expander('Xem kịch bản và kết quả mong đợi'):
                rows = [[f'<b>{ui.esc(name)}</b>', f'<span class="tm-cell-muted">{ui.esc(how)}</span>',
                         ui.esc(expect)] for name, how, expect in SCENARIOS]
                ui.html(ui.table(['Kịch bản', 'Cách kích hoạt', 'Kết quả mong đợi'], rows))
    with right:
        if common.backend_mode() == 'agent':
            from ui.agent_backend import MAPPING_NOTES
            with kit.section_card('Kết nối dịch vụ', 'Trạng thái các thành phần đang chạy.', key='settings_wiring'):
                ui.html(ui.kv([(k, ui.esc(v)) for k, v in common.get_backend().wiring_info().items()]))
                with st.expander('Chi tiết tích hợp'):
                    st.caption('Ghi chú ánh xạ UI ↔ backend: ' + common.md_inline(' '.join(MAPPING_NOTES.values())))
        with kit.section_card('Kết nối Plane', 'Đọc dữ liệu và trạng thái ghi.', key='settings_plane'):
            live = common.backend_mode() == 'agent' and \
                common.get_backend().wiring_info().get('plane_read', '').startswith('LIVE')
            adapter = ui.badge('LIVE — chưa xác minh Gate', 'orange') if live else ui.badge('MOCK', 'violet')
            ui.html(ui.kv([('Adapter', adapter), ('Provenance', ui.esc(wi.provenance)),
                           ('Đọc lúc', ui.esc(common.fmt_dt(wi.fetched_at))),
                           ('Ghi Plane thật', ui.badge('Tắt', 'gray')),
                           ('WRITE credential', ui.esc('Chỉ Executor (F08) — UI/Agent không giữ'))]))
        with kit.section_card('Phiên hiện tại', 'Danh tính và dự án được lấy từ phiên đăng nhập.',
                              key='settings_session'):
            ui.html(ui.kv([('Actor', ui.esc(actor.display_name)), ('actor_id', ui.esc(actor.actor_id)),
                           ('Dự án', ui.esc(actor.project_name)), ('project_id', ui.esc(actor.project_id)),
                           ('Vai trò TaskMate', ui.esc(actor.taskmate_role.value)),
                           ('Vai trò Plane', ui.esc(actor.plane_role))]))
            with st.popover('ⓘ Trạng thái đăng nhập', icon=':material/info:'):
                st.markdown('Đăng nhập sandbox là giả lập, không thay thế IdP hay RBAC production.')
        _reset_card(actor)
