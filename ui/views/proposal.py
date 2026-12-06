"""Chi tiết đề xuất — trang riêng (layout rộng) mở từ nút “Xem đề xuất” ở AI Workspace.

- action_id lấy từ query param `?action=` (dự phòng: session state). Tra cứu qua `get_result_view(token)` nên chỉ
  thấy đề xuất thuộc project của phiên; không có → báo không tìm thấy (không lộ project khác).
- Chỉ hiển thị: không duyệt, không đổi validation/approval/execution. Quyết định ở trang Phê duyệt.
- Thông tin kỹ thuật (nguồn F05/F02, F07 rule/version, ID nội bộ, hash, pipeline, JSON) nằm trong mục
  “Chi tiết kỹ thuật” có thể mở rộng — không bị xóa khỏi hệ thống.
"""
from __future__ import annotations

import streamlit as st

from shared.models import ActionStatus
from ui.demo_backend import ActionView, BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

BACK_LABEL = 'Quay lại AI Workspace'
REVIEW_LABEL = 'Đi tới Phê duyệt'
TECH_LABEL = 'Chi tiết kỹ thuật'

def _action_id() -> str | None:
    aid = st.query_params.get(common.PROPOSAL_PARAM) or st.session_state.get(common.PROPOSAL_STATE_KEY)
    return aid.strip() if isinstance(aid, str) and aid.strip() else None


def _nav_bar(*, show_review: bool = True) -> None:
    with st.container(key='tm_prop_nav'):
        c1, c2, _ = st.columns([1.3, 1.3, 3], vertical_alignment='center')
        origin = st.session_state.get('tm_proposal_origin', 'chat')
        label = {'review': 'Quay lại Phê duyệt', 'dashboard': 'Quay lại Dashboard'}.get(origin, BACK_LABEL)
        if c1.button(label, key='tm_prop_back', icon=':material/arrow_back:', width='stretch'):
            scope = st.session_state.get('tm_proposal_origin_scope')
            common.go(origin, **({'scope': scope} if scope else {}))
        if show_review and c2.button(REVIEW_LABEL, key='tm_prop_review', type='primary', width='stretch',
                                     icon=':material/check_circle:'):
            common.go('review')


def _header_card(av: ActionView, group: list[ActionView] | None = None) -> None:
    a, p = av.action, av.action.payload
    op = a.operation.value
    with ui.card('prop_head'):
        ui.html(f'<div class="tm-proposal__meta">{ui.badge(common.OP_LABEL.get(op, op), "blue", title=op)}'
                f'{common.status_label_badge(a.status)}</div>'
                f'<div class="tm-prop-title">{ui.esc(common.action_title(av))}</div>')
        # Trạng thái nghiệp vụ dựng từ dữ liệu thật (cùng hàm với trang Phê duyệt → thông báo nhất quán).
        text, tone = common.action_state_text(av, group)
        ui.html(ui.note(ui.esc(text), tone, 'info'))
        if group and len(group) > 1:
            prog = common.group_progress(group)
            st.caption(f'Nhóm đề xuất: {prog["total"]} công việc · {prog["approved"]} đã duyệt · '
                       f'{prog["rejected"]} đã từ chối · {prog["undecided"]} chưa quyết định.')
        assignees = ', '.join(av.assignee_names)
        pairs = [('Loại thao tác', ui.esc(common.OP_LABEL.get(op, op))),
                 ('Mức ưu tiên', ui.priority_badge(getattr(p, 'priority', None))),
                 ('Hạn chót', ui.esc(common.fmt_date(getattr(p, 'due_date', None)))),
                 ('Người được giao', ui.esc(assignees) if assignees else ui.badge('Chưa giao', 'orange'))]
        if av.cycle_name or getattr(p, 'cycle_id', None):
            pairs.append(('Cycle', ui.esc(av.cycle_name or 'Chưa rõ tên Cycle')))
        if av.requester_name:
            pairs.append(('Người yêu cầu', ui.esc(av.requester_name)))
        ui.html(ui.kv(pairs))


def _content_card(av: ActionView) -> None:
    a, p = av.action, av.action.payload
    desc = getattr(p, 'description', None)
    ac = getattr(p, 'acceptance_criteria', None)
    with ui.card('prop_content'):
        ui.html(ui.card_head('Nội dung đề xuất', 'file'))
        st.markdown(f'**Mô tả:** {common.md(desc)}' if desc else '**Mô tả:** _(chưa có)_')
        if ac:
            st.markdown('**Tiêu chí chấp nhận:**\n' + '\n'.join(f'- {common.md_inline(x)}' for x in ac))
        else:
            st.markdown('**Tiêu chí chấp nhận:** _(chưa có)_')
        v = av.validation
        if v is not None and v.passed:
            ui.html(ui.note('Đề xuất đã qua kiểm tra chính sách tự động.', 'ok', 'shield'))
        elif v is not None:
            msgs = '; '.join(ui.esc(e.safe_message) for e in v.errors)
            ui.html(ui.note(f'<b>Đề xuất bị chặn bởi kiểm tra chính sách:</b> {msgs}', 'error', 'alert'))
        if (a.operation.value == 'CREATE_WORK_ITEM'
                and a.status == ActionStatus.PENDING_REVIEW
                and not getattr(p, 'assignee_ids', None)):
            ui.html(ui.note('Công việc chưa có người phụ trách. Bạn có thể phân công trước khi duyệt.', 'warn', 'alert'))
        if not a.read_complete:
            ui.html(ui.note('Agent chưa đọc đủ dữ liệu khi lập đề xuất — kết luận về trùng lặp có thể chưa chắc chắn.',
                            'warn', 'alert'))
        if a.duplicate_candidates:
            items = '; '.join(f'“{ui.esc(d.title)}”' for d in a.duplicate_candidates[:5])
            ui.html(ui.note(f'<b>Có Work Item tương tự:</b> {items}', 'warn', 'layers'))
        if av.due_date_in_past:
            ui.html(ui.note('Hạn chót đã ở quá khứ — cần Owner phê duyệt.', 'warn', 'clock'))
        if common.business_note(av):
            ui.html(ui.note(ui.esc(common.business_note(av)), 'warn', 'info'))
        excerpts = [ev.excerpt for ev in a.evidence_refs if ev.excerpt]
        if excerpts:
            st.markdown('**Căn cứ của đề xuất**')
            for excerpt in excerpts:
                st.markdown(f'- {common.md_inline(excerpt)}')


_DECISION_LABEL = {'APPROVE': 'Đã duyệt', 'REJECT': 'Đã từ chối', 'EDIT': 'Đã sửa đề xuất'}


def _approval_card(av: ActionView) -> None:
    """Trạng thái và lịch sử quyết định từ ActionView."""
    a = av.action
    with ui.card('prop_approval'):
        ui.html(ui.card_head('Trạng thái phê duyệt', 'check'))
        reasons = f' ({ui.esc(", ".join(av.role_reasons))})' if av.role_reasons else ''
        if a.status == ActionStatus.PENDING_REVIEW:
            you = (ui.badge('Bạn có quyền duyệt', 'green') if av.can_decide
                   else ui.badge('Bạn chưa đủ quyền duyệt', 'gray'))
        else:
            you = ui.badge('Đã có quyết định', 'gray')
        pairs = [('Trạng thái', common.status_label_badge(a.status)),
                 ('Vai trò được duyệt', f'{ui.esc(av.required_role.value)}{reasons}'),
                 ('Quyền của bạn', you)]
        ui.html(ui.kv(pairs))
        if av.approvals or av.edits:
            # Quyết định (Approval) và chỉnh sửa (lịch sử EDIT riêng — không phải approval) theo thời gian.
            timeline = [(x.decided_at, [ui.badge(_DECISION_LABEL.get(x.decision.value, x.decision.value),
                                                 ui.STATUS_TONE.get(x.decision.value, 'gray')),
                                        ui.esc(common.fmt_dt(x.decided_at)),
                                        ui.esc('đã dùng để thực thi' if x.consumed_at else
                                               ('không còn hiệu lực' if x.invalidated_at else '—'))])
                        for x in av.approvals]
            timeline += [(e.edited_at, [ui.badge(_DECISION_LABEL['EDIT'], 'gray'),
                                        ui.esc(common.fmt_dt(e.edited_at)),
                                        ui.esc(f'phiên bản {e.from_revision} → {e.to_revision}, cần duyệt lại'
                                               + (' (phê duyệt trước đó bị hủy)' if e.invalidated_approval else ''))])
                         for e in av.edits]
            rows = [row for _, row in sorted(timeline, key=lambda t: t[0])]
            ui.html('<div class="tm-cell-muted" style="margin:.7rem 0 .3rem">Lịch sử quyết định</div>'
                    + ui.table(['Quyết định', 'Thời điểm', 'Hiệu lực'], rows))
        else:
            st.caption('Chưa có quyết định.')


def _f03_card(av: ActionView) -> None:
    rv = av.recommendation
    if rv is None or getattr(av.action.payload, 'assignee_ids', None):
        return
    with ui.card('prop_f03'):
        ui.html(ui.card_head('Gợi ý người thực hiện', 'user',
                             sub='Chỉ là gợi ý để tham khảo — hệ thống không tự giao việc. Chọn người ở mục '
                                 '“Người phụ trách” trên trang Phê duyệt, rồi duyệt.'))
        if not rv.verified:
            ui.html(ui.note('Gợi ý người thực hiện không qua được kiểm tra bằng chứng nên không được hiển thị.',
                            'error', 'alert'))
            return
        ui.html(common.f03_quality_note(rv) + common.f03_candidates_html(rv))


def _execution_card(av: ActionView) -> None:
    ex = av.execution
    if ex is None:
        return
    with ui.card('prop_exec'):
        ui.html(ui.card_head('Kết quả thực thi', 'layers'))
        rb = ex.readback
        pairs = [('Kết quả', common.status_label_badge(ex.status.value)),
                 ('Môi trường', 'Mock' if ex.execution_mode == 'MOCK' else 'Live' if ex.execution_mode == 'LIVE' else 'Chưa xác định'),
                 ('Đọc lại xác nhận', ui.esc('có' if rb and rb.confirmed else ('không' if rb else 'chưa đọc lại')))]
        ui.html(ui.kv(pairs))


def _technical(av: ActionView) -> None:
    """Thông tin kỹ thuật — ẩn mặc định, không xóa khỏi hệ thống."""
    a = av.action
    with st.expander(TECH_LABEL, icon=':material/code:'):
        v = av.validation
        f07 = '—' if v is None else (
            f'PASS (rev {v.revision}, {common.fmt_dt(v.checked_at)})' if v.passed
            else 'BLOCK: ' + ', '.join(f'{e.policy_rule_id or e.code.value}' for e in v.errors))
        rv = av.recommendation
        pairs = [('action_id', ui.esc(a.action_id)), ('project_id', ui.esc(a.project_id)),
                 ('batch_id', ui.esc(a.batch_id or '—')), ('Nguồn', ui.esc(a.source_feature.value)),
                 ('operation', ui.esc(a.operation.value)), ('status (enum)', ui.esc(a.status.value)),
                 ('revision', str(a.revision)), ('payload_hash', ui.esc(a.payload_hash)),
                 ('schema_version', ui.esc(a.schema_version)), ('F07', ui.esc(f07)),
                 ('assignment_resolution', ui.esc(a.assignment_resolution.value)),
                 ('read_complete', ui.esc(a.read_complete)), ('trace_id', ui.esc(av.trace_id or '—')),
                 ('Tạo lúc', ui.esc(common.fmt_dt(a.created_at)))]
        for x in av.approvals:
            pairs.append((f'approval {x.decision.value} rev {x.revision}',
                          ui.esc(f'{x.approval_id} · actor {x.actor_id} · hash {x.reviewed_payload_hash[:16]}…')))
        if rv is not None:
            rec = rv.recommendation
            pairs += [('recommendation_id', ui.esc(rec.recommendation_id)), ('F03 model', ui.esc(rec.model_version)),
                      ('F03 data_complete', ui.esc(rec.data_complete)),
                      ('F03 F07 verify', ui.esc('PASS' if rv.verified else 'BLOCK (F07-F03-001)'))]
        ui.html(ui.kv(pairs))
        st.caption('Tiến trình xử lý (theo trạng thái thật):')
        ui.html(ui.steps(common.pipeline_steps(av)))
        common.render_execution(av.execution)
        if a.evidence_refs:
            st.caption(f'Bằng chứng ({len(a.evidence_refs)}):')
            for ev in a.evidence_refs:
                st.markdown(f'- {common.md_code(ev.kind)} · {common.md_code(ev.source_id)} · {common.fmt_dt(ev.captured_at)}')
        st.json(a.model_dump(mode='json'), expanded=False)


def render() -> None:
    actor = common.require_project()
    layout.page_header(actor, 'Chi tiết đề xuất', icon_name='file')
    aid = _action_id()
    if not aid:
        _nav_bar(show_review=False)
        ui.html(ui.note('Chưa chọn đề xuất. Hãy mở đề xuất từ AI Workspace.', 'info', 'info'))
        return
    try:
        res = common.get_backend().get_result_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    av = res.find(aid)
    if av is None:
        _nav_bar(show_review=False)
        st.error('Không tìm thấy đề xuất trong dự án hiện tại.')
        return
    st.session_state[common.PROPOSAL_STATE_KEY] = aid
    _nav_bar()
    # Một cột rộng (giới hạn độ rộng đọc bằng CSS) — danh sách F03 luôn đủ chỗ, không chia cột hẹp.
    with st.container(key='tm_prop_body'):
        _header_card(av, common.batch_siblings(av, res.actions))
        _content_card(av)
        _approval_card(av)
        _f03_card(av)
        _execution_card(av)
