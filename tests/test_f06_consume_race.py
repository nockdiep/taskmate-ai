"""consume_approval không được lưu đè document F06 bằng bản trong bộ nhớ đã cũ (race UI ↔ worker F08).

OFFLINE: Plane MOCK. Một process khác (UI) ghi document giữa lúc worker đã nạp (find_candidates) và lúc consume
(trong lúc F08 đang ghi Plane). Sau consume: thay đổi của process kia còn nguyên, approval đã consume, không ghi lặp.
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from shared.models import ActionStatus
from tests.agent_doubles import ScriptedLLM
from tests.test_workspace_plane_roles import OWNER_M, SBX, TITLE, Env, _approve_pending, _propose

MARKER = 'ghi-boi-process-khac'


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path, ScriptedLLM([*_propose(SBX)], [{'title': TITLE, 'project_text': 'Sandbox'}]))
    yield e
    e.backend.close()


def _doc(env, rid):
    with sqlite3.connect(env.data / 'agent_review.sqlite3') as conn:
        (doc,) = conn.execute('SELECT document FROM hitl_review_documents WHERE review_request_id=?', (rid,)).fetchone()
    return json.loads(doc)


def test_consume_reloads_document_and_keeps_concurrent_write(env):
    b = env.backend
    tok = b.select_project(b.login_member(OWNER_M), SBX)
    b.send_chat(tok, f'Tạo task "{TITLE}"')
    [group] = b.get_review_view(tok).groups
    rid = group.review.review_request_id
    action = _approve_pending(b, tok)

    write = env.plane.execute

    def concurrent_ui_write(*args, **kwargs):
        raw = _doc(env, rid)
        raw['review_summary_note'] = MARKER       # khóa lạ: _load bỏ qua, nhưng chỉ còn trên đĩa nếu không bị đè
        raw['request']['review_summary'] = MARKER
        with sqlite3.connect(env.data / 'agent_review.sqlite3') as conn:
            conn.execute('UPDATE hitl_review_documents SET document=? WHERE review_request_id=?',
                         (json.dumps(raw, ensure_ascii=False), rid))
        return write(*args, **kwargs)

    env.plane.execute = concurrent_ui_write
    results = env.run_worker(retry_after_s=0)
    assert [(r.action_id, r.status) for r in results] == [(action.action_id, ActionStatus.SUCCESS)]

    raw = _doc(env, rid)
    assert raw['request']['review_summary'] == MARKER          # thay đổi của process khác KHÔNG bị lưu đè
    [approval] = [a for a in raw['approvals'] if a['action_id'] == action.action_id]
    assert approval['consumed_at'] is not None                 # vẫn consume đúng approval
    env.plane.execute = write
    assert env.run_worker(max_polls=2, retry_after_s=0) == [] and len(env.plane.requests) == 1
