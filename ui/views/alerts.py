"""Trang Cảnh báo (V3.2 §10, WI-03.3): cảnh báo chủ động theo quyền project LIVE của member đang đăng nhập.

Một thẻ = một NHÓM cảnh báo: mọi rủi ro (P01/P02/P07) của cùng Work Item hiện thành nhiều nhãn trên một thẻ, với một
lượt phân tích AI tổng hợp; P03 (cấp dự án) giữ thẻ riêng. Thống kê và bộ lọc tính theo nhóm. Ẩn chỉ áp dụng cho
người dùng hiện tại (không đóng rủi ro) và tự hết hiệu lực khi có rủi ro mới hoặc nghiêm trọng hơn.
Trang tự cập nhật (danh sách, kết quả, thống kê) từ store nội bộ mà không làm mờ giao diện; quyền dự án được kiểm LIVE
khi tải, định kỳ và ngay khi roster đồng bộ cho thấy quyền đổi.

Mỗi thẻ tách HAI phần:
- Cảnh báo detector (quy tắc, không dùng AI): rule, mức độ, đối tượng, dữ kiện detector, thời điểm snapshot.
- Phân tích AI: trạng thái lấy NGUYÊN từ backend (analysis_status + job hiện tại + kết luận đã kiểm chứng). UI không tự
  dựng lý do/bằng chứng/trạng thái: chỉ ánh xạ mã backend sang nhãn tiếng Việt; mã lạ hiển thị nguyên văn.
  Chỉ READY mới hiển thị kết luận; STALE/FAILED không hiển thị kết quả cũ như kết quả hiện hành.

Mọi dữ liệu từ Plane/F03/LLM đều escape (ui.esc / common.md*). Không có nút duyệt/ghi; hành động mở đề xuất / hội
thoại qua F07 → F06.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

import streamlit as st

from ui.demo_backend import BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

RULE_LABEL = {'P01': 'Hết hạn', 'P02': 'Chưa phân công', 'P03': 'Chênh lệch khối lượng', 'P07': 'Lâu không cập nhật'}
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
            return {'key': 'ABSTAIN', 'label': 'Đã phân tích · Chưa đủ bằng chứng', 'tone': 'orange',
                    'note': _code_text(reason, REASON_TEXT) if reason else ''}
        return {'key': 'READY', 'label': 'Đã phân tích · ' + CONCLUSION_LABEL[conclusion], 'tone': 'green', 'note': ''}
    if status == 'STALE':
        stale = ui.esc('Dữ liệu đã thay đổi — phân tích trước không còn hiện hành. ')
        if running:
            return {'key': 'RUNNING', 'label': 'Đang phân tích', 'tone': 'blue', 'note': stale}
        if waiting:
            return {'key': 'PENDING', 'label': 'Chờ phân tích', 'tone': 'gray',
                    'note': stale + f"Sớm nhất {_when(job.get('next_attempt_at'))}."}
        return {'key': 'STALE', 'label': 'Dữ liệu đã thay đổi', 'tone': 'orange',
                'note': stale + ui.esc('Chưa có lịch phân tích lại.')}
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
        return {'key': 'FAILED', 'label': 'Phân tích thất bại', 'tone': 'red',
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
_FILTER_STATE_KEY = '_alerts_filters'
REFRESH_S = 5                      # tự cập nhật từ store nội bộ (không Plane / AI)
SCOPE_RECHECK_S = common.OVERVIEW_TTL_S   # kiểm lại quyền dự án LIVE trên Plane định kỳ (và ngay khi có dấu hiệu đổi)
VIEW_LABEL = {'VISIBLE': 'Đang hiển thị', 'HIDDEN': 'Đã ẩn', 'ALL': 'Tất cả'}
# Tự cập nhật không làm mờ giao diện: Streamlit đánh dấu phần tử data-stale trong lúc chạy lại → giữ nguyên độ rõ.
# Dòng "đang phân tích" có vòng quay CSS (không phải spinner chặn của Streamlit).
_PAGE_CSS = """<style>
[data-stale="true"] { opacity: 1 !important; transition: none !important; }
.tm-al-running { display: flex; align-items: center; gap: 0.75rem; padding: 0.85rem 1rem; margin: 0.25rem 0 0.75rem;
  border-radius: 12px; background: #EEF4FF; border: 1px solid #C7D9FB; font-size: 1.08rem; font-weight: 600; }
.tm-al-spin { width: 1.15rem; height: 1.15rem; flex: none; border-radius: 50%; border: 3px solid #C7D9FB;
  border-top-color: #2563EB; animation: tm-al-spin 0.9s linear infinite; }
@keyframes tm-al-spin { to { transform: rotate(360deg); } }
</style>"""


def _owner(token: str | None) -> str:
    import hashlib
    return hashlib.sha256((token or '').encode('utf-8')).hexdigest()


def _cache(token: str | None) -> dict[str, Any] | None:
    cache = st.session_state.get(ALERTS_CACHE_KEY)
    return cache if isinstance(cache, dict) and cache.get('owner') == _owner(token) else None


def _verify(backend, token, project_id: str | None) -> dict[str, Any]:
    """Danh sách nhóm cảnh báo + KIỂM QUYỀN LIVE (backend.list_alerts đọc roster Plane). Không chạy đồng bộ, không AI."""
    import time
    data = backend.list_alerts(token, project_id=project_id) if project_id is not None else backend.list_alerts(token)
    projects = {pid: name for pid, name in (data.get('projects') or {}).items()
                if project_id is None or pid == project_id}
    rows = [row for row in data.get('alerts') or [] if row['project_id'] in projects]
    cache = {'owner': _owner(token), 'project_id': project_id, 'verified_at': time.monotonic(), 'rows': rows,
             'projects': projects, 'last_sync_at': data.get('last_sync_at'),
             'analyzing': [], 'notice': None}
    st.session_state[ALERTS_CACHE_KEY] = cache
    return cache


def _apply_live(row: dict[str, Any], live: dict[str, Any]) -> dict[str, Any]:
    """Trạng thái MỚI NHẤT từ store cho một thẻ. Có nội dung (backend đã kiểm quyền theo roster đồng bộ) → thay nội
    dung; chỉ có mã trạng thái mà khác nội dung đang có → không coi nội dung cũ là hiện hành (_newer_in_store)."""
    out = dict(row, analysis_job=live.get('job'), analysis_status=live.get('analysis_status'))
    if 'analysis' in live:
        out.update(analysis=live['analysis'], updated_at=live.get('updated_at'))
        out.pop('_newer_in_store', None)
    elif (live.get('analysis_status') != row.get('analysis_status')
          or (live.get('updated_at') and live.get('updated_at') != row.get('updated_at')
              and live.get('analysis_status') in ('READY', 'FAILED'))):
        out['_newer_in_store'] = True
    return out


def _merge(cache: dict[str, Any], act: dict[str, Any]) -> None:
    """Gộp kết quả backend.alert_activity (store nội bộ) vào danh sách đang hiển thị:
    - dự án mà roster đồng bộ vẫn cho quyền: thay bằng danh sách nhóm hiện hành (nhóm mới hiện, nhóm đóng biến mất);
    - dự án chưa có roster đồng bộ: giữ thẻ đã tải, cập nhật trạng thái; thẻ đã đóng biến mất;
    - dự án bị loại theo roster đồng bộ: bỏ toàn bộ thẻ và kiểm lại quyền LIVE ở lượt kế tiếp."""
    projects = cache['projects']
    revoked = set(act.get('revoked_projects') or []) & projects.keys()
    groups = act.get('groups')
    content = (set(act.get('content_projects') or []) & projects.keys()) - revoked if groups is not None else set()
    live = act.get('alerts') or {}
    rows = [dict(g) for g in groups or [] if g.get('project_id') in content]
    for r in cache['rows']:
        pid = r.get('project_id')
        if pid in revoked or pid in content:
            continue
        state = live.get(r['alert_id'])
        if state is not None and not state.get('open'):
            continue
        row = _apply_live(r, state) if state is not None else r
        if row.get('_newer_in_store') and row.get('analysis_status') == 'READY':
            cache['verified_at'] = float('-inf')   # có kết quả mới nhưng chưa xác minh quyền đồng bộ → kiểm LIVE lượt tới
        rows.append(row)
    cache['rows'] = sorted(rows, key=lambda r: SEVERITY_ORDER.get(r.get('severity'), len(SEVERITY_ORDER)))
    if revoked:
        cache['projects'] = {p: n for p, n in cache['projects'].items() if p not in revoked}
        cache['notice'] = 'REVOKED'
        cache['verified_at'] = float('-inf')
    if 'last_sync_at' in act:
        cache['last_sync_at'] = act['last_sync_at']
    if 'analyzing' in act:
        selected = cache.get('project_id')
        cache['analyzing'] = [job for job in act.get('analyzing') or []
                              if selected is None or job.get('project_id') in cache['projects']]


def _poll(backend, token, cache: dict[str, Any], alert_ids: list[str] | None = None) -> None:
    """backend.alert_activity: CHỈ store nội bộ (không Plane, không LLM). Lỗi → không hiển thị dữ liệu cho tới khi kiểm
    lại quyền LIVE thành công (fail closed)."""
    if not callable(getattr(backend, 'alert_activity', None)):
        return
    try:
        act = backend.alert_activity(token, alert_ids=alert_ids)
    except BackendError:
        cache['notice'] = 'UNVERIFIED'
        cache['verified_at'] = float('-inf')
        return
    _merge(cache, act or {})


def render() -> None:
    actor = common.current_actor()
    layout.page_header(actor, 'Cảnh báo', actor.project_name if actor else common.ALL_SCOPE_LABEL, icon_name='alert')
    backend = common.get_backend()
    if not getattr(backend, 'alerts_enabled', False):
        st.info('Tính năng cảnh báo chưa bật.')
        return
    flash = st.session_state.pop(common.FLASH_KEY, None)
    if flash:
        st.info(flash)
    ui.html(_PAGE_CSS)
    _live_page(backend, common.member_token(), actor.project_id if actor else None)


@st.fragment(run_every=REFRESH_S)
def _live_page(backend, token, project_id: str | None) -> None:
    """Toàn bộ nội dung trang tự cập nhật mỗi REFRESH_S giây từ store nội bộ (danh sách, kết quả, thống kê) — chỉ phần
    này vẽ lại, giữ bộ lọc và vị trí cuộn. Quyền dự án được kiểm LIVE khi tải lần đầu, định kỳ SCOPE_RECHECK_S và ngay
    khi roster đồng bộ cho thấy quyền đổi. Không gọi AI, không tạo job."""
    import time
    cache = _cache(token)
    try:
        if cache is None or cache.get('project_id') != project_id:
            with st.spinner('Đang tải cảnh báo…'):
                cache = _verify(backend, token, project_id)
        elif time.monotonic() - cache['verified_at'] >= SCOPE_RECHECK_S:
            cache = _verify(backend, token, project_id)
    except BackendError as e:
        st.session_state.pop(ALERTS_CACHE_KEY, None)
        common.handle_error(e)
        return
    _poll(backend, token, cache)
    if cache.get('notice') == 'UNVERIFIED':
        st.warning('Chưa kiểm tra được quyền truy cập dự án; cảnh báo tạm ẩn và sẽ tự kiểm tra lại.')
        return
    if cache.get('notice') == 'REVOKED':
        st.warning('Quyền của bạn trên một số dự án đã thay đổi theo dữ liệu đồng bộ mới nhất; cảnh báo của các dự án '
                   'đó đã được ẩn và quyền sẽ được kiểm tra lại.')
    projects = cache['projects']
    if not projects:
        ui.html(ui.empty('Chưa xác minh được dự án', 'Chưa đọc đủ quyền dự án từ Plane. Trang sẽ tự kiểm tra lại.'))
        return
    summary = st.container()
    running_box = st.container()
    saved = st.session_state.get(_FILTER_STATE_KEY)
    if saved and saved['owner'] == cache['owner']:
        for key, value in saved['values'].items():
            st.session_state.setdefault(key, value)
    c1, c2, c3 = st.columns(3)
    rule = c1.selectbox('Loại rủi ro', ['', *RULE_LABEL], format_func=lambda r: RULE_LABEL.get(r, 'Tất cả'),
                        key='tm_al_rule')
    sev = c2.selectbox('Mức độ', ['', *SEVERITY_LABEL], format_func=lambda s: SEVERITY_LABEL.get(s, 'Tất cả'),
                       key='tm_al_sev')
    view = c3.selectbox('Hiển thị', list(VIEW_LABEL), format_func=VIEW_LABEL.get, key='tm_al_view')
    st.session_state[_FILTER_STATE_KEY] = {
        'owner': cache['owner'], 'values': {'tm_al_rule': rule, 'tm_al_sev': sev, 'tm_al_view': view},
    }
    rows = [a for a in cache['rows']
            if (not rule or rule in _rules(a))
            and (not sev or a.get('severity') == sev)
            and (view == 'ALL' or bool(a.get('hidden')) == (view == 'HIDDEN'))]
    last_sync_at = cache.get('last_sync_at') if project_id is None else max(
        (row['snapshot_as_of'] for row in cache['rows'] if isinstance(row.get('snapshot_as_of'), datetime)),
        default=None,
    )
    with summary:
        _summary(rows, last_sync_at, show_sync=project_id is None or last_sync_at is not None)
    with running_box:
        _running(cache.get('analyzing') or [], cache['rows'])
    if not rows:
        ui.html(ui.empty('Không có cảnh báo', 'Không có cảnh báo nào khớp bộ lọc trong phạm vi của bạn.'))
        return
    for a in rows:
        _card_body(backend, token, a)


def _summary(rows: list[dict[str, Any]], last_sync_at: Any, *, show_sync: bool = True) -> None:
    """Ba ô thống kê THEO NHÓM cảnh báo (một Work Item = một cảnh báo) khớp bộ lọc + lần đồng bộ gần nhất."""
    analyzed = sum(1 for a in rows if live_analysis_state(a)['key'] in ('READY', 'ABSTAIN'))
    m1, m2, m3 = st.columns(3)
    m1.metric('Cảnh báo đang mở', len(rows))
    m2.metric('Chưa phân tích', len(rows) - analyzed)
    m3.metric('Đã phân tích', analyzed)
    if show_sync:
        st.caption('Đồng bộ dữ liệu Plane gần nhất: '
                   + (_tz_time(last_sync_at) if isinstance(last_sync_at, datetime) else 'chưa có'))


def _running(analyzing: list[dict[str, Any]], rows: list[dict[str, Any]]) -> None:
    """Dòng lớn có vòng quay + tên công việc — CHỈ khi Agent nền đang thực sự phân tích (job RUNNING còn lease)."""
    by_id = {r['alert_id']: r for r in rows}
    for item in analyzing:
        row = by_id.get(item.get('alert_id'))
        title = _work_title(row) if row else _work_title({'title': item.get('title')})
        ui.html(f'<div class="tm-al-running"><span class="tm-al-spin"></span>'
                f'<span>AI đang phân tích: «{ui.esc(title)}»</span></div>')


# Nút hành động chính theo loại cảnh báo (nhãn cố định; NỘI DUNG phương án do Agent lập và backend kiểm chứng).
ACTION_LABEL = {'P01': 'Lập phương án xử lý quá hạn', 'P02': 'Tạo đề xuất phân công',
                'P03': 'Đề xuất phân bổ lại công việc', 'P07': 'Lập phương án xử lý đình trệ'}
_ACTIONABLE = ('ACTION_PLAN', 'STAFFING_RECOMMENDATION', 'DUPLICATE_WORK', 'REVIEW_DEADLINE', 'REVIEW_PROGRESS')
_GROUP_TEXT = {'backlog': 'Backlog', 'unstarted': 'Chưa bắt đầu', 'started': 'Đang thực hiện',
               'completed': 'Hoàn thành', 'cancelled': 'Đã hủy'}
_FIT_TEXT = {'HIGH': 'phù hợp cao', 'MEDIUM': 'phù hợp trung bình', 'LOW': 'phù hợp thấp'}
SEVERITY_ORDER = {'HIGH': 0, 'MEDIUM': 1, 'LOW': 2}


def _rules(a: dict[str, Any]) -> list[str]:
    """Các nhãn rủi ro của thẻ (nhóm cảnh báo: P01/P02/P07 của cùng Work Item; dòng cũ: một rule)."""
    return list(a.get('rules') or [a['rule']])


def _risk_evidence(a: dict[str, Any]) -> list[dict[str, Any]]:
    """Dữ kiện detector RIÊNG của từng rủi ro trong nhóm (nặng nhất trước)."""
    risks = a.get('risks') or []
    if risks:
        return [(r.get('evidence') or {}).get('evidence') or {} for r in risks]
    return [(a.get('evidence') or {}).get('evidence') or {}]


def _work_title(a: dict[str, Any]) -> str:
    facts = ((a.get('analysis') or {}).get('claim') or {}).get('facts') or {}
    title = facts.get('title') or a.get('title') or a.get('subject_id') or 'Chưa có tiêu đề'
    return title.split(': ', 1)[1] if ': ' in title and not facts.get('title') else title


def _fmt_iso(value: Any) -> str:
    from datetime import date
    try:
        return common.fmt_date(date.fromisoformat(str(value)[:10]))
    except (TypeError, ValueError):
        return str(value)


def situation_lines(a: dict[str, Any]) -> list[str]:
    """Tình trạng thực tế + nguyên nhân cảnh báo, từ dữ kiện detector (đã đồng bộ) của MỌI rủi ro trong nhóm (dòng
    trùng giữa các rủi ro chỉ hiện một lần). Văn bản thuần (UI escape)."""
    names = a.get('member_names') or {}
    lines: list[str] = []
    for ev in _risk_evidence(a):
        for line in _risk_lines(ev, names):
            if line not in lines:
                lines.append(line)
    return lines


def _risk_lines(ev: dict[str, Any], names: dict[str, str]) -> list[str]:
    lines = []
    if ev.get('state_group'):
        lines.append(f"Trạng thái: {_GROUP_TEXT.get(ev['state_group'], ev['state_group'])}")
    if ev.get('due_date'):
        days = ev.get('days')
        when = (f'đã quá {-days} ngày' if isinstance(days, int) and days < 0 else
                f'còn {days} ngày' if isinstance(days, int) else '')
        lines.append(f"Hết hạn {_fmt_iso(ev['due_date'])}"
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
        lines.append(f"Có thể trùng với «{dup.get('title') or dup.get('work_item_id') or 'công việc khác'}» (độ tương đồng tiêu đề {claim.get('similarity')})")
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


def _card_body(backend, token, a: dict[str, Any]) -> None:
    aid = a['alert_id']
    sev = a.get('severity')
    with st.container(border=True):
        # ---- 1. Nhãn rủi ro (nhiều nhãn trên một Work Item), mức độ, dự án, công việc
        rules = _rules(a)
        labels = ' '.join(ui.badge(RULE_LABEL.get(r, str(r)), 'violet') for r in rules)
        unread = '' if a.get('read_at') else ' ' + ui.badge('Chưa đọc', 'blue')
        hidden = ' ' + ui.badge('Đã ẩn', 'gray') if a.get('hidden') else ''
        ui.html(f'<div class="tm-card-sub">{labels} '
                f'{ui.badge("Mức " + SEVERITY_LABEL.get(sev, str(sev)), SEVERITY_TONE.get(sev, "gray"))}'
                f'{unread}{hidden} <span class="tm-cell-muted">{ui.esc(a.get("project_name") or "")} · dữ liệu đồng bộ '
                f'lúc {_when(a.get("snapshot_as_of"))}</span></div>')
        st.markdown(f"**{common.md_inline(_work_title(a))}**")
        # ---- 2. Tình trạng thực tế & nguyên nhân (detector, từng rủi ro)
        st.caption('Tình trạng thực tế và nguyên nhân cảnh báo')
        _bullets(situation_lines(a))
        # ---- 3. Phân tích AI tổng hợp (chỉ kết luận đã kiểm chứng)
        state = live_analysis_state(a)
        failed = state['key'] == 'FAILED'
        note = f' <span class="tm-cell-muted">{state["note"]}</span>' if state['note'] and not failed else ''
        ui.html(f'<div class="tm-card-sub">{ui.badge("Phân tích AI", "violet")} '
                f'{ui.badge(state["label"], state["tone"], dot=True)}{note}</div>')
        job = a.get('analysis_job') or {}
        busy = job.get('running') is True or job.get('state') in ('QUEUED', 'RETRY_WAIT')
        if failed:                                          # lỗi phân tích ngay trên thẻ + thử lại
            e1, e2 = st.columns([4, 1])
            with e1:
                ui.html(ui.note('Phân tích thất bại. ' + (state['note'] or ''), 'error', 'alert'))
            e2.button('Thử lại', key=f'tm_al_retry_{aid}', on_click=_reanalyze, args=(backend, token, aid),
                      disabled=busy, help='Xếp lịch cho Agent nền phân tích lại cảnh báo này (có giới hạn tần suất).')
        if state['key'] in ('READY', 'ABSTAIN'):
            _bullets(analysis_lines(a))
        # ---- 4. Khuyến nghị xử lý (chỉ khi nội dung đang hiển thị là kết quả hiện hành)
        verified = (state['key'] == 'READY' and not a.get('_newer_in_store')
                    and (a['analysis'].get('claim') or {}).get('conclusion') in _ACTIONABLE)
        rec = recommendation_text(a) if verified else None
        if rec:
            ui.html(ui.note('Khuyến nghị (đề xuất của AI, căn cứ đã kiểm chứng): ' + ui.esc(rec), 'info'))
        option, member = _choices(a) if verified else (None, None)
        # ---- 5. Hành động
        b1, b2, b3, b4 = st.columns([2.2, 1.4, 1, 1])
        label = ACTION_LABEL.get(a['rule'], 'Lập phương án xử lý') if len(rules) == 1 else 'Lập phương án xử lý'
        claim = (a.get('analysis') or {}).get('claim') or {}
        options = claim.get('options') or []
        concrete = (claim.get('conclusion') == 'STAFFING_RECOMMENDATION' and claim.get('work_item_id')
                    and claim.get('candidates')) or (
            isinstance(option, int) and 0 <= option < len(options) and options[option].get('proposal'))
        if verified and not concrete:
            st.caption('Phương án này cần Agent phân tích bổ sung trong hội thoại trước khi có thể lập đề xuất.')
        if b1.button(label, key=f"tm_al_act_{aid}", type='primary', disabled=not verified,
                     help=None if verified else 'Chưa có khuyến nghị đã kiểm chứng — hãy phân tích lại.'):
            _act(backend, token, aid, option, member)
        if not failed:
            b2.button('Phân tích lại', key=f"tm_al_re_{aid}", disabled=busy, on_click=_reanalyze,
                      args=(backend, token, aid),
                      help=('Cảnh báo đang chờ hoặc đang được phân tích.' if busy else
                            'Xếp lịch cho Agent nền phân tích lại cảnh báo này (có giới hạn tần suất).'))
        msg = st.session_state.pop(f'tm_al_msg_{aid}', None)
        if msg:                                             # kết quả yêu cầu ngay trên thẻ (không phải đầu trang)
            (st.success if msg[0] == 'QUEUED' else st.warning)(msg[1])
        b3.button('Đã đọc', key=f"tm_al_read_{aid}", on_click=_mark, args=(backend, token, aid),
                  kwargs={'dismiss': False}, disabled=bool(a.get('read_at')))
        if a.get('hidden'):
            b4.button('Bỏ ẩn', key=f"tm_al_unhide_{aid}", on_click=_hide, args=(backend, token, aid),
                      kwargs={'hidden': False}, help='Hiện lại cảnh báo này trong danh sách của bạn.')
        else:
            b4.button('Ẩn', key=f"tm_al_hide_{aid}", on_click=_hide, args=(backend, token, aid),
                      kwargs={'hidden': True},
                      help='Chỉ ẩn với bạn, không đóng rủi ro. Tự hiện lại khi có rủi ro mới hoặc nghiêm trọng hơn.')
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
    if res.get('outcome') == 'BLOCKED':          # dữ liệu hiện tại không còn khớp khuyến nghị: không chuyển trang
        st.warning('Chưa lập được đề xuất: ' + (res.get('message') or 'dữ liệu đã thay đổi.'))
        return
    common.clear_ui_session()
    st.session_state[common.TOKEN_KEY] = res['token']
    common.go('review' if res.get('outcome') == 'REVIEW' else 'chat')


def _reanalyze(backend, token, alert_id: str) -> None:
    """Callback của nút (chạy TRƯỚC khi trang vẽ lại): xếp hàng + làm mới trạng thái của đúng thẻ này từ store nội bộ."""
    try:
        res = backend.reanalyze_alert(token, alert_id)
    except BackendError as e:
        st.session_state[f'tm_al_msg_{alert_id}'] = ('ERROR', e.error.safe_message)
        return
    code = res.get('code')
    msg = {'QUEUED': 'Đã xếp hàng phân tích lại — trạng thái trên thẻ tự cập nhật khi Agent nền nhận và xử lý xong.',
           'ALREADY_QUEUED': 'Cảnh báo đã có trong hàng chờ phân tích.',
           'TOO_SOON': 'Cảnh báo vừa được phân tích gần đây; vui lòng thử lại sau.',
           'QUEUE_FULL': 'Hàng chờ phân tích đang đầy; vui lòng thử lại sau.',
           'NOT_APPLICABLE': 'Cảnh báo này hiện chưa cần phân tích bằng AI (ví dụ: việc sắp đến hạn nhưng chưa quá hạn).',
           'NOT_OPEN': 'Cảnh báo không còn mở.'}.get(code, 'Không xếp lịch được.')
    at = res.get('next_allowed_at')
    if code == 'TOO_SOON' and isinstance(at, datetime):
        msg += f' Sớm nhất {common.fmt_dt(at)}.'
    st.session_state[f'tm_al_msg_{alert_id}'] = (code, msg)
    cache = _cache(token)
    if cache is not None:            # store nội bộ: trạng thái mới của ĐÚNG thẻ này, không đọc Plane
        _poll(backend, token, cache, [alert_id])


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


def _set_row(token, alert_id: str, **values: Any) -> None:
    cache = _cache(token)
    for row in (cache or {}).get('rows', []):
        if row['alert_id'] == alert_id:
            row.update(values)
            break


def _mark(backend, token, alert_id: str, *, dismiss: bool) -> None:
    try:
        backend.mark_alert(token, alert_id, dismiss=dismiss)
    except BackendError as e:
        common.handle_error(e)
        return
    _set_row(token, alert_id, **({'hidden': True} if dismiss else {'read_at': datetime.now().isoformat()}))


def _hide(backend, token, alert_id: str, *, hidden: bool) -> None:
    """Ẩn / bỏ ẩn cho riêng người dùng (backend kiểm quyền live); không đóng rủi ro."""
    try:
        backend.hide_alert(token, alert_id, hidden=hidden)
    except BackendError as e:
        common.handle_error(e)
        return
    _set_row(token, alert_id, hidden=hidden)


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


def live_analysis_state(live: dict[str, Any]) -> dict[str, str]:
    """Trạng thái hiển thị của thẻ. Kết quả READY mới trong store mà chưa có nội dung đã xác minh quyền → không dùng
    nội dung cũ; FAILED chỉ cần mã lỗi (trạng thái, không phải nội dung) → hiện lỗi + thử lại ngay."""
    if live.get('_newer_in_store') and live.get('analysis_status') == 'READY':
        return {'key': 'NEW_RESULT', 'label': 'Đã phân tích xong', 'tone': 'green',
                'note': ui.esc('Đang kiểm tra lại quyền dự án để hiển thị nội dung — trang tự cập nhật.')}
    if live.get('_newer_in_store'):
        return analysis_state({**live, 'analysis': None})          # không dùng nội dung cũ như hiện hành
    return analysis_state(live)


def _tz_time(dt: Any, *, with_date: bool = True) -> str:
    if not isinstance(dt, datetime):
        return '—'
    from shared.models import BUSINESS_TIMEZONE
    local = dt.astimezone(BUSINESS_TIMEZONE)
    return local.strftime('%H:%M:%S %d/%m' if with_date else '%H:%M:%S')
