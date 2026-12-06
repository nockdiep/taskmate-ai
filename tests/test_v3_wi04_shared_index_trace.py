"""V3 WI-04 — Shared F03 Index & Background Agent Trace (offline: Plane MOCK/giả, LLM giả, embedder giả)."""
from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import timedelta

import pytest

from observability.store import TraceStore
from proactive.service import AgentAnalyzer, ProactiveService
from proactive.store import COOLDOWN_S, AlertStore
from runtime.f03_index import SharedLiveIndex
from runtime.proactive_trace import GROUNDING_TOOL, ProactiveTrace
from shared.models import Intent, RecommendAssigneesInput, WorkItemDraft
from tests.agent_doubles import D, FakeClock, FakePlaneRead, PolicyLLM, T

# ================================================================== 1. Shared F03 index


class CountingIndex:
    created = 0

    def __init__(self, index_dir, *, semantic=True):
        time.sleep(0.05)                                   # mở rộng cửa sổ race
        type(self).created += 1
        self.index_dir, self.semantic, self.warm, self.waited = index_dir, semantic, 0, 0

    def warm_up(self):
        self.warm += 1

    def wait_background(self, timeout=0):
        self.waited += 1
        return True


def test_concurrent_get_builds_one_index_per_dir(tmp_path):
    CountingIndex.created = 0
    owner = SharedLiveIndex(CountingIndex)
    got, barrier = [], threading.Barrier(8)

    def worker():
        barrier.wait()
        got.append(owner.get(tmp_path / 'f03', semantic=False))
    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert CountingIndex.created == 1 and len({id(x) for x in got}) == 1 and got[0].warm == 1
    other = owner.get(tmp_path / 'khac', semantic=False)
    assert other is not got[0] and owner.created == 2


def test_close_waits_background_and_blocks_new_get(tmp_path):
    owner = SharedLiveIndex(CountingIndex)
    idx = owner.get(tmp_path / 'f03')
    assert owner.close() is True and idx.waited == 1
    assert owner.close() is True                            # idempotent
    with pytest.raises(RuntimeError, match='F03_INDEX_CLOSED'):
        owner.get(tmp_path / 'f03')


def test_close_reports_worker_still_running(tmp_path):
    from tests.test_f03_stage_b_index import FakeEmbedder
    from f03.index_sync import LiveIndex
    gate = threading.Event()
    owner = SharedLiveIndex(lambda d, semantic: LiveIndex(d, embedder=FakeEmbedder(ready=False, gate=gate),
                                                          semantic=semantic))
    owner.get(tmp_path / 'f03')                             # warm_up → worker nền đang chờ gate
    assert owner.close(timeout=0.05) is False
    gate.set()


def _f03_env(monkeypatch, tmp_path):
    monkeypatch.setenv('TASKMATE_F03', 'on')
    monkeypatch.setenv('TASKMATE_F03_INDEX', 'on')
    monkeypatch.setenv('TASKMATE_F03_SEMANTIC', 'off')      # không tải model trong test
    monkeypatch.setenv('TASKMATE_F03_INDEX_DIR', str(tmp_path / 'f03'))
    monkeypatch.delenv('TASKMATE_F03_SKILL_DB', raising=False)


def test_factory_shares_index_but_not_adapter_state(monkeypatch, tmp_path):
    from ui.agent_backend import f03_factory_from_env
    _f03_env(monkeypatch, tmp_path)
    owner = SharedLiveIndex()
    factory = f03_factory_from_env(owner)
    reactive, background = factory(object()), factory(object())
    assert reactive is not background
    assert reactive._live_index is background._live_index and owner.created == 1
    # Không chia sẻ cache Plane (run+actor), chẩn đoán hay khóa của adapter.
    assert reactive._cache is not background._cache and reactive._diagnostics is not background._diagnostics
    reactive._cache[('run-a:actor-a', 'p1')] = ('store', 0.0)
    assert background._cache == {}
    legacy = f03_factory_from_env()                         # không owner → hành vi cũ (index riêng)
    assert legacy(object())._live_index is not reactive._live_index
    owner.close()


def test_shared_index_keeps_project_isolation_across_two_agents(tmp_path):
    """Hai adapter (reactive / nền) dùng CHUNG LiveIndex; dữ liệu P2 không bao giờ thành evidence của P và ngược lại."""
    from f03.agent_adapter import F03RecommenderAdapter
    from f03.index_sync import LiveIndex
    from tests.test_f03_stage_b_index import M1, P, P2, FakeEmbedder, FakePlane, _plane, wid
    owner = SharedLiveIndex(lambda d, semantic: LiveIndex(d, embedder=FakeEmbedder(), semantic=semantic))
    shared = owner.get(tmp_path / 'f03')
    plane_p = _plane()
    plane_p2 = FakePlane(project_id=P2)
    plane_p2.add(11, 'User Login & Authentication v2', 'JWT login', [M1])   # cùng member, cùng chủ đề, KHÁC project
    plane_p2.add(12, 'Login OAuth', 'đăng nhập', [M1])
    a = F03RecommenderAdapter(plane=plane_p, llm_mode='mock', live_index=shared)
    b = F03RecommenderAdapter(plane=plane_p2, llm_mode='mock', live_index=shared)

    def ask(adapter, pid):
        req = RecommendAssigneesInput(action_id=str(uuid.uuid4()), project_id=pid, request_id=str(uuid.uuid4()),
                                      work_item_draft=WorkItemDraft(title='Đăng nhập JWT', description='login'))
        res = adapter.recommend_assignees(req, timeout_s=30)
        assert res.status in ('SUCCESS', 'INCOMPLETE'), res.error_code
        return {e for c in res.data.candidates for e in c.evidence_work_item_ids}
    ev_p, ev_p2 = ask(a, P), ask(b, P2)
    p_ids, p2_ids = set(plane_p.items), {wid(11), wid(12)}
    assert ev_p <= p_ids and not (ev_p & p2_ids)
    assert ev_p2 <= p2_ids and not (ev_p2 & p_ids)
    assert ev_p and ev_p2                                    # thực sự có evidence (không pass rỗng)
    owner.close()


# ================================================================== 2. Background Agent trace


def _policy(ctx):
    if not ctx.observations:
        return T('get_work_item', 'kiểm chứng đối tượng', project_id='proj-web', work_item_id='wi-103')
    return D('ANSWER_READ_ONLY', 'kết luận', intent=Intent.READ_ONLY, answer_text=(
        'Dữ kiện: wi-103.\n```json\n{"conclusion": "INSUFFICIENT_EVIDENCE", "work_item_id": "wi-103", '
        '"evidence_refs": ["wi-103"]}\n```'))


def _analyzer(store, policy=_policy):
    from agent.graph import AgentDeps
    from agent.runner import AgentRunner
    from agent.state import AgentLimits
    clock = FakeClock()
    trace = ProactiveTrace(store)

    def runner():
        return AgentRunner(AgentDeps(plane=FakePlaneRead(clock), llm=PolicyLLM(policy), clock=clock,
                                     limits=AgentLimits(read_only=True)), trace_sink=trace)
    return AgentAnalyzer(runner, trace=trace)


ALERT = {'alert_id': 'alert-0001', 'fingerprint': 'f' * 64, 'rule': 'P02', 'subject_id': 'wi-103',
         'project_id': 'proj-web', 'evidence': {'evidence': {'assignee_ids': []}}}


def test_background_run_writes_real_agent_trace_and_grounding():
    store = TraceStore(':memory:')
    result = _analyzer(store)(ALERT)
    assert result['status'] == 'READY'
    events = store.events_by_trace(result['trace_id'])
    types = [e.event_type.value for e in events]
    for t in ('agent.run.started', 'agent.step', 'agent.tool.called', 'agent.tool.result', 'agent.llm.usage',
              'agent.run.finished'):
        assert t in types, t                                 # trace thực tế, không chỉ trace_id
    expected_thread = (
        f"proactive:{ALERT['alert_id']}:"
        f"{ALERT['fingerprint']}:"
        f"{ALERT.get('analysis_generation') or ''}"
)

    assert {e.thread_id for e in events} == {
        expected_thread
}
    assert len({e.run_id for e in events}) == 1
    tool = next(e for e in events if e.event_type.value == 'agent.tool.result')
    assert tool.payload['tool_contract'] == 'get_work_item' and 'wi-103' in tool.payload['source_ids']
    usage = next(e for e in events if e.event_type.value == 'agent.llm.usage')
    assert usage.payload['input_tokens'] > 0 and usage.payload['latency_ms'] >= 0
    [grounding] = [e for e in events if e.payload.get('selected_tool') == GROUNDING_TOOL]
    assert 'READY' in grounding.payload['decision_summary'] and ALERT['alert_id'] in grounding.payload['decision_summary']
    [audit] = store.audits(action_id=ALERT['alert_id'])
    assert audit.event_type == 'proactive.analysis' and audit.result == 'READY:INSUFFICIENT_EVIDENCE'
    assert store.event_by_id(audit.event_id).trace_id == result['trace_id']   # alert → trace nối được
    store.close()


def test_background_failure_records_grounding_errors():
    def bad(ctx):
        if not ctx.observations:
            return T('get_work_item', project_id='proj-web', work_item_id='wi-103')
        return D('ANSWER_READ_ONLY', 'x', intent=Intent.READ_ONLY, answer_text=(
            '```json\n{"conclusion": "STAFFING_RECOMMENDATION", "work_item_id": "wi-103", "member_id": "mem-linh", '
            '"recommendation_id": "rec-gia", "evidence_refs": ["wi-103"]}\n```'))
    store = TraceStore(':memory:')
    result = _analyzer(store, bad)(ALERT)
    assert result['status'] == 'FAILED'
    [audit] = store.audits(action_id=ALERT['alert_id'])
    assert audit.result == 'FAILED:UNGROUNDED_CLAIM:F03_MISSING'
    step = store.event_by_id(audit.event_id)
    assert step.payload['error'] == 'UNGROUNDED_CLAIM,F03_MISSING'
    store.close()


def test_trace_contains_no_secrets_or_answer_text(monkeypatch):
    monkeypatch.setenv('LLM_API_KEY', 'sk-test-SECRET-123')
    store = TraceStore(':memory:')
    result = _analyzer(store)(ALERT)
    blob = json.dumps([e.model_dump(mode='json') for e in store.events_by_trace(result['trace_id'])]
                      + [a.model_dump(mode='json') for a in store.audits(action_id=ALERT['alert_id'])],
                      ensure_ascii=False)
    assert 'sk-test-SECRET' not in blob and 'Dữ kiện: wi-103' not in blob and 'Viết tài liệu' not in blob
    store.close()


def test_unbound_or_broken_trace_never_breaks_job():
    assert _analyzer(None)(ALERT)['status'] == 'READY'      # chưa bind store → bỏ qua

    class Broken:
        def insert_event(self, *_):
            raise RuntimeError('disk full')

        def insert_audit(self, *_):
            raise RuntimeError('disk full')
    assert _analyzer(Broken())(ALERT)['status'] == 'READY'


# ================================================================== 3. P06 trace


def test_p06_dependency_change_and_requeue_are_audited(tmp_path):
    from tests.test_v3_wi032_adaptive_p06 import Env, _candidate_ineligible, _workload_changed
    store = TraceStore(':memory:')
    e = Env(tmp_path)
    try:
        e.svc.trace = ProactiveTrace(store)
        aid = e.ready()
        e.publish('g2', *_workload_changed())                # CHANGED → STALE + enqueue
        e.t += timedelta(seconds=COOLDOWN_S)

        def during(env):
            env.publish('g3', *_candidate_ineligible())      # căn cứ đổi trong lúc chạy → requeue
        e.during = during
        assert e.svc.run_jobs() == [{'alert_id': aid, 'state': 'REQUEUED'}]
        audits = [(a.event_type, a.result) for a in store.audits(action_id=aid)]
        assert ('proactive.p06.dependency', 'CHANGED:STALE_REQUEUED') in audits
        assert ('proactive.job', 'REQUEUED:BASIS_CHANGED_DURING_RUN') in audits
        dep = next(a for a in store.audits(action_id=aid) if a.event_type == 'proactive.p06.dependency')
        assert dep.before_fingerprint and dep.after_fingerprint and dep.before_fingerprint != dep.after_fingerprint
    finally:
        e.alerts.close()
        store.close()


# ================================================================== 4. wiring thật (AgentBackend.from_env)


@pytest.fixture
def wired(monkeypatch, tmp_path):
    import agent.llm_factory as llm_factory
    from proactive.service import ProactiveWorker
    from sync.service import SyncWorker
    from ui.agent_backend import AgentBackend
    for f in ('TASKMATE_SYNC_ENABLED', 'TASKMATE_PLANNING_ENABLED', 'TASKMATE_WORKSPACE_MODE', 'TASKMATE_PLANE_MODE',
              'TASKMATE_UI_ACTORS_FILE'):
        monkeypatch.delenv(f, raising=False)
    monkeypatch.setenv('TASKMATE_CACHE_ENABLED', '1')
    monkeypatch.setenv('TASKMATE_PROACTIVE_ENABLED', '1')
    monkeypatch.setenv('TASKMATE_PROACTIVE_AUTO_ANALYZE', '1')   # cô lập khỏi .env (có thể đặt 0 để tiết kiệm token)
    monkeypatch.setenv('TASKMATE_UI_DATA_DIR', str(tmp_path / 'ui'))
    _f03_env(monkeypatch, tmp_path)
    monkeypatch.setattr(llm_factory, 'llm_configured', lambda: True)     # LLM giả: không key, không API thật
    monkeypatch.setattr(llm_factory, 'make_agent_llm', lambda: PolicyLLM(_policy))
    monkeypatch.setattr(ProactiveWorker, 'start', lambda self: None)     # test tự gọi run_jobs (không race thread)
    monkeypatch.setattr(SyncWorker, 'start', lambda self: None)
    built = []
    real_init = SharedLiveIndex.__init__

    def tracking(self, *a, **k):
        real_init(self, *a, **k)
        built.append(self)
    monkeypatch.setattr(SharedLiveIndex, '__init__', tracking)
    b = AgentBackend.from_env()
    yield b, built
    b.close()


def test_from_env_reactive_and_background_share_one_index(wired):
    b, built = wired
    [owner] = built
    reactive = b.runtime.runner.deps.recommender
    assert owner.created == 1                                # reactive dựng lúc build_runtime (như trước)
    background = b.v3.proactive.analyzer._factory()          # Agent nền dựng LAZY ở job đầu tiên
    assert background.deps.recommender is not reactive
    assert background.deps.recommender._live_index is reactive._live_index and owner.created == 1
    assert background.sink is not None and b.runtime.runner.sink is not background.sink


def test_from_env_background_job_writes_trace_to_runtime_store(wired):
    b, _ = wired
    from proactive.detectors import Finding
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    b.v3.alerts.upsert_findings(b.v3.workspace, 'proj-web', 'g1',
                                [Finding('P07', 'wi-103', 'LOW', 't', {}, ('wi-103',), 'fp-wi04')], now)
    out = b.v3.proactive.run_jobs()
    assert out and out[0]['state'] == 'SUCCEEDED', out
    alert = b.v3.alerts.get(out[0]['alert_id'])
    trace_id = alert['analysis']['trace_id']
    events = b.runtime.trace_store.events_by_trace(trace_id)
    assert any(e.event_type.value == 'agent.tool.result' for e in events)
    assert all(e.thread_id.startswith('proactive:') for e in events)
    assert [a.event_type for a in b.runtime.trace_store.audits(action_id=alert['alert_id'])] == ['proactive.analysis']


def test_close_releases_shared_index(wired):
    b, built = wired
    [owner] = built
    b.close()
    assert owner.closed


def test_malformed_trace_input_is_swallowed():
    from types import SimpleNamespace as NS

    class Store:
        def insert_event(self, e):
            raise AssertionError('không được ghi event sai schema')

        def insert_audit(self, a):
            pass
    bad = NS(trace_id='khong-phai-uuid', run_id='x', reasoning_steps='oops', thread_id=None)
    ProactiveTrace(Store()).analysis(ALERT, bad, {'status': 'READY'}, duration_ms=-5)   # không ném lỗi
