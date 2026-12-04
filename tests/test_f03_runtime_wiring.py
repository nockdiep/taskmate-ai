"""F03 nối vào Agent runtime (SPEC v7.2 §0, §3.1, §4.4, §5.2) — offline: runtime thật (AgentRunner, F07, F06,
trace) + F03RecommenderAdapter thật (MockRanker, không Claude) + Plane MOCK. Không gọi Plane/Anthropic thật.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from f03.agent_adapter import F03RecommenderAdapter
from f03.llm_client import RankedCandidate
from plane.mock_adapter import PlaneMockAdapter
from runtime import FreshPlaneRead, StaticSessionDirectory, build_runtime
from shared.contracts import ToolResult
from shared.models import ApproverRole, AssignmentResolution, ErrorCode, Intent, PaginatedResult, WaitState
from tests.agent_doubles import D, ScriptedLLM, T

P = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
OWNER_M = 'bf4d48e5-667b-4bd1-89c5-c90b3f79f6b3'
SESSIONS = StaticSessionDirectory({('u-owner', P): ApproverRole.OWNER})
NOW = datetime(2026, 11, 23, 3, 0, tzinfo=timezone.utc)
ELIGIBLE = {'9fe4ed1e-ca35-4e32-908e-47a17e6aad96', 'fd14a82b-8b78-491b-a8f3-2b90666b4a40',
            '94b48640-ecd9-4cbd-ba5e-fcc17faa15e7', OWNER_M}                    # bot "Plane" không eligible
SCRIPT = [D('RUN_F05_EXTRACTION', 'trích yêu cầu'),
          T('search_work_items', 'kiểm tra trùng', project_id=P, query='tài liệu cycle'),
          T('recommend_assignees', 'chưa có assignee → gợi ý F03', project_id=P),
          D('BUILD_PROPOSAL', 'đề xuất có gợi ý', intent=Intent.CHAT_TO_WORK,
            proposal={'assignment_resolution': 'RECOMMENDED'})]
F05 = {'title': 'Viết tài liệu kiểm thử Cycle', 'project_text': 'Sandbox'}


def _f03_factory(plane):
    return F03RecommenderAdapter(plane=plane, llm_mode='mock', now=lambda: NOW)


@pytest.fixture
def made(tmp_path):
    runtimes = []

    def make(llm, **kw):
        rt = build_runtime(data_dir=tmp_path / f'rt{len(runtimes)}', llm=llm, sessions=SESSIONS, **kw)
        runtimes.append(rt)
        return rt
    yield make
    for rt in runtimes:
        rt.close()


def _start(rt, text='Tạo task "Viết tài liệu kiểm thử Cycle" trong Sandbox'):
    return rt.runner.start_turn(thread_id='t-f03', session_user_id='u-owner', user_request=text, project_id=P,
                                session_member_id=OWNER_M)


def _tools(rt, state):
    return [e.payload['tool_contract'] for e in rt.trace_store.events_by_trace(state.trace_id)
            if e.event_type.value == 'agent.tool.called']


def test_factory_wires_f03_on_the_same_plane_port(made):
    rt = made(ScriptedLLM([]), recommender_factory=_f03_factory)
    rec = rt.runner.deps.recommender
    assert isinstance(rec, F03RecommenderAdapter) and rec._plane is rt.plane       # CÙNG port READ với Agent/F07
    assert rt.wiring['f03'] == 'F03RecommenderAdapter'


def test_without_factory_f03_stays_unavailable(made):
    rt = made(ScriptedLLM([]))
    assert rt.runner.deps.recommender is None and rt.wiring['f03'].startswith('NOT WIRED')


@pytest.mark.parametrize('bad_ref', ['unknown', 'other_assignee', 'other_skill'])
def test_unverified_f03_never_reaches_review_or_candidate_trace(made, bad_ref):
    class IncorrectRanker:
        model_version = 'offline-injected'

        def rank(self, request, max_candidates=3):
            member = next(m for m in request.members if m.history)
            other = next(m for m in request.members if m.member_id != member.member_id)
            if bad_ref == 'other_assignee':
                assert member.history[0]['work_item_id']
            evidence = {'unknown': ['missing-item'], 'other_assignee': [member.history[0]['work_item_id']],
                        'other_skill': []}
            return [RankedCandidate(member_id=other.member_id, fit_level='HIGH', rationale='Test',
                                    evidence_work_item_ids=evidence[bad_ref],
                                    skill_evidence_refs=['unknown-skill'] if bad_ref == 'other_skill' else [])]

    rt = made(ScriptedLLM(list(SCRIPT), [F05]), recommender_factory=lambda plane:
              F03RecommenderAdapter(plane=plane, llm_client=IncorrectRanker()))
    state = _start(rt)
    assert state.stop_reason.value == 'BLOCKED' and state.errors[-1].code == ErrorCode.VALIDATION_FAILED
    assert state.recommendation is None and not state.draft_actions and not state.executions
    events = rt.trace_store.events_by_trace(state.trace_id)
    assert any(e.payload.get('error_code') == 'VALIDATION_FAILED' for e in events)
    assert not {'f03.recommendation', 'f06.review', 'f08.execution'} & {e.event_type.value for e in events}


@pytest.mark.parametrize('provider, model', [('anthropic', 'claude-sonnet-5-5'), ('gemini', 'gemini-test-model')])
def test_missing_live_ranker_key_stops_agent_before_review(made, monkeypatch, provider, model):
    # Cô lập môi trường: provider/model ghim tường minh; key của MỌI provider tồn tại nhưng rỗng → load_dotenv() (không
    # ghi đè biến đã có) không thể nạp key thật từ .env hay từ test khác đã nạp .env vào os.environ.
    monkeypatch.setenv('LLM_PROVIDER', provider)
    monkeypatch.setenv('LLM_MODEL', model)
    monkeypatch.setenv('LLM_API_KEY', '')
    monkeypatch.setenv('GEMINI_API_KEY', '')
    rt = made(ScriptedLLM(list(SCRIPT), [F05]), recommender_factory=lambda plane: F03RecommenderAdapter(plane=plane))
    state = _start(rt)
    assert state.stop_reason.value == 'LLM_UNAVAILABLE' and state.errors[-1].code == ErrorCode.LLM_UNAVAILABLE
    assert state.recommendation is None and not state.draft_actions and not state.executions


def test_slow_plane_read_cannot_start_ranking_after_deadline(monkeypatch):
    from f03 import agent_adapter
    from shared.models import RecommendAssigneesInput, WorkItemDraft

    ticks = iter([0.0, 2.0])
    monkeypatch.setattr(agent_adapter, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(agent_adapter, 'load_store_from_plane', lambda *a, **kw: object())
    monkeypatch.setattr(agent_adapter, '_f03_recommend', lambda *a, **kw: pytest.fail('ranker after deadline'))
    req = RecommendAssigneesInput(action_id='draft', request_id='r', project_id=P, work_item_draft=WorkItemDraft(title='Test'))
    result = F03RecommenderAdapter(plane=object()).recommend_assignees(req, timeout_s=1.0)
    assert result.status == 'ERROR' and result.error_code == ErrorCode.TIMEOUT and result.data is None
    assert result.provenance == 'f03'


def test_ranker_timeout_stops_agent_without_consuming_mock_result(made):
    from f03.llm_client import LLMTimeoutError

    class SlowRanker:
        model_version = 'offline-timeout'

        def rank(self, request, max_candidates=3):
            raise LLMTimeoutError('offline timeout')

    rt = made(ScriptedLLM(list(SCRIPT), [F05]), recommender_factory=lambda plane:
              F03RecommenderAdapter(plane=plane, llm_client=SlowRanker()))
    state = _start(rt)
    assert state.stop_reason.value == 'LLM_UNAVAILABLE' and state.recommendation is None
    assert state.errors[-1].code == ErrorCode.LLM_UNAVAILABLE and not state.executions


def test_agent_calls_recommend_assignees_through_runtime_and_reaches_review(made):
    rt = made(ScriptedLLM(list(SCRIPT), [F05]), recommender_factory=_f03_factory)
    state = _start(rt)
    assert state.wait_state == WaitState.PENDING_REVIEW, [e.safe_message for e in state.errors]
    assert _tools(rt, state) == ['search_work_items', 'recommend_assignees']
    rec = state.recommendation
    assert rec is not None and rec.project_id == P
    assert set(rec.eligible_member_ids) == ELIGIBLE                                   # từ list_members của Plane
    assert {c.member_id for c in rec.candidates} <= ELIGIBLE and 1 <= len(rec.candidates) <= 3
    assert not any('seed_demo (MiniShop' in l for l in rec.limitations)              # không còn đọc snapshot
    [a] = state.draft_actions
    assert a.assignment_resolution == AssignmentResolution.RECOMMENDED and a.payload.assignee_ids is None
    assert a.recommendation_id == rec.recommendation_id                               # người duyệt chọn ở F06
    assert state.f03_outcome.status == 'RECOMMENDED' and all(v.passed for v in state.validation_results)


class _MembershipIncomplete:
    """Như Plane live hiện tại: list_members INCOMPLETE, không data (MCP chưa có nguồn membership project)."""

    def __init__(self):
        self._inner = FreshPlaneRead(lambda: PlaneMockAdapter('success'))

    def list_members(self, **kw):
        return ToolResult[PaginatedResult](tool_name='list_members', call_id='c', status='INCOMPLETE', data=None,
                                           read_complete=False, error_code=ErrorCode.PAGINATION_INCOMPLETE,
                                           observed_at=NOW)

    def __getattr__(self, name):
        return getattr(self._inner, name)


def test_membership_incomplete_f03_fails_closed_without_fake_candidates(made):
    llm = ScriptedLLM(list(SCRIPT) + [D('ASK_CLARIFY', 'chưa đủ dữ liệu thành viên',
                                        clarification_question='Bạn muốn giao cho ai?')] * 3, [F05])
    rt = made(llm, plane=_MembershipIncomplete(), recommender_factory=_f03_factory)
    state = _start(rt)
    assert 'recommend_assignees' in _tools(rt, state)
    rec = state.recommendation
    assert rec is not None and rec.candidates == [] and rec.eligible_member_ids == []
    assert rec.data_complete is False and any('list_members chua doc du' in l for l in rec.limitations)
    assert all(not (a.payload.assignee_ids or []) for a in state.draft_actions)       # không tự gán ai
    assert state.executions == []


def test_f03_does_not_change_other_read_tools(made):
    """Cùng kịch bản đọc, có/không F03: các tool READ khác gọi giống hệt; F03 chỉ chạy khi LLM chọn."""
    script = [D('RUN_F05_EXTRACTION', 'trích'), T('search_work_items', 'trùng', project_id=P, query='tài liệu'),
              T('list_cycles', 'xem cycle', project_id=P),
              D('ANSWER_READ_ONLY', 'chỉ hỏi', intent=Intent.READ_ONLY, answer_text='Đã xem.')]
    with_f03 = made(ScriptedLLM(list(script), [F05]), recommender_factory=_f03_factory)
    without = made(ScriptedLLM(list(script), [F05]))
    s1, s2 = _start(with_f03), _start(without)
    assert _tools(with_f03, s1) == _tools(without, s2) == ['search_work_items', 'list_cycles']
    assert s1.recommendation is None and s1.f03_available is True and s2.f03_available is False


def test_from_env_enables_f03_on_runtime_plane_and_can_be_disabled(tmp_path, monkeypatch):
    from ui.agent_backend import AgentBackend
    monkeypatch.delenv('LLM_API_KEY', raising=False)
    monkeypatch.delenv('TASKMATE_PLANE_MODE', raising=False)
    monkeypatch.delenv('TASKMATE_F03_SKILL_DB', raising=False)
    for flag in ('TASKMATE_CACHE_ENABLED', 'TASKMATE_SYNC_ENABLED', 'TASKMATE_PROACTIVE_ENABLED'):
        monkeypatch.setenv(flag, '0')        # cô lập khỏi .env (V3 cache bật → F03 đọc qua CachedPlaneRead, đúng thiết kế)
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path / 'on'))
    monkeypatch.delenv('TASKMATE_F03', raising=False)
    b = AgentBackend.from_env()
    try:
        rec = b.runtime.runner.deps.recommender
        assert isinstance(rec, F03RecommenderAdapter) and rec._plane is b.runtime.plane
        assert b.wiring_info()['f03'] == 'F03RecommenderAdapter'
    finally:
        b.close()
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path / 'off'))
    monkeypatch.setenv('TASKMATE_F03', 'off')
    b = AgentBackend.from_env()
    try:
        assert b.runtime.runner.deps.recommender is None
    finally:
        b.close()
