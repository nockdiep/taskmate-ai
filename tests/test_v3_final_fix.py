"""Final fix trước nghiệm thu Live (OFFLINE, không gọi API trả phí, không ghi Plane thật).

- B2: phân tích nền nhận ngữ cảnh tổng hợp (cảnh báo khác cùng dự án / cùng Cycle / cùng người + kết luận đã kiểm chứng)
  từ dữ liệu đã lưu — không gọi thêm LLM; người bị cảnh báo P03 không bị loại cứng.
- B3: dependency P06 của ACTION_PLAN (Work Item được dẫn, đích đề xuất, evidence/thành viên/khối lượng của người được
  nêu, roster) — dữ liệu liên quan đổi → STALE; không liên quan → giữ READY.
- Chế độ tắt phân tích AI tự động: Detector/Sync/P06 vẫn chạy, không job tự động; người dùng yêu cầu từng cảnh báo.
- Claude adapter: max_tokens/effort/prompt caching qua env; cache_control CHỈ trên system prompt tĩnh.
"""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

from proactive.service import ProactiveService, analysis_request, related_context
from proactive.store import AlertStore
from tests.test_v3_wi032_adaptive_p06 import T0, FakeSync, mem, wi

# ------------------------------------------------------------------ dữ liệu: nhiều tín hiệu rủi ro cùng một Cycle

PAST = (T0 - timedelta(days=3)).date().isoformat()
STALE_AT = (T0 - timedelta(days=12)).isoformat()


def cycle_items():
    return [wi(1, assignee_ids=['m1'], cycle_id='C1', due_date=PAST),                         # P01 quá hạn
            wi(2, assignee_ids=['m1'], cycle_id='C1', updated_at=STALE_AT),                   # P07 lâu không cập nhật
            wi(3, assignee_ids=[], cycle_id='C1'),                                             # P02 chưa có người
            wi(5, assignee_ids=['m1'], cycle_id='C1'), wi(6, assignee_ids=['m1'], cycle_id='C1'),
            wi(7, assignee_ids=['m2'], cycle_id='C2'),                                         # Cycle khác
            wi(8, assignee_ids=['m3'], cycle_id='C2', state_group='completed', title='Viết API báo cáo')]


def members():
    return [mem(1), mem(2), mem(3)]


PLAN_P01 = {'conclusion': 'ACTION_PLAN', 'work_item_id': 'w1', 'situation': 'm1 quá tải trong Cycle C1.',
            'recommended_option': 0, 'work_item_refs': ['w1', 'w3'], 'member_evidence': {'m3': ['w8']},
            'options': [{'title': 'Chuyển w1 sang m3', 'steps': ['Trao đổi'], 'evidence_refs': ['w1', 'w8'],
                         'member_ids': ['m3'], 'proposal': {'operation': 'ASSIGN', 'work_item_id': 'w1',
                                                            'assignee_id': 'm3'}}]}


class Svc:
    def __init__(self, tmp_path, *, auto=True, claim=PLAN_P01):
        self.alerts = AlertStore(tmp_path / 'alerts.sqlite3', auto_analyze=auto)
        self.sync = FakeSync()
        self.t = T0
        self.seen: list[dict] = []
        self.claim = claim
        self.svc = ProactiveService(self.alerts, self.sync, workspace='ws', now=lambda: self.t, analyzer=self._analyze)

    def _analyze(self, alert):
        self.seen.append(alert)
        claim = {**self.claim, 'work_item_id': alert['subject_id'] if alert['rule'] != 'P03' else None}
        return {'status': 'READY', 'answer': 'x', 'conclusion': claim['conclusion'], 'claim': claim,
                'evidence_refs': ['w1']}

    def publish(self, gen, items=None, mems=None):
        self.sync.publish(gen, items if items is not None else cycle_items(), mems if mems is not None else members())
        return self.svc.on_snapshot_published('p1', gen)

    def by_rule(self, rule):
        return [a for a in self.alerts.list_alerts('ws', ['p1'], 'u') if a['rule'] == rule]


@pytest.fixture
def svc(tmp_path):
    s = Svc(tmp_path)
    yield s
    s.alerts.close()


# ------------------------------------------------------------------ B2


def test_multiple_risk_signals_in_one_cycle_are_linked_for_the_background_agent(svc):
    svc.publish('g1')
    rules = sorted(a['rule'] for a in svc.alerts.list_alerts('ws', ['p1'], 'u'))
    assert {'P01', 'P02', 'P03', 'P07'} <= set(rules)
    svc.t = T0 + timedelta(hours=25)                     # qua grace P02
    svc.svc.run_jobs()
    first, later = svc.seen[0], svc.seen[-1]
    assert first['rule'] == 'P01' and first['subject_facts'] == {'cycle_id': 'C1'}
    related = {r['subject_id']: r for r in first['related']}
    assert related['w2']['link'] and 'SAME_CYCLE' in related['w2']['link']        # P07 cùng Cycle, cùng m1
    assert 'SHARED_MEMBER' in related['w2']['link']
    assert 'w7' not in related                                                    # không có cảnh báo cho w7
    # Cảnh báo phân tích SAU thấy kết luận ĐÃ KIỂM CHỨNG của cảnh báo trước → tránh khuyến nghị trùng/mâu thuẫn
    done = {r['subject_id']: r for r in later['related'] if 'verified_analysis' in r}
    assert done['w1']['verified_analysis']['recommended']['proposal'] == PLAN_P01['options'][0]['proposal']
    p03 = next(a for a in svc.seen if a['rule'] == 'P03')
    assert any('SHARED_MEMBER' in r['link'] for r in p03['related'])               # P03 (m1 quá tải) ↔ việc của m1
    text = analysis_request(first)
    assert 'Cycle C1' in text and 'KHÔNG tự động bị loại' in text and '"rule":"P07"' in text.replace(' ', '')
    assert 'phải đọc lại' in text                                                   # ID liên quan chưa là bằng chứng


def test_related_context_is_bounded_ranked_and_excludes_unverified_results():
    alert = {'alert_id': 'a0', 'project_id': 'p1', 'rule': 'P01', 'subject_id': 'w1', 'evidence': {}}
    items = cycle_items()
    others = [{'alert_id': f'a{i}', 'project_id': 'p1', 'rule': 'P02', 'subject_id': f'x{i}', 'severity': 'LOW',
               'title': 't', 'evidence': {}, 'analysis_status': 'READY', 'analysis': {'answer': 'văn bản LLM'}}
              for i in range(1, 20)]
    others.append({'alert_id': 'b', 'project_id': 'p1', 'rule': 'P07', 'subject_id': 'w2', 'severity': 'LOW',
                   'title': 't', 'evidence': {}, 'analysis_status': 'STALE',
                   'analysis': {'claim': {'conclusion': 'ACTION_PLAN'}}})
    others.append({'alert_id': 'c', 'project_id': 'p2', 'rule': 'P01', 'subject_id': 'w9', 'severity': 'HIGH',
                   'title': 't', 'evidence': {}, 'analysis_status': 'READY', 'analysis': None})
    out = related_context(alert, others, items)
    assert len(out) == 8 and out[0]['subject_id'] == 'w2'                          # cùng Cycle/người lên đầu
    assert 'verified_analysis' not in out[0] and out[0]['analysis_status'] == 'STALE'   # STALE không là căn cứ
    assert all(r['subject_id'] != 'w9' for r in out)                               # dự án khác bị loại
    assert all('verified_analysis' not in r for r in out)                          # không claim → không tóm tắt


# ------------------------------------------------------------------ B3


def _ready_p01(s):
    s.publish('g1')
    s.svc.run_jobs()
    [a] = s.by_rule('P01')
    assert a['analysis_status'] == 'READY'
    return a['alert_id']


def test_action_plan_dependencies_cover_cited_items_target_and_named_people(svc):
    aid = _ready_p01(svc)
    deps = svc.alerts.dependencies(aid)
    assert set(deps['digests']) == {'WI:w1', 'WI:w3', 'MEMBER:m3', 'WORKLOAD:m3', 'EVIDENCE:w8', 'ROSTER'}


def _evidence_changed():
    items = cycle_items()
    items[-1]['title'] = 'Viết API thanh toán'                      # evidence F03 của m3 đổi nội dung
    return items, members()


def _staffing_changed():
    ms = members()
    ms[2]['eligible'] = False                                       # m3 không còn đủ điều kiện
    return cycle_items(), ms


def _workload_changed():
    items = cycle_items()
    items[5]['assignee_ids'] = ['m3']                               # m3 nhận thêm việc đang mở
    return items, members()


def _cited_item_changed():
    items = cycle_items()
    items[2]['priority'] = 'urgent'                                  # w3 (được dẫn trong phương án) đổi
    return items, members()


@pytest.mark.parametrize('mutate', [_evidence_changed, _staffing_changed, _workload_changed, _cited_item_changed])
def test_relevant_change_marks_action_plan_stale_and_requeues(svc, mutate):
    aid = _ready_p01(svc)
    svc.t += timedelta(minutes=5)
    stats = svc.publish('g2', *mutate())
    [a] = [x for x in svc.by_rule('P01') if x['alert_id'] == aid]
    assert stats['dependency_changed'] >= 1 and a['analysis_status'] == 'STALE'
    assert any(j['state'] == 'QUEUED' for j in svc.alerts.jobs(aid))


def test_unrelated_change_keeps_action_plan_ready(svc):
    aid = _ready_p01(svc)
    items = cycle_items()
    items[5]['title'] = 'Đổi tên việc của m2 ở Cycle khác'           # w7: không được dẫn, không thuộc người được nêu
    items[5]['description'] = 'mô tả mới'
    svc.t += timedelta(minutes=5)
    svc.publish('g2', items, members())
    [a] = [x for x in svc.by_rule('P01') if x['alert_id'] == aid]
    assert a['analysis_status'] == 'READY'
    assert [j['state'] for j in svc.alerts.jobs(aid)] == ['SUCCEEDED']


# ------------------------------------------------------------------ tắt phân tích AI tự động


def test_auto_analysis_off_detects_and_tracks_p06_but_calls_ai_only_on_request(tmp_path):
    s = Svc(tmp_path, auto=False)
    try:
        s.publish('g1')
        p01 = s.by_rule('P01')[0]
        assert p01['analysis_status'] == 'PENDING' and s.alerts.jobs(p01['alert_id']) == []   # không job tự động
        s.t = T0 + timedelta(hours=25)
        assert s.svc.run_jobs() == [] and s.seen == []                                      # không tốn token
        ok, code, _ = s.alerts.request_reanalysis(p01['alert_id'], s.t)                      # người dùng yêu cầu
        assert ok and code == 'QUEUED'
        s.svc.run_jobs()
        assert [a['rule'] for a in s.seen] == ['P01']                                        # đúng một cảnh báo
        # P06 vẫn chạy: dữ liệu liên quan đổi → STALE nhưng KHÔNG tự xếp lại job
        s.t += timedelta(minutes=5)
        s.publish('g2', *_staffing_changed())
        [a] = [x for x in s.by_rule('P01')]
        assert a['analysis_status'] == 'STALE'
        assert [j['state'] for j in s.alerts.jobs(a['alert_id'])] == ['SUCCEEDED']
        s.alerts.auto_analyze = True
        s.publish('g3', *_staffing_changed())
        assert s.alerts.get_group(a['alert_id'])['analysis_status'] == 'STALE'
        assert [j['state'] for j in s.alerts.jobs(a['alert_id'])] == ['SUCCEEDED']
        assert s.alerts.request_reanalysis(a['alert_id'], s.t)[1] == 'TOO_SOON'              # có giới hạn tần suất
        assert s.alerts.request_reanalysis(a['alert_id'], s.t + timedelta(minutes=11))[0]
    finally:
        s.alerts.close()


def test_runtime_flag_disables_auto_analysis(tmp_path, monkeypatch):
    from runtime.v3 import build_v3
    monkeypatch.setenv('TASKMATE_PROACTIVE_ENABLED', '1')
    monkeypatch.setenv('TASKMATE_PROACTIVE_AUTO_ANALYZE', '0')
    for name in ('TASKMATE_CACHE_ENABLED', 'TASKMATE_SYNC_ENABLED'):
        monkeypatch.delenv(name, raising=False)
    v3 = build_v3(data_dir=tmp_path, live_plane=None, project_ids=lambda: [], interactive_busy=lambda: False)
    try:
        assert v3.alerts.auto_analyze is False and v3.flags['proactive_auto_analyze'] is False
        assert v3.proactive_worker is not None                    # worker vẫn chạy cho job người dùng yêu cầu
    finally:
        v3.close()


def test_alert_card_explains_how_to_analyze_when_no_job():
    from ui.views.alerts import analysis_state
    st = analysis_state({'analysis_status': 'PENDING', 'analysis_job': None})
    assert st['label'] == 'Chưa phân tích' and 'Phân tích lại' in st['note']


# ------------------------------------------------------------------ Claude adapter


def test_claude_env_settings_validated():
    from agent.llm_anthropic import DEFAULT_MAX_TOKENS, env_settings
    assert env_settings({}) == {'max_tokens': DEFAULT_MAX_TOKENS, 'effort': None, 'prompt_cache': True}
    assert env_settings({'LLM_MAX_TOKENS': '8000', 'LLM_EFFORT': 'Medium', 'LLM_PROMPT_CACHE': 'off'}) == {
        'max_tokens': 8000, 'effort': 'medium', 'prompt_cache': False}
    for bad in ({'LLM_MAX_TOKENS': 'nhiều'}, {'LLM_MAX_TOKENS': '64000'}, {'LLM_MAX_TOKENS': '10'},
                {'LLM_EFFORT': 'turbo'}):
        with pytest.raises(ValueError):
            env_settings(bad)


def test_prompt_cache_marks_only_the_static_system_prompt_and_reports_cache_usage(monkeypatch):
    from agent.llm_anthropic import AnthropicLLM
    from agent.routing import ROUTER_SYSTEM_PROMPT
    from tests.agent_doubles import D
    from tests.test_agent_units import _ctx, _FakeClient, _Resp

    resp = _Resp(D('ANSWER_READ_ONLY', 'x', answer_text='ok'))
    resp.usage = type('U', (), {'input_tokens': 50, 'output_tokens': 7, 'cache_read_input_tokens': 4000,
                                'cache_creation_input_tokens': 0})()
    client = _FakeClient([resp])
    monkeypatch.setenv('LLM_PROVIDER', 'claude')                     # bí danh của anthropic
    monkeypatch.setenv('LLM_MAX_TOKENS', '12000')
    monkeypatch.setenv('LLM_EFFORT', 'medium')
    monkeypatch.delenv('LLM_PROMPT_CACHE', raising=False)
    llm = AnthropicLLM.from_settings(client=client)
    call = llm.route(_ctx())
    kw = client.messages.calls[0]
    assert kw['system'] == [{'type': 'text', 'text': ROUTER_SYSTEM_PROMPT, 'cache_control': {'type': 'ephemeral'}}]
    assert isinstance(kw['messages'][0]['content'], str)              # dữ liệu động (người dùng/dự án) không cache
    assert 'cache_control' not in json.dumps(kw['messages'])
    assert kw['max_tokens'] == 12000 and kw['output_config'] == {'effort': 'medium'}
    assert call.usage.cache_read_input_tokens == 4000 and call.usage.cache_creation_input_tokens == 0
