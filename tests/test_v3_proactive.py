"""V3.2 §3/§7/§8 — detector, alert/job store (P06 adaptive), Agent nền READ-only (LLM/Plane giả)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agent.graph import AgentDeps
from agent.runner import AgentRunner
from agent.state import AgentLimits
from proactive.detectors import Finding, detect, fingerprint
from proactive.service import AgentAnalyzer, ProactiveService, analysis_request
from proactive.store import COOLDOWN_S, AlertStore
from shared.models import Intent
from sync.service import SyncService
from sync.store import SyncStore
from tests.agent_doubles import D, FakeClock, FakePlaneRead, FakeRecommender, PolicyLLM, T

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)   # 10:00 giờ VN


def wi(i, **kw):
    base = {'work_item_id': f'w{i}', 'project_id': 'p1', 'title': f'Việc {i}', 'description': None,
            'assignee_ids': ['m1'], 'state_group': 'started', 'priority': 'medium', 'due_date': None,
            'updated_at': NOW.isoformat()}
    return {**base, **kw}


def mem(i, **kw):
    return {'member_id': f'm{i}', 'project_id': 'p1', 'eligible': True, 'status': 'active', **kw}


def rules(findings):
    return sorted((f.rule, f.subject_id) for f in findings)


def test_detectors_p01_p02_p07_and_abstain_rules():
    items = [wi(1, due_date='2026-11-30'),                            # quá hạn
             wi(2, due_date='2026-12-03'),                            # trong 2 ngày
             wi(3, due_date='2026-12-20'),                            # còn xa
             wi(4, assignee_ids=[]),                                  # chưa gán
             wi(5, assignee_ids=[], state_group='completed', due_date='2026-11-01'),   # đã xong: bỏ qua
             wi(6, assignee_ids=[], state_group=None, due_date='2026-11-01'),          # thiếu state_group: abstain
             wi(7, updated_at=(NOW - timedelta(days=9)).isoformat()),               # đình trệ
             wi(8, assignee_ids=None)]                                # assignee chưa xác nhận → không P02
    got = rules(detect(items, [mem(1)], now=NOW))
    assert got == [('P01', 'w1'), ('P01', 'w2'), ('P02', 'w4'), ('P07', 'w7')]
    sev = {f.subject_id: f.severity for f in detect(items, [mem(1)], now=NOW) if f.rule == 'P01'}
    assert sev == {'w1': 'HIGH', 'w2': 'MEDIUM'}


def test_detector_p03_workload_gap_and_no_false_alert():
    members = [mem(i) for i in range(1, 5)]
    balanced = [wi(i, assignee_ids=[f'm{1 + i % 4}']) for i in range(8)]
    assert [f for f in detect(balanced, members, now=NOW) if f.rule == 'P03'] == []   # INT06: không cảnh báo giả
    skewed = [wi(i, assignee_ids=['m1']) for i in range(5)] + [wi(10, assignee_ids=['m2'])]
    p03 = [f for f in detect(skewed, members, now=NOW) if f.rule == 'P03']
    assert len(p03) == 1 and p03[0].evidence['max_member_id'] == 'm1' and p03[0].evidence['max_open'] == 5
    assert [f for f in detect(skewed, members[:2], now=NOW) if f.rule == 'P03'] == []  # <3 thành viên


def test_fingerprint_ignores_fetch_time_and_changes_with_business_fields():
    a = detect([wi(4, assignee_ids=[])], [mem(1)], now=NOW)[0]
    b = detect([wi(4, assignee_ids=[], updated_at='2026-12-01T09:00:00Z')], [mem(1)], now=NOW + timedelta(hours=2))[0]
    c = detect([wi(4, assignee_ids=[], priority='urgent')], [mem(1)], now=NOW)[0]
    assert a.fingerprint == b.fingerprint != c.fingerprint


@pytest.fixture
def alerts(tmp_path):
    s = AlertStore(tmp_path / 'alerts.sqlite3')
    yield s
    s.close()


def F(subject='w4', fp='fp1', rule='P02'):
    return Finding(rule, subject, 'MEDIUM', 'Chưa có người phụ trách', {'x': 1}, (subject,), fp)


def test_alert_dedup_p06_adaptive_resolve_and_cooldown(alerts):
    s = alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW - timedelta(hours=24))
    assert s == {'new': 1, 'changed': 0, 'unchanged': 0, 'resolved': 0}
    aid = alerts.list_alerts('ws', ['p1'], 'm1')[0]['alert_id']
    assert alerts.upsert_findings('ws', 'p1', 'g2', [F()], NOW)['unchanged'] == 1     # cùng fingerprint: không job mới
    assert len(alerts.jobs(aid)) == 1
    job = alerts.claim_job(NOW)
    assert alerts.complete_job(job, {'status': 'READY', 'answer': 'ok'}, NOW)
    assert alerts.get(aid)['analysis_status'] == 'READY'
    later = NOW + timedelta(minutes=5)
    assert alerts.upsert_findings('ws', 'p1', 'g3', [F(fp='fp2')], later)['changed'] == 1   # P06
    a = alerts.get(aid)
    assert a['analysis_status'] == 'STALE' and a['analysis']['answer'] == 'ok'           # kết quả cũ đánh STALE
    jobs = alerts.jobs(aid)
    assert len(jobs) == 2 and jobs[1]['fingerprint'] == 'fp2'
    assert datetime.fromisoformat(jobs[1]['next_attempt_at']) >= NOW + timedelta(seconds=COOLDOWN_S)  # cooldown
    assert alerts.claim_job(later) is None
    assert alerts.upsert_findings('ws', 'p1', 'g4', [], later)['resolved'] == 1          # snapshot đầy đủ: hết điều kiện
    assert alerts.get(aid)['status'] == 'RESOLVED' and alerts.list_alerts('ws', ['p1'], 'm1') == []


def test_job_fencing_superseded_result_not_published_and_retry_limit(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW - timedelta(hours=24))
    job = alerts.claim_job(NOW)
    assert alerts.claim_job(NOW) is None                                                 # 1 job đồng thời
    alerts.upsert_findings('ws', 'p1', 'g2', [F(fp='fp2')], NOW)                         # dữ liệu đổi giữa chừng
    assert alerts.complete_job(job, {'status': 'READY'}, NOW) is False                   # job cũ không ghi đè
    assert alerts.get(job['alert_id'])['analysis_status'] == 'PENDING'
    t = NOW + timedelta(seconds=COOLDOWN_S + 1)
    j2 = alerts.claim_job(t)
    assert j2['fingerprint'] == 'fp2' and alerts.fail_job(j2, 'TIMEOUT', t, retry_after_s=0) == 'RETRY_WAIT'
    j3 = alerts.claim_job(t)
    assert j3['attempts'] == 2 and alerts.fail_job(j3, 'TIMEOUT', t) == 'FAILED'
    assert alerts.get(j3['alert_id'])['analysis_status'] == 'FAILED'
    stale = dict(j3, fencing_token=j3['fencing_token'] - 1)
    assert alerts.complete_job(stale, {'status': 'READY'}, t) is False                   # token cũ bị chặn


def test_user_state_is_per_member(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW)
    aid = alerts.list_alerts('ws', ['p1'], 'm1')[0]['alert_id']
    alerts.mark(aid, 'm1', NOW, dismiss=True)
    assert alerts.list_alerts('ws', ['p1'], 'm1') == []
    assert len(alerts.list_alerts('ws', ['p1'], 'm2')) == 1                              # người khác vẫn thấy
    assert alerts.list_alerts('ws', ['p2'], 'm2') == []                                  # ngoài scope → không thấy


# ------------------------------------------------------------------ Agent nền READ-only, cùng lõi LangGraph


def _bg_runner(policy, clock):
    deps = AgentDeps(plane=FakePlaneRead(clock), llm=PolicyLLM(policy), clock=clock, recommender=FakeRecommender(clock),
                     limits=AgentLimits(read_only=True))
    return AgentRunner(deps)


def _policy(call_f03: bool):
    """LLM giả phản ứng theo quan sát: đọc Work Item, rồi TỰ quyết có gọi F03 hay không (không hardcode)."""
    def policy(ctx):
        tools = [o['tool'] for o in ctx.observations]
        if 'search_work_items' not in tools:
            return T('search_work_items', 'kiểm chứng dữ liệu', project_id='proj-web')
        if call_f03 and 'recommend_assignees' not in tools:
            return D('BUILD_PROPOSAL', 'thử tạo', intent=Intent.CHAT_TO_WORK, project_id='proj-web',
                     proposal={'assignment_resolution': 'UNASSIGNED', 'f03_skip_reason': 'F03_UNAVAILABLE'}) \
                if 'READ_ONLY_ENTRYPOINT' not in ' '.join(ctx.guard_feedback) else \
                T('recommend_assignees', 'so sánh ứng viên', project_id='proj-web', title='API quên mật khẩu')
        return D('ANSWER_READ_ONLY', 'kết luận', intent=Intent.READ_ONLY,
                 answer_text='Dữ kiện: wi-101 chưa có người phụ trách. Suy luận: cần phân công. Khuyến nghị: xem xét.\n'
                             '```json\n{"conclusion": "OTHER_RECOMMENDATION", "work_item_id": "wi-101", '
                             '"evidence_refs": ["wi-101"]}\n```')   # WI-03.1: kết luận có cấu trúc
    return policy


@pytest.mark.parametrize('call_f03', [True, False])
def test_background_agent_chooses_tools_and_cannot_propose(alerts, call_f03):
    clock = FakeClock()
    alerts.upsert_findings('ws', 'proj-web', 'g1', [F(subject='wi-101')], NOW - timedelta(hours=24))
    svc = ProactiveService(alerts, None, workspace='ws', now=lambda: NOW,
                           analyzer=AgentAnalyzer(lambda: _bg_runner(_policy(call_f03), clock)))
    out = svc.run_jobs()
    a = alerts.list_alerts('ws', ['proj-web'], 'm1')[0]
    assert out == [{'alert_id': a['alert_id'], 'state': 'SUCCEEDED'}] and a['analysis_status'] == 'READY'
    r = a['analysis']
    assert r['tools'][0] == 'search_work_items' and r['f03_called'] is call_f03       # lựa chọn động
    assert 'wi-101' in r['evidence_refs']
    assert 'Phân tích nền' in analysis_request(a) and 'recommend_assignees' not in analysis_request(a)


def test_background_skips_without_analyzer_and_defers_for_chat(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW - timedelta(hours=24))
    busy = ProactiveService(alerts, None, workspace='ws', now=lambda: NOW, interactive_busy=lambda: True,
                            analyzer=lambda a: pytest.fail('không chạy khi chat bận'))
    assert busy.run_jobs() == [] and busy.metrics['deferred_busy'] == 1
    ProactiveService(alerts, None, workspace='ws', now=lambda: NOW).run_jobs()
    assert alerts.list_alerts('ws', ['p1'], 'm1')[0]['analysis_status'] == 'SKIPPED'   # chỉ tín hiệu detector


def test_sync_publish_triggers_detection(tmp_path, alerts):
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    store = SyncStore(tmp_path / 's.sqlite3')
    svc = ProactiveService(alerts, store, workspace='ws', now=clock.now)
    sync = SyncService(store, plane, workspace='ws', project_ids=lambda: ['proj-web'], now=clock.now,
                       on_published=svc.on_snapshot_published)
    assert sync.sync_project('proj-web').status == 'PUBLISHED'
    assert svc.metrics['detect_runs'] == 1
    items, _ = store.entities('ws', 'proj-web', 'WORK_ITEM')
    expected = rules(detect(items, store.entities('ws', 'proj-web', 'MEMBER')[0], now=clock.now()))
    got = sorted((a['rule'], a['subject_id']) for a in alerts.list_alerts('ws', ['proj-web'], 'x'))
    assert got == expected
    store.close()


def test_fingerprint_helper_stable():
    assert fingerprint('P01', 'a', {'x': 1, 'y': 2}) == fingerprint('P01', 'a', {'y': 2, 'x': 1})


def test_background_cannot_verify_unread_subject(alerts):
    clock = FakeClock()

    alerts.upsert_findings(
        'ws', 'proj-web', 'g1',
        [F(subject='wi-101')], NOW
    )

    alert = alerts.list_alerts(
        'ws', ['proj-web'], 'm1'
    )[0]

    def policy(ctx):
        return D(
            'ANSWER_READ_ONLY', 'answer without reading',
            intent=Intent.READ_ONLY,
            answer_text='wi-101 needs assignment.'
        )

    analyzer = AgentAnalyzer(
        lambda: _bg_runner(policy, clock)
    )

    result = analyzer(alert)

    assert result['tools'] == []
    assert result['status'] != 'READY'
    assert 'wi-101' not in result.get('evidence_refs', [])


def test_reopened_alert_requires_new_analysis(alerts):
    alerts.upsert_findings(
        'ws', 'p1', 'g1', [F()], NOW - timedelta(hours=24)
    )

    first = alerts.claim_job(NOW)

    assert alerts.complete_job(
        first, {'status': 'READY', 'answer': 'Old analysis'}, NOW
    )

    later = NOW + timedelta(hours=1)

    alerts.upsert_findings(
        'ws', 'p1', 'g2', [], later
    )

    assert alerts.get(first['alert_id'])['status'] == 'RESOLVED'

    reopened = later + timedelta(hours=1)

    alerts.upsert_findings(
        'ws', 'p1', 'g3', [F()], reopened
    )

    alert = alerts.get(first['alert_id'])

    assert alert['status'] == 'OPEN'
    assert alert['analysis_status'] == 'STALE'

    assert alerts.claim_job(reopened) is None
    ready_at = reopened + timedelta(hours=24)
    second = alerts.claim_job(ready_at)

    assert second is not None
    assert second['alert_id'] == first['alert_id']
    assert second['attempts'] == 1

    assert alerts.complete_job(
        second, {'status': 'READY', 'answer': 'New analysis'}, ready_at
    )

    assert alerts.get(first['alert_id'])['analysis']['answer'] == 'New analysis'


def test_expired_job_respects_retry_limit(alerts):
    alerts.upsert_findings(
        'ws', 'p1', 'g1', [F()], NOW - timedelta(hours=24)
    )

    first = alerts.claim_job(NOW, lease_s=10)
    assert first['attempts'] == 1

    later = NOW + timedelta(seconds=11)

    second = alerts.claim_job(later, lease_s=10)
    assert second['attempts'] == 2

    expired = later + timedelta(seconds=11)

    third = alerts.claim_job(expired, lease_s=10)

    assert third is None
    assert alerts.get(first['alert_id'])['analysis_status'] == 'FAILED'
    assert alerts.jobs(first['alert_id'])[0]['state'] == 'FAILED'


def test_p02_delays_background_analysis(alerts):
    findings = detect(
        [wi(4, assignee_ids=[])],
        [mem(1)], now=NOW
    )

    alerts.upsert_findings(
        'ws', 'p1', 'g1', findings, NOW
    )

    a = alerts.list_alerts('ws', ['p1'], 'm1')[0]

    assert a['rule'] == 'P02'
    assert a['status'] == 'OPEN'
    assert alerts.claim_job(NOW) is None

    before = NOW + timedelta(hours=23)
    assert alerts.claim_job(before) is None

    later = NOW + timedelta(hours=24)
    alerts.upsert_findings(
        'ws', 'p1', 'g2', findings, later
    )

    job = alerts.claim_job(later)
    assert job is not None
    assert job['alert_id'] == a['alert_id']


def test_p02_reopen_resets_grace(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW)

    resolved = NOW + timedelta(hours=25)
    alerts.upsert_findings('ws', 'p1', 'g2', [], resolved)

    reopened = resolved + timedelta(hours=1)
    alerts.upsert_findings('ws', 'p1', 'g3', [F()], reopened)

    assert alerts.claim_job(reopened) is None
    assert alerts.claim_job(reopened + timedelta(hours=23)) is None
    assert alerts.claim_job(reopened + timedelta(hours=24)) is not None


def test_p02_legacy_job_cannot_run_early(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW)

    with alerts._tx() as c:
        c.execute(
            "UPDATE analysis_jobs SET next_attempt_at=?",
            (NOW.isoformat(),)
        )

    assert alerts.claim_job(NOW) is None
    assert alerts.claim_job(NOW + timedelta(hours=24)) is not None


def test_p02_fingerprint_change_preserves_grace(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW)

    later = NOW + timedelta(hours=12)
    alerts.upsert_findings(
        'ws', 'p1', 'g2', [F(fp='fp2')], later
    )

    assert alerts.claim_job(later) is None

    job = alerts.claim_job(NOW + timedelta(hours=24))
    assert job is not None
    assert job['fingerprint'] == 'fp2'


def test_cooldown_after_actual_analysis(alerts):
    alerts.upsert_findings('ws', 'p1', 'g1', [F()], NOW)

    ready = NOW + timedelta(hours=24)
    job = alerts.claim_job(ready)
    assert job is not None

    assert alerts.complete_job(
        job, {'status': 'READY', 'answer': 'ok'}, ready
    )

    changed = ready + timedelta(minutes=5)
    alerts.upsert_findings(
        'ws', 'p1', 'g2', [F(fp='fp2')], changed
    )

    assert alerts.claim_job(changed) is None

    next_job = alerts.claim_job(
        ready + timedelta(seconds=COOLDOWN_S)
    )
    assert next_job is not None
    assert next_job['fingerprint'] == 'fp2'


def test_p01_only_overdue_triggers_analysis(alerts):
    items = [wi(1, due_date='2026-12-02')]
    members = [mem(1)]

    findings = detect(items, members, now=NOW)
    alerts.upsert_findings('ws', 'p1', 'g1', findings, NOW)

    a = alerts.list_alerts('ws', ['p1'], 'm1')[0]
    assert a['rule'] == 'P01'
    assert a['status'] == 'OPEN'
    assert a['severity'] == 'MEDIUM'
    assert a['analysis_status'] == 'SKIPPED'
    assert alerts.jobs(a['alert_id']) == []
    assert alerts.claim_job(NOW) is None

    later = NOW + timedelta(days=2)
    findings = detect(items, members, now=later)
    alerts.upsert_findings('ws', 'p1', 'g2', findings, later)

    updated = alerts.get(a['alert_id'])
    assert updated['severity'] == 'HIGH'
    assert updated['analysis_status'] == 'PENDING'

    job = alerts.claim_job(later)
    assert job is not None
    assert job['alert_id'] == a['alert_id']
    assert job['fingerprint'] == updated['fingerprint']


def test_p01_extension_supersedes_analysis(alerts):
    findings = detect(
        [wi(1, due_date='2026-11-30')],
        [mem(1)], now=NOW
    )
    alerts.upsert_findings('ws', 'p1', 'g1', findings, NOW)

    job = alerts.claim_job(NOW)
    assert job is not None

    later = NOW + timedelta(seconds=5)
    findings = detect(
        [wi(1, due_date='2026-12-03')],
        [mem(1)], now=later
    )
    alerts.upsert_findings('ws', 'p1', 'g2', findings, later)

    a = alerts.get(job['alert_id'])
    assert a['status'] == 'OPEN'
    assert a['analysis_status'] == 'SKIPPED'
    assert alerts.complete_job(
        job, {'status': 'READY'}, later
    ) is False
    assert alerts.claim_job(later) is None


def test_p01_legacy_job_cannot_run(alerts):
    findings = detect(
        [wi(1, due_date='2026-12-02')],
        [mem(1)], now=NOW
    )
    alerts.upsert_findings('ws', 'p1', 'g1', findings, NOW)
    a = alerts.list_alerts('ws', ['p1'], 'm1')[0]

    with alerts._tx() as c:
        c.execute(
            "INSERT INTO analysis_jobs "
            "(job_id, alert_id, fingerprint, state, "
            "next_attempt_at, created_at) "
            "VALUES (?,?,?,'QUEUED',?,?)",
            ('legacy', a['alert_id'], a['fingerprint'],
             NOW.isoformat(), NOW.isoformat())
        )

    assert alerts.claim_job(NOW) is None


def test_expired_lease_rejects_late_result(alerts):
    alerts.upsert_findings(
        'ws', 'p1', 'g1', [F(rule='P07')], NOW
    )

    job = alerts.claim_job(NOW, lease_s=10)
    assert job is not None

    expired = NOW + timedelta(seconds=11)

    assert alerts.complete_job(
        job, {'status': 'READY'}, expired
    ) is False

    assert alerts.fail_job(
        job, 'TIMEOUT', expired
    ) == 'LOST'

    assert alerts.get(job['alert_id'])['analysis_status'] == 'PENDING'

    retry = alerts.claim_job(expired, lease_s=10)
    assert retry is not None
    assert retry['attempts'] == 2


def test_resolved_alert_rejects_running_result(alerts):
    alerts.upsert_findings(
        'ws', 'p1', 'g1', [F(rule='P07')], NOW
    )

    job = alerts.claim_job(NOW)
    assert job is not None

    later = NOW + timedelta(seconds=5)
    alerts.upsert_findings('ws', 'p1', 'g2', [], later)

    assert alerts.get(job['alert_id'])['status'] == 'RESOLVED'

    assert alerts.complete_job(
        job, {'status': 'READY'}, later
    ) is False

    assert alerts.fail_job(
        job, 'TIMEOUT', later
    ) == 'LOST'

    assert alerts.jobs(job['alert_id'])[0]['state'] == 'SUPERSEDED'


def test_background_agent_time_budget():
    clock = FakeClock()
    runner = _bg_runner(_policy(False), clock)

    state = runner.start_turn(
        thread_id='background-budget-test',
        session_user_id='system:proactive',
        user_request='Analyze work item wi-101',
        project_id='proj-web'
    )

    assert state.tool_budget.max_run_seconds == 60


@pytest.mark.parametrize(
    "actor,expected_budget,expected_f03,expected_stop",
    [
        ("system:proactive", 60, 20, "LIMIT_REACHED"),
        ("test-user", 120, 45, "ANSWER_READ_ONLY"),
    ],
)
def test_background_f03_remaining_budget(
    actor, expected_budget, expected_f03, expected_stop
):
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    plane.latency_s["search_work_items"] = 40

    rec = FakeRecommender(clock, latency_s=21)

    def policy(ctx):
        tools = [o["tool"] for o in ctx.observations]
        if "search_work_items" not in tools:
            return T("search_work_items", project_id="proj-web")
        if "recommend_assignees" not in tools:
            return T(
                "recommend_assignees",
                project_id="proj-web",
                title="API password reset",
            )
        return D(
            "ANSWER_READ_ONLY",
            intent=Intent.READ_ONLY,
            answer_text="wi-101: review assignment.",
        )

    llm = PolicyLLM(policy)
    runner = AgentRunner(AgentDeps(
        plane=plane,
        llm=llm,
        clock=clock,
        recommender=rec,
        limits=AgentLimits(read_only=True),
    ))

    state = runner.start_turn(
        thread_id="budget-" + actor,
        session_user_id=actor,
        user_request="Analyze wi-101 assignment",
        project_id="proj-web",
    )

    assert state.tool_budget.max_run_seconds == expected_budget
    assert len(rec.calls) == 1
    assert rec.timeouts[0] == pytest.approx(expected_f03)
    assert state.stop_reason.value == expected_stop

    if actor == "system:proactive":
        assert len(llm.contexts) == 2
        assert state.limit_kind == "agent_time"
        assert not state.answer_text
    else:
        assert len(llm.contexts) == 3


def test_background_stops_after_llm_budget():
    clock = FakeClock()
    plane = FakePlaneRead(clock)
    llm = PolicyLLM(
        _policy(False),
        clock=clock,
        think_s=61,
    )

    runner = AgentRunner(AgentDeps(
        plane=plane,
        llm=llm,
        clock=clock,
        limits=AgentLimits(read_only=True),
    ))

    state = runner.start_turn(
        thread_id="background-llm-timeout",
        session_user_id="system:proactive",
        user_request="Analyze wi-101",
        project_id="proj-web",
    )

    assert state.stop_reason.value == "LIMIT_REACHED"
    assert state.limit_kind == "agent_time"
    assert len(llm.contexts) == 1
    assert not plane.calls
    assert not state.answer_text


def test_background_timeout_not_ready():
    clock = FakeClock()

    def factory():
        return AgentRunner(AgentDeps(
            plane=FakePlaneRead(clock),
            llm=PolicyLLM(
                _policy(False),
                clock=clock,
                think_s=61,
            ),
            clock=clock,
            limits=AgentLimits(read_only=True),
        ))

    result = AgentAnalyzer(factory)({
        "alert_id": "timeout-alert",
        "fingerprint": "timeout-fp",
        "rule": "P07",
        "subject_id": "wi-101",
        "project_id": "proj-web",
        "evidence": {},
    })

    assert result["status"] != "READY"


# ------------------------------------------------------------------ phân tích lại có kiểm soát + yêu cầu hành động


def test_manual_reanalysis_is_controlled(tmp_path):
    from datetime import datetime, timedelta, timezone

    from proactive.detectors import Finding
    from proactive.store import MANUAL_REANALYSIS_MIN_S, AlertStore
    now = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
    store = AlertStore(tmp_path / 'a.sqlite3')
    try:
        store.upsert_findings('ws', 'p1', 'g1', [Finding('P07', 'w1', 'LOW', 't', {}, ('w1',), 'fp1')], now)
        aid = store.list_alerts('ws', ['p1'], 'm')[0]['alert_id']
        assert store.request_reanalysis(aid, now)[1] == 'ALREADY_QUEUED'           # job tự động vẫn đang chờ
        job = store.claim_job(now, lease_s=60)
        store.complete_job(job, {'status': 'READY', 'answer': 'x'}, now)
        assert store.request_reanalysis(aid, now + timedelta(seconds=10))[1] == 'TOO_SOON'
        later = now + timedelta(seconds=MANUAL_REANALYSIS_MIN_S + 1)
        ok, code, at = store.request_reanalysis(aid, later)
        assert ok and code == 'QUEUED' and at == later
        assert store.get(aid)['analysis_status'] == 'PENDING'
        assert store.request_reanalysis(aid, later)[1] == 'ALREADY_QUEUED'          # không xếp trùng
        assert store.request_reanalysis('khong-co', later)[1] == 'NOT_OPEN'
    finally:
        store.close()


def test_manual_reanalysis_respects_global_queue_cap(tmp_path):
    from datetime import datetime, timedelta, timezone

    from proactive.detectors import Finding
    from proactive.store import AlertStore
    now = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
    store = AlertStore(tmp_path / 'a.sqlite3')
    try:
        store.upsert_findings('ws', 'p1', 'g1', [Finding('P07', 'w1', 'LOW', 't', {}, ('w1',), 'fp1'),
                                                 Finding('P07', 'w2', 'LOW', 't', {}, ('w2',), 'fp2')], now)
        rows = store.list_alerts('ws', ['p1'], 'm')
        for _ in rows:
            store.complete_job(store.claim_job(now, lease_s=60), {'status': 'READY', 'answer': 'x'}, now)
        later = now + timedelta(hours=1)
        assert store.request_reanalysis(rows[0]['alert_id'], later, max_pending=1)[0]
        assert store.request_reanalysis(rows[1]['alert_id'], later, max_pending=1)[1] == 'QUEUE_FULL'
    finally:
        store.close()


def test_action_request_carries_verified_choice_without_prescribing_tools():
    from proactive.service import alert_action_request
    alert = {'rule': 'P02', 'subject_id': 'wi-1', 'title': 'Chưa có người phụ trách: Viết tài liệu'}
    plan = {'conclusion': 'ACTION_PLAN', 'facts': {'title': 'Viết tài liệu'}, 'recommended_option': 0,
            'options': [{'title': 'A', 'steps': ['s1'], 'evidence_refs': ['wi-1']},
                        {'title': 'B', 'steps': ['s2'], 'evidence_refs': ['wi-1']}]}
    assert 'Phương án đã chọn: A' in alert_action_request(alert, plan)
    assert 'Phương án đã chọn: B' in alert_action_request(alert, plan, 1)
    staffing = {'conclusion': 'STAFFING_RECOMMENDATION', 'recommendation_id': 'rec-1',
                'candidates': [{'member_id': 'm1', 'display_name': 'An'}, {'member_id': 'm2', 'display_name': 'Bình'}]}
    text = alert_action_request(alert, staffing, None, 'm2')
    assert 'Người dùng chọn ứng viên F03: Bình (m2)' in text and 'đọc lại dữ liệu hiện tại' in text
    for tool in ('get_work_item', 'recommend_assignees', 'search_work_items'):
        assert tool not in text
