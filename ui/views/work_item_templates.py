"""Workspace and project Work Item template library."""
from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path

import streamlit as st

from shared.models import BUSINESS_TIMEZONE, ApproverRole
from ui.components import ui_kit as kit
from ui.services.text import fold
from ui.services.work_item_template_store import (
    TemplateStoreError,
    WorkItemTemplate,
    WorkItemTemplateStore,
    template_store_path,
)
from ui.views import common, layout
from ui.views import ui_kit as ui

logger = logging.getLogger(__name__)

FORM_MODE_KEY = 'tm_template_form_mode'
FORM_ID_KEY = 'tm_template_form_id'
ARCHIVE_CONFIRM_KEY = 'tm_template_archive_confirm'
FLASH_KEY = 'tm_template_flash'
SEARCH_KEY = 'tm_template_search'
SCOPE_FILTER_KEY = 'tm_template_scope_filter'
STATUS_FILTER_KEY = 'tm_template_status_filter'


@st.cache_resource(show_spinner=False)
def _store(path: str) -> WorkItemTemplateStore:
    return WorkItemTemplateStore(path)


def _open_create() -> None:
    st.session_state[FORM_MODE_KEY] = 'create'
    st.session_state.pop(FORM_ID_KEY, None)


def _close_form() -> None:
    st.session_state.pop(FORM_MODE_KEY, None)
    st.session_state.pop(FORM_ID_KEY, None)


def _open_edit(template_id: str) -> None:
    st.session_state[FORM_MODE_KEY] = 'edit'
    st.session_state[FORM_ID_KEY] = template_id


def _edit_allowed(item: WorkItemTemplate, actor) -> bool:
    return item.created_by == actor.plane_member_id or actor.taskmate_role == ApproverRole.OWNER


def _split_lines(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip()]


def _split_keywords(value: str) -> list[str]:
    return [word.strip() for word in value.split(',') if word.strip()]


def _flash(message: str, kind: str = 'success') -> None:
    st.session_state[FLASH_KEY] = (kind, message)


def _form(store: WorkItemTemplateStore, actor, item: WorkItemTemplate | None, mode: str) -> None:
    is_edit = mode == 'edit'
    if is_edit and item is None:
        raise TemplateStoreError('Không tìm thấy template cần chỉnh sửa.')
    form_title = 'Chỉnh sửa template' if is_edit else 'Tạo template mới'
    with kit.section_card(form_title, 'Ở chế độ Agent, mẫu phù hợp có thể tự điền mô tả và tiêu chí còn trống trong bản nháp chatbot.',
                          key='template_editor'):
        if is_edit:
            scope_label = 'Dùng chung toàn workspace' if item.scope == 'WORKSPACE' else \
                f'Chỉ trong project · {ui.esc(actor.project_name)}'
            st.caption(f'Phạm vi: {scope_label} · Phiên bản {item.version}')
        with st.form(key=f'tm_template_form_{mode}_{item.template_id if item else "new"}_'
                             f'{item.version if item else 1}', border=False):
            name = st.text_input('Tên mẫu *', value=item.name if item else '',
                                 placeholder='Ví dụ: Kiểm thử API')
            keywords = st.text_input(
                'Từ khóa nhận diện',
                value=', '.join(item.keywords) if item else '',
                placeholder='Ví dụ: API, kiểm thử, backend',
                help='Phân cách bằng dấu phẩy; giúp tìm mẫu dễ hơn.',
            )
            description = st.text_area(
                'Mô tả',
                value=item.description if item else '',
                placeholder='Mục tiêu, phạm vi và nội dung công việc…',
                height=150,
            )
            criteria = st.text_area(
                'Tiêu chí nghiệm thu (mỗi dòng một tiêu chí)',
                value='\n'.join(item.acceptance_criteria) if item else '',
                placeholder='Ví dụ: API trả đúng mã trạng thái và schema đã thống nhất.',
                height=170,
            )
            scope = 'PROJECT'
            if not is_edit:
                scope = st.selectbox(
                    'Phạm vi sử dụng',
                    ['PROJECT', 'WORKSPACE'],
                    format_func=lambda value: 'Chỉ project hiện tại' if value == 'PROJECT'
                    else 'Dùng chung toàn workspace',
                    help='Template workspace sẽ hiển thị trong mọi project của workspace này.',
                )
                if scope == 'WORKSPACE':
                    st.caption('Mẫu dùng chung sẽ hiển thị với thành viên ở các project khác.')
            save = st.form_submit_button('Lưu template', type='primary', icon=':material/save:')

        if not save:
            return
        try:
            if is_edit:
                store.update(
                    template_id=item.template_id,
                    project_id=actor.project_id,
                    editor_id=actor.plane_member_id,
                    is_owner=actor.taskmate_role == ApproverRole.OWNER,
                    expected_version=item.version,
                    name=name,
                    description=description,
                    acceptance_criteria=_split_lines(criteria),
                    keywords=_split_keywords(keywords),
                )
                _flash('Đã cập nhật template.')
            else:
                store.create(
                    scope=scope, project_id=actor.project_id if scope == 'PROJECT' else None,
                    name=name, description=description,
                    acceptance_criteria=_split_lines(criteria), keywords=_split_keywords(keywords),
                    created_by=actor.plane_member_id, creator_name=actor.display_name,
                )
                _flash('Đã thêm template vào thư viện.')
            _close_form()
            st.rerun()
        except TemplateStoreError as exc:
            st.error(str(exc))
        except (OSError, sqlite3.Error):
            logger.exception('Could not save Work Item template')
            st.error('Không thể lưu template do lỗi cơ sở dữ liệu. Dữ liệu nhập vẫn còn trên biểu mẫu.')


def _card(item: WorkItemTemplate, actor, store: WorkItemTemplateStore, *, archived: bool) -> None:
    card_key = f'tm_template_card_{ui.safe_key(item.template_id)}'
    with st.container(border=True, key=card_key):
        scope_label = 'Workspace' if item.scope == 'WORKSPACE' else actor.project_name
        scope_tone = 'blue' if item.scope == 'WORKSPACE' else 'gray'
        ui.html(
            f'<div class="tm-template-card__top">{ui.badge(scope_label, scope_tone)}'
            f'{ui.badge("Đã lưu trữ", "gray") if archived else ui.badge("Đang sử dụng", "green")}</div>'
            f'<div class="tm-template-card__title">{ui.esc(item.name)}</div>'
        )
        if item.keywords:
            ui.html('<div class="tm-template-card__keywords">' +
                    ''.join(ui.badge(word, 'blue') for word in item.keywords) + '</div>')
        if item.description:
            st.markdown(f'**Mô tả**  \n{common.md(item.description)}')
        if item.acceptance_criteria:
            st.markdown('**Tiêu chí nghiệm thu**')
            for criterion in item.acceptance_criteria:
                st.markdown(f'- {common.md_inline(criterion)}')
        ui.html(
            f'<div class="tm-template-card__meta">Tạo bởi {ui.esc(item.creator_name)}'
            f' · Cập nhật {item.updated_at.astimezone(BUSINESS_TIMEZONE).strftime("%d/%m/%Y")}'
            f' · v{item.version}</div>'
        )

        may_manage = _edit_allowed(item, actor)
        if archived:
            if may_manage and st.button('Khôi phục', key=f'tm_template_restore_{item.template_id}',
                                        icon=':material/restore:', type='secondary'):
                try:
                    store.restore(
                        template_id=item.template_id, project_id=actor.project_id,
                        editor_id=actor.plane_member_id,
                        is_owner=actor.taskmate_role == ApproverRole.OWNER,
                        expected_version=item.version,
                    )
                    _flash('Đã khôi phục template.')
                    st.rerun()
                except TemplateStoreError as exc:
                    st.error(str(exc))
                except (OSError, sqlite3.Error):
                    logger.exception('Could not restore Work Item template')
                    st.error('Không thể khôi phục template do lỗi cơ sở dữ liệu.')
            return

        if not may_manage:
            return
        edit_col, archive_col = st.columns(2, gap='small')
        with edit_col:
            if st.button('Chỉnh sửa', key=f'tm_template_edit_{item.template_id}',
                         icon=':material/edit:', width='stretch'):
                _open_edit(item.template_id)
                st.rerun()
        with archive_col:
            confirm_id = st.session_state.get(ARCHIVE_CONFIRM_KEY)
            if confirm_id == item.template_id:
                st.warning('Mẫu sẽ được lưu trữ, không xóa vĩnh viễn.')
                yes, no = st.columns(2)
                with yes:
                    if st.button('Xác nhận xóa', key=f'tm_template_archive_yes_{item.template_id}',
                                 type='primary', width='stretch'):
                        try:
                            store.archive(
                                template_id=item.template_id, project_id=actor.project_id,
                                editor_id=actor.plane_member_id,
                                is_owner=actor.taskmate_role == ApproverRole.OWNER,
                                expected_version=item.version,
                            )
                            st.session_state.pop(ARCHIVE_CONFIRM_KEY, None)
                            _flash('Đã xóa template khỏi danh sách đang sử dụng. Có thể khôi phục trong mục Đã lưu trữ.')
                            st.rerun()
                        except TemplateStoreError as exc:
                            st.error(str(exc))
                        except sqlite3.Error:
                            logger.exception('Could not archive Work Item template')
                            st.error('Không thể lưu trữ template do lỗi cơ sở dữ liệu.')
                with no:
                    if st.button('Hủy', key=f'tm_template_archive_no_{item.template_id}', width='stretch'):
                        st.session_state.pop(ARCHIVE_CONFIRM_KEY, None)
                        st.rerun()
            elif st.button('Xóa', key=f'tm_template_archive_{item.template_id}',
                           icon=':material/archive:', type='secondary', width='stretch',
                           help='Lưu trữ mẫu để có thể khôi phục sau này.'):
                st.session_state[ARCHIVE_CONFIRM_KEY] = item.template_id
                st.rerun()


def _matches(item: WorkItemTemplate, query: str) -> bool:
    normalized = fold(query)
    if not normalized:
        return True
    content = fold(' '.join((item.name, item.description, *item.keywords, *item.acceptance_criteria)))
    return normalized in content


def render() -> None:
    actor = common.require_project()
    data_dir = Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent')
    try:
        store = _store(str(template_store_path(data_dir)))
    except (OSError, sqlite3.Error):
        logger.exception('Could not open Work Item template database')
        layout.page_header(actor, 'Work Item Templates', 'Quản lý các mẫu mô tả và tiêu chí nghiệm thu.',
                           icon_name='library_books')
        st.error('Không thể mở cơ sở dữ liệu template. Hãy kiểm tra quyền truy cập thư mục dữ liệu.')
        return

    mode = st.session_state.get(FORM_MODE_KEY)
    layout.page_header(
        actor,
        'Work Item Templates',
        'Lưu và quản lý các mẫu mô tả, tiêu chí nghiệm thu theo workspace hoặc project.',
        icon_name='library_books',
        actions=[{
            'label': 'Đóng biểu mẫu' if mode else 'Thêm template',
            'key': 'tm_template_header_action',
            'type': 'secondary' if mode else 'primary',
            'icon': 'close' if mode else 'add',
            'on_click': _close_form if mode else _open_create,
        }],
    )

    flash = st.session_state.pop(FLASH_KEY, None)
    if flash:
        kind, message = flash
        getattr(st, kind if kind in ('success', 'warning', 'info', 'error') else 'success')(message)
    st.caption('Ở chế độ Agent, chatbot chỉ tự điền mô tả và tiêu chí còn trống khi tìm được một mẫu đủ phù hợp; các trường bạn đã nhập được giữ nguyên.')

    template_id = st.session_state.get(FORM_ID_KEY)
    selected = store.get_visible(template_id, actor.project_id) if template_id else None
    if mode == 'edit' and (selected is None or not _edit_allowed(selected, actor)):
        _close_form()
        st.warning('Template không còn khả dụng hoặc bạn không có quyền chỉnh sửa.')
        mode = None
    if mode in ('create', 'edit'):
        _form(store, actor, selected, mode)

    try:
        all_items = store.list_visible(actor.project_id, include_archived=True)
    except sqlite3.Error:
        logger.exception('Could not read Work Item templates')
        st.error('Không thể tải danh sách template do lỗi cơ sở dữ liệu.')
        return
    active_items = [item for item in all_items if item.archived_at is None]
    archived_items = [item for item in all_items if item.archived_at is not None]
    with st.container(key='tm_template_kpis'):
        columns = st.columns(3, gap='medium')
        stats = [
            ('Đang sử dụng', len(active_items), 'Tất cả mẫu khả dụng trong phạm vi hiện tại'),
            ('Dùng chung workspace', sum(item.scope == 'WORKSPACE' for item in active_items),
             'Có thể dùng lại ở project khác'),
            ('Đã lưu trữ', len(archived_items), 'Có thể khôi phục'),
        ]
        for column, (label, value, hint) in zip(columns, stats):
            with column:
                kit.kpi_card(label, value, hint=hint)

    query_col, scope_col, status_col = st.columns([2.4, 1.2, 1.2], gap='medium')
    with query_col:
        query = st.text_input('Tìm template', placeholder='Tên, từ khóa hoặc nội dung…', key=SEARCH_KEY)
    with scope_col:
        scope_filter = st.selectbox(
            'Phạm vi',
            ['ALL', 'WORKSPACE', 'PROJECT'],
            format_func=lambda value: {'ALL': 'Mọi phạm vi', 'WORKSPACE': 'Workspace',
                                       'PROJECT': 'Project'}[value],
            key=SCOPE_FILTER_KEY,
        )
    with status_col:
        status_filter = st.selectbox(
            'Trạng thái',
            ['ACTIVE', 'ARCHIVED'],
            format_func=lambda value: 'Đang sử dụng' if value == 'ACTIVE' else 'Đã lưu trữ',
            key=STATUS_FILTER_KEY,
        )

    shown = active_items if status_filter == 'ACTIVE' else archived_items
    if scope_filter != 'ALL':
        shown = [item for item in shown if item.scope == scope_filter]
    shown = [item for item in shown if _matches(item, query)]
    if not shown:
        title = 'Chưa có template nào' if not all_items else 'Không tìm thấy template phù hợp'
        detail = ('Tạo mẫu đầu tiên để lưu lại mô tả và tiêu chí nghiệm thu dùng chung.'
                  if not all_items else 'Thử từ khóa hoặc bộ lọc khác.')
        if kit.empty_state(title, detail, cta_label='Thêm template' if not all_items else None,
                           key='work_item_templates_empty'):
            _open_create()
            st.rerun()
        return

    columns = st.columns(2, gap='medium')
    for index, item in enumerate(shown):
        with columns[index % len(columns)]:
            _card(item, actor, store, archived=item.archived_at is not None)
