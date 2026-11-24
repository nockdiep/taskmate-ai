"""Cài đặt demo — chế độ Mock, trạng thái Plane, schema version, API Gate chưa xác minh, kịch bản mô phỏng lỗi,
phiên sandbox và reset.

Trạng thái Gate lấy theo docs/03 + docs/06: P01–P07 / G01–G10 = PENDING GATE cho tới khi có bằng chứng test thật.
Trang này KHÔNG đánh dấu PASS cho mục nào chưa có bằng chứng.
"""
from __future__ import annotations

import streamlit as st

from shared.models import SCHEMA_VERSION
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
        mode_card,
        plane_card,
        ('Schema version', SCHEMA_VERSION, 'blue', 'file', 'shared/models.py (Schema D0).'),
        ('Dữ liệu đọc', 'Đủ' if wi.read_complete else 'Thiếu', 'green' if wi.read_complete else 'orange', 'check',
         f'{len(wi.items)} Work Item · {len(wi.members)} member · {len(wi.cycles)} cycle'),
    ]
    with st.container(key='tm_kpi_row'):
        for col, (label, value, tone, icon_name, meta) in zip(st.columns(4, gap='medium'), cards):
            with col:
                ui.html(ui.kpi_card(label=label, value=value, tone=tone, icon_name=icon_name, meta=ui.esc(meta)))


def _reset_card(actor) -> None:
    """Reset dùng chung cho cả project: chỉ OWNER/AUTHORIZED_ROLE, phải xác nhận, báo rõ phạm vi."""
    with ui.card('set_reset'):
        ui.html(ui.card_head('Reset sandbox', 'history'))
        try:
            scope = common.get_backend().describe_reset(common.token())
        except BackendError as e:
            common.handle_error(e)
            return
        st.caption(f'Áp dụng cho **cả project** {common.md_code(actor.project_id)}: xóa đề xuất từ chat, approval, '
                   'kết quả Executor và Work Item trên Plane MOCK; đưa proposal mẫu về PENDING_REVIEW với review mới. '
                   f'Đang có **{scope.other_active_sessions}** phiên khác mở project này. Không ảnh hưởng: phiên đăng '
                   'nhập, chat, project khác, audit log, trace.')
        if not scope.allowed:
            st.caption(f'Yêu cầu quyền: {scope.reason}')
            return
        confirmed = st.checkbox('Tôi hiểu reset ảnh hưởng mọi phiên của project', key='tm_reset_confirm')
        if st.button('Reset dữ liệu demo', disabled=not confirmed, icon=':material/restart_alt:'):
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
    layout.page_header(actor, 'Cài đặt demo', 'Chế độ chạy, kết nối Plane, schema, API Gate và kịch bản mô phỏng lỗi.')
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
        with ui.card('set_gates'):
            ui.html(ui.card_head('API Gate chưa xác minh', 'shield',
                                 sub='Theo docs/03 và docs/06. Không có bằng chứng test thật → giữ PENDING GATE.'))
            rows = [[f'<b style="white-space:nowrap">{ui.esc(g)}</b>', ui.esc(desc), ui.esc(owner), ui.badge('PENDING GATE', 'orange', dot=True),
                     f'<span class="tm-cell-muted">{ui.esc(fallback)}</span>'] for g, desc, owner, fallback in GATES]
            ui.html(ui.table(['Gate', 'Nội dung', 'Nhánh', 'Trạng thái', 'Phương án khi chưa đạt'], rows))
        with ui.card('set_scenarios'):
            ui.html(ui.card_head('Kịch bản mô phỏng lỗi (mock)', 'alert',
                                 sub='Có trong mock và được kiểm bằng test tự động (pytest ui/tests). Chưa có nút '
                                     'kích hoạt trên UI cho các lỗi của Plane MOCK.'))
            rows = [[f'<b>{ui.esc(name)}</b>', f'<span class="tm-cell-muted">{ui.esc(how)}</span>', ui.esc(expect)]
                    for name, how, expect in SCENARIOS]
            ui.html(ui.table(['Kịch bản', 'Cách kích hoạt', 'Kết quả mong đợi'], rows))
    with right:
        if common.backend_mode() == 'agent':
            from ui.agent_backend import MAPPING_NOTES
            with ui.card('set_wiring'):
                ui.html(ui.card_head('Wiring UI → Agent', 'activity',
                                     sub='Trạng thái thật của từng thành phần (runtime.build_runtime).'))
                ui.html(ui.kv([(k, ui.esc(v)) for k, v in common.get_backend().wiring_info().items()]))
                st.caption('Chưa có hợp đồng UI ↔ backend: ' + common.md_inline(' '.join(MAPPING_NOTES.values())))
        with ui.card('set_plane'):
            ui.html(ui.card_head('Kết nối Plane', 'database'))
            live = common.backend_mode() == 'agent' and \
                common.get_backend().wiring_info().get('plane_read', '').startswith('LIVE')
            adapter = ui.badge('LIVE — chưa xác minh Gate', 'orange') if live else ui.badge('MOCK', 'violet')
            ui.html(ui.kv([('Adapter', adapter), ('Provenance', ui.esc(wi.provenance)),
                           ('Đọc lúc', ui.esc(common.fmt_dt(wi.fetched_at))),
                           ('Ghi Plane thật', ui.badge('Tắt', 'gray')),
                           ('WRITE credential', ui.esc('Chỉ Executor (F08) — UI/Agent không giữ'))]))
        with ui.card('set_session'):
            ui.html(ui.card_head('Phiên sandbox', 'user'))
            ui.html(ui.kv([('Actor', ui.esc(actor.display_name)), ('actor_id', ui.esc(actor.actor_id)),
                           ('Dự án', ui.esc(actor.project_name)), ('project_id', ui.esc(actor.project_id)),
                           ('Vai trò TaskMate', ui.esc(actor.taskmate_role.value)),
                           ('Vai trò Plane', ui.esc(actor.plane_role))]))
            st.caption('Đăng nhập giả lập: không mật khẩu, không IdP — KHÔNG phải xác thực/RBAC production.')
        _reset_card(actor)
