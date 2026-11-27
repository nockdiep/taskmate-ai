"""AI Workspace — MỘT ô chat thống nhất với Agent.

Người dùng không chọn chức năng: Agent LangGraph (runtime thật) tự nhận diện theo nội dung — tạo một việc (F05),
mục tiêu cần phân rã (F01 Goal-to-Work), biên bản họp (F02, lô nhiều đề xuất), câu hỏi dữ liệu (READ/F03). Bản demo
mock chỉ xử lý F05 và câu hỏi chỉ đọc.
Agent chỉ đọc (READ + F03) và lập ProposedAction; F07 kiểm tra; đề xuất hợp lệ chuyển sang Phê duyệt (F06).
Workspace không bao giờ ghi Plane. Câu hỏi lại (trùng tên, thiếu tiêu đề, trùng Work Item...) hiển thị kèm nút chọn;
khi đang có câu hỏi chờ, tin nhắn gửi đi là CÂU TRẢ LỜI (ô nhập ghi rõ) — muốn yêu cầu mới thì bấm "Hủy câu hỏi".
Tin nhắn dài (biên bản họp) không bị cắt: vượt giới hạn kỹ thuật thì backend từ chối rõ ràng.

Sau khi Agent lập đề xuất, khu vực chat chỉ hiện một Proposal Summary Card (tên, loại thao tác, trạng thái, nút
“Xem đề xuất”). Nút điều hướng THẬT sang trang chi tiết đề xuất (views/proposal.py) với `?action=<action_id>`.
Card dựng từ dữ liệu có cấu trúc (ActionView + trace `f06.review`), KHÔNG parse chuỗi phản hồi của Agent.
"""
from __future__ import annotations

import re

import streamlit as st

from shared.models import ActionStatus
from ui.demo_backend import ActionView, BackendError
from ui.views import common, layout
from ui.views import ui_kit as ui

_ROLE = {'USER': 'user', 'ASSISTANT': 'assistant'}
EXAMPLES = [
    'Tạo task viết API xuất báo cáo eval, ưu tiên thấp',
    'Tạo task kiểm thử màn hình Result, giao cho tôi',
    'Giao cho Minh làm test API đăng nhập',
    'Tạo task chuẩn bị slide demo, giao cho Chi, ưu tiên cao, hạn 28/11',
    'Tạo task kiểm thử tích hợp F07 vào Sprint 2',
    'Tình hình?',
]
AGENT_EXAMPLES = [
    'Mục tiêu: hệ thống có giám sát lỗi production trước khi demo',
    'Biên bản họp 23/11\n1. Chốt: An hoàn thiện Dashboard trước 28/11.\n2. Đã thống nhất: viết tài liệu staging.',
]
PROMPT_NEW = 'Nhập yêu cầu, mục tiêu hoặc dán biên bản họp'
PROMPT_REPLY = 'Trả lời câu hỏi của Agent (muốn gửi yêu cầu mới: bấm “Hủy câu hỏi”)'
CHAT_PROPOSALS_SHOWN = 3          # số Proposal Summary Card trong khu vực chat (còn lại xem ở Phê duyệt)
LONG_REPLY = 240                  # tương thích consumer cũ; UI không còn cắt phản hồi theo ký tự
VIEW_LABEL = 'Xem đề xuất'
EMPTY_SUGGESTIONS = [
    'Lập kế hoạch dự án từ mục tiêu của tôi',
    'Xử lý biên bản họp và đề xuất công việc',
    'Tìm người phù hợp cho công việc',
]


def chat_proposal_ids(res, actor) -> list[str]:
    """action_id của các đề xuất mà actor hiện tại đã tạo qua hội thoại F05 (mới nhất trước).

    Lấy từ dữ liệu CÓ CẤU TRÚC: sự kiện trace `f06.review` lúc phát hành review (payload.source == 'F05',
    actor_ref == actor). KHÔNG đọc/parse chuỗi phản hồi của Agent. Giới hạn: phạm vi theo actor (không theo
    phiên) — backend chưa trả thread_id của phiên; cùng actor mở hai tab sẽ thấy đề xuất của nhau."""
    seen: list[str] = []
    for e in reversed(res.trace_events):
        if (e.event_type.value == 'f06.review' and not e.payload.get('decision')
                and e.payload.get('source') == 'F05' and e.actor_ref == actor.actor_id
                and e.action_id and e.action_id not in seen):
            seen.append(e.action_id)
    return seen


def _render_clarification(backend):
    """Hiện câu hỏi đang chờ (nếu có) và trả về nó — ô nhập dùng để ghi rõ tin nhắn kế tiếp là câu trả lời."""
    try:
        pending = backend.get_pending_clarification(common.token())
    except BackendError as e:
        common.handle_error(e)
        return None
    if pending is None:
        return None
    ui.html(ui.note(f'<b>Agent cần bạn trả lời:</b> {ui.esc(pending.question)}', 'warn', 'bot'))
    if pending.options:
        cols = st.columns(min(len(pending.options), 4))
        for i, (value, label) in enumerate(pending.options):
            if cols[i % len(cols)].button(label, key=f'tm_clarify_{pending.kind}_{i}'):
                _answer(backend, value)
    else:
        st.caption('Gõ câu trả lời vào ô nhập bên dưới — tin nhắn sẽ tiếp tục đúng yêu cầu đang chờ.')
    if pending.kind != 'DUPLICATE' and st.button('Hủy câu hỏi', key=f'tm_clarify_{pending.kind}_cancel'):
        _answer(backend, 'cancel')
    return pending


def _answer(backend, value: str) -> None:
    try:
        backend.answer_clarification(common.token(), value)
    except BackendError as e:
        common.handle_error(e)
        return
    st.rerun()


def _capability_note() -> None:
    """Thông tin (không phải lựa chọn): người dùng không phải chọn chức năng trước khi gửi."""
    if common.backend_mode() == 'agent':
        ui.html(ui.note('<b>Một ô chat cho mọi yêu cầu.</b> TaskMate AI tự nhận diện: tạo một việc, mục tiêu cần phân '
                        'rã thành công việc, biên bản họp (nhiều đề xuất trong một nhóm) hoặc câu hỏi về dữ liệu dự án. '
                        'Mọi đề xuất đều qua kiểm tra an toàn và cần được phê duyệt trước khi ghi lên Plane.',
                        'info', 'info'))
        return
    ui.html(ui.note('<b>Bản demo (Agent mock theo luật).</b> Chỉ xử lý tạo một việc và câu hỏi chỉ đọc; Goal-to-Work '
                    'và biên bản họp mới cần Agent thật (LangGraph). Sandbox có sẵn một lô F02 mẫu ở trang Phê duyệt.',
                    'info', 'info'))

def _format_chat_markdown(content: str) -> str:
    text = str(content or '')
    text = text.replace('\r\n', '\n').replace('\r', '\n')

    # Tách các nhóm kết quả đối chiếu mục tiêu.
    text = re.sub(
        r'[ \t]+(?=- (?:Đã có|Có một phần|Chưa có|Chưa xác minh)\b)',
        '\n\n',
        text,
    )

    lines = []
    source_lines = text.split('\n')
    for index, line in enumerate(source_lines):
        match = re.match(r'^(\s*)([-*]|\d+\.)\s+(.+)$', line)
        if match:
            indent, marker, body = match.groups()
            prefix = f'{indent}{marker} '
        else:
            prefix = line[:len(line) - len(line.lstrip())]
            body = line[len(prefix):]

        # Only the renderer supplies emphasis. Escape the heading and its value just like ordinary text.
        label = re.match(r'(?:\*\*.+?(?::\*\*|\*\*(?::|$))|#{1,6}[ \t]+\S.*|[^\W\d_][\w /()–-]*?:(?=\s|$))',
                         body.rstrip())
        following = source_lines[index + 1] if index + 1 < len(source_lines) else ''
        starts_section = not match and (index == 0 or not source_lines[index - 1].strip())
        has_body = following.strip() or (index + 2 < len(source_lines) and source_lines[index + 2].strip())
        has_subitems = bool(re.match(r'^\s*([-*]|\d+\.)\s', following)) and (
            not match or len(following) - len(following.lstrip()) > len(indent))
        if label:
            end = label.end()
        elif (((starts_section and has_body) or has_subitems)
              and re.fullmatch(r'[\w][\w ()/–-]*', body.rstrip())):
            end = len(body.rstrip())
        else:
            end = 0
        lines.append(prefix + (f'**{common.md(body[:end])}**' if end else '') + common.md(body[end:]))

    return '\n'.join(lines)
def _render_message(m: dict) -> None:
    """Hiển thị hội thoại; không cắt phản hồi nghiệp vụ theo giới hạn ký tự tùy ý.

    Tin nhắn của trợ lý: chỉ diễn đạt lại các câu TRẠNG THÁI do hệ thống dựng (tiền tố, mã dừng) bằng ngôn ngữ nghiệp
    vụ; câu trả lời của Agent giữ nguyên văn. Nguyên văn kỹ thuật vẫn xem được trong mục chẩn đoán (không bị che)."""
    content = m['content']
    if m['role'] == 'ASSISTANT':
        content, _ = common.agent_message(content)
    with st.chat_message(_ROLE.get(m['role'], 'assistant')):
        if m['role'] == 'ASSISTANT':
           st.markdown(_format_chat_markdown(content))
        else:
           st.markdown(common.md(content))
        if m.get('recommendation'):
            _render_read_only_recommendation(m['recommendation'])


def _render_read_only_recommendation(view: dict) -> None:
    """Chi trinh bay du lieu F03 da validate; khong suy dien/rank lai va khong hien UUID noi bo."""
    rec = view.get('recommendation') or {}
    st.html('<style>.st-key-tm_ws_transcript [data-testid="stChatMessage"] .tm-cand__sec-title,'
            '.st-key-tm_ws_transcript [data-testid="stChatMessage"] [data-testid="stExpander"] summary p'
            '{font-weight:700}</style>')
    st.markdown('#### **Gợi ý người thực hiện**')
    for candidate in rec.get('candidates') or []:
        rank = candidate.get('rank')
        name = candidate.get('display_name') or 'Thành viên'
        fit = common.f03_fit_label(candidate.get('fit_level'))
        with st.expander(f'#{rank} · {name} — {fit}', expanded=rank == 1):
            # Cùng một hàm dựng nội dung với Phê duyệt / Chi tiết đề xuất; Chat không hiện ID nội bộ.
            ui.html(common.f03_candidate_body_html(candidate, show_ids=False))
    if rec.get('data_complete') is False:
        st.warning('Dữ liệu gợi ý chưa đầy đủ. Hãy xác minh trước khi giao việc.')


_SUMMARY_DESC_MAX = 320
_UUID = re.compile(r'\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b', re.I)


def _clip(text: str, limit: int) -> str:
    text = ' '.join(text.split())
    return text if len(text) <= limit else text[:limit].rstrip() + '…'


def _business_lines(av: ActionView) -> str:
    """Nội dung nghiệp vụ THẬT của đề xuất (mô tả, căn cứ, người phụ trách / gợi ý) — HTML đã escape.

    Chỉ dùng dữ liệu Agent đã tạo và đã qua kiểm tra (payload, evidence excerpt, Recommendation đã xác minh). Không suy
    diễn thêm, không dùng ghi chú nội bộ của Agent."""
    a, p = av.action, av.action.payload
    rows = []
    desc = getattr(p, 'description', None)
    if desc:
        rows.append(f'<div class="tm-cell-muted">{ui.esc(_clip(desc, _SUMMARY_DESC_MAX))}</div>')
    basis = [ev.excerpt for ev in a.evidence_refs if ev.excerpt]
    if basis:
        rows.append(f'<div class="tm-cell-muted"><b>Căn cứ:</b> {ui.esc(_clip(basis[0], 200))}</div>')
    if av.assignee_names:
        rows.append(f'<div class="tm-cell-muted"><b>Người phụ trách:</b> {ui.esc(", ".join(av.assignee_names))}</div>')
    elif av.recommendation is not None and av.recommendation.verified and av.recommendation.recommendation.candidates:
        top = min(av.recommendation.recommendation.candidates, key=lambda c: c.rank)
        fit = common.FIT_LABEL.get(top.fit_level.value, '')
        why = f' — {_clip(_UUID.sub("thành viên", top.rationale), 180)}' if top.rationale else ''
        rows.append(f'<div class="tm-cell-muted"><b>Gợi ý người phụ trách:</b> {ui.esc(top.display_name)} '
                    f'({ui.esc(fit)}){ui.esc(why)}. Bạn chọn người khi phê duyệt.</div>')
    else:
        rows.append('<div class="tm-cell-muted"><b>Người phụ trách:</b> chưa phân công — chọn khi phê duyệt.</div>')
    return ''.join(rows)


def _summary_card(av: ActionView) -> None:
    """Proposal Summary Card: tên công việc, loại thao tác, trạng thái dễ hiểu, nội dung nghiệp vụ, nút “Xem đề xuất”."""
    a = av.action
    op = a.operation.value
    with ui.card(f'ws_sum_{a.action_id}'):
        text, btn = st.columns([4, 1.25], vertical_alignment='center')
        with text:
            ui.html(f'<div class="tm-sum"><span class="tm-sum__icon">{ui.icon("sparkles", size=18)}</span>'
                    f'<div class="tm-sum__body"><div class="tm-sum__title">{ui.esc(common.action_title(av))}</div>'
                    f'<div class="tm-proposal__meta">{ui.badge(common.OP_LABEL.get(op, op), "blue", title=op)}'
                    f'{common.status_label_badge(a.status)}</div>{_business_lines(av)}</div></div>')
        with btn:
            if st.button(VIEW_LABEL, key=f'tm_ws_view_{a.action_id}', type='primary', width='stretch',
                         icon=':material/arrow_forward:', icon_position='right'):
                common.open_proposal(a.action_id)


def _chat_proposals(backend, actor) -> None:
    """Đề xuất do hội thoại của actor tạo ra — chỉ hiện Summary Card trong khu vực chat."""
    try:
        # Agent runtime thật: thẻ tóm tắt lấy từ draft_actions của các thread của PHIÊN (mới nhất trước), không đọc
        # Plane (thẻ chỉ cần tiêu đề/thao tác/trạng thái). Chế độ demo: lọc trace của result view như trước.
        session_views = getattr(backend, 'session_proposal_views', None)
        if callable(session_views):
            found = session_views(common.token())
            total = len(found)
        else:
            res = backend.get_result_view(common.token())
            session_ids = getattr(backend, 'session_proposal_ids', None)
            ids = session_ids(common.token()) if callable(session_ids) else chat_proposal_ids(res, actor)
            found = [av for av in (res.find(aid) for aid in ids[:CHAT_PROPOSALS_SHOWN]) if av is not None]
            total = len(ids)
    except BackendError as e:
        common.handle_error(e)
        return
    if not total:
        return
    ui.html(f'<div class="tm-section-label">Các công việc đề xuất ({total})</div>')
    for av in found[:CHAT_PROPOSALS_SHOWN]:
        _summary_card(av)
    if total > CHAT_PROPOSALS_SHOWN:
        st.caption(f'Hiển thị {CHAT_PROPOSALS_SHOWN}/{total} đề xuất mới nhất — xem tất cả ở trang Phê duyệt.')
    waiting = sum(1 for av in found if av.action.status == ActionStatus.PENDING_REVIEW)
    if waiting:   # Bước tiếp theo — tách khỏi nội dung nghiệp vụ, dựng từ trạng thái thật
        ui.html(ui.note(f'<b>Bước tiếp theo:</b> {waiting} đề xuất đang chờ bạn xem xét ở trang Phê duyệt. '
                        'Chưa có thay đổi nào trên Plane.', 'info', 'info'))


CONTEXT_COMMANDS = [
    'Tóm tắt các Work Item còn lại trong dự án',
    'Cho tôi xem các task sắp đến hạn',
    'Ai đang có nhiều việc nhất trong dự án?',
]


def _fill_prompt(text: str) -> None:
    """Đưa câu lệnh vào ô nhập (người dùng vẫn tự bấm gửi) — không tự gửi thay người dùng."""
    st.session_state['tm_ws_chat_input'] = text


def _chips() -> None:
    with st.container(key='tm_chips'):
        cols = st.columns(len(CONTEXT_COMMANDS), gap='small')
        for i, (col, text) in enumerate(zip(cols, CONTEXT_COMMANDS)):
            col.button(text, key=f'tm_chip_{i}', width='stretch', on_click=_fill_prompt, args=(text,))


def _context_panel(backend) -> None:
    """Cột ngữ cảnh (bố cục redesign) — CHỈ ĐỌC dữ liệu đã có (thẻ đề xuất của hội thoại, không đọc Plane thêm).
    Không có nút Duyệt / Từ chối / Sửa: quyết định chỉ thực hiện ở Phê duyệt / Chi tiết đề xuất."""
    session_views = getattr(backend, 'session_proposal_views', None)
    proposals = []
    if callable(session_views):
        try:
            proposals = session_views(common.token())
        except BackendError as e:
            common.handle_error(e)
    chosen = next((av for av in proposals if av.action.status == ActionStatus.PENDING_REVIEW),
                  proposals[0] if proposals else None)
    from ui.components import ui_kit as kit
    with kit.section_card('Đề xuất đang xem', key='ws_proposal_context'):
        if chosen is None:
            st.caption('Chưa có đề xuất nào trong cuộc trò chuyện này.')
        else:
            text, tone = common.action_state_text(chosen)
            ui.html(f'<div class="tm-attn__name">{ui.esc(common.action_title(chosen))}</div>'
                    f'<div class="tm-proposal__meta">{common.status_label_badge(chosen.action.status)}'
                    f'{ui.badge("Cần vai trò " + chosen.required_role.value, "violet")}</div>'
                    f'<div class="tm-cell-muted">{ui.esc(text)}</div>')
            left, right = st.columns(2, gap='small')
            if 'proposal' in common.pages() and left.button('Xem chi tiết', key='tm_ws_ctx_detail', width='stretch'):
                common.open_proposal(chosen.action.action_id)
            if 'review' in common.pages() and right.button('Đi tới Phê duyệt', key='tm_ws_ctx_review',
                                                            type='primary', width='stretch'):
                common.go('review')
    with kit.section_card('Cycle', key='ws_sprint_context'):
        cycle_id = getattr(chosen.action.payload, 'cycle_id', None) if chosen is not None else None
        if cycle_id:
            st.markdown(f'**{common.md_inline(chosen.cycle_name or "Chưa rõ tên Sprint")}**')
        else:
            st.markdown('Chưa chọn Cycle')
    with kit.section_card('Lệnh gợi ý', key='ws_suggested_commands'):
        for i, text in enumerate(CONTEXT_COMMANDS):
            st.button(text, key=f'tm_ws_context_suggest_{i}', width='stretch', on_click=_fill_prompt, args=(text,))


def _chat_panel(backend, actor) -> None:
    try:
        messages = backend.get_chat(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    with ui.card('ws_chat'):
        ui.html(ui.card_head('Trò chuyện với Agent', 'bot', sub='Đề xuất cần được phê duyệt trước khi ghi lên Plane.'))
        with st.container(height=560, border=False, key='tm_ws_transcript'):
            if not messages:
                ui.html(ui.empty('Hôm nay bạn muốn làm gì?', ''))
                cols = st.columns(3, gap='small')
                for i, suggestion in enumerate(EMPTY_SUGGESTIONS):
                    cols[i].button(suggestion, key=f'tm_ws_suggestion_{i}', width='stretch',
                                   on_click=lambda value=suggestion: st.session_state.update(
                                       tm_ws_chat_input=value))
            for m in messages:
                _render_message(m)
            _chat_proposals(backend, actor)
        pending = _render_clarification(backend)
        if pending is None and messages:
            _chips()
        # MỘT ô nhập duy nhất; không có mode/tab quyết định nghiệp vụ — Agent tự nhận diện. Mọi tin nhắn đi qua
        # backend.send_chat (đang có câu hỏi chờ → tiếp tục đúng thread đó; không → yêu cầu mới, thread mới).
        prompt = st.chat_input(PROMPT_REPLY if pending is not None else PROMPT_NEW, key='tm_ws_chat_input')
    if prompt:
        # The transcript was read at the start of this Streamlit run. Show the
        # accepted prompt before the synchronous Agent/LLM call; the following
        # rerun replaces it with the persisted transcript rather than duplicating it.
        _render_message({'role': 'USER', 'content': prompt})
        try:
            with st.spinner('Agent đang xử lý…'):
                backend.send_chat(common.token(), prompt)
        except BackendError as e:
            common.handle_error(e)
            return
        st.rerun()


NEW_CONVERSATION_LABEL = 'Cuộc trò chuyện mới'


def _new_conversation() -> None:
    try:
        common.get_backend().create_conversation(common.token())
    except BackendError as e:
        common.handle_error(e)


def _conversation_subtitle(backend) -> str | None:
    title_of = getattr(backend, 'current_conversation_title', None)
    if not callable(title_of):
        return None
    try:
        title = title_of(common.token())
    except BackendError:
        return None
    return title or None


def _conversation_switcher(backend) -> None:
    """Danh sách hội thoại của bạn trong dự án này (redesign: quản lý phiên). Mở lại chỉ đọc lại transcript đã lưu."""
    list_conversations = getattr(backend, 'list_conversations', None)
    if not callable(list_conversations):
        return
    try:
        items = list_conversations(common.token())
    except BackendError as e:
        common.handle_error(e)
        return
    if not items:
        return
    with st.expander(f'Các cuộc trò chuyện ({len(items)})', icon=':material/forum:'):
        for c in items[:20]:
            name, btn = st.columns([4, 1.3], vertical_alignment='center')
            with name:
                badge = ui.badge('Đang mở', 'green', dot=True) if c.is_active else ''
                ui.html(f'<div class="tm-attn__name" title="{ui.esc(c.title)}">{ui.esc(c.title)}</div>'
                        f'<div class="tm-attn__sub">{c.message_count} tin nhắn · '
                        f'{ui.esc(ui.rel_time(c.updated_at))} {badge}</div>')
            with btn:
                if not c.is_active and st.button('Mở lại', key=f'tm_conv_open_{c.conversation_id}', type='tertiary'):
                    common.open_conversation(c.conversation_id)


def render() -> None:
    actor = common.require_project()
    backend = common.get_backend()
    actions = []
    if callable(getattr(backend, 'create_conversation', None)):
        actions.append({'label': NEW_CONVERSATION_LABEL, 'key': 'tm_ws_new', 'type': 'primary', 'icon': 'add',
                        'on_click': _new_conversation})
    if 'history' in common.pages():
        actions.append({'label': 'Lịch sử', 'key': 'tm_ws_history', 'page': 'history', 'icon': 'history'})
    layout.page_header(actor, 'AI Workspace', _conversation_subtitle(backend), icon_name='bot', actions=actions)
    _conversation_switcher(backend)
    with st.container(key='tm_ws_main'):
        chat_col, context_col = st.columns([2, 1], gap='large')
        with chat_col:
            _chat_panel(backend, actor)
        with context_col:
            _context_panel(backend)
