"""Giai đoạn B — quản lý nhiều cuộc trò chuyện (lớp ứng dụng: ui/conversations.py). OFFLINE: Plane MOCK, ScriptedLLM,
F06/F07/F08 thật, AppTest. Không phải bằng chứng Live."""
from __future__ import annotations

from pathlib import Path

import pytest

from shared.models import ActionStatus
from tests.agent_doubles import ScriptedLLM
from tests.test_workspace_multiproject import (DEV, M1, OWNER_M, SBX, TITLE_DEV, TITLE_SBX, Env, _approve,
                                               _propose)
from ui.agent_backend import AgentBackend
from ui.demo_backend import BackendError

st_testing = pytest.importorskip('streamlit.testing.v1')
APP = str(Path(__file__).resolve().parents[1] / 'ui' / 'app.py')


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(SBX), *_propose(DEV), *_propose(SBX)],
                                  [{'title': TITLE_SBX, 'project_text': 'Sandbox'}, {'title': TITLE_DEV},
                                   {'title': TITLE_SBX + ' 2', 'project_text': 'Sandbox'}]))
    yield e
    e.backend.close()


def test_conversations_are_isolated_by_member_and_project(env):
    b = env.backend
    owner = b.login_member(OWNER_M)
    sbx = b.select_project(owner, SBX)
    b.send_chat(sbx, f'Tạo task "{TITLE_SBX}"')
    [conv] = b.list_conversations(sbx)
    assert conv.is_active and conv.message_count == 2 and TITLE_SBX in conv.title
    dev = b.select_project(owner, DEV)
    assert b.list_conversations(dev) == []                                   # cùng member, dự án khác
    m1 = b.select_project(b.login_member(M1), SBX)
    assert b.list_conversations(m1) == []                                    # cùng dự án, member khác
    with pytest.raises(BackendError):
        b.select_conversation(m1, conv.conversation_id)                      # không mở được hội thoại người khác
    with pytest.raises(BackendError):
        b.select_conversation(dev, conv.conversation_id)                     # không mở chéo dự án


def test_new_conversation_keeps_proposals_and_switching_back_restores(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    first = b.list_conversations(tok)[0].conversation_id
    ids = b.session_proposal_ids(tok)
    assert len(ids) == 1
    b.create_conversation(tok)
    assert b.get_chat(tok) == [] and b.session_proposal_ids(tok) == []
    assert len(b.get_review_view(tok).groups) == 1                           # đề xuất vẫn nằm trong F06
    b.select_conversation(tok, first)
    assert [m['role'] for m in b.get_chat(tok)] == ['USER', 'ASSISTANT'] and b.session_proposal_ids(tok) == ids


def test_project_switch_and_back_keeps_current_conversation(env):
    b = env.backend
    m = b.login_member(OWNER_M)
    sbx = b.select_project(m, SBX)
    b.send_chat(sbx, f'Tạo task "{TITLE_SBX}"')
    title = b.current_conversation_title(sbx)
    b.select_project(m, DEV)
    assert b.select_project(m, SBX) == sbx and b.current_conversation_title(sbx) == title


def test_conversation_survives_restart_and_reopen_never_reexecutes(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
    _, action = _approve(b, tok)
    run, close = env.worker()
    try:
        assert [r.status for r in run()] == [ActionStatus.SUCCESS]
    finally:
        close()
    writes = list(env.plane.requests)
    b.close()
    env.backend = env.make_backend()                                         # restart
    nb = env.backend
    tok = nb.select_project(nb.login_member(OWNER_M), SBX)
    assert nb.get_chat(tok) == []                                            # phiên mới: chưa mở hội thoại nào
    [conv] = nb.list_conversations(tok)
    assert conv.message_count == 2
    nb.select_conversation(tok, conv.conversation_id)
    assert [m['role'] for m in nb.get_chat(tok)] == ['USER', 'ASSISTANT']
    assert nb.session_proposal_ids(tok) == [action.action_id]
    assert nb.get_result_view(tok).find(action.action_id).action.status == ActionStatus.SUCCESS
    run, close = env.worker()
    try:
        assert run(max_polls=2) == []                                        # không tái thực thi
    finally:
        close()
    assert env.plane.requests == writes


def test_ui_chat_header_and_history_page(env, monkeypatch):
    from ui.views import common
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: env.backend))
    common.get_backend.clear()
    try:
        b = env.backend
        at = st_testing.AppTest.from_file(APP, default_timeout=30).run()
        next(s for s in at.selectbox if s.label == 'Thành viên').set_value(OWNER_M).run()
        next(x for x in at.button if x.label == 'Đăng nhập').click()
        at.run()
        next(s for s in at.sidebar.selectbox if s.label == 'Dự án').set_value(SBX).run()
        tok = at.session_state[common.TOKEN_KEY]
        b.send_chat(tok, f'Tạo task "{TITLE_SBX}"')
        assert 'history' in at.session_state[common.PAGES_KEY]

        def page(name):
            from ui.views import chat, history
            {'chat': chat.render, 'history': history.render}[name]()
        for name in ('chat', 'history'):
            view = st_testing.AppTest.from_function(page, args=(name,), default_timeout=30)
            view.session_state[common.TOKEN_KEY] = tok
            view.session_state[common.MEMBER_TOKEN_KEY] = at.session_state[common.MEMBER_TOKEN_KEY]
            view.run()
            assert not view.exception, (name, view.exception)
            if name == 'chat':
                assert any(x.label == 'Cuộc trò chuyện mới' for x in view.button)
                assert not {x.label for x in view.button} & {'Duyệt', 'Phê duyệt', 'Từ chối', 'Duyệt & tạo'}
            else:
                assert any(TITLE_SBX in (m.value or '') for m in view.markdown)
    finally:
        common.get_backend.clear()


# --------------------------------------------------------------------------- khả năng thực tế sau restart


def test_after_restart_pending_clarification_resumes_but_new_messages_start_fresh_threads(tmp_path):
    """Mở lại hội thoại sau restart: (a) câu hỏi làm rõ đang chờ → tin nhắn tiếp theo NỐI ĐÚNG thread cũ (checkpoint
    LangGraph bền); (b) yêu cầu mới → thread MỚI, Agent chỉ nhận yêu cầu mới (không nhận transcript cũ)."""
    from tests.agent_doubles import D
    route = [D('RUN_F05_EXTRACTION', 'trích'),
             D('ASK_CLARIFY', 'hỏi', clarification_question='Có deadline không?', missing_fields=['due_date']),
             *_propose(SBX), *_propose(SBX)]
    e = Env(tmp_path, ScriptedLLM(route, [{'title': TITLE_SBX, 'project_text': 'Sandbox'}] * 3))
    try:
        tok = e.backend.select_project(e.backend.login_member(OWNER_M), SBX)
        assert e.backend.send_chat(tok, f'Tạo task "{TITLE_SBX}"') == '[Agent] Có deadline không?'
        e.backend.close()
        e.backend = e.make_backend()                                          # restart
        b = e.backend
        tok = b.select_project(b.login_member(OWNER_M), SBX)
        [conv] = b.list_conversations(tok)
        b.select_conversation(tok, conv.conversation_id)
        q = b.get_pending_clarification(tok)
        assert q is not None and q.question == 'Có deadline không?'          # câu hỏi đang chờ được khôi phục
        threads_before = set(b._conversations.threads(conv.conversation_id))
        assert 'chờ phê duyệt' in b.send_chat(tok, 'Không cần deadline')      # resume đúng thread cũ
        assert set(b._conversations.threads(conv.conversation_id)) == threads_before
        b.send_chat(tok, f'Tạo task "{TITLE_SBX} khác"')                     # yêu cầu mới
        threads_after = b._conversations.threads(conv.conversation_id)
        assert len(threads_after) == len(threads_before) + 1                  # thread MỚI
        new_state = b._state(threads_after[-1])
        assert new_state.user_request == f'Tạo task "{TITLE_SBX} khác"'       # Agent chỉ nhận yêu cầu mới
    finally:
        e.backend.close()
