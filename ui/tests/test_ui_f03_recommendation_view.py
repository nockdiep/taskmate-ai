"""RCA Live E2E 23/11 (run 01a207aa): Agent tạo proposal CREATE với assignment_resolution=RECOMMENDED và
state.recommendation có 3 ứng viên hợp lệ, nhưng AgentBackend._action_views gán cứng recommendation=None →
trang /proposal hiện "Chưa giao" và không có danh sách gợi ý; form EDIT ở trang Phê duyệt không có ứng viên ⭐ F03.

Các test dựng luồng THẬT: AgentRunner LangGraph → F03 thật (F03RecommenderAdapter đọc Plane MOCK, F07
verify_recommendation production bên trong F03; ranker xếp hạng offline xác định) → F07 validate_proposal → F06.
Chỉ LLM router là kịch bản (ScriptedLLM). Không Anthropic, không Plane WRITE.
"""
from __future__ import annotations

import pytest

from f03.agent_adapter import F03RecommenderAdapter
from plane.mock_adapter import PlaneMockAdapter
from runtime import StaticSessionDirectory, build_runtime
from shared.models import ActionStatus, AssignmentResolution, Intent
from tests.agent_doubles import D, ScriptedLLM, T
from ui.agent_backend import AgentBackend, _recommendation_view
from ui.tests.test_ui_agent_backend import ACTORS, F05, OWNER, P, _view

ROUTE = [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
         T('search_work_items', 'kiểm tra trùng', project_id=P, query='báo cáo'),
         T('recommend_assignees', 'chưa có assignee', project_id=P),
         D('BUILD_PROPOSAL', 'đề xuất tạo, người dùng chọn assignee ở bước duyệt', intent=Intent.CHAT_TO_WORK,
           proposal={'assignment_resolution': 'RECOMMENDED'})]


def _make(tmp_path) -> AgentBackend:
    sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in ACTORS})
    rt = build_runtime(data_dir=tmp_path / 'rt', llm=ScriptedLLM(list(ROUTE), [F05]), sessions=sessions,
                       recommender_factory=lambda plane: F03RecommenderAdapter(plane=plane, llm_mode='mock'))
    return AgentBackend(rt, ACTORS, project_names={P: 'Sandbox (Plane MOCK)'})


@pytest.fixture
def proposed(tmp_path):
    b = _make(tmp_path)
    tok = b.login_sandbox(OWNER, P)
    reply = b.send_chat(tok, 'Tạo task "Viết báo cáo kiểm thử UI"')
    assert 'chờ phê duyệt' in reply, reply
    yield b, tok
    b.close()


def _roster_names() -> dict[str, str]:
    with PlaneMockAdapter('success') as plane:
        page = plane.list_members(project_id=P, timeout_s=5).data
    return {m.member_id: m.preferred_name for m in page.items if m.eligible}


def _recommended_action(b, tok):
    [group] = b.get_review_view(tok).groups
    [av] = group.actions
    return group, av


def test_recommended_action_carries_verified_f03_candidates(proposed):
    b, tok = proposed
    _, av = _recommended_action(b, tok)
    a = av.action
    assert a.assignment_resolution == AssignmentResolution.RECOMMENDED
    assert a.payload.assignee_ids is None                          # không tự chọn top-1
    rv = av.recommendation
    assert rv is not None and rv.verified, 'RCA: AgentBackend làm rơi gợi ý F03 (recommendation=None)'
    rec = rv.recommendation
    assert rec.recommendation_id == a.recommendation_id
    assert 1 <= len(rec.candidates) <= 3 and [c.rank for c in rec.candidates] == list(range(1, len(rec.candidates) + 1))
    names = _roster_names()
    for c in rec.candidates:                                       # member ID Plane + Full name giữ nguyên
        assert c.member_id in names and c.display_name == names[c.member_id]
    # Cùng gợi ý trên mọi view dùng _action_views (kết quả, thẻ tóm tắt AI Workspace).
    assert b.get_result_view(tok).find(a.action_id).recommendation.recommendation.recommendation_id == rec.recommendation_id
    assert b.session_proposal_views(tok)[0].recommendation is not None


def test_review_edit_options_list_candidates_and_default_to_unassigned(proposed):
    from ui.views.review import NO_VALUE, _member_options
    b, tok = proposed
    rv_page = b.get_review_view(tok)
    av = rv_page.groups[0].actions[0]
    order, labels = _member_options(av, rv_page.edit_options)
    cands = [c.member_id for c in av.recommendation.recommendation.candidates]
    assert order[0] == NO_VALUE and labels[NO_VALUE] == '(chưa giao)'   # mặc định: chưa giao (không tự chọn)
    assert order[1:1 + len(cands)] == cands
    assert all(labels[m].startswith('⭐ F03 #') for m in cands)


def test_choosing_a_candidate_goes_through_edit_and_new_review(proposed):
    b, tok = proposed
    group, av = _recommended_action(b, tok)
    a = av.action
    pick = av.recommendation.recommendation.candidates[0].member_id
    edited = a.payload.model_copy(update={'assignee_ids': [pick]}).model_dump(mode='json')
    resp = b.submit_review_decisions(tok, {
        'review_request_id': group.review.review_request_id, 'submission_id': 'sub-pick-1',
        'decisions': [{'action_id': a.action_id, 'decision': 'EDIT', 'revision': a.revision,
                       'reviewed_payload_hash': a.payload_hash, 'edited_payload': edited}]})
    assert resp.status == 'ACCEPTED'
    now = b.get_result_view(tok).find(a.action_id).action
    assert now.revision == a.revision + 1 and now.payload.assignee_ids == [pick]
    assert now.payload_hash != a.payload_hash and now.status == ActionStatus.PENDING_REVIEW   # F07 đạt, phải duyệt lại


def test_user_may_keep_unassigned_by_approving_without_edit(proposed):
    b, tok = proposed
    group, av = _recommended_action(b, tok)
    a = av.action
    resp = b.submit_review_decisions(tok, {
        'review_request_id': group.review.review_request_id, 'submission_id': 'sub-keep-1',
        'decisions': [{'action_id': a.action_id, 'decision': 'APPROVE', 'revision': a.revision,
                       'reviewed_payload_hash': a.payload_hash}]})
    assert resp.status == 'ACCEPTED'
    done = b.get_result_view(tok).find(a.action_id).action
    assert done.status == ActionStatus.APPROVED and done.payload.assignee_ids is None


def test_proposal_page_renders_candidates_instead_of_only_unassigned(proposed, monkeypatch):
    from ui.views import common
    b, tok = proposed
    _, av = _recommended_action(b, tok)
    monkeypatch.setenv(common.BACKEND_ENV, 'agent')
    monkeypatch.setattr(AgentBackend, 'from_env', classmethod(lambda cls: b))
    common.get_backend.clear()
    try:
        page = _view('proposal', tok, **{common.PROPOSAL_PARAM: av.action.action_id})
        assert not page.exception
        html = ' '.join(m.value for m in page.markdown)
        assert 'Gợi ý người thực hiện' in html and 'tm-cand__name' in html
        for c in av.recommendation.recommendation.candidates:
            assert c.display_name in html
    finally:
        common.get_backend.clear()


# ------------------------------------------------------------------ chỉ gắn đúng gợi ý của action


def test_recommendation_view_requires_matching_ids_outcome_and_project(proposed):
    b, tok = proposed
    _, av = _recommended_action(b, tok)
    thread = next(iter(b._threads))
    st = b._state(thread)
    a = st.draft_actions[0]
    assert _recommendation_view(st, a) is not None
    assert _recommendation_view(st, a.model_copy(update={'recommendation_id': None})) is None
    assert _recommendation_view(st, a.model_copy(update={'recommendation_id': 'REC-other'})) is None
    assert _recommendation_view(st.model_copy(update={'recommendation': None}), a) is None
    failed = st.f03_outcome.model_copy(update={'status': 'FAILED'})
    assert _recommendation_view(st.model_copy(update={'f03_outcome': failed}), a) is None
    other = st.recommendation.model_copy(update={'project_id': '8e609f62-a4ab-4945-b48b-02440cfa0145'})
    assert _recommendation_view(st.model_copy(update={'recommendation': other}), a) is None
