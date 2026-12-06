"""Trang Cảnh báo (V3.2 §10, WI-03.3): cảnh báo chủ động theo quyền project LIVE của member đang đăng nhập.

Mỗi thẻ tách HAI phần:
- Cảnh báo detector (quy tắc, không dùng AI): rule, mức độ, đối tượng, dữ kiện detector, thời điểm snapshot.
- Phân tích AI: trạng thái lấy NGUYÊN từ backend (analysis_status + job hiện tại + kết luận đã kiểm chứng). UI không tự
  dựng lý do/bằng chứng/trạng thái: chỉ ánh xạ mã backend sang nhãn tiếng Việt; mã lạ hiển thị nguyên văn.
  Chỉ READY mới hiển thị kết luận; STALE/FAILED không hiển thị kết quả cũ như kết quả hiện hành.

Mọi dữ liệu từ Plane/F03/LLM đều escape (ui.esc / common.md*). Không có nút duyệt/ghi; "Xử lý" mở hội thoại mới.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import streamlit as st

from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

RULE_LABEL = {'P01': 'Hạn chót', 'P02': 'Chưa phân công', 'P03': 'Chênh lệch khối lượng', 'P07': 'Lâu không cập nhật'}
SEVERITY_LABEL = {'HIGH': 'Cao', 'MEDIUM': 'Trung bình', 'LOW': 'Thấp'}
SEVERITY_TONE = {'HIGH': 'red', 'MEDIUM': 'orange', 'LOW': 'gray'}
CONCLUSION_LABEL = {'REVIEW_DEADLINE': 'Kiểm tra tiến độ và hạn xử lý',
                    'REVIEW_PROGRESS': 'Kiểm tra tiến độ với người phụ trách',
                    'ACTION_PLAN': 'Đã lập phương án xử lý',
                    'STAFFING_RECOMMENDATION': 'Gợi ý nhân sự (đã kiểm chứng)', 'DUPLICATE_WORK': 'Có thể trùng việc',
                    'NO_ACTION_NEEDED': 'Không cần can thiệp', 'OTHER_RECOMMENDATION': 'Khuyến nghị khác',
                    'INSUFFICIENT_EVIDENCE': 'Chưa đủ bằng chứng'}
# Mã do backend (proactive/grounding.py, service.py, store.py) trả về → câu tiếng Việt. Không tự suy lý do.
REASON_TEXT = {
    'AGENT_ABSTAINED': 'Agent nền chưa đủ căn cứ để kết luận.',
    'RECOMMENDATION_NOT_VERIFIABLE': 'Agent nêu khuyến nghị nhưng TaskMate chưa kiểm chứng được, nên không hiển thị.',
    'F03_BINDING_AMBIGUOUS': 'Gợi ý F03 không gắn chắc chắn được với Work Item này.',
    'BACKEND_UNVERIFIED_READ': 'Còn lần đọc dữ liệu chưa xác minh được.',
    'BACKGROUND_AGENT_DISABLED': 'Agent nền chưa được bật.',
}
ERROR_TEXT = {
    'UNGROUNDED_CLAIM': 'Kết luận không kiểm chứng được với dữ liệu đã đọc.',
    'UNSTRUCTURED_ANALYSIS': 'Kết quả phân tích không đúng định dạng có cấu trúc.',
    'LEASE_EXPIRED': 'Phân tích quá thời gian cho phép.',
    'LIMIT_REACHED': 'Hết ngân sách thời gian hoặc số bước của Agent nền.',
    'TIMEOUT': 'Hết thời gian chờ.',
    'NO_ANSWER': 'Agent nền không trả lời.',
}


def _code_text(code: object, table: dict[str, str]) -> str:
    """HTML đã escape: câu đã ánh xạ, hoặc mã nguyên văn nếu chưa biết."""
    return ui.esc(table[code]) if code in table else f'Mã: <code>{ui.esc(code)}</code>'


def _when(dt: Any) -> str:
    return ui.esc(common.fmt_dt(dt)) if isinstance(dt, datetime) else '—'


def analysis_state(a: dict[str, Any]) -> dict[str, str]:
    """Trạng thái phân tích AI hiển thị: {key, label, tone, note(HTML đã escape)} — chỉ từ dữ liệu backend."""
    status = a.get('analysis_status')
    res = a.get('analysis') if isinstance(a.get('analysis'), dict) else {}
    job = a.get('analysis_job') if isinstance(a.get('analysis_job'), dict) else {}
    running = job.get('running') is True
    waiting = job.get('state') in ('QUEUED', 'RETRY_WAIT')
    if status == 'READY':
        conclusion, claim = res.get('conclusion'), res.get('claim')
        if conclusion not in CONCLUSION_LABEL or not isinstance(claim, dict):
            return {'key': 'READY_LEGACY', 'label': 'Đã phân tích (định dạng cũ)', 'tone': 'gray',
                    'note': ui.esc('Kết quả tạo trước khi có kiểm chứng có cấu trúc; không hiển thị như khuyến nghị.')}
        if conclusion == 'INSUFFICIENT_EVIDENCE':
            reason = claim.get('reason')
            return {'key': 'ABSTAIN', 'label': 'Chưa đủ bằng chứng', 'tone': 'orange',
                    'note': _code_text(reason, REASON_TEXT) if reason else ''}
        return {'key': 'READY', 'label': CONCLUSION_LABEL[conclusion], 'tone': 'green', 'note': ''}
    if status == 'STALE':
        if running:
            follow = 'Đang phân tích lại.'
        elif waiting:
            follow = f"Đã xếp lịch phân tích lại (sớm nhất {_when(job.get('next_attempt_at'))})."
        else:
            follow = 'Chưa có lịch phân tích lại.'
        return {'key': 'STALE', 'label': 'Dữ liệu đã thay đổi', 'tone': 'orange',
                'note': ui.esc('Phân tích trước không còn hiện hành. ') + follow}
    if status == 'PENDING':
        if running:
            return {'key': 'RUNNING', 'label': 'Đang phân tích', 'tone': 'blue', 'note': ''}
        if not job:     # không có job: phân tích tự động đang tắt — chỉ chạy khi người dùng yêu cầu
            return {'key': 'PENDING', 'label': 'Chưa phân tích', 'tone': 'gray',
                    'note': ui.esc('Bấm "Phân tích lại" để Agent phân tích cảnh báo này.')}
        note = f"Sớm nhất {_when(job.get('next_attempt_at'))}." if waiting else ''
        return {'key': 'PENDING', 'label': 'Chờ phân tích', 'tone': 'gray', 'note': note}
    if status == 'FAILED':
        code = job.get('safe_error_code')
        return {'key': 'FAILED', 'label': 'Phân tích không thành công', 'tone': 'red',
                'note': _code_text(code, ERROR_TEXT) if code else ''}
    if status == 'SKIPPED':
        reason = res.get('reason')
        return {'key': 'SKIPPED', 'label': 'Chưa phân tích bằng AI', 'tone': 'gray',
                'note': _code_text(reason, REASON_TEXT) if reason else ui.esc('Chỉ có tín hiệu detector.')}
    return {'key': 'UNKNOWN', 'label': str(status or 'Không rõ'), 'tone': 'gray', 'note': ''}


# ------------------------------------------------------------------ chi tiết kết luận (chỉ claim đã kiểm chứng)


def _name(member_id: Any, names: dict[str, str] | None) -> str:
    """Tên thành viên (đã escape) nếu snapshot có; không có → ID rút gọn (không tự đoán tên)."""
    if names and member_id in names:
        return ui.esc(names[member_id])
    return f'<code>{ui.esc(str(member_id)[:8])}…</code>' if member_id else '—'


def _facts_html(f: dict[str, Any] | None, names: dict[str, str] | None = None) -> str:
    if not isinstance(f, dict):
        return ''
    assignees = ', '.join(_name(x, names) for x in f.get('assignee_ids') or []) or 'chưa có'
    return ui.kv([('Work Item', f'{ui.esc(f.get("title"))} <span class="tm-cell-muted">'
                                f'<code>{ui.esc(str(f.get("work_item_id"))[:8])}…</code></span>'),
                  ('Nhóm trạng thái', ui.esc(f.get('state_group') or '—')), ('Người phụ trách', assignees)])


def claim_html(res: dict[str, Any], names: dict[str, str] | None = None) -> str:
    """HTML (đã escape) của kết luận đã kiểm chứng. Thiếu trường → bỏ qua phần đó (không tự điền)."""
    claim = res.get('claim') or {}
    conclusion = claim.get('conclusion')
    parts = [_facts_html(claim.get('facts'), names)]
    if conclusion == 'STAFFING_RECOMMENDATION':
        parts.append(ui.note(ui.esc('Gợi ý từ F03, chưa giao việc. Giao việc phải qua đề xuất và phê duyệt.'), 'info'))
        rows = [[ui.esc(c.get('display_name')) if c.get('display_name') else _name(c.get('member_id'), names),
                 ui.esc(c.get('rank')),
                 ui.badge(c.get('fit_level'), ui.FIT_TONE.get(str(c.get('fit_level')), 'gray')),
                 ', '.join(f'<code>{ui.esc(e)}</code>' for e in c.get('evidence') or []) or '—']
                for c in claim.get('candidates') or []]
        parts.append(ui.table(['Thành viên', 'Hạng', 'Mức phù hợp', 'Bằng chứng F03'], rows,
                              empty_text='Không có ứng viên đã kiểm chứng.'))
        if claim.get('recommendation_id'):
            parts.append(ui.kv([('Mã gợi ý F03', f'<code>{ui.esc(claim["recommendation_id"])}</code>')]))
        if claim.get('f03_data_complete') is False:
            lim = '; '.join(ui.esc(x) for x in claim.get('f03_limitations') or [])
            parts.append(ui.note('F03 báo dữ liệu chưa đầy đủ' + (f': {lim}' if lim else '.'), 'warn'))
    elif conclusion == 'DUPLICATE_WORK':
        parts.append('<div class="tm-card-sub">Có thể trùng với:</div>' + _facts_html(claim.get('duplicate_facts'), names))
        if claim.get('similarity') is not None:
            parts.append(ui.kv([('Độ tương đồng tiêu đề', ui.esc(claim['similarity']))]))
    elif conclusion == 'REVIEW_DEADLINE':
        parts.append(ui.note('Hạn ' + ui.esc((claim.get('facts') or {}).get('due_date')) +
                             ' đã qua. Nên kiểm tra tiến độ và thống nhất lại hạn xử lý.', 'warn'))
    elif conclusion == 'REVIEW_PROGRESS':
        age = claim.get('age_days')
        parts.append(ui.note(ui.esc('Việc đang thực hiện nhưng chưa cập nhật' + (f' {age} ngày' if age is not None else '')
                                    + '. Nên trao đổi với người phụ trách về tiến độ, vướng mắc và cập nhật trạng thái.'),
                             'warn'))
    elif conclusion == 'NO_ACTION_NEEDED':
        parts.append(ui.note(ui.esc('Điều kiện cảnh báo không còn theo dữ liệu đã đọc.'), 'ok'))
    elif conclusion == 'INSUFFICIENT_EVIDENCE' and claim.get('requested_conclusion') in CONCLUSION_LABEL:
        parts.append(ui.kv([('Agent đã định kết luận', ui.esc(CONCLUSION_LABEL[claim['requested_conclusion']]))]))
    refs = ', '.join(f'<code>{ui.esc(r)}</code>' for r in res.get('evidence_refs') or []) or '—'
    tools = ', '.join(ui.esc(t) for t in res.get('tools') or []) or '—'
    parts.append(ui.kv([('Bằng chứng đã kiểm chứng', refs), ('Công cụ Agent đã dùng', tools)]))
    return ''.join(p for p in parts if p)


# ------------------------------------------------------------------ trang


ALERTS_CACHE_KEY = 'tm_alerts_cache'


def _load_alerts(backend, token, *, force: bool = False) -> dict[str, Any]:
    """Danh sách cảnh báo trong phạm vi được cấp quyền, đọc MỘT lần rồi lưu theo phiên (TTL như Dashboard tổng hợp).
    Đổi bộ lọc chỉ lọc tại chỗ — không gọi lại backend (backend kiểm quyền bằng roster live mỗi lần gọi) và KHÔNG gọi
    AI: phân tích đã lưu sẵn trong kho cảnh báo. Đánh dấu / Xử lý / Làm mới → đọc lại."""
    import hashlib
    import time
    owner = hashlib.sha256((token or '').encode('utf-8')).hexdigest()
    cache = st.session_state.get(ALERTS_CACHE_KEY)
    if (not force and isinstance(cache, dict) and cache.get('owner') == owner
            and time.monotonic() - cache.get('at', float('-inf')) < common.OVERVIEW_TTL_S):
        return cache['data']
    with st.spinner('Đang tải cảnh báo…'):
        data = backend.list_alerts(token)
    st.session_state[ALERTS_CACHE_KEY] = {'owner': owner, 'at': time.monotonic(), 'data': data}
    return data


ALERTS_FORCE_REFRESH_KEY = 'tm_al_force_refresh'


def _request_refresh() -> None:
    st.session_state[ALERTS_FORCE_REFRESH_KEY] = True


def render() -> None:
    layout.page_header(
        None, 'Cảnh báo', 'Phát hiện chủ động từ dữ liệu Plane đã đồng bộ', icon_name='alert', icon_tone='danger',
        actions=[{'label': 'Làm mới', 'key': 'tm_al_refresh', 'icon': 'refresh', 'on_click': _request_refresh}],
    )
    backend = common.get_backend()
    if not getattr(backend, 'alerts_enabled', False):
        st.info('Tính năng cảnh báo chưa bật.')
        return
    token = common.member_token()
    flash = st.session_state.pop(common.FLASH_KEY, None)
    if flash:
        st.info(flash)
    force = bool(st.session_state.pop(ALERTS_FORCE_REFRESH_KEY, False))
    try:
        data = _load_alerts(backend, token, force=force)
    except BackendError as e:
        common.handle_error(e)
        return
    projects = data.get('projects') or {}
    alerts = data.get('alerts') or []
    c1, c2, c3, c4 = st.columns([1.5, 1.2, 1.1, 1])
    pid = c1.selectbox('Dự án', ['', *projects], format_func=lambda p: projects.get(p, 'Tất cả'), key='tm_al_proj')
    rule = c2.selectbox('Loại', ['', *RULE_LABEL], format_func=lambda r: RULE_LABEL.get(r, 'Tất cả'), key='tm_al_rule')
    sev = c3.selectbox('Mức độ', ['', *SEVERITY_LABEL], format_func=lambda s: SEVERITY_LABEL.get(s, 'Tất cả'),
                       key='tm_al_sev')
    read_state = c4.selectbox('Đọc', ['', 'unread', 'read'],
                              format_func=lambda s: {'': 'Tất cả', 'unread': 'Chưa đọc', 'read': 'Đã đọc'}[s],
                              key='tm_al_read_filter')
    rows = [a for a in alerts if (not pid or a['project_id'] == pid) and (not rule or a['rule'] == rule)
            and (not sev or a.get('severity') == sev)
            and (not read_state or (not a.get('read_at') if read_state == 'unread' else bool(a.get('read_at'))))]
    if not projects:
        ui.html(ui.empty('Chưa xác minh được dự án', 'Chưa đọc đủ quyền dự án từ Plane. Bấm Làm mới để thử lại.'))
        return
    _summary_cards(rows)
    groups = _group_alerts(rows)
    task_count = sum(not all(a.get('rule') == 'P03' for a in group) for group in groups)
    project_alert_count = len(groups) - task_count
    scope_summary = f'{task_count} task' + (f' · {project_alert_count} cảnh báo cấp dự án' if project_alert_count else '')
    st.caption(f'{len(rows)} vấn đề trên {scope_summary} · {len(projects)} dự án trong phạm vi của bạn')
    if not rows:
        ui.html(ui.empty('Không có cảnh báo', 'Không có cảnh báo nào khớp bộ lọc trong phạm vi của bạn.'))
        return
    for index, group in enumerate(sorted(groups, key=_group_sort_key)):
        _task_card(backend, token, group, index)


# Nút hành động chính theo loại cảnh báo (nhãn cố định; NỘI DUNG phương án do Agent lập và backend kiểm chứng).
ACTION_LABEL = {'P01': 'Lập phương án xử lý quá hạn', 'P02': 'Tạo đề xuất phân công',
                'P03': 'Đề xuất phân bổ lại công việc', 'P07': 'Lập phương án xử lý đình trệ'}
_ACTIONABLE = ('ACTION_PLAN', 'STAFFING_RECOMMENDATION', 'DUPLICATE_WORK', 'REVIEW_DEADLINE', 'REVIEW_PROGRESS')
_GROUP_TEXT = {'backlog': 'Backlog', 'unstarted': 'Chưa bắt đầu', 'started': 'Đang thực hiện',
               'completed': 'Hoàn thành', 'cancelled': 'Đã hủy'}
_FIT_TEXT = {'HIGH': 'phù hợp cao', 'MEDIUM': 'phù hợp trung bình', 'LOW': 'phù hợp thấp'}


def _work_title(a: dict[str, Any]) -> str:
    facts = ((a.get('analysis') or {}).get('claim') or {}).get('facts') or {}
    title = facts.get('title') or a.get('title') or ''
    return title.split(': ', 1)[1] if ': ' in title and not facts.get('title') else title


def _fmt_iso(value: Any) -> str:
    from datetime import date
    try:
        return common.fmt_date(date.fromisoformat(str(value)[:10]))
    except (TypeError, ValueError):
        return str(value)


def situation_lines(a: dict[str, Any]) -> list[str]:
    """Tình trạng thực tế + nguyên nhân cảnh báo, từ dữ kiện detector (đã đồng bộ). Văn bản thuần (UI escape)."""
    ev = (a.get('evidence') or {}).get('evidence') or {}
    names = a.get('member_names') or {}
    lines = []
    if ev.get('state_group'):
        lines.append(f"Trạng thái: {_GROUP_TEXT.get(ev['state_group'], ev['state_group'])}")
    if ev.get('due_date'):
        days = ev.get('days')
        when = (f'đã quá {-days} ngày' if isinstance(days, int) and days < 0 else
                f'còn {days} ngày' if isinstance(days, int) else '')
        lines.append(f"Hạn chót {_fmt_iso(ev['due_date'])}"
                     + (f' — {when}' if when else ''))
    if 'assignee_ids' in ev:
        people = ', '.join(names.get(m, 'thành viên chưa rõ tên') for m in ev['assignee_ids'] or [])
        lines.append(f'Người phụ trách: {people or "chưa có"}')
    if ev.get('updated_at'):
        lines.append(f"Cập nhật lần cuối {_fmt_iso(ev['updated_at'])}" + (f" ({ev['age_days']} ngày trước)"
                                                                if isinstance(ev.get('age_days'), int) else ''))
    if isinstance(ev.get('counts'), dict):
        top = ev.get('max_member_id')
        lines.append(f"{names.get(top, 'Một thành viên')} đang có {ev.get('max_open')} việc mở, "
                     f"trung vị nhóm {ev.get('median')} việc")
        loads = ', '.join(f'{names.get(m, "chưa rõ tên")}: {n}' for m, n in sorted(ev['counts'].items(),
                                                                                    key=lambda kv: -kv[1]))
        lines.append(f'Số việc đang mở: {loads}')
    if ev.get('priority') and ev['priority'] != 'none':
        lines.append(f"Ưu tiên: {ev['priority']}")
    return lines


def analysis_lines(a: dict[str, Any]) -> list[str]:
    """Phân tích AI dạng gạch đầu dòng — CHỈ từ claim đã kiểm chứng (văn bản thuần, không UUID)."""
    claim = (a.get('analysis') or {}).get('claim') or {}
    names = dict(a.get('member_names') or {})
    names.update({c.get('member_id'): c.get('display_name') for c in claim.get('candidates') or []
                  if c.get('member_id') and c.get('display_name')})
    lines = []
    facts = claim.get('facts') or {}
    if facts:
        people = ', '.join(names.get(m, 'thành viên chưa rõ tên') for m in facts.get('assignee_ids') or [])
        lines.append(f"Dữ liệu hiện tại đã đọc: {_GROUP_TEXT.get(facts.get('state_group'), 'trạng thái chưa rõ')}"
                     + (f", hạn {facts['due_date']}" if facts.get('due_date') else '')
                     + f", người phụ trách: {people or 'chưa có'}")
    if claim.get('situation'):
        lines.append(f"Nhận định: {claim['situation']}")
    for i, o in enumerate(claim.get('options') or []):
        mark = ' — khuyến nghị' if i == claim.get('recommended_option') else ''
        who = ', '.join(names.get(m, 'ứng viên F03') for m in o.get('member_ids') or [])
        lines.append(f"Phương án {i + 1}{mark}: {o['title']}"
                     + (f" (người đề xuất: {who})" if who else '')
                     + (f". Lợi ích: {o['benefits']}" if o.get('benefits') else '')
                     + (f". Rủi ro: {o['risks']}" if o.get('risks') else '')
                     + f". Dựa trên {len(o.get('evidence_refs') or [])} dữ liệu đã đọc.")
    for c in claim.get('candidates') or []:
        ev_n = len(c.get('evidence') or [])
        lines.append(f"Ứng viên F03 hạng {c.get('rank')}: {c.get('display_name')} "
                     f"({_FIT_TEXT.get(str(c.get('fit_level')), 'mức phù hợp chưa rõ')}, {ev_n} bằng chứng)")
    if claim.get('conclusion') == 'DUPLICATE_WORK':
        dup = claim.get('duplicate_facts') or {}
        lines.append(f"Có thể trùng với «{dup.get('title')}» (độ tương đồng tiêu đề {claim.get('similarity')})")
    if claim.get('conclusion') == 'REVIEW_DEADLINE':
        lines.append(f"Đã xác minh: việc còn mở và hạn {facts.get('due_date')} đã qua")
    if claim.get('conclusion') == 'REVIEW_PROGRESS':
        lines.append('Đã xác minh: việc vẫn đang thực hiện'
                     + (f", chưa cập nhật {claim['age_days']} ngày" if claim.get('age_days') is not None else ''))
    if claim.get('conclusion') == 'NO_ACTION_NEEDED':
        lines.append('Điều kiện cảnh báo không còn theo dữ liệu hiện tại')
    if claim.get('conclusion') == 'INSUFFICIENT_EVIDENCE':
        reason = claim.get('reason')
        lines.append('Chưa đủ căn cứ: ' + REASON_TEXT.get(reason, 'Agent nền chưa đủ căn cứ để kết luận.'))
        if claim.get('requested_conclusion') in CONCLUSION_LABEL:
            lines.append(f"Agent đã định kết luận: {CONCLUSION_LABEL[claim['requested_conclusion']]}")
    if claim.get('f03_data_complete') is False:
        lines.append('F03 báo dữ liệu lịch sử chưa đầy đủ — cân nhắc khi chọn người')
    refs = (a.get('analysis') or {}).get('evidence_refs') or []
    if refs:
        lines.append(f'Bằng chứng đã kiểm chứng: {len(refs)} dữ liệu đã đọc trong lượt phân tích')
    return lines


def recommendation_text(a: dict[str, Any]) -> str | None:
    claim = (a.get('analysis') or {}).get('claim') or {}
    options = claim.get('options') or []
    i = claim.get('recommended_option')
    if isinstance(i, int) and 0 <= i < len(options):
        o = options[i]
        return f"{o['title']}: " + '; '.join(o.get('steps') or [])
    if claim.get('conclusion') == 'STAFFING_RECOMMENDATION' and claim.get('candidates'):
        first = min(claim['candidates'], key=lambda c: c.get('rank') or 99)
        return (f"Cân nhắc giao cho {first.get('display_name')} (gợi ý F03 hạng {first.get('rank')}); "
                'có thể chọn ứng viên khác bên dưới. Người duyệt quyết định cuối cùng.')
    if claim.get('conclusion') == 'DUPLICATE_WORK':
        return 'Đối chiếu hai công việc để gộp hoặc phân biệt phạm vi trước khi tiếp tục.'
    return None


def _bullets(lines: list[str]) -> None:
    if lines:
        ui.html('<ul class="tm-alert-list">' + ''.join(f'<li>{ui.esc(x)}</li>' for x in lines) + '</ul>')


_SEVERITY_RANK = {'HIGH': 3, 'MEDIUM': 2, 'LOW': 1}


def _summary_cards(rows: list[dict[str, Any]]) -> None:
    counts = {
        'total': len(rows),
        'high': sum(a.get('severity') == 'HIGH' for a in rows),
        'medium': sum(a.get('severity') == 'MEDIUM' for a in rows),
        'low': sum(a.get('severity') == 'LOW' for a in rows),
        'unread': sum(not a.get('read_at') for a in rows),
    }
    stats = [('Tổng vấn đề', counts['total'], ''), ('Mức cao', counts['high'], 'high'),
             ('Mức trung bình', counts['medium'], 'medium'), ('Mức thấp', counts['low'], ''),
             ('Chưa đọc', counts['unread'], 'unread')]
    cards = ''.join(
        f'<div class="tm-alert-stat tm-alert-stat--{tone}"><div class="tm-alert-stat__label">{ui.esc(label)}</div>'
        f'<div class="tm-alert-stat__value">{value}</div></div>'
        for label, value, tone in stats
    )
    ui.html(f'<div class="tm-alert-summary" aria-label="Thống kê cảnh báo">{cards}</div>')


def _group_alerts(alerts: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    grouped: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for alert in alerts:
        if alert.get('rule') == 'P03':
            key = ('project', str(alert.get('alert_id')))
        else:
            key = ('work_item', str(alert.get('project_id')), str(alert.get('subject_id') or alert.get('alert_id')))
        grouped.setdefault(key, []).append(alert)
    return list(grouped.values())


def _group_sort_key(group: list[dict[str, Any]]) -> tuple[int, str, bool, str]:
    severity = max((_SEVERITY_RANK.get(a.get('severity'), 0) for a in group), default=0)
    due_dates = [(a.get('evidence') or {}).get('evidence', {}).get('due_date') for a in group]
    due_date = min((str(value) for value in due_dates if value), default='9999-12-31')
    unread_first = not any(a.get('read_at') for a in group)
    title = _work_title(group[0]).casefold()
    return -severity, due_date, not unread_first, title


def _task_state(group: list[dict[str, Any]]) -> str | None:
    for alert in group:
        evidence = (alert.get('evidence') or {}).get('evidence') or {}
        state = evidence.get('state_group')
        if not state:
            state = (((alert.get('analysis') or {}).get('claim') or {}).get('facts') or {}).get('state_group')
        if state:
            return _GROUP_TEXT.get(state, str(state))
    return None


def _task_card(backend, token, group: list[dict[str, Any]], index: int) -> None:
    project_level = all(a.get('rule') == 'P03' for a in group)
    first = group[0]
    project_name = first.get('project_name') or ''
    title = first.get('title') if project_level else _work_title(first)
    severity = max(group, key=lambda a: _SEVERITY_RANK.get(a.get('severity'), 0)).get('severity')
    unread_count = sum(not a.get('read_at') for a in group)
    state = None if project_level else _task_state(group)
    state_html = f'<span class="tm-alert-state">{ui.esc(state)}</span>' if state else ''
    unread_html = ui.badge(f'{unread_count} chưa đọc', 'blue', dot=True) if unread_count else ''
    summary = ui.badge(f'{len(group)} vấn đề', 'gray')
    max_severity = ui.badge(f'Mức cao nhất: {SEVERITY_LABEL.get(severity, str(severity))}',
                            SEVERITY_TONE.get(severity, 'gray'))
    with st.container(border=True, key=f'tm_alert_task_{index}'):
        ui.html(
            '<div class="tm-alert-task__head">'
            f'<span class="tm-alert-task__project">{ui.esc(project_name)}</span>'
            f'<span class="tm-alert-task__meta">{summary}{max_severity}{unread_html}</span>'
            '</div>'
            f'<div class="tm-alert-task__title">{ui.esc(title)}{state_html}</div>'
        )
        for alert in group:
            _alert_issue(backend, token, alert)


def _alert_issue(backend, token, a: dict[str, Any]) -> None:
    aid = a['alert_id']
    sev = a.get('severity')
    with st.container(key=f'tm_alert_issue_{ui.safe_key(aid)}'):
        unread = ui.badge('Chưa đọc', 'blue', dot=True) if not a.get('read_at') else ''
        ui.html(
            '<div class="tm-alert-issue"><div class="tm-alert-issue__head">'
            f'<span class="tm-alert-issue__badges">{ui.badge(RULE_LABEL.get(a["rule"], str(a["rule"])), "violet")} '
            f'{ui.badge("Mức " + SEVERITY_LABEL.get(sev, str(sev)), SEVERITY_TONE.get(sev, "gray"))}</span>'
            f'<span>{unread}</span></div></div>'
        )
        situation = [line for line in situation_lines(a) if not line.startswith('Trạng thái:')]
        if situation:
            ui.html('<div class="tm-alert-section-label">Tình trạng thực tế và nguyên nhân cảnh báo</div>')
            _bullets(situation)
        # ---- 3. Phân tích AI (chỉ kết luận đã kiểm chứng)
        state = analysis_state(a)
        note = f' <span class="tm-cell-muted">{state["note"]}</span>' if state['note'] else ''
        ui.html(f'<div class="tm-alert-section-label">{ui.badge("Phân tích AI", "violet")} '
                f'{ui.badge(state["label"], state["tone"], dot=True)}{note}</div>')
        if state['key'] in ('READY', 'ABSTAIN'):
            _bullets(analysis_lines(a))
        # ---- 4. Khuyến nghị xử lý
        verified = state['key'] == 'READY' and (a['analysis'].get('claim') or {}).get('conclusion') in _ACTIONABLE
        rec = recommendation_text(a) if verified else None
        if rec:
            ui.html(ui.note('Khuyến nghị (đề xuất của AI, căn cứ đã kiểm chứng): ' + ui.esc(rec), 'info'))
        option, member = _choices(a) if verified else (None, None)
        # ---- 5. Hành động
        b1, b2, b3, b4 = st.columns([2.2, 1.4, 1, 1])
        label = ACTION_LABEL.get(a['rule'], 'Lập phương án xử lý')
        if b1.button(label, key=f"tm_al_act_{aid}", type='primary', disabled=not verified,
                     help=None if verified else 'Chưa có khuyến nghị đã kiểm chứng — hãy phân tích lại.'):
            _act(backend, token, aid, option, member)
        running = (a.get('analysis_job') or {}).get('running') is True
        if b2.button('Phân tích lại', key=f"tm_al_re_{aid}", disabled=running,
                     help='Xếp lịch cho Agent nền phân tích lại cảnh báo này (có giới hạn tần suất).'):
            _reanalyze(backend, token, aid)
        if b3.button('Đã đọc', key=f"tm_al_read_{aid}"):
            _mark(backend, token, aid, dismiss=False)
        if b4.button('Ẩn', key=f"tm_al_hide_{aid}"):
            _mark(backend, token, aid, dismiss=True)
        if verified:
            st.caption('Bấm để đọc lại dữ liệu hiện tại trên Plane và lập đề xuất theo phương án đã chọn; đề xuất chỉ '
                       'được thực hiện sau khi phê duyệt.')


def _choices(a: dict[str, Any]) -> tuple[int | None, str | None]:
    """Cho người dùng chọn phương án khác / ứng viên F03 khác (đều đã kiểm chứng). Không gọi backend."""
    claim = a['analysis'].get('claim') or {}
    options = claim.get('options') or []
    if len(options) > 1:
        idx = st.radio('Chọn phương án', list(range(len(options))), index=claim.get('recommended_option') or 0,
                       format_func=lambda i: options[i]['title'], key=f"tm_al_opt_{a['alert_id']}", horizontal=True)
        return idx, None
    cands = claim.get('candidates') or []
    if len(cands) > 1:
        ids = [c['member_id'] for c in sorted(cands, key=lambda c: c.get('rank') or 99)]
        by = {c['member_id']: c for c in cands}
        mid = st.radio('Chọn ứng viên F03', ids, format_func=lambda m: f"{by[m].get('display_name')} "
                       f"(hạng {by[m].get('rank')})", key=f"tm_al_cand_{a['alert_id']}", horizontal=True)
        return None, mid
    return (claim.get('recommended_option') if options else None), None


def _act(backend, token, alert_id: str, option: int | None, member: str | None) -> None:
    try:
        with st.spinner('Agent đang đọc lại dữ liệu hiện tại và lập đề xuất…'):
            res = backend.act_on_alert(token, alert_id, option, member)
    except BackendError as e:
        common.handle_error(e)
        return
    st.session_state.pop(ALERTS_CACHE_KEY, None)
    if res.get('outcome') == 'BLOCKED':          # dữ liệu hiện tại không còn khớp khuyến nghị: không chuyển trang
        st.session_state[common.FLASH_KEY] = 'Chưa lập được đề xuất: ' + (res.get('message') or 'dữ liệu đã thay đổi.')
        st.rerun()
        return
    common.clear_ui_session()
    st.session_state[common.TOKEN_KEY] = res['token']
    common.go('review' if res.get('outcome') == 'REVIEW' else 'chat')


def _reanalyze(backend, token, alert_id: str) -> None:
    try:
        res = backend.reanalyze_alert(token, alert_id)
    except BackendError as e:
        common.handle_error(e)
        return
    msg = {'QUEUED': 'Đã xếp lịch phân tích lại; kết quả sẽ cập nhật khi Agent nền xử lý xong.',
           'ALREADY_QUEUED': 'Cảnh báo đã có trong hàng chờ phân tích.',
           'TOO_SOON': 'Cảnh báo vừa được phân tích gần đây; vui lòng thử lại sau.',
           'QUEUE_FULL': 'Hàng chờ phân tích đang đầy; vui lòng thử lại sau.',
           'NOT_OPEN': 'Cảnh báo không còn mở.'}.get(res.get('code'), 'Không xếp lịch được.')
    st.session_state[common.FLASH_KEY] = msg
    st.session_state.pop(ALERTS_CACHE_KEY, None)
    st.rerun()


_EVIDENCE_LABEL = {'due_date': 'hạn', 'days': 'số ngày tới hạn', 'overdue': 'quá hạn', 'state_group': 'nhóm trạng thái',
                   'priority': 'ưu tiên', 'updated_at': 'cập nhật lần cuối', 'age_days': 'số ngày không cập nhật',
                   'assignee_ids': 'người phụ trách'}


def _evidence_text(ev: dict[str, Any], names: dict[str, str]) -> str:
    """Dữ kiện detector dạng đọc được; ID thành viên → tên (nếu snapshot có). Giá trị lấy NGUYÊN từ detector."""
    parts = []
    for k, v in ev.items():
        if isinstance(v, list):
            v = ', '.join(names.get(x, x) if isinstance(x, str) else str(x) for x in v) or 'chưa có'
        elif isinstance(v, str) and v in names:
            v = names[v]
        parts.append(f'{_EVIDENCE_LABEL.get(k, k)}: {v}')
    return '; '.join(parts)


def _subject(a: dict[str, Any]) -> str:
    """Đối tượng cảnh báo (HTML đã escape): Work Item → tiêu đề đã có trong title cảnh báo; thành viên → tên; dự án →
    tên dự án. Không rõ → ID rút gọn."""
    sid = a.get('subject_id')
    names = a.get('member_names') or {}
    if sid in names:
        return ui.esc(names[sid])
    if sid == a.get('project_id'):
        return ui.esc(a.get('project_name') or sid)
    return f'<code>{ui.esc(str(sid)[:8])}…</code>'


def _mark(backend, token, alert_id: str, *, dismiss: bool) -> None:
    try:
        backend.mark_alert(token, alert_id, dismiss=dismiss)
    except BackendError as e:
        common.handle_error(e)
        return
    st.session_state.pop(ALERTS_CACHE_KEY, None)
    st.rerun()


def _handoff(backend, token, alert_id: str) -> None:
    try:
        with st.spinner('Đang mở hội thoại và kiểm tra lại dữ liệu…'):
            project_token = backend.handoff_alert(token, alert_id)
    except BackendError as e:
        common.handle_error(e)
        return
    st.session_state.pop(ALERTS_CACHE_KEY, None)
    common.clear_ui_session()
    st.session_state[common.TOKEN_KEY] = project_token
    common.go('chat')
