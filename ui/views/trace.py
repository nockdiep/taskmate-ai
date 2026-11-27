"""Trace & Audit — đọc bảng trace_events theo trace_id (qua backend, phạm vi project của phiên) + dòng sự kiện + audit.

Trace theo yêu cầu, theo thứ tự luồng: quyết định tool của Agent → F03 (ứng viên + bằng chứng) → F07 (pass/block +
policy_rule_id) → HITL (chờ duyệt, APPROVE/REJECT/EDIT) → F08 (các bước, Plane ID, read-back/đối soát).
Payload trace chỉ chứa ID, nhãn, số đếm, safe_message — không có token/secret hay chain-of-thought.
Bảng (st.dataframe) không render Markdown; mọi chuỗi đưa vào markdown/caption/error/HTML đều được escape.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import streamlit as st

from ui.demo_backend import BackendError, TraceView
from ui.demo_backend.trace_view import F03_NOT_CALLED
from ui.components import ui_kit as kit
from ui.views import common, layout
from ui.views import ui_kit as ui

SELECT_KEY = 'tm_trace_select'
QUERY_KEY = 'tm_trace_query'
_STEP_STATUS = {'SUCCESS': 'Thành công', 'FAILED': 'Thất bại', 'UNKNOWN': 'Chưa rõ'}


def _step_label(step: str) -> str:
    if ':' not in step:
        return step
    name, status = step.rsplit(':', 1)
    return f'{name}: {_STEP_STATUS.get(status, status)}'
# Nhóm sự kiện §10.2 để lọc.
EVENT_GROUPS = {
    'Lần chạy Agent': ('agent.run.started', 'agent.run.finished', 'agent.step', 'agent.llm.usage'),
    'Lần gọi/kết quả công cụ': ('agent.tool.called', 'agent.tool.result'),
    'Gợi ý nhân sự': ('f03.recommendation',),
    'Kiểm tra dữ liệu': ('f07.validation',),
    'Phê duyệt': ('f06.review',),
    'Thực thi': ('f08.execution',),
}
TIME_WINDOWS = {'Tất cả': None, '1 giờ qua': timedelta(hours=1), '24 giờ qua': timedelta(hours=24),
                '7 ngày qua': timedelta(days=7)}
# Khóa payload an toàn để tóm tắt (không có nội dung tự do ngoài title đã có trong trace).
_SUMMARY_KEYS = ('intent', 'tool_contract', 'phase', 'passed', 'policy_rule_ids', 'decision', 'result',
                 'stop_reason', 'wait_state', 'plane_work_item_id', 'status', 'reconciliation_status')


def _label(t) -> str:
    flags = []
    if t.f07_blocked:
        flags.append('F07 chặn')
    if t.waiting_review:
        flags.append('chờ duyệt')
    if t.hitl_decisions:
        flags.append('HITL: ' + '/'.join(t.hitl_decisions))
    if t.f08_results:
        flags.append('F08: ' + '/'.join(t.f08_results))
    return f'{common.fmt_dt(t.last_at)} · {t.label[:60]} · {", ".join(flags) or "—"} · {t.trace_id}'


def _event_state(e) -> str:
    """Trạng thái hiển thị của một sự kiện: PASS / BLOCK / PENDING_REVIEW / quyết định / kết quả F08 / —."""
    p = e.payload
    if e.event_type.value == 'f07.validation':
        return 'PASS' if p.get('passed') else 'BLOCK'
    if e.event_type.value == 'f06.review':
        return p.get('decision') or p.get('status') or '—'
    if e.event_type.value == 'f08.execution':
        return p.get('result') or '—'
    if e.event_type.value == 'agent.run.finished':
        return p.get('stop_reason') or p.get('wait_state') or '—'
    if e.event_type.value == 'agent.tool.result':
        return p.get('status') or '—'
    return '—'


# ----------------------------------------------------------------------------- tab 1: trace theo yêu cầu

def _section_tools(v: TraceView) -> None:
    st.subheader('1. Agent — quyết định gọi tool')
    if not v.agent_runs and not v.tool_calls:
        st.caption('Trace này không có run Agent (đề xuất mẫu nạp sẵn hoặc chỉ có bước duyệt).')
        return
    for r in v.agent_runs:
        end = r.get('stop_reason') or r.get('wait_state') or '—'
        st.caption(f'Run {common.md_code(r["run_id"])} · intent {common.md_code(r.get("intent"))} · kết thúc: '
                   f'{common.md_code(end)} · {r.get("tool_calls") or 0} tool call · {common.md_inline(r.get("model_version"))}')
    if v.tool_calls:
        st.dataframe([{
            'Thời điểm': common.fmt_dt(c['at']), 'Công cụ': c.get('tool') or '', 'Lý do chọn': c.get('reason') or '',
            'Đọc đủ dữ liệu': '—' if c.get('complete') is None else ('Có' if c['complete'] else 'Không'),
            'Số nguồn': c.get('sources') or 0, 'Kết quả': c.get('summary') or '', 'Trạng thái': c.get('status') or '',
        } for c in v.tool_calls], hide_index=True)


def _f03_call_note(call: dict) -> None:
    """Lời gọi recommend_assignees KHÔNG có sự kiện f03.recommendation đi kèm — nói rõ nguyên nhân, không suy đoán."""
    rid = f' · {common.md_code(call["recommendation_id"])}' if call['recommendation_id'] else ''
    if call['status'] == 'ERROR':
        st.error(f'F03 đã được gọi nhưng lỗi ({common.md_code(call["error_code"] or "UPSTREAM_ERROR")}) — không có '
                 'Recommendation; đề xuất (nếu có) để trống người thực hiện với lý do F03_FAILED.')
    elif call['status'] == 'CALLED':
        st.warning('F03 đã được gọi nhưng trace chưa có kết quả tool (agent.tool.result).')
    else:
        st.warning(f'F03 đã chạy (recommend_assignees: {common.md_code(call["status"])}{rid}) nhưng trace THIẾU sự kiện '
                   '`f03.recommendation` nên không hiển thị được ứng viên/bằng chứng. Đây là thiếu sót ghi trace, '
                   'không có nghĩa F03 không chạy.')


def _section_f03(v: TraceView) -> None:
    st.subheader('2. F03 — gợi ý người thực hiện & bằng chứng')
    if v.f03_state == F03_NOT_CALLED:
        st.caption('Agent không gọi F03 (recommend_assignees) trong trace này.')
        return
    for call in v.f03_calls:
        if not call['has_event']:
            _f03_call_note(call)
    for rec in v.f03:
        verified = {True: 'F07 xác minh đạt', False: 'F07 loại (F07-F03-001)',
                    None: 'Chưa xác minh'}[rec['verified']]
        st.caption(f'{common.md_code(rec["recommendation_id"] or "—")} · tool {common.md_code(rec["tool_status"] or "—")} · '
                   f'đã xét {rec["evaluated"]}/{rec["eligible"]} thành viên đủ điều kiện · '
                   f'đọc đủ dữ liệu={rec["data_complete"]} · {common.md_inline(rec["model_version"])} · {verified}')
        if not rec['data_complete']:
            st.warning('Dữ liệu F03 chưa đầy đủ (data_complete=false) — gợi ý vẫn hợp lệ nhưng cần đọc phần giới hạn.')
        if not rec['has_evidence']:
            st.warning('Không ứng viên nào có bằng chứng Work Item hoặc skill — F03 không đủ dữ liệu để so sánh; '
                       'danh sách chỉ là thành viên đủ điều kiện, người duyệt cần tự xác minh trước khi chọn.')
        if rec['candidates']:
            st.dataframe([{'hạng': c['rank'], 'thành viên': c['name']} for c in rec['candidates']], hide_index=True)
        else:
            st.caption('F03 không trả ứng viên nào.')
        if rec['evidence']:
            st.caption('Bằng chứng Work Item: ' + common.md_inline(
                '; '.join(f'{wid} {title or "(không tìm thấy)"}' for wid, title in rec['evidence'])))
        if rec['skill_refs']:
            st.caption('Skill: ' + common.md_inline(', '.join(rec['skill_refs'])))
        if rec['gaps']:
            st.caption('Lưu ý (gaps): ' + common.md_inline(' · '.join(rec['gaps'])))
        if rec['limitations']:
            st.caption('Giới hạn: ' + common.md_inline(' '.join(rec['limitations'])))


def _section_f07(v: TraceView) -> None:
    st.subheader('3. F07 — kiểm tra deterministic')
    if not v.f07:
        st.caption('Không có lần kiểm tra F07.')
        return
    st.dataframe([{
        'Thời điểm': common.fmt_dt(x['at']), 'Giai đoạn': x['phase'] or '', 'Đề xuất': x['action_id'] or '',
        'Bản sửa': x['revision'], 'Kết quả': 'Đạt' if x['passed'] else 'Bị chặn',
        'Quy tắc kiểm tra': ', '.join(x['rules']),
    } for x in v.f07], hide_index=True)
    for x in v.f07:
        if not x['passed']:
            st.error(f'F07 chặn ({common.md_inline(x["phase"])}, {common.md_code(x["action_id"])}): ' + '; '.join(
                f'{common.md_code(e.get("rule"))} {common.md_inline(e.get("message"))}' for e in x['errors']))


def _section_hitl(v: TraceView) -> None:
    st.subheader('4. HITL — chờ duyệt và quyết định')
    if not v.hitl:
        st.caption('Chưa tới bước duyệt (F07 chặn hoặc Agent còn chờ người dùng trả lời).')
        return
    st.dataframe([{
        'Thời điểm': common.fmt_dt(h['at']), 'Đề xuất': h['action_id'] or '',
        'Sự kiện': 'Chờ duyệt' if h['kind'] == 'ISSUED' else f'Quyết định {h["decision"]}',
        'Vai trò yêu cầu': h['required_role'] or '', 'Lý do vai trò': ', '.join(h['role_reasons']),
        'Người duyệt (đã ẩn danh)': h['reviewer'] or '', 'Bản sửa': h['revision'],
        'Thời gian chờ (giây)': h['waiting_s'], 'Nguồn': h['source'] or '',
    } for h in v.hitl], hide_index=True)
    if v.summary.waiting_review:
        st.warning('⏳ Trace đang dừng ở bước chờ duyệt (PENDING_REVIEW).')


def _section_f08(v: TraceView) -> None:
    from shared.models import execution_mode_for_adapter

    st.subheader('5. F08 — kết quả ghi')
    if not v.f08:
        st.caption('Chưa có thao tác ghi: chỉ ghi sau khi được duyệt và F07 kiểm tra lại đạt.')
        return
    st.dataframe([{
        'Thời điểm': common.fmt_dt(x['at']), 'Đề xuất': x['action_id'] or '', 'Kết quả': x['result'] or '',
        'Các bước': ' → '.join(_step_label(step) for step in x['steps']),
        'Mã Work Item': x['plane_work_item_id'] or '', 'Đọc lại': str(x['readback']),
        'Đối soát': x['reconciliation'] or '', 'Chế độ': execution_mode_for_adapter(x['adapter']),
        'Bộ kết nối': x['adapter'] or 'UNKNOWN',
    } for x in v.f08], hide_index=True)
    if any(execution_mode_for_adapter(x['adapter']) == 'MOCK' for x in v.f08):
        st.caption('Dòng có chế độ MOCK được ghi trong dữ liệu giả lập, không phải Plane thật.')


def _trace_tab(backend) -> None:
    try:
        traces = backend.list_traces(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    if not traces:
        kit.empty_state('Chưa có trace nào', 'Gửi một yêu cầu ở AI Workspace để bắt đầu.')
        return

    by_id = {t.trace_id: t for t in traces}
    trace_rows = []
    for trace in traces:
        result_values = {value.upper() for value in trace.f08_results}
        if 'PARTIAL_SUCCESS' in result_values:
            outcome, tone = 'Một phần', 'warning'
        elif 'SUCCESS' in result_values:
            outcome, tone = 'Thành công', 'success'
        elif result_values.intersection({'FAILED', 'UNKNOWN_RESULT'}) or trace.f07_blocked:
            outcome, tone = 'Thất bại', 'danger'
        elif trace.waiting_review:
            outcome, tone = 'Chờ duyệt', 'warning'
        else:
            outcome, tone = 'Chưa thực thi', 'neutral'
        trace_rows.append([
            ui.esc(trace.trace_id),
            ui.esc(common.fmt_dt(trace.last_at)),
            kit.status_badge(outcome, tone),
            str(trace.event_count),
        ])
    with kit.section_card(f'Danh sách trace ({len(traces)})', key='trace_list'):
        ui.html(ui.table(['Trace ID', 'Cập nhật', 'Kết quả', 'Sự kiện'], trace_rows))
    c1, c2 = st.columns([2, 1])
    chosen = c1.selectbox('Mở trace (mới nhất trước)', list(by_id), format_func=lambda i: _label(by_id[i]),
                          key=SELECT_KEY)
    query = c2.text_input('Tìm theo trace hoặc action', key=QUERY_KEY).strip()
    trace_id = chosen
    if query:
        trace_id = backend.trace_for_action(common.token(), query) if query.startswith('act-') else query
        if not trace_id:
            st.error(f'Không tìm thấy trace cho {common.md_code(query)}.')
            return
    try:
        view = backend.get_trace_view(common.token(), trace_id)
    except BackendError as e:
        common.handle_error(e)
        return

    s = view.summary
    with kit.section_card('Tóm tắt trace', key='trace_summary'):
        flags = ''.join([ui.badge('F07 chặn', 'red') if s.f07_blocked else '',
                         ui.badge('Chờ duyệt', 'orange') if s.waiting_review else '',
                         *[ui.status_badge(d) for d in s.hitl_decisions], *[ui.status_badge(r) for r in s.f08_results]])
        ui.html(f'<div class="tm-card-head"><div class="tm-card-title">{ui.icon("activity", size=22)}'
                f'<span>{ui.esc(s.label)}</span></div><div class="tm-proposal__meta">{flags}</div></div>')
        st.caption(f'Trace {common.md_code(view.trace_id)} · {common.fmt_dt(s.started_at)} → {common.fmt_dt(s.last_at)} '
                   '· action: ' + (', '.join(common.md_code(a) for a in s.action_ids) or '—'))
        metrics = [
            ('Sự kiện', s.event_count), ('Lần gọi công cụ', s.counts.get('agent.tool.called', 0)),
            ('F07 chặn', sum(1 for x in view.f07 if not x['passed'])),
            ('Quyết định phê duyệt', len(s.hitl_decisions)), ('Kết quả ghi', ', '.join(s.f08_results) or '—'),
        ]
        for start in range(0, len(metrics), 3):
            cols = st.columns(3)
            for col, (label, value) in zip(cols, metrics[start:start + 3]):
                with col:
                    kit.kpi_card(label, value)

    section_cards = [
        ('Agent và công cụ', _section_tools),
        ('Gợi ý nhân sự (F03)', _section_f03),
        ('Kiểm tra dữ liệu (F07)', _section_f07),
        ('Phê duyệt (HITL)', _section_hitl),
        ('Thực thi (F08)', _section_f08),
    ]
    for i, (title, section) in enumerate(section_cards, 1):
        with kit.section_card(title, key=f'trace_sec{i}'):
            section(view)

    with st.expander(f'Sự kiện gốc ({len(view.events)})', icon=':material/list:'):
        st.dataframe([{
            'thời điểm': common.fmt_dt(e.occurred_at), 'event_type': e.event_type.value, 'run_id': e.run_id,
            'action_id': e.action_id or '', 'actor': e.actor_ref or '',
            'payload': ', '.join(sorted(e.payload)),
        } for e in view.events], hide_index=True)


# ----------------------------------------------------------------------------- tab 2–3: dòng sự kiện + audit

def _since(window: str) -> datetime | None:
    delta = TIME_WINDOWS.get(window)
    return datetime.now(timezone.utc) - delta if delta else None


def _events_tab(res) -> None:
    c1, c2, c3 = st.columns([2, 1.2, 1])
    groups = c1.multiselect('Loại sự kiện', list(EVENT_GROUPS), key='tm_ev_groups',
                            placeholder='Tất cả loại sự kiện')
    states = sorted({_event_state(e) for e in res.trace_events} - {'—'})
    state = c2.selectbox('Trạng thái', ['Tất cả', *states], key='tm_ev_state')
    window = c3.selectbox('Thời gian', list(TIME_WINDOWS), key='tm_ev_window')
    allowed = {t for g in groups for t in EVENT_GROUPS[g]} if groups else None
    since = _since(window)
    rows = []
    for e in reversed(res.trace_events):
        st_ = _event_state(e)
        if allowed is not None and e.event_type.value not in allowed:
            continue
        if state != 'Tất cả' and st_ != state:
            continue
        if since is not None and e.occurred_at < since:
            continue
        rows.append({'thời điểm': common.fmt_dt(e.occurred_at), 'event_type': e.event_type.value, 'trạng thái': st_,
                     'action_id': e.action_id or '', 'trace_id': e.trace_id, 'actor': e.actor_ref or '',
                     'tóm tắt': ', '.join(f'{k}={v}' for k, v in e.payload.items() if k in _SUMMARY_KEYS)})
    st.caption(f'{len(rows)}/{len(res.trace_events)} sự kiện, tối đa 500 sự kiện gần nhất. '
               'Bao gồm các lần chạy, công cụ, gợi ý, kiểm tra, phê duyệt và thực thi.')
    if rows:
        st.dataframe(rows, hide_index=True)
    else:
        ui.html(ui.empty('Không có sự kiện khớp bộ lọc', 'Đổi bộ lọc hoặc gửi yêu cầu ở AI Workspace.'))


def _audit_tab(res) -> None:
    types = sorted({e.event_type for e in res.audit_events})
    c1, c2, c3 = st.columns([2, 1.2, 1])
    chosen = c1.multiselect('Loại audit', types, key='tm_audit_types', placeholder='Tất cả loại audit')
    q = c2.text_input('Kết quả chứa', key='tm_audit_q').strip().lower()
    window = c3.selectbox('Thời gian', list(TIME_WINDOWS), key='tm_audit_window')
    since = _since(window)
    rows = [{'thời điểm': common.fmt_dt(e.occurred_at), 'event_type': e.event_type, 'actor': e.actor_ref,
             'action_id': e.action_id or '', 'revision': e.revision if e.revision is not None else '',
             'result': e.result}
            for e in reversed(res.audit_events)
            if (not chosen or e.event_type in chosen) and (not q or q in e.result.lower())
            and (since is None or e.occurred_at >= since)]
    st.caption(f'{len(rows)}/{len(res.audit_events)} sự kiện kiểm toán. Reset sandbox không xóa lịch sử này.')
    if rows:
        st.dataframe(rows, hide_index=True)
    else:
        ui.html(ui.empty('Không có audit khớp bộ lọc', ''))


def render() -> None:
    actor = common.require_project()
    backend = common.get_backend()
    layout.page_header(
        actor, 'Trace & Audit', icon_name='shield',
        actions=[
            {'label': 'AI Workspace', 'key': 'tm_trace_workspace', 'type': 'primary',
             'page': 'chat', 'icon': 'chat'},
            {'label': 'ⓘ', 'key': 'tm_trace_header_info', 'icon': 'info',
             'popover': 'Trace ghi nhận các bước Agent, công cụ, F03, F07, phê duyệt (HITL), F08 và đọc lại. '
                        'Danh tính reviewer được ẩn danh; dữ liệu chỉ thuộc dự án của phiên hiện tại.'},
        ],
    )
    try:
        res = backend.get_result_view(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    t_trace, t_events, t_audit = st.tabs(['Trace theo yêu cầu', f'Dòng sự kiện ({len(res.trace_events)})',
                                          f'Kiểm toán ({len(res.audit_events)})'])
    with t_trace:
        _trace_tab(backend)
    with t_events:
        _events_tab(res)
    with t_audit:
        _audit_tab(res)
