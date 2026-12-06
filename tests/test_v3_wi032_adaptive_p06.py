"""V3 WI-03.2 — Adaptive P06: dependency của phân tích nền (không LLM/Plane thật).

Analyzer giả trả kết quả READY với claim ĐÃ xác minh (dạng proactive/grounding.verify); phần kiểm chứng claim đã có
test riêng (test_v3_wi031_grounding.py). Ở đây kiểm: lưu dependency, phát hiện đổi, UNKNOWN, supersede, cooldown, restart.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone

import pytest

from proactive.service import ProactiveService
from proactive.store import COOLDOWN_S, AlertStore

T0 = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)


def wi(i, **kw):
    return {'work_item_id': f'w{i}', 'project_id': 'p1', 'title': f'Việc {i}', 'description': None,
            'assignee_ids': [], 'assignees_known': True, 'state_group': 'started', 'priority': 'medium',
            'due_date': None, 'cycle_id': None, 'updated_at': T0.isoformat(), **kw}


def mem(i, **kw):
    return {'member_id': f'm{i}', 'project_id': 'p1', 'eligible': True, 'status': 'active', **kw}


def base_items():
    return [wi(4),                                                        # P02: đích (chưa có người)
            wi(1, assignee_ids=['m1']),                                   # workload của candidate m1
            wi(2, assignee_ids=['m2']),                                   # việc của người khác
            wi(9, assignee_ids=['m1'], state_group='completed', title='Viết API báo cáo')]   # evidence F03 của m1


def base_members():
    return [mem(1), mem(2), mem(3)]


class FakeSync:
    """Snapshot đã publish theo generation (giống SyncStore.entities: generation không còn → ([], None))."""

    def __init__(self):
        self.gens: dict[str, dict[str, list]] = {}
        self.active: str | None = None

    def publish(self, gen, items, members):
        self.gens[gen] = {'WORK_ITEM': copy.deepcopy(items), 'MEMBER': copy.deepcopy(members)}
        self.active = gen

    def entities(self, ws, pid, kind, generation_id=None):
        gen = generation_id or self.active
        if gen not in self.gens:
            return [], None
        return copy.deepcopy(self.gens[gen][kind]), {'generation_id': gen, 'observed_at': T0}


STAFFING = {'conclusion': 'STAFFING_RECOMMENDATION', 'work_item_id': 'w4', 'recommendation_id': 'rec-1',
            'member_ids': ['m1'], 'candidates': [{'member_id': 'm1', 'display_name': 'M1', 'rank': 1,
                                                  'fit_level': 'HIGH', 'evidence': ['w9']}],
            'f03_data_complete': True, 'f03_limitations': []}


class Env:
    def __init__(self, tmp_path, claim=STAFFING, during=None):
        self.path = tmp_path / 'alerts.sqlite3'
        self.alerts = AlertStore(self.path)
        self.sync = FakeSync()
        self.t = T0
        self.during = during
        self.claim = claim
        self.svc = self._service()

    def _service(self):
        return ProactiveService(self.alerts, self.sync, workspace='ws', now=lambda: self.t, analyzer=self._analyze)

    def _analyze(self, alert):
        if self.during:
            self.during(self)
        return {'status': 'READY', 'answer': 'x', 'conclusion': self.claim['conclusion'], 'claim': self.claim,
                'evidence_refs': ['w4', 'rec-1', 'w9']}

    def publish(self, gen, items=None, members=None):
        self.sync.publish(gen, items or base_items(), members or base_members())
        return self.svc.on_snapshot_published('p1', gen)

    def alert(self):
        [a] = [x for x in self.alerts.list_alerts('ws', ['p1'], 'u', status='OPEN') if x['rule'] == 'P02'] or [None]
        return a

    def ready(self):
        """Snapshot g1 → alert P02 → qua grace 24h → phân tích READY có dependency."""
        self.publish('g1')
        self.t = T0 + timedelta(hours=24)
        out = self.svc.run_jobs()
        assert out == [{'alert_id': self.alert()['alert_id'], 'state': 'SUCCEEDED'}]
        assert self.alert()['analysis_status'] == 'READY'
        return self.alert()['alert_id']

    def jobs(self, aid):
        return self.alerts.jobs(aid)


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.alerts.close()


def changed(items=None, members=None):
    return items if items is not None else base_items(), members if members is not None else base_members()


def test_dependencies_recorded_from_verified_claim(env):
    aid = env.ready()
    deps = env.alerts.dependencies(aid)
    assert set(deps['digests']) == {'WI:w4', 'ROSTER', 'MEMBER:m1', 'WORKLOAD:m1', 'EVIDENCE:w9'}
    assert deps['generation_id'] == 'g1'


# ------------------------------------------------------------------ 1–3. dependency liên quan đổi → STALE + enqueue


def _workload_changed():
    items = base_items()
    items[2]['assignee_ids'] = ['m1']                                    # w2 chuyển sang m1: workload m1 tăng
    return items, base_members()


def _candidate_ineligible():
    members = base_members()
    members[0]['eligible'] = False
    return base_items(), members


def _evidence_changed():
    items = base_items()
    items[3]['title'] = 'Viết API thanh toán'                            # evidence w9 đổi nội dung
    return items, base_members()


@pytest.mark.parametrize('mutate', [_workload_changed, _candidate_ineligible, _evidence_changed])
def test_relevant_dependency_change_marks_stale_and_enqueues(env, mutate):
    aid = env.ready()
    before_fp = env.alert()['fingerprint']
    env.t += timedelta(minutes=5)
    stats = env.publish('g2', *mutate())
    a = env.alert()
    assert a['fingerprint'] == before_fp                                 # Work Item đích không đổi
    assert stats['dependency_changed'] == 1 and a['analysis_status'] == 'STALE'
    assert a['analysis']['conclusion'] == 'STAFFING_RECOMMENDATION'      # kết quả cũ giữ để tham khảo, đánh STALE
    [job] = env.jobs(aid)                                                # cùng dòng job, không tạo trùng
    assert job['state'] == 'QUEUED'
    assert datetime.fromisoformat(job['next_attempt_at']) >= T0 + timedelta(hours=24, seconds=COOLDOWN_S)
    assert env.alerts.dependencies(aid) is None                          # căn cứ cũ hết hiệu lực


# ------------------------------------------------------------------ 4. dữ liệu không liên quan


def test_unrelated_change_does_not_enqueue(env):
    aid = env.ready()
    items = base_items()
    items[0]['updated_at'] = (T0 + timedelta(hours=1)).isoformat()      # chỉ updated_at/description của đích
    items[0]['description'] = 'mô tả mới'
    items[2]['title'] = 'Việc 2 đổi tên'                                 # việc của người khác
    items.append(wi(10, assignee_ids=['m2']))                            # việc mới không liên quan candidate
    env.t += timedelta(minutes=5)
    stats = env.publish('g2', items)
    assert stats['dependency_changed'] == 0 and stats['dependency_unknown'] == 0
    assert env.alert()['analysis_status'] == 'READY' and [j['state'] for j in env.jobs(aid)] == ['SUCCEEDED']


# ------------------------------------------------------------------ 5. UNKNOWN


def test_unknown_keeps_alert_marks_untrusted_then_recovers(env):
    aid = env.ready()
    items = base_items()
    items[2].update(assignee_ids=[], assignees_known=False)              # việc đang mở chưa rõ người → workload ?
    env.t += timedelta(minutes=5)
    stats = env.publish('g2', items)
    a = env.alert()
    assert stats['dependency_unknown'] == 1
    assert a['status'] == 'OPEN' and a['analysis_status'] == 'STALE'     # giữ cảnh báo, phân tích không còn tin
    assert [j['state'] for j in env.jobs(aid)] == ['SUCCEEDED']          # không phân tích lại trên dữ liệu thiếu
    env.publish('g3')                                                    # dữ liệu trở lại y hệt căn cứ
    assert env.alert()['analysis_status'] == 'READY'
    env.publish('g4', *_workload_changed())                              # sau đó đổi thật → phân tích lại
    assert env.alert()['analysis_status'] == 'STALE' and env.jobs(aid)[0]['state'] == 'QUEUED'


def test_unknown_target_does_not_resolve_alert(env):
    env.ready()
    items = base_items()
    items[0].update(state_group=None)                                    # đích không rõ trạng thái
    env.publish('g2', items)
    a = env.alert()
    assert a is not None and a['status'] == 'OPEN' and a['analysis_status'] == 'STALE'


# ------------------------------------------------------------------ 6. job đang chạy bị supersede


def test_running_job_superseded_when_dependency_changes(tmp_path):
    def during(e):                                                       # snapshot mới publish trong lúc Agent chạy
        e.sync.publish('g2', *_workload_changed())
    e = Env(tmp_path, during=during)
    try:
        e.publish('g1')
        e.t = T0 + timedelta(hours=24)
        aid = e.alert()['alert_id']
        out = e.svc.run_jobs()
        assert out == [{'alert_id': aid, 'state': 'REQUEUED'}]
        a = e.alert()
        assert a['analysis_status'] == 'PENDING' and a['analysis'] is None   # kết quả dựa trên dữ liệu cũ không ghi
        [job] = e.jobs(aid)
        assert job['state'] == 'QUEUED' and job['attempts'] == 0
        assert e.alerts.claim_job(e.t) is None                              # cooldown tính từ lần chạy vừa rồi
        e.during = None
        e.t += timedelta(seconds=COOLDOWN_S)
        assert e.svc.run_jobs() == [{'alert_id': aid, 'state': 'SUCCEEDED'}]
        assert e.alerts.dependencies(aid)['generation_id'] == 'g2'
    finally:
        e.alerts.close()


def test_reanalysis_superseded_when_snapshot_published_mid_run(env):
    """Phân tích lại đang chạy; sync publish snapshot mới (callback thật) làm đổi căn cứ → kết quả không ghi đè."""
    aid = env.ready()
    first = env.alert()['analysis']
    env.publish('g2', *_workload_changed())                              # STALE + QUEUED
    env.t += timedelta(seconds=COOLDOWN_S)

    def during(e):
        e.publish('g3', *_candidate_ineligible())                        # sync thread publish + check dependency
    env.during = during
    assert env.svc.run_jobs() == [{'alert_id': aid, 'state': 'REQUEUED'}]
    a = env.alert()
    assert a['analysis_status'] == 'STALE' and a['analysis'] == first    # kết quả cũ không bị kết quả mới-sai đè
    [job] = env.jobs(aid)
    assert job['state'] == 'QUEUED' and env.alerts.claim_job(env.t) is None   # cooldown tính từ lần chạy này


# ------------------------------------------------------------------ 7. không job trùng / không bypass cooldown


def test_no_duplicate_job_and_cooldown_respected(env):
    aid = env.ready()
    env.t += timedelta(minutes=1)
    env.publish('g2', *_workload_changed())
    env.publish('g3', *_candidate_ineligible())                          # đổi tiếp khi job đã chờ
    env.publish('g4', *_evidence_changed())
    jobs = env.jobs(aid)
    assert len(jobs) == 1 and jobs[0]['state'] == 'QUEUED'
    assert env.alerts.claim_job(env.t) is None
    assert env.alerts.claim_job(T0 + timedelta(hours=24, seconds=COOLDOWN_S - 1)) is None
    assert env.alerts.claim_job(T0 + timedelta(hours=24, seconds=COOLDOWN_S)) is not None


def test_p02_grace_still_applies_to_dependency_requeue(tmp_path):
    e = Env(tmp_path)
    try:
        e.publish('g1')
        aid = e.alert()['alert_id']
        job = e.alerts.claim_job(T0 + timedelta(hours=24))
        e.alerts.complete_job(job, {'status': 'READY', 'claim': STAFFING}, T0 + timedelta(hours=24),
                              dependencies={'digests': {'WORKLOAD:m1': 'old'}, 'generation_id': 'g1'})
        e.t = T0 + timedelta(hours=24, minutes=1)
        e.publish('g2')
        [j] = e.jobs(aid)
        assert datetime.fromisoformat(j['next_attempt_at']) >= T0 + timedelta(hours=24, seconds=COOLDOWN_S)
    finally:
        e.alerts.close()


# ------------------------------------------------------------------ 8. restart


def test_restart_keeps_dependencies_and_status(tmp_path):
    e = Env(tmp_path)
    aid = e.ready()
    deps = e.alerts.dependencies(aid)
    e.alerts.close()
    e.alerts = AlertStore(e.path)                                        # process khởi động lại
    e.svc = e._service()
    assert e.alerts.dependencies(aid) == deps and e.alert()['analysis_status'] == 'READY'
    stats = e.publish('g2', *_candidate_ineligible())
    assert stats['dependency_changed'] == 1 and e.alert()['analysis_status'] == 'STALE'
    e.alerts.close()


def test_legacy_db_without_dependency_table_migrates(tmp_path):
    path = tmp_path / 'old.sqlite3'
    s = AlertStore(path)
    with s._tx() as c:
        c.execute('DROP TABLE analysis_dependencies')                    # DB tạo trước WI-03.2
    s.close()
    s = AlertStore(path)
    assert s.dependency_watch('ws', 'p1') == []
    s.close()


# ------------------------------------------------------------------ bổ sung: P02 NO_ACTION_NEEDED + assignees_known


def test_p02_no_action_not_confirmed_when_assignees_unknown():
    from types import SimpleNamespace as NS

    from proactive.grounding import verify
    rec = NS(kind='WORK_ITEM', source_id='w4', project_id='p1', name='Việc 4',
             attrs={'assignee_ids': ['m1'], 'assignees_known': False, 'state_group': 'started'})
    state = NS(observed_records={'x': rec}, tool_calls=[], observations=[], item_recommendations={},
               item_recommendation_titles={}, recommendation=None, run_id='r1')
    claim = {'conclusion': 'NO_ACTION_NEEDED', 'work_item_id': 'w4', 'evidence_refs': ['w4']}
    alert = {'rule': 'P02', 'subject_id': 'w4', 'project_id': 'p1'}
    assert verify(alert, state, claim)[2] == ['CONDITION_NOT_CLEARED']
    rec.attrs['assignees_known'] = True
    assert verify(alert, state, claim)[2] == []
