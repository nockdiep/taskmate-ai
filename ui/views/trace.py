"""Trang Trace Viewer — đọc bảng trace_events theo trace_id (qua backend, phạm vi project của phiên).

Hiển thị theo thứ tự luồng: quyết định tool của Agent → F03 (ứng viên + bằng chứng) → F07 (pass/block +
policy_rule_id) → HITL (chờ duyệt, APPROVE/REJECT/EDIT) → F08 (các bước, Plane ID, read-back).
Bảng (st.dataframe) không render Markdown; mọi chuỗi đưa vào markdown/caption/error đều được escape.
"""
from __future__ import annotations

import streamlit as st

from ui.demo_backend import BackendError, TraceView
from ui.views import common

SELECT_KEY = 'tm_trace_select'
QUERY_KEY = 'tm_trace_query'
_STEP_ICON = {'SUCCESS': '✅', 'FAILED': '❌', 'UNKNOWN': '❓'}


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
            'thời điểm': common.fmt_dt(c['at']), 'tool': c.get('tool') or '', 'lý do chọn': c.get('reason') or '',
            'đọc đủ (complete)': '—' if c.get('complete') is None else ('có' if c['complete'] else 'KHÔNG'),
            'số nguồn': c.get('sources') or 0, 'kết quả': c.get('summary') or '', 'trạng thái': c.get('status') or '',
        } for c in v.tool_calls], hide_index=True)


def _section_f03(v: TraceView) -> None:
    st.subheader('2. F03 — gợi ý người thực hiện & bằng chứng')
    if not v.f03:
        st.caption('Không gọi F03 trong trace này (đã có người được giao rõ ràng hoặc không phải yêu cầu tạo việc).')
        return
    for rec in v.f03:
        verified = {True: '✅ F07 xác minh đạt', False: '⛔ F07 loại (F07-F03-001)', None: 'chưa xác minh'}[rec['verified']]
        st.caption(f'{common.md_code(rec["recommendation_id"])} · yêu cầu kỹ năng: '
                   f'{common.md_inline(", ".join(rec["requirements"]))} · đã xét {rec["evaluated"]}/{rec["eligible"]} '
                   f'thành viên đủ điều kiện · data_complete={rec["data_complete"]} · {verified}')
        st.dataframe([{
            'hạng': c['rank'], 'thành viên': c['name'], 'mức phù hợp': c['fit_label'],
            'bằng chứng Work Item': '; '.join(f'{wid} {title or "(không tìm thấy)"}' for wid, title in c['evidence']),
            'skill': ', '.join(c['skills']), 'đang mở': c['open'], 'quá hạn': c['overdue'], 'số lưu ý': c['gaps'],
        } for c in rec['candidates']], hide_index=True)
        if rec['limitations']:
            st.caption('Giới hạn: ' + common.md_inline(' '.join(rec['limitations'])))


def _section_f07(v: TraceView) -> None:
    st.subheader('3. F07 — kiểm tra deterministic')
    if not v.f07:
        st.caption('Không có lần kiểm tra F07.')
        return
    st.dataframe([{
        'thời điểm': common.fmt_dt(x['at']), 'giai đoạn': x['phase'] or '', 'action': x['action_id'] or '',
        'revision': x['revision'], 'kết quả': 'PASS' if x['passed'] else 'BLOCK', 'policy_rule_id': ', '.join(x['rules']),
    } for x in v.f07], hide_index=True)
    for x in v.f07:
        if not x['passed']:
            st.error(f'⛔ F07 chặn ({common.md_inline(x["phase"])}, {common.md_code(x["action_id"])}): ' + '; '.join(
                f'{common.md_code(e.get("rule"))} {common.md_inline(e.get("message"))}' for e in x['errors']))


def _section_hitl(v: TraceView) -> None:
    st.subheader('4. HITL — chờ duyệt và quyết định')
    if not v.hitl:
        st.caption('Chưa tới bước duyệt (F07 chặn hoặc Agent còn chờ người dùng trả lời).')
        return
    st.dataframe([{
        'thời điểm': common.fmt_dt(h['at']), 'action': h['action_id'] or '',
        'sự kiện': 'Chờ duyệt (PENDING_REVIEW)' if h['kind'] == 'ISSUED' else f'Quyết định {h["decision"]}',
        'vai trò cần': h['required_role'] or '', 'lý do vai trò': ', '.join(h['role_reasons']),
        'người duyệt (ẩn danh §10.2)': h['reviewer'] or '', 'revision': h['revision'],
        'chờ (giây)': h['waiting_s'], 'nguồn': h['source'] or '',
    } for h in v.hitl], hide_index=True)
    if v.summary.waiting_review:
        st.warning('⏳ Trace đang dừng ở bước chờ duyệt (PENDING_REVIEW).')


def _section_f08(v: TraceView) -> None:
    st.subheader('5. F08 — kết quả ghi (Executor MOCK)')
    if not v.f08:
        st.caption('Chưa có thao tác ghi: chỉ ghi sau khi được duyệt và F07 kiểm tra lại đạt.')
        return
    st.dataframe([{
        'thời điểm': common.fmt_dt(x['at']), 'action': x['action_id'] or '', 'kết quả': x['result'] or '',
        'các bước': ' → '.join(f'{_STEP_ICON.get(s.split(":")[-1], "")} {s}' for s in x['steps']),
        'Plane ID': x['plane_work_item_id'] or '', 'read-back': str(x['readback']),
        'đối soát': x['reconciliation'] or '', 'adapter': x['adapter'] or '',
    } for x in v.f08], hide_index=True)
    st.caption('Adapter MOCK: ghi vào Plane giả lập trong bộ nhớ, không phải Plane thật.')


def render() -> None:
    actor = common.current_actor()
    if actor is None:
        st.rerun()
    backend = common.get_backend()

    st.title('🔎 Trace Viewer')
    common.demo_banner()
    st.caption('Đọc bảng trace_events theo trace_id (EventEnvelope §10.2). Chỉ thấy trace của project trong phiên.')

    try:
        traces = backend.list_traces(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    if not traces:
        st.info('Chưa có trace nào. Gửi một yêu cầu ở trang Chat để bắt đầu.')
        return

    by_id = {t.trace_id: t for t in traces}
    chosen = st.selectbox('Chọn trace (mới nhất trước)', list(by_id), format_func=lambda i: _label(by_id[i]),
                          key=SELECT_KEY)
    query = st.text_input('Hoặc nhập trace_id / action_id', key=QUERY_KEY).strip()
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
    st.markdown(f'**Trace** {common.md_code(view.trace_id)} — {common.md_inline(s.label)}')
    st.caption(f'{common.fmt_dt(s.started_at)} → {common.fmt_dt(s.last_at)} · action: '
               + (', '.join(common.md_code(a) for a in s.action_ids) or '—'))
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric('Sự kiện', s.event_count)
    c2.metric('Tool call', s.counts.get('agent.tool.called', 0))
    c3.metric('F07 chặn', sum(1 for x in view.f07 if not x['passed']))
    c4.metric('Quyết định HITL', len(s.hitl_decisions))
    c5.metric('F08', ', '.join(s.f08_results) or '—')

    _section_tools(view)
    _section_f03(view)
    _section_f07(view)
    _section_hitl(view)
    _section_f08(view)

    with st.expander(f'Sự kiện gốc ({len(view.events)})'):
        st.dataframe([{
            'thời điểm': common.fmt_dt(e.occurred_at), 'event_type': e.event_type.value, 'run_id': e.run_id,
            'action_id': e.action_id or '', 'actor': e.actor_ref or '',
            'payload': ', '.join(sorted(e.payload)),
        } for e in view.events], hide_index=True)
