"""F03 — Giai đoạn A (Reliability): hồi quy cho A1 chẩn đoán bền, A2 structured output/retry, A3 lịch sử có trạng thái,
A4 không xếp hạng giả. Offline hoàn toàn: transport/ranker giả, Plane mock — không gọi Anthropic hay Plane thật."""
from __future__ import annotations

import json
import logging

import pytest

from f03 import recommend
from f03.agent_adapter import F03RecommenderAdapter, safe_diagnostic
from f03.llm_client import (
    CLAUDE_MAX_TOKENS,
    CLAUDE_RETRY_MAX_TOKENS,
    CLAUDE_SYSTEM_PROMPT,
    RANKER_PROMPT_VERSION,
    ClaudeClient,
    LLMError,
    LLMOutputError,
    MockRanker,
    RankedCandidate,
)
from f03.plane_source import load_store_from_plane
from f03.recommend import F03OutputRejectedError, F03RankerUnavailableError, recommend_assignees
from plane.mock_adapter import PlaneMockAdapter
from shared.contracts import ToolResult
from shared.models import ErrorCode, RecommendAssigneesInput, WorkItemDraft
from tests.test_f03_plane_source import NOW, P, _Wrap
from tests.test_f03_pr3_fixes import _GOOD, _inp, env  # noqa: F401 — env là fixture dùng lại

KEY = 'sk-ant-SECRET-KEY'


def _resp(text, *, stop_reason='end_turn', output_tokens=300):
    return {'content': [{'type': 'thinking', 'thinking': 'SECRET THOUGHT'}, {'type': 'text', 'text': text}],
            'stop_reason': stop_reason, 'usage': {'output_tokens': output_tokens}}


class _Seq:
    """Transport giả trả lần lượt từng phần tử (dict = response, Exception = ném)."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.bodies: list[dict] = []

    def __call__(self, url, headers, body, timeout):
        self.bodies.append(json.loads(body))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def _client(transport):
    return ClaudeClient(api_key=KEY, model='claude-sonnet-5-5', transport=transport)


def _http(status):
    return LLMError(f'Anthropic API HTTP {status}', diagnostic={'stage': 'anthropic_request',
                                                                 'reason_code': 'http_status', 'http_status': status})


GOOD_TEXT = json.dumps([_GOOD], ensure_ascii=False)


# ================================================================== A3 — lịch sử có trạng thái, không suy diễn


def test_history_carries_description_state_group_and_completion(env):
    hist = recommend._member_history(env['store'], 'MEM-01')
    assert hist, 'MEM-01 phải có lịch sử trong seed tổng hợp'
    for h in hist:
        assert set(h) == {'work_item_id', 'title', 'description_excerpt', 'state_group', 'completion', 'updated_at',
                          'due_date', 'priority'}
        assert 'state_id' not in h                                   # ID state thô không có nghĩa với ranker
        assert h['completion'] == recommend.completion_status(h['state_group'] or None)
        assert len(h['description_excerpt']) <= recommend.HISTORY_DESCRIPTION_CHARS + 1
        assert h['completion'] != 'CANCELLED'                        # cancelled vẫn bị loại khỏi lịch sử


@pytest.mark.parametrize('group,expected', [
    ('completed', 'COMPLETED'), ('done', 'COMPLETED'), ('started', 'IN_PROGRESS'), ('in_progress', 'IN_PROGRESS'),
    ('backlog', 'NOT_STARTED'), ('unstarted', 'NOT_STARTED'), ('todo', 'NOT_STARTED'),
    (None, 'UNKNOWN'), ('', 'UNKNOWN'), ('Done', 'UNKNOWN'),           # chỉ nhận nhóm đã chuẩn hóa, không đoán
])
def test_completion_maps_only_from_state_group(group, expected):
    assert recommend.completion_status(group) == expected


def test_plane_history_marks_unknown_completion_when_state_group_missing():
    with PlaneMockAdapter('success') as inner:
        def search(**kw):
            res = inner.search_work_items(**kw)
            items = [i.model_copy(update={'state_group': None, 'description': 'mô tả ' * 200}) for i in res.data.items]
            return res.model_copy(update={'data': res.data.model_copy(update={'items': items})})
        store = load_store_from_plane(_Wrap(inner, search_work_items=search), P, now=NOW, timeout_s=5)
    assigned = {m for it in store.work_items.values() for m in it.get('assignee_ids') or []}
    hist = recommend._member_history(store, sorted(assigned)[0])
    assert hist and all(h['completion'] == 'UNKNOWN' and h['state_group'] == '' for h in hist)
    assert all(h['description_excerpt'].endswith('…') for h in hist)   # mô tả dài bị cắt, không gửi nguyên văn


def test_plane_source_sends_unknown_remaining_hours_as_null_not_zero():
    with PlaneMockAdapter('success') as inner:
        store = load_store_from_plane(inner, P, now=NOW, timeout_s=5)
    member = next(iter(store.members.values()))
    bundle, _, _ = recommend.build_member_bundle(store, P, member, 'thử', 3, 'fts')
    assert bundle.remaining_hours is None                             # Plane không có giờ còn lại


def test_seed_remaining_hours_kept_when_source_provides_it(env):
    member = env['store'].members['MEM-01']
    bundle, _, _ = recommend.build_member_bundle(env['store'], env['store'].project_id, member, 'android', 3, 'fts')
    assert isinstance(bundle.remaining_hours, float)


def test_ranker_prompt_payload_contains_completion_not_state_id(env):
    transport = _Seq(_resp(GOOD_TEXT))
    recommend_assignees(_inp(), store=env['store'], llm_client=_client(transport), backend='fts')
    user = transport.bodies[0]['messages'][0]['content']
    members = json.loads(user[user.index('{'):user.rindex('}') + 1])['untrusted_data']['members']
    first = next(m for m in members if m['history'])
    assert 'completion' in first['history'][0] and 'state_id' not in first['history'][0]


# ================================================================== A2 — prompt ID + retry có giới hạn


def test_prompt_has_no_seed_style_id_examples_and_grounding_rules():
    assert '"SK-..."' not in CLAUDE_SYSTEM_PROMPT and '"MS-..."' not in CLAUDE_SYSTEM_PROMPT
    for rule in ('NGUYÊN VĂN', 'completion = COMPLETED', 'TỐI ĐA 3', 'INSUFFICIENT_DATA'):
        assert rule in CLAUDE_SYSTEM_PROMPT, rule
    assert _client(_Seq()).prompt_version.endswith(RANKER_PROMPT_VERSION)


@pytest.mark.parametrize('status', [429, 500, 529])
def test_transient_http_error_is_retried_once_then_succeeds(env, status):
    transport = _Seq(_http(status), _resp(GOOD_TEXT))
    client = _client(transport)
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=client, backend='fts')
    assert rec.candidates[0].member_id == 'MEM-01' and len(transport.bodies) == 2
    assert client.last_response_meta['attempts'] == 2 and client.last_response_meta['retried_after'] == f'http_{status}'


def test_truncated_output_retried_once_with_larger_max_tokens(env):
    transport = _Seq(_resp(GOOD_TEXT[:-10], stop_reason='max_tokens', output_tokens=CLAUDE_MAX_TOKENS),
                     _resp(GOOD_TEXT))
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=_client(transport), backend='fts')
    assert rec.candidates and [b['max_tokens'] for b in transport.bodies] == [CLAUDE_MAX_TOKENS, CLAUDE_RETRY_MAX_TOKENS]


def test_retry_is_bounded_and_last_failure_keeps_attempt_count(env):
    transport = _Seq(_http(529), _http(529), _resp(GOOD_TEXT))
    with pytest.raises(F03RankerUnavailableError) as err:
        recommend_assignees(_inp(), store=env['store'], llm_client=_client(transport), backend='fts')
    assert len(transport.bodies) == 2                                 # tối đa 2 lần, không lần thứ 3
    assert err.value.diagnostic['attempts'] == 2 and err.value.diagnostic['retried_after'] == 'http_529'


@pytest.mark.parametrize('step', [
    _http(400),                                                       # lỗi request: không tạm thời
    _resp('', stop_reason='end_turn'),                                # output rỗng: lỗi của model, không retry
    {'content': [{'type': 'thinking', 'thinking': 'x'}], 'stop_reason': 'end_turn', 'usage': {'output_tokens': 5}},
    _resp('[{"member_id": ', stop_reason='end_turn'),                  # JSON hỏng: không retry
])
def test_non_transient_failures_are_not_retried(env, step):
    transport = _Seq(step, _resp(GOOD_TEXT))
    with pytest.raises((F03RankerUnavailableError, F03OutputRejectedError)) as err:
        recommend_assignees(_inp(), store=env['store'], llm_client=_client(transport), backend='fts')
    assert len(transport.bodies) == 1 and 'attempts' not in err.value.diagnostic


def test_no_retry_when_remaining_budget_too_small():
    transport = _Seq(_http(529), _resp(GOOD_TEXT))
    with pytest.raises(LLMError):
        _client(transport).rank(recommend.RankingRequest(members=[]), timeout_s=3.0)
    assert len(transport.bodies) == 1


def test_truncation_retry_needs_larger_budget_than_transient_retry():
    trunc = _resp('[', stop_reason='max_tokens', output_tokens=CLAUDE_MAX_TOKENS)
    transport = _Seq(trunc, _resp('[]'))
    with pytest.raises(LLMOutputError):                               # 12s: đủ cho retry HTTP, không đủ cho cắt
        _client(transport).rank(recommend.RankingRequest(members=[]), timeout_s=12.0)
    assert len(transport.bodies) == 1
    transport = _Seq(_http(503), _resp('[]'))
    assert _client(transport).rank(recommend.RankingRequest(members=[]), timeout_s=12.0) == []
    assert len(transport.bodies) == 2


def test_timeout_before_any_member_read_reports_not_ranked(env, monkeypatch):
    def slow(*a, **k):
        raise recommend._WorkerDeadline()
    monkeypatch.setattr(recommend, '_call_until', slow)
    diag: dict = {}
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=_MustNotRank(), backend='fts', diagnostics=diag)
    assert rec.candidates == [] and rec.data_complete is False
    assert diag['ranking_status'] == 'NOT_RANKED_TIMEOUT_OR_BUDGET'


def test_too_many_candidates_still_rejected_whole_not_truncated(env):
    many = [{**_GOOD, 'member_id': f'MEM-0{i}'} for i in range(1, 5)]
    transport = _Seq(_resp(json.dumps(many, ensure_ascii=False)))
    with pytest.raises(F03OutputRejectedError) as err:
        recommend_assignees(_inp(), store=env['store'], llm_client=_client(transport), backend='fts')
    assert err.value.diagnostic['reason_code'] == 'too_many_candidates' and len(transport.bodies) == 1


# ================================================================== A4 — không xếp hạng giả


class _MustNotRank:
    model_version = 'never-called'

    def rank(self, *a, **k):
        raise AssertionError('ranker không được gọi khi không ai có căn cứ')


class _Fixed:
    """Ranker trả danh sách cố định (ghi lại request)."""
    model_version = 'fixed-v1'

    def __init__(self, cands):
        self.cands = cands
        self.requests = []

    def rank(self, request, max_candidates=3):
        self.requests.append(request)
        return [RankedCandidate(**c) for c in self.cands]


def _strip_basis(store, *, keep=()):
    """Bỏ hồ sơ kỹ năng + gỡ assignee khỏi Work Item của mọi member trừ `keep` (biến thể test của store thật)."""
    store.skill_profiles = {m: p for m, p in store.skill_profiles.items() if m in keep}
    for it in store.work_items.values():
        it['assignee_ids'] = [a for a in it.get('assignee_ids') or [] if a in keep]
    return store


def test_no_member_with_any_basis_skips_ranker_and_returns_no_ranking(env):
    store = _strip_basis(env['store'])
    diag: dict = {}
    rec = recommend_assignees(_inp(), store=store, llm_client=_MustNotRank(), backend='fts', diagnostics=diag)
    assert rec.candidates == [] and set(rec.evaluated_member_ids) == set(rec.eligible_member_ids)
    assert any(l.startswith('F03_NO_RANKING:') for l in rec.limitations)
    assert diag['ranking_status'].startswith('NO_RANKING') and diag['members_ranked_input'] == 0


def test_unreadable_work_items_give_explicit_status_not_member_id_order():
    with PlaneMockAdapter('success') as inner:
        def search(**kw):
            return ToolResult(tool_name='search_work_items', call_id='c', status='INCOMPLETE', data=None,
                              read_complete=False, error_code=ErrorCode.PAGINATION_INCOMPLETE,
                              observed_at=NOW)
        store = load_store_from_plane(_Wrap(inner, search_work_items=search), P, now=NOW, timeout_s=5)
    assert store.read_status['work_items_complete'] is False and store.read_status['work_items_read'] == 0
    req = RecommendAssigneesInput(action_id='a', project_id=P, request_id='q',
                                  work_item_draft=WorkItemDraft(title='Cải thiện tìm kiếm sản phẩm'))
    diag: dict = {}
    rec = recommend_assignees(req, store=store, llm_client=_MustNotRank(), backend='fts', diagnostics=diag)
    assert rec.candidates == [] and rec.data_complete is False
    assert diag['ranking_status'] == 'NO_RANKING_WORK_ITEMS_UNREADABLE'
    assert any('NO_RANKING_WORK_ITEMS_UNREADABLE' in l and 'PAGINATION_INCOMPLETE' in l for l in rec.limitations)


def test_members_without_basis_are_not_sent_to_ranker(env):
    store = _strip_basis(env['store'], keep=('MEM-01',))
    ranker = _Fixed([_GOOD])
    rec = recommend_assignees(_inp(), store=store, llm_client=ranker, backend='fts')
    assert [b.member_id for b in ranker.requests[0].members] == ['MEM-01']
    assert [c.member_id for c in rec.candidates] == ['MEM-01']
    assert any('khong dua vao xep hang' in l for l in rec.limitations)


def test_all_insufficient_data_is_not_presented_as_a_ranking(env):
    insuff = [{**_GOOD, 'member_id': m, 'fit_level': 'INSUFFICIENT_DATA', 'evidence_work_item_ids': []}
              for m in ('MEM-01', 'MEM-02')]
    diag: dict = {}
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=_Fixed(insuff), backend='fts', diagnostics=diag)
    assert rec.candidates == [] and diag['ranking_status'] == 'NO_RANKING_INSUFFICIENT_EVIDENCE'
    assert any('NO_RANKING_INSUFFICIENT_EVIDENCE' in l for l in rec.limitations)


def test_mixed_fit_levels_keep_ranking_unchanged(env):
    mixed = [_GOOD, {**_GOOD, 'member_id': 'MEM-02', 'fit_level': 'INSUFFICIENT_DATA', 'evidence_work_item_ids': []}]
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=_Fixed(mixed), backend='fts')
    assert [(c.member_id, c.fit_level.value) for c in rec.candidates] == [('MEM-01', 'HIGH'),
                                                                          ('MEM-02', 'INSUFFICIENT_DATA')]


def test_candidate_outside_ranking_input_is_rejected(env):
    store = _strip_basis(env['store'], keep=('MEM-01',))
    other = {**_GOOD, 'member_id': 'MEM-02', 'evidence_work_item_ids': []}   # thuộc project nhưng không được gửi
    with pytest.raises(F03OutputRejectedError) as err:
        recommend_assignees(_inp(), store=store, llm_client=_Fixed([_GOOD, other]), backend='fts')
    assert (err.value.diagnostic['stage'], err.value.diagnostic['reason_code']) == ('roster_validation',
                                                                                     'member_not_in_ranking_input')


def test_mock_ranker_path_unchanged_when_everyone_has_basis(env):
    rec = recommend_assignees(_inp(), store=env['store'], llm_client=MockRanker(), backend='fts')
    assert rec.candidates and rec.candidates[0].rank == 1


# ================================================================== A1 — chẩn đoán bền, an toàn


def test_safe_diagnostic_keeps_only_whitelisted_safe_fields():
    raw = {'stage': 'f07_verification', 'reason_code': 'not_found', 'http_status': 529, 'output_tokens': 10,
           'content_types': ['thinking', 'text'], 'rationale': 'SECRET', 'prompt': 'SECRET', 'api_key': KEY,
           'field_path': 'candidates[0].member_id<script>', 'f07_errors': [{'field': 'x', 'reason': 'y', 'value': 'S'}],
           'plane_read': {'work_items_complete': False, 'token': KEY}}
    out = safe_diagnostic(raw)
    assert 'rationale' not in out and 'prompt' not in out and 'api_key' not in out
    assert out['field_path'] == 'candidates[0].member_idscript'      # ký tự lạ bị loại
    assert out['f07_errors'] == [{'field': 'x', 'reason': 'y'}] and out['plane_read'] == {'work_items_complete': False}
    assert KEY not in json.dumps(out) and 'SECRET' not in json.dumps(out)


def test_adapter_records_success_diagnostic_once_per_request(env):
    adapter = F03RecommenderAdapter(store=env['store'], llm_client=_client(_Seq(_resp(GOOD_TEXT))), backend='fts')
    res = adapter.recommend_assignees(_inp(), timeout_s=30)
    assert res.status in ('SUCCESS', 'INCOMPLETE')
    diag = adapter.pop_diagnostic('REQ-PR3-1')
    assert diag['outcome'] == res.status and diag['stage'] == 'completed' and diag['ranking_status'] == 'RANKED'
    assert diag['ranker_prompt_version'] == RANKER_PROMPT_VERSION and diag['diagnostic_version']
    assert diag['output_tokens'] == 300 and isinstance(diag['latency_ms'], int)
    assert adapter.pop_diagnostic('REQ-PR3-1') is None                # lấy một lần
    assert 'SECRET' not in json.dumps(diag) and KEY not in json.dumps(diag)


def test_adapter_records_rejection_stage_and_logs(env, caplog):
    bad = json.dumps([{**_GOOD, 'skill_evidence_refs': ['SK-404']}], ensure_ascii=False)
    adapter = F03RecommenderAdapter(store=env['store'], llm_client=_client(_Seq(_resp(bad))), backend='fts')
    with caplog.at_level(logging.WARNING, logger='f03.agent_adapter'):
        res = adapter.recommend_assignees(_inp(), timeout_s=30)
    assert res.error_code == ErrorCode.VALIDATION_FAILED
    diag = adapter.pop_diagnostic('REQ-PR3-1')
    assert (diag['outcome'], diag['stage'], diag['reason_code']) == ('VALIDATION_FAILED', 'f07_verification',
                                                                      'not_found')
    assert diag['policy_rule_ids'] and diag['f07_errors'][0]['field'] == 'candidates[0].skill_evidence_refs[0]'


def test_adapter_diagnostic_includes_plane_read_status():
    with PlaneMockAdapter('success') as inner:
        adapter = F03RecommenderAdapter(plane=inner, llm_client=MockRanker(), now=lambda: NOW)
        req = RecommendAssigneesInput(action_id='a', project_id=P, request_id='q-plane',
                                      work_item_draft=WorkItemDraft(title='Thử Cycle mới'))
        adapter.recommend_assignees(req, timeout_s=30)
    diag = adapter.pop_diagnostic('q-plane')
    assert diag['plane_read']['skill_store'] == 'missing' and diag['plane_read']['work_items_complete'] is True
    assert diag['plane_source_version'] and diag['ranker'] == 'mock'


def test_adapter_unexpected_error_records_type_only(env):
    class Boom:
        model_version = 'x'

        def rank(self, *a, **k):
            raise RuntimeError('SECRET detail')
    adapter = F03RecommenderAdapter(store=env['store'], llm_client=Boom(), backend='fts')
    adapter.recommend_assignees(_inp(), timeout_s=30)
    diag = adapter.pop_diagnostic('REQ-PR3-1')
    assert diag['outcome'] in ('LLM_UNAVAILABLE', 'UPSTREAM_ERROR') and 'SECRET' not in json.dumps(diag)


# ================================================================== A1 — Agent lưu chẩn đoán (trace + checkpoint)


def test_agent_persists_f03_diagnostic_in_trace_and_contract_error():
    from tests.agent_doubles import D, FakeClock, FakeRecommender, ScriptedLLM, T
    from tests.test_agent_graph import f05, run_agent

    class DiagRecommender(FakeRecommender):
        def __init__(self, clock):
            super().__init__(clock, error=ErrorCode.VALIDATION_FAILED)
            self.diags = {}

        def recommend_assignees(self, request, *, timeout_s):
            self.diags[request.request_id] = {'stage': 'f07_verification', 'reason_code': 'not_found',
                                              'outcome': 'VALIDATION_FAILED'}
            return super().recommend_assignees(request, timeout_s=timeout_s)

        def pop_diagnostic(self, request_id):
            return self.diags.pop(request_id, None)

    clock = FakeClock()
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'),
              T('recommend_assignees', project_id='proj-web')]
    r = run_agent(ScriptedLLM(script, [f05()]), rec=DiagRecommender(clock), clock=clock)
    assert r.state.stop_reason.value == 'BLOCKED'
    assert r.state.errors[-1].details == {'f03_diagnostic': {'stage': 'f07_verification', 'reason_code': 'not_found',
                                                             'outcome': 'VALIDATION_FAILED'}}
    [res] = [e for e in r.sink.of('agent.tool.result') if e.payload['tool_contract'] == 'recommend_assignees']
    assert res.payload['f03_diagnostic']['reason_code'] == 'not_found'


def test_agent_without_pop_diagnostic_is_unchanged():
    from tests.agent_doubles import D, FakeClock, FakeRecommender, ScriptedLLM, T
    from tests.test_agent_graph import f05, run_agent

    clock = FakeClock()
    script = [D('RUN_F05_EXTRACTION', 'trích', project_id='proj-web'),
              T('search_work_items', project_id='proj-web', query='mật khẩu'),
              T('recommend_assignees', project_id='proj-web')]
    r = run_agent(ScriptedLLM(script, [f05()]), rec=FakeRecommender(clock, error=ErrorCode.VALIDATION_FAILED),
                  clock=clock)
    assert r.state.errors[-1].details is None
    [res] = [e for e in r.sink.of('agent.tool.result') if e.payload['tool_contract'] == 'recommend_assignees']
    assert 'f03_diagnostic' not in res.payload


def test_llm_output_error_type_still_importable():  # giữ API công khai cho test cũ
    assert issubclass(LLMOutputError, LLMError)
