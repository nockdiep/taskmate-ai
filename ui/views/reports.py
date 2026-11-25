"""Editable, project-scoped Plane progress reports and reviewed meeting minutes."""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import BackendError
from ui.components import ui_kit as kit
from ui.project_reports import (
    ProjectReportDraft,
    ReportError,
    ReportExportError,
    export_docx,
    export_pdf,
    report_filename,
)
from ui.views import common, layout
from ui.views import ui_kit as ui

_KIND_LABELS = {
    'Báo cáo tiến độ': 'PROGRESS_REPORT',
    'Biên bản rà soát tiến độ': 'MEETING_MINUTES',
}
GENERATE_REQUEST_KEY = 'tm_project_report_generate_requested'


def _request_report_generation() -> None:
    st.session_state[GENERATE_REQUEST_KEY] = True


def _draft_key(actor) -> str:
    return f'tm_project_report_draft_{actor.project_id}_{actor.actor_id}'


def _widget_cleanup_key(actor) -> str:
    return f'tm_project_report_cleanup_{actor.project_id}_{actor.actor_id}'


def _clear_draft(actor) -> None:
    st.session_state.pop(_draft_key(actor), None)
    st.session_state[_widget_cleanup_key(actor)] = True


def _cleanup_draft_widgets(actor) -> None:
    if not st.session_state.pop(_widget_cleanup_key(actor), False):
        return
    prefix = f'{_draft_key(actor)}_'
    for key in list(st.session_state.keys()):
        if isinstance(key, str) and key.startswith(prefix):
            st.session_state.pop(key, None)


def _render_draft(backend, actor, draft: ProjectReportDraft) -> None:
    key = _draft_key(actor)
    draft_prefix = f'{key}_{draft.draft_id}'
    with kit.section_card('Bản nháp cần xem lại', 'Chỉnh sửa và xác nhận trước khi lưu.', key='report_draft'):
        ui.html(ui.note(
            'Bản nháp được tổng hợp từ dữ liệu Plane tại thời điểm tạo; không đại diện cho cuộc họp đã diễn ra. '
            'Xác nhận nội dung và quyết định trước khi lưu.',
            'warn', 'alert'))
        if not draft.source_read_complete:
            st.warning('Nguồn Plane chưa đọc đầy đủ. Số liệu có thể chưa bao quát toàn bộ dự án.')
        title = st.text_input('Tiêu đề', value=draft.title, key=f'{draft_prefix}_title', max_chars=200)
        body = st.text_area('Nội dung (có thể chỉnh sửa trước khi lưu)', value=draft.body,
                            key=f'{draft_prefix}_body', height=520, max_chars=200_000)
        confirmed = st.checkbox('Tôi đã kiểm tra, duyệt nội dung và đồng ý lưu bản này.',
                                key=f'{draft_prefix}_confirmed')
        save_col, cancel_col = st.columns([1, 1])
        with save_col:
            if st.button('Xác nhận duyệt và lưu', type='primary', disabled=not confirmed,
                         key=f'{draft_prefix}_save'):
                try:
                    report = backend.save_project_report(common.token(), draft, title=title, body=body,
                                                         confirmed=confirmed)
                except BackendError as exc:
                    common.handle_error(exc)
                else:
                    _clear_draft(actor)
                    st.session_state[f'tm_project_report_flash_{actor.project_id}_{actor.actor_id}'] = (
                        f'Đã lưu “{report.title}”. Bản đã lưu có thể tải DOCX/PDF bên dưới.')
                    st.rerun()
        with cancel_col:
            if st.button('Hủy bản nháp', key=f'{draft_prefix}_cancel'):
                _clear_draft(actor)
                st.rerun()


def _render_saved_report(backend, token: str, report) -> None:
    status = 'Đọc đủ' if report.source_read_complete else 'Nguồn đọc chưa đủ'
    title = f'{report.title} · {report.saved_at.astimezone(common.BUSINESS_TIMEZONE).strftime("%d/%m/%Y %H:%M")}'
    with st.expander(title):
        st.caption(f'{status} · {report.source_item_count} Work Items · {report.source_provenance} · '
                   f'Người lưu: {report.author_name}')
        st.text_area('Nội dung đã lưu', value=report.body, disabled=True, height=360,
                     key=f'tm_saved_report_body_{report.report_id}')
        docx_col, pdf_col = st.columns(2)
        try:
            docx_data = export_docx(report)
        except ReportExportError as exc:
            docx_data = None
            st.error(str(exc))
        if docx_data is not None:
            with docx_col:
                st.download_button('Tải DOCX', docx_data,
                                   file_name=report_filename(report, 'docx'),
                                   mime='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                                   key=f'tm_report_docx_{report.report_id}')
        try:
            pdf_data = export_pdf(report)
        except ReportExportError as exc:
            pdf_data = None
            st.error(str(exc))
        if pdf_data is not None:
            with pdf_col:
                st.download_button('Tải PDF', pdf_data, file_name=report_filename(report, 'pdf'),
                                   mime='application/pdf', key=f'tm_report_pdf_{report.report_id}')

        if report.report_kind == 'MEETING_MINUTES':
            st.caption('Chỉ nội dung được ghi rõ là đã thống nhất mới có thể gửi thành đề xuất; gợi ý không tự thành quyết định.')
            with st.popover('ⓘ Gửi biên bản vào AI Workspace', icon=':material/info:'):
                st.markdown('Nội dung đã lưu được đưa qua bước phân tích biên bản; các đề xuất mới vẫn cần được xem lại '
                            'và phê duyệt trước khi ghi lên Plane.')
            if st.button('Gửi biên bản đã lưu vào AI Workspace (F02)',
                         key=f'tm_report_f02_{report.report_id}'):
                try:
                    backend.submit_saved_report_to_f02(token, report.report_id)
                except BackendError as exc:
                    common.handle_error(exc)
                else:
                    st.success('Đã gửi nội dung biên bản vào F02. Mở AI Workspace để kiểm tra các đề xuất.')
                    pages = common.pages()
                    if 'chat' in pages:
                        st.page_link(pages['chat'], label='Mở AI Workspace', icon=':material/chat:')


def render() -> None:
    actor = common.require_actor()
    _cleanup_draft_widgets(actor)
    backend = common.get_backend()
    is_live = common.backend_mode() == 'agent' and getattr(backend, 'plane_live', False)
    layout.page_header(
        actor, 'Báo cáo', 'Tạo, rà soát và lưu tài liệu tiến độ.',
        actions=[
            {'label': 'Tạo bản nháp', 'key': 'tm_report_create_header', 'type': 'primary',
             'icon': 'description', 'on_click': _request_report_generation,
             'disabled': not is_live or bool(st.session_state.get(_draft_key(actor)))},
            {'label': 'ⓘ', 'key': 'tm_report_header_info', 'icon': 'info',
             'popover': 'Bản nháp được tạo từ dữ liệu Plane READ, cần người dùng chỉnh sửa và xác nhận trước khi lưu. '
                        'Biên bản chưa tự biến gợi ý thành quyết định; chỉ nội dung được xác nhận mới có thể gửi qua F02.'},
        ],
    )
    if common.backend_mode() != 'agent':
        st.info('Trang này tạo tài liệu từ dữ liệu Plane thật; hãy khởi chạy Agent UI live để sử dụng. '
                'Bản demo không được dùng làm báo cáo thật.')
        return

    if not getattr(backend, 'plane_live', False):
        st.warning('Báo cáo từ Plane chỉ khả dụng khi kết nối READ đang ở chế độ LIVE.')
        return

    token = common.token()
    flash_key = f'tm_project_report_flash_{actor.project_id}_{actor.actor_id}'
    flash = st.session_state.pop(flash_key, None)
    if flash:
        st.success(flash)
    try:
        reports = backend.list_project_reports(token)
    except BackendError as exc:
        common.handle_error(exc)
        return
    draft_key = _draft_key(actor)
    draft = st.session_state.get(draft_key)
    if draft is not None and (not isinstance(draft, ProjectReportDraft)
                              or draft.project_id != actor.project_id or draft.author_id != actor.actor_id):
        _clear_draft(actor)
        _cleanup_draft_widgets(actor)
        draft = None

    with st.container(key='tm_report_kpis'):
        col1, col2 = st.columns(2, gap='medium')
        with col1:
            kit.kpi_card('Tài liệu đã lưu', len(reports), hint='Báo cáo và biên bản của dự án')
        with col2:
            kit.kpi_card('Bản nháp cần duyệt', 1 if draft is not None else 0,
                         hint='Chưa lưu, chỉ hiển thị trong phiên hiện tại',
                         badge=('Cần xem lại', 'warning') if draft is not None else ('Không có', 'neutral'))

    if draft is None:
        with kit.section_card('Tạo tài liệu', 'Chọn định dạng nội dung trước khi tạo bản nháp.',
                              key='report_create'):
            label = st.selectbox('Loại tài liệu', list(_KIND_LABELS), key='tm_report_kind')
            st.caption('Số liệu lấy từ Plane. Gợi ý cần được xác nhận, chưa phải quyết định đã duyệt.')
        if st.session_state.pop(GENERATE_REQUEST_KEY, False):
            try:
                draft = backend.create_project_report_draft(token, _KIND_LABELS[label])
            except BackendError as exc:
                common.handle_error(exc)
            except ReportError as exc:
                st.error(str(exc))
            else:
                st.session_state[draft_key] = draft
                st.rerun()
    else:
        _render_draft(backend, actor, draft)

    with kit.section_card('Tài liệu đã lưu', f'{len(reports)} báo cáo hoặc biên bản.', key='report_saved'):
        if not reports:
            kit.empty_state('Chưa có tài liệu đã lưu', 'Tạo bản nháp, chỉnh sửa và xác nhận để lưu.',
                            key='saved_reports')
        else:
            for report in reports:
                _render_saved_report(backend, token, report)
