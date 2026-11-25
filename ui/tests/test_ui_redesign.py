"""Test cho giao diện redesign (design system dùng chung): mọi trang render, Dashboard tính số liệu từ mock,
component HTML escape dữ liệu không tin cậy, form Work Items không ghi Plane trực tiếp, tiến trình pipeline.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

pytest.importorskip('streamlit', reason='Cần streamlit (pip install -r ui/requirements.txt) để test UI')

from streamlit.testing.v1 import AppTest  # noqa: E402

from shared.models import ActionStatus, is_due_date_in_past  # noqa: E402
from ui.views import common, layout  # noqa: E402
from ui.views import ui_kit as ui  # noqa: E402

APP = str(Path(__file__).resolve().parents[1] / 'app.py')
TIMEOUT = 30
P, MS = 'proj-taskmate-demo', 'proj-minishop'
OWNER, MEMBER = 'demo-user-an', 'demo-user-binh'
MS_OWNER, MS_MEMBER = 'ms-user-hung', 'ms-user-ha'
PAGES = ['dashboard', 'chat', 'review', 'work_items', 'trace', 'settings', 'result', 'proposal', 'project', 'history']
EVIL = '<img src=x onerror=alert(1)> ![p](http://attacker.example/x.png) [link](http://attacker.example)'
# Thẻ/ảnh/link CHƯA escape (md() escape bằng `\`, ui.esc() bằng entity → cả hai đều không khớp).
_UNESCAPED = re.compile(r'(?<!\\)!\[|(?<!\\)\]\(|(?<!\\)<img|(?<!\\)<script')


@pytest.fixture
def backend():
    common.get_backend.clear()
    b = common.get_backend()
    yield b
    common.get_backend.clear()


def _render_view(name: str) -> None:
    import importlib
    importlib.import_module(f'ui.views.{name}').render()


def _view(name: str, token: str) -> AppTest:
    at = AppTest.from_function(_render_view, args=(name,), default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    return at.run()


def _texts(elements) -> list[str]:
    return [str(e.value) for e in elements]


def _html_sources(at: AppTest) -> list[str]:
    return [*_texts(at.markdown), *_texts(at.caption), *_texts(at.sidebar.markdown)]


# ------------------------------------------------------------------ mọi trang

@pytest.mark.parametrize('actor,project', [(OWNER, P), (MEMBER, P), (MS_OWNER, MS), (MS_MEMBER, MS)])
@pytest.mark.parametrize('page', PAGES)
def test_every_page_renders_without_exception(backend, page, actor, project):
    at = _view(page, backend.login_sandbox(actor, project))
    assert not at.exception, at.exception
    assert len(at.title) == 1                       # header chung: đúng một tiêu đề trang


def test_app_sidebar_has_shared_navigation(backend):
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    next(s for s in at.selectbox if s.label == 'Đăng nhập với vai trò').set_value(OWNER)
    next(b for b in at.button if b.label == 'Vào sandbox').click()
    at.run()
    assert not at.exception
    side = ' '.join(_texts(at.sidebar.markdown))
    assert 'TaskMate AI' in side
    assert 'aria-current="page"' in side and 'Tổng quan' in side          # mục đang chọn
    assert 'tm-sb-user' in side                                          # thẻ người dùng ở đáy sidebar
    assert any(b.label == layout.LOGOUT_LABEL for b in at.sidebar.button)


# ------------------------------------------------------------------ Dashboard: số liệu từ mock, không hardcode

def test_dashboard_kpis_are_computed_from_mock(backend):
    from ui.project_overview import build_overview, portfolio_counts
    token = backend.login_sandbox(MS_OWNER, MS)
    views = backend.project_overview_views(token)
    overviews = [build_overview(v) for v in views]
    counts = portfolio_counts(overviews)

    at = _view('dashboard', token)
    assert not at.exception
    kpis = [m for m in _texts(at.markdown) if 'tm-stat__value' in m]
    values = [re.search(r'tm-stat__value">([^<]*)<', k).group(1) for k in kpis]
    assert values[:4] == [str(len(overviews)), str(counts['in_progress']), str(counts['done']), str(counts['paused'])]
    joined = ' '.join(_texts(at.markdown))
    for o in overviews:                                                  # mỗi project một dòng trong bảng
        assert ui.esc(o.name) in joined
    assert 'tm-donut' in joined and 'Đề xuất chờ phê duyệt' in joined and 'Dự án sắp tới cần chú ý' in joined
    assert 'Đang thu thập dữ liệu' in joined                              # chưa có lịch sử → không vẽ đường giả
    assert any(b.label == 'Xem chi tiết' for b in at.button)


def test_dashboard_pending_count_follows_backend_state(backend):
    token = backend.login_sandbox(MEMBER, P)
    before = _view('dashboard', token)
    backend.send_chat(token, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    after = _view('dashboard', token)
    # Tiêu đề card đi qua ui.esc(): "(" / ")" thành entity.
    count = lambda at: re.search(r'Đề xuất chờ phê duyệt &#40;(\d+)&#41;', ' '.join(_texts(at.markdown))).group(1)  # noqa: E731
    assert int(count(after)) == int(count(before)) + 1


def test_dashboard_escapes_untrusted_titles(backend):
    token = backend.login_sandbox(OWNER, P)
    st_ = backend._state[P]
    a = st_.actions['act-demo-0001']
    st_.actions[a.action_id] = a.model_copy(update={'payload': a.payload.model_copy(update={'title': EVIL})})
    backend.send_chat(token, f'Tạo task {EVIL}')        # tiêu đề độc hại cũng đi vào trace (timeline)
    for page in ('dashboard', 'chat', 'review', 'trace', 'work_items'):
        at = _view(page, token)
        assert not at.exception
        sources = _html_sources(at)
        if page in ('dashboard', 'review'):
            assert any('attacker' in s for s in sources)             # vẫn hiển thị (dạng chữ)
        bad = [s for s in sources if _UNESCAPED.search(s)]
        assert bad == [], (page, bad[:1])


def test_esc_neutralises_html_and_markdown():
    out = ui.esc('<b>x</b> ![a](http://e) :red[y] $z$ `c`\n\n# h')
    assert '<' not in out and '>' not in out and '![' not in out and '](' not in out
    assert ':red[' not in out and '$' not in out and '`' not in out and '\n' not in out
    assert ui.esc(None) == ''


# ------------------------------------------------------------------ Work Items: không ghi trực tiếp

def test_work_items_list_reads_plane_mock(backend):
    token = backend.login_sandbox(MS_MEMBER, MS)
    at = _view('work_items', token)
    assert not at.exception
    table = next(m for m in _texts(at.markdown) if 'tm-table' in m and 'MS-1<' in m)
    assert table.count('<tr>') == 41                     # header + 40 Work Item
    at.text_input(key='tm_wi_q').set_value('MS-22').run()
    table = next(m for m in _texts(at.markdown) if 'tm-table' in m)
    assert 'MS-22' in table and 'MS-21<' not in table


DESC = 'Mô tả chi tiết: hướng dẫn từng bước cho khách demo.'
AC = ['Có ảnh chụp từng bước', 'Có mục xử lý lỗi thường gặp']


def _open_work_item_forms(at: AppTest) -> AppTest:
    return next(b for b in at.button if b.label == 'Đề xuất thay đổi').click().run()


def test_build_create_payload_keeps_description_and_acceptance_criteria():
    from ui.views.work_items import NONE, build_create_payload
    p = build_create_payload(title=' Viết tài liệu demo ', desc=f'  {DESC} ', ac=f'{AC[0]}\n\n  {AC[1]} \n',
                             prio='low', due=None, assignee=NONE, cycle=NONE)
    assert p.title == 'Viết tài liệu demo' and p.description == DESC and p.acceptance_criteria == AC


def test_create_form_previews_full_payload_and_never_sends(backend):
    """Regression (Codex Finding 1): CREATE từng đổi payload thành câu chat cho Agent parse lại → mất description /
    acceptance_criteria. Nay form chỉ kiểm tra + xem trước ĐỦ payload; nút gửi khóa; không tạo đề xuất/chat nào."""
    from ui.views.work_items import SUBMIT_LABEL
    token = backend.login_sandbox(MEMBER, P)
    actions_before = dict(backend._state[P].actions)
    chat_before = backend.get_chat(token)
    at = _open_work_item_forms(_view('work_items', token))
    at.text_input(key='tm_wi_c_title').set_value('Viết tài liệu hướng dẫn demo UI')
    at.text_area(key='tm_wi_c_desc').set_value(DESC)
    at.text_area(key='tm_wi_c_ac').set_value('\n'.join(AC))
    at.selectbox(key='tm_wi_c_prio').set_value('low')
    assert next(b for b in at.button if b.label == SUBMIT_LABEL['CREATE']).disabled
    next(b for b in at.button if b.label == 'Kiểm tra payload').click().run()
    assert not at.exception
    import json
    preview = json.loads(at.json[0].value)
    assert preview['description'] == DESC and preview['acceptance_criteria'] == AC   # không mất dữ liệu
    assert backend._state[P].actions == actions_before                       # không tạo ProposedAction
    assert backend.get_chat(token) == chat_before                            # không gửi câu chat ngầm
    assert backend._state[P].svc.store.write_calls == []
    assert any('chỉ kiểm tra và xem trước' in m for m in _texts(at.markdown))


def test_work_items_view_never_converts_payload_to_chat():
    """Chốt chặn tĩnh: trang Work Items không được gọi send_chat / answer_clarification (đường văn bản, mất dữ liệu)."""
    import inspect
    from ui.views import work_items
    src = inspect.getsource(work_items)
    assert '.send_chat(' not in src and '.answer_clarification(' not in src


def test_structured_edit_path_preserves_description_and_criteria_to_readback(backend):
    """Đường có cấu trúc hiện có (EDIT → edited_payload) giữ nguyên description / acceptance_criteria tới tận
    read-back sau khi duyệt và Executor MOCK ghi."""
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    next(b for b in at.button if b.key == 'tm_edit_toggle_act-demo-0001_1').click().run()
    k = 'tm_review_edit_act-demo-0001_1'
    at.text_area(key=f'{k}_description').set_value(DESC)
    at.text_area(key=f'{k}_criteria').set_value('\n'.join(AC))
    next(b for b in at.button if b.label == 'Lưu & kiểm tra lại').click().run()
    assert not at.exception
    a = backend.get_review_view(token).find('act-demo-0001').action
    assert a.revision == 2 and a.payload.description == DESC and a.payload.acceptance_criteria == AC
    at = _view('review', token)
    next(b for b in at.button if b.key == 'tm_approve_act-demo-0001_2').click().run()
    av = backend.get_result_view(token).find('act-demo-0001')
    assert av.action.status == ActionStatus.SUCCESS and av.execution.readback.confirmed is True
    store = backend._state[P].svc.store
    wid = av.execution.plane_work_item_id
    assert store.work_items[wid].description == DESC and store.acceptance_criteria[wid] == AC


def test_update_assign_cycle_forms_follow_schema_and_cannot_submit(backend):
    from ui.views.work_items import SUBMIT_LABEL
    token = backend.login_sandbox(OWNER, P)
    actions_before = dict(backend._state[P].actions)
    at = _open_work_item_forms(_view('work_items', token))
    at.button_group(key='tm_wi_op').set_value('UPDATE').run()
    assert not at.exception
    update_widgets = [w for w in [*at.text_input, *at.text_area, *at.selectbox, *at.multiselect, *at.checkbox,
                                  *at.date_input] if (w.key or '').startswith('tm_wi_u_')]
    labels = ' '.join(w.label for w in update_widgets)
    assert 'Tiêu đề mới' in labels and 'Mức ưu tiên mới' in labels and 'Nhãn' in labels
    assert 'Người được giao' not in labels and 'Cycle' not in labels       # D28: UPDATE không có assignee/cycle
    assert next(b for b in at.button if b.label == SUBMIT_LABEL['UPDATE']).disabled
    at.checkbox(key='tm_wi_u_use_prio').check()
    at.selectbox(key='tm_wi_u_prio').set_value('high')
    next(b for b in at.button if b.label == 'Kiểm tra payload').click().run()
    assert not at.exception
    payload = at.json[0].value
    assert '"priority": "high"' in payload.replace("'", '"') or 'high' in payload
    assert 'assignee_ids' not in payload and 'cycle_id' not in payload and 'title' not in payload

    for op in ('ASSIGN', 'ATTACH_CYCLE'):
        at.button_group(key='tm_wi_op').set_value(op).run()
        assert not at.exception
        assert next(b for b in at.button if b.label == SUBMIT_LABEL[op]).disabled
        assert any('chỉ kiểm tra và xem trước' in m for m in _texts(at.markdown))
        next(b for b in at.button if b.label == 'Kiểm tra payload').click().run()
        assert not at.exception and at.json                                   # xem trước được, không gửi
    assert backend._state[P].actions == actions_before
    assert backend._state[P].svc.store.write_calls == []


# ------------------------------------------------------------------ pipeline + cài đặt

def test_pipeline_steps_reflect_real_state(backend):
    token = backend.login_sandbox(OWNER, P)
    av = backend.get_review_view(token).find('act-demo-0001')
    steps = dict(common.pipeline_steps(av))
    assert steps['F06 phê duyệt'] == 'wait' and steps['F08 Executor'] == 'todo' and steps['Read-back'] == 'todo'
    at = _view('review', token)
    next(b for b in at.button if b.key == 'tm_approve_act-demo-0001_1').click().run()
    av = backend.get_result_view(token).find('act-demo-0001')
    steps = dict(common.pipeline_steps(av))
    assert av.action.status == ActionStatus.SUCCESS
    assert steps['F06 phê duyệt'] == steps['F07 revalidate'] == steps['F08 Executor'] == steps['Read-back'] == 'done'


def test_reject_shows_no_execution(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('review', token)
    next(b for b in at.button if b.key == 'tm_reject_submit_act-demo-0001_1').click().run()
    av = backend.get_result_view(token).find('act-demo-0001')
    assert av.action.status == ActionStatus.REJECTED and av.execution is None
    steps = dict(common.pipeline_steps(av))
    assert steps['F06 phê duyệt'] == 'fail' and steps['F08 Executor'] == 'skip'
    assert backend._state[P].svc.store.write_calls == []


def test_settings_shows_mock_schema_and_pending_gates(backend):
    at = _view('settings', backend.login_sandbox(OWNER, P))
    assert not at.exception
    joined = ' '.join(_texts(at.markdown))
    assert 'MOCK' in joined and '1.2.0' in joined
    from ui.views.settings import GATES
    assert joined.count('Chờ xác minh') == len(GATES)                    # mọi Gate đều chờ bằng chứng thật
    assert '</span>PASS</span>' not in joined                            # không tự đánh dấu Gate PASS
    assert any(b.label == 'Reset dữ liệu demo' for b in at.button)       # reset chỉ ở Cài đặt demo


def test_member_cannot_reset_in_settings(backend):
    at = _view('settings', backend.login_sandbox(MEMBER, P))
    assert not at.exception
    assert not any(b.label == 'Reset dữ liệu demo' for b in at.button)




# ------------------------------------------------------------------ AI Workspace → trang chi tiết đề xuất

from streamlit.navigation.page import calc_hash  # noqa: E402

from ui.views import proposal as proposal_view  # noqa: E402
from ui.views.chat import APPROVE_LABEL, LONG_REPLY, VIEW_LABEL  # noqa: E402

UNASSIGNED_REQ = 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp'


def _summary_titles(at: AppTest) -> list[str]:
    return [m for m in _texts(at.markdown) if 'tm-sum__title' in m]


def _app_logged_in(actor: str, project: str = P) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=TIMEOUT).run()
    next(s for s in at.selectbox if s.label == 'Đăng nhập với vai trò').set_value(actor)
    next(b for b in at.button if b.label == 'Vào sandbox').click()
    at.run()
    if common.get_backend().whoami(at.session_state[common.TOKEN_KEY]).project_id != project:
        next(s for s in at.selectbox if s.key == common.PROJECT_SELECTOR_KEY).set_value(project).run()
    return at


def _goto(at: AppTest, url_path: str) -> AppTest:
    """Mở trang theo url_path (AppTest.switch_page chỉ hỗ trợ trang dạng file)."""
    at._page_hash = calc_hash(url_path)
    return at.run()


def test_summary_card_is_built_from_structured_data_not_agent_text(backend):
    """Proposal card lấy từ ActionView, không đọc nội dung trả lời của Agent để tạo trường."""
    token = backend.login_sandbox(MEMBER, P)
    backend.send_chat(token, 'Tạo task kiểm thử màn hình Result, giao cho tôi, ưu tiên thấp')
    av = max(backend.get_result_view(token).actions, key=lambda v: v.action.created_at)
    for m in backend._sessions.get(token).chat:
        m['content'] = 'xyz'
    at = _view('chat', token)
    assert not at.exception
    sources = _html_sources(at)
    joined = ' '.join(sources)
    assert ui.esc(av.action.payload.title) in joined
    assert 'Tạo Work Item' in joined and 'Kiểm tra hợp lệ' in joined
    assert 'tm-proposal-fields' in joined
    assert 'tm-steps' not in joined and 'tm-cand' not in joined
    assert not any(b.label == VIEW_LABEL for b in at.button)
    assert any(b.label == 'Duyệt & tạo' for b in at.button)
    assert 'Người phụ trách' in joined and 'Lệnh gợi ý' in joined
    assert backend.get_result_view(token).find(av.action.action_id).action.status == ActionStatus.PENDING_REVIEW


def test_workspace_approve_shows_verified_mock_creation(backend):
    token = backend.login_sandbox(OWNER, P)
    at = _view('chat', token)
    at.chat_input[0].set_value('Tạo task "Kiểm tra hoàn tất AI Workspace", giao cho tôi, ưu tiên thấp').run()
    assert not at.exception
    [action_id] = backend.session_proposal_ids(token)

    joined = ' '.join(_html_sources(at))
    assert 'Chưa có gì được ghi vào Plane' in joined
    assert any('Đã thực hiện 4 bước kiểm tra' in item.label for item in at.expander)
    assert any(button.label == 'Duyệt & tạo' for button in at.button)
    next(button for button in at.button if button.label == 'Duyệt & tạo').click().run()
    assert not at.exception

    action = backend.get_result_view(token).find(action_id)
    assert action.action.status == ActionStatus.SUCCESS
    assert action.execution is not None and action.execution.readback.confirmed is True
    joined = ' '.join([*_html_sources(at), *_texts(at.success)])
    assert 'Đã tạo ·' in joined and 'Đã đọc lại xác nhận' in joined


def test_workspace_non_owner_cannot_approve_owner_only_proposal(backend):
    token = backend.login_sandbox(MEMBER, P)
    backend.send_chat(token, 'Tạo task chuẩn bị slide demo, giao cho Chi, ưu tiên cao, hạn 28/11')
    at = _view('chat', token)
    assert not at.exception
    joined = ' '.join(_html_sources(at))
    assert 'Đã gửi đi duyệt' in joined
    assert not any(button.label == 'Duyệt & tạo' for button in at.button)


def test_summary_cards_are_scoped_to_actor_and_not_fabricated(backend):
    token = backend.login_sandbox(MEMBER, P)
    other = backend.login_sandbox(OWNER, P)
    backend.send_chat(other, 'Tạo task chuẩn bị slide demo, ưu tiên thấp')           # đề xuất của người khác
    backend.send_chat(token, 'Tình hình?')                                             # chỉ đọc → không đề xuất
    assert _summary_titles(_view('chat', token)) == []
    ms = backend.login_sandbox(MS_MEMBER, MS)
    backend.send_chat(ms, 'Giao cho Lan kiểm tra nội dung trang khuyến mãi')            # F07 chặn → không có action
    assert _summary_titles(_view('chat', ms)) == []


def test_long_agent_reply_is_summarized_without_internal_status_codes(backend):
    token = backend.login_sandbox(MEMBER, P)
    reply = backend.send_chat(token, UNASSIGNED_REQ)
    assert len(reply) > LONG_REPLY
    at = _view('chat', token)
    joined = ' '.join(_texts(at.markdown))
    assert 'Có đề xuất đang chờ duyệt' in joined
    assert 'Tạo Work Item' in joined
    assert 'PENDING_REVIEW' not in joined and '[Agent mock]' not in joined


def test_view_proposal_detail_remains_accessible(backend):
    """Chi tiết đề xuất vẫn mở được theo action query param và điều hướng sang Phê duyệt."""
    at = _app_logged_in(MEMBER)
    token = at.session_state[common.TOKEN_KEY]
    backend.send_chat(token, UNASSIGNED_REQ)
    aid = max(backend.get_result_view(token).actions, key=lambda v: v.action.created_at).action.action_id
    _goto(at, 'chat')
    assert [t.value for t in at.title] == ['AI Workspace']
    assert not any(b.label == VIEW_LABEL for b in at.button)
    detail = _proposal_view(token, aid)
    assert not detail.exception and [t.value for t in detail.title] == ['Chi tiết đề xuất']
    assert detail.query_params[common.PROPOSAL_PARAM] in (aid, [aid])
    assert detail.session_state[common.TOKEN_KEY] == token and backend.whoami(token).actor_id == MEMBER
    joined = ' '.join(_texts(detail.markdown))
    assert ui.esc(backend.get_result_view(token).find(aid).action.payload.title) in joined
    assert any(b.label == proposal_view.REVIEW_LABEL for b in detail.button)

    av = backend.get_result_view(token).find(aid)
    assert av.action.status == ActionStatus.PENDING_REVIEW and av.approvals == [] and av.execution is None
    assert backend._state[P].svc.store.write_calls == []


def _proposal_view(token: str, aid: str | None) -> AppTest:
    at = AppTest.from_function(_render_view, args=('proposal',), default_timeout=TIMEOUT)
    at.session_state[common.TOKEN_KEY] = token
    if aid is not None:
        at.query_params[common.PROPOSAL_PARAM] = aid
    return at.run()


def test_proposal_detail_shows_f03_rows_and_hides_technical_info(backend):
    token = backend.login_sandbox(MEMBER, P)
    backend.send_chat(token, UNASSIGNED_REQ)
    av = max(backend.get_result_view(token).actions, key=lambda v: v.action.created_at)
    at = _proposal_view(token, av.action.action_id)
    assert not at.exception
    f03 = [m for m in _texts(at.markdown) if 'tm-cand-list' in m]
    assert len(f03) == 1                                                     # một khối, xếp dọc — không chia cột
    assert 1 <= f03[0].count('tm-cand--row') <= 3
    assert '%' not in f03[0] and 'Bằng chứng Work Item' in f03[0] and 'Khối lượng việc' in f03[0]
    rec = av.recommendation.recommendation
    if not rec.data_complete or rec.limitations:                             # cảnh báo dữ liệu không bị che
        assert any(ui.esc(' '.join(rec.limitations)) in m for m in _texts(at.markdown))
    tech = next(e for e in at.expander if e.label == proposal_view.TECH_LABEL)
    assert any(av.action.payload_hash in m for m in _texts(tech.markdown))  # vẫn còn trong hệ thống
    outside = [m for m in _texts(at.markdown) if av.action.payload_hash in m]
    assert len(outside) == len([m for m in _texts(tech.markdown) if av.action.payload_hash in m])  # chỉ ở mục kỹ thuật
    assert 'tm-steps' not in ' '.join(m for m in _texts(at.markdown) if m not in _texts(tech.markdown))
    assert not any(b.label in ('Gửi quyết định', 'Duyệt') for b in at.button)


def test_proposal_detail_unknown_or_other_project_action_is_not_found(backend):
    token = backend.login_sandbox(MEMBER, P)
    ms_action = 'act-ms-0001'                                                # thuộc project khác
    for aid in (ms_action, 'act-khong-co', '<script>x</script>'):
        at = _proposal_view(token, aid)
        assert not at.exception
        assert any('Không tìm thấy' in e for e in _texts(at.error))
        assert not any('tm-prop-title' in m for m in _texts(at.markdown))
    at = _proposal_view(token, None)
    assert not at.exception and any('Chưa chọn đề xuất' in m for m in _texts(at.markdown))


def test_f03_in_review_is_vertical_not_columns(backend):
    token = backend.login_sandbox(MEMBER, P)
    backend.send_chat(token, UNASSIGNED_REQ)
    at = _view('review', token)
    blocks = [m for m in _texts(at.markdown) if 'tm-cand-list' in m]
    assert blocks and all(b.count('tm-cand--row') <= 3 for b in blocks)


def test_css_prevents_overflow_and_keeps_typography_consistent():
    from ui.views.theme import CSS
    assert '@media (max-width: 1200px)' in CSS and '@media (max-width: 768px)' in CSS
    for rule in ('overflow-wrap: anywhere', 'text-overflow: ellipsis', '.tm-side-user__text { min-width: 0',
                 '.tm-cand-list', "font-family: 'Material Symbols Rounded' !important"):
        assert rule in CSS, rule
    # Regression: ép font lên mọi span/div làm icon Material (span ligature) hiện thành chữ.
    assert ':is(div' not in CSS and ', span,' not in CSS
    # Không có chiều rộng cố định lớn cho khối nội dung (chỉ min-width trong vùng cuộn bảng).
    import re as _re
    fixed = [w for w in _re.findall(r'(?<![-\w])width:\s*(\d+)px', CSS) if int(w) > 60]
    assert fixed == []

def test_proposal_detail_shows_approval_status_and_history(backend):
    """Trạng thái phê duyệt lấy từ ActionView (required_role, quyền, approvals); actor_id người duyệt chỉ ở mục kỹ thuật."""
    token = backend.login_sandbox(OWNER, P)
    at = _proposal_view(token, 'act-demo-0001')
    joined = ' '.join(_texts(at.markdown))
    assert 'Trạng thái phê duyệt' in joined and 'Bạn có quyền duyệt' in joined
    assert any('Chưa có quyết định' in c for c in _texts(at.caption))
    rv = _view('review', token)
    next(b for b in rv.button if b.key == 'tm_approve_act-demo-0001_1').click().run()
    at = _proposal_view(token, 'act-demo-0001')
    assert not at.exception
    tech = next(e for e in at.expander if e.label == proposal_view.TECH_LABEL)
    tech_md = _texts(tech.markdown)
    outside = [m for m in _texts(at.markdown) if m not in tech_md]
    joined = ' '.join(outside)
    assert 'Lịch sử quyết định' in joined and '>Đã duyệt<' in joined and 'đã dùng để thực thi' in joined
    assert 'Đã tạo trên Plane' in joined                                     # SUCCESS sau Executor + read-back
    assert OWNER not in joined and any(OWNER in m for m in tech_md)           # actor_id chỉ ở mục kỹ thuật

def test_decided_draft_leaves_workspace_and_is_recorded_in_history(backend):
    token = backend.login_sandbox(OWNER, P)
    backend.send_chat(token, 'Tạo task chuẩn bị slide demo, giao cho Chi, ưu tiên cao, hạn 28/11')
    [aid] = backend.session_proposal_ids(token)
    before = _view('chat', token)
    assert 'Chuẩn bị slide demo' in ' '.join(_texts(before.markdown))
    assert any(b.label == 'Duyệt & tạo' for b in before.button)
    next(b for b in before.button if b.label == 'Duyệt & tạo').click().run()

    after = _view('chat', token)                                   # thẻ hội thoại giữ trạng thái kết quả
    assert not after.exception
    after_text = ' '.join([*_texts(after.markdown), *_html_sources(after), *_texts(after.success)])
    assert 'Đã tạo ·' in after_text and 'Đã đọc lại xác nhận' in after_text
    assert len(after.chat_input) == 1

    hist = _view('history', token)                                 # ...và được ghi vào Lịch sử
    assert not hist.exception
    joined = ' '.join(_texts(hist.markdown))
    assert ui.esc('Chuẩn bị slide demo') in joined and 'quyết định bởi bạn' in joined
    assert any(b.key == f'tm_hist_open_{aid}' for b in hist.button)


def test_sidebar_theo_doi_group_order():
    from ui.components.sidebar import GROUPS
    assert [k for k, *_ in dict(GROUPS)['Theo dõi']] == ['dashboard', 'reports', 'history', 'trace']
