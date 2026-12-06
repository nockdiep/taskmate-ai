"""Gộp cảnh báo theo Work Item + ẩn theo người dùng (OFFLINE: không LLM thật, không Plane).

- Một Work Item = một nhóm (một thẻ) gồm nhiều rủi ro P01/P02/P07; detector + evidence vẫn riêng từng rủi ro; P03 giữ
  nhóm riêng và là ngữ cảnh liên quan; một lượt phân tích Agent tổng hợp cho cả nhóm.
- P06 theo dõi TỪNG rủi ro: rủi ro đổi / thêm / hết → phân tích lại MỘT lần; không đổi → không phân tích lại.
- Ẩn theo người dùng, không đóng rủi ro; tự hiện lại khi có rủi ro mới hoặc nghiêm trọng hơn.
- Dữ liệu theo cảnh báo của phiên bản trước được chuyển sang nhóm, không mất.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from proactive.detectors import Finding, group_fingerprint
from proactive.service import ProactiveService, analysis_request
from proactive.store import COOLDOWN_S, P02_GRACE_S, AlertStore

NOW = datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc)


def p01(wid='w1', *, overdue=True, fp=None):
    return Finding('P01', wid, 'HIGH' if overdue else 'MEDIUM', f'{"Quá hạn" if overdue else "Sắp đến hạn"}: Việc',
                   {'due_date': '2026-11-30', 'overdue': overdue}, (wid,), fp or f'p01-{wid}-{overdue}')


def p02(wid='w1', fp=None):
    return Finding('P02', wid, 'MEDIUM', 'Chưa có người phụ trách: Việc', {'assignee_ids': []}, (wid,),
                   fp or f'p02-{wid}')


def p07(wid='w1', fp=None):
    return Finding('P07', wid, 'LOW', 'Lâu không cập nhật: Việc', {'age_days': 9, 'updated_at': '2026-11-20'}, (wid,),
                   fp or f'p07-{wid}')


def p03():
    return Finding('P03', 'p1', 'MEDIUM', 'Chênh lệch số việc', {'max_member_id': 'm1', 'max_open': 5, 'median': 1},
                   ('m1', 'm2', 'm3'), 'p03')


@pytest.fixture
def store(tmp_path):
    s = AlertStore(tmp_path / 'alerts.sqlite3')
    yield s
    s.close()


def groups(store, member='m', **kw):
    return {g['subject_id']: g for g in store.list_groups('ws', ['p1'], member, **kw)}


def active_jobs(store, ref):
    return [j for j in store.jobs(ref) if j['state'] in ('QUEUED', 'RETRY_WAIT', 'RUNNING')]


# ------------------------------------------------------------------ gộp nhóm


def test_one_work_item_one_group_with_separate_detector_evidence(store):
    stats = store.upsert_findings('ws', 'p1', 'g1', [p01(), p02(), p07(), p03()], NOW)
    assert stats == {'new': 4, 'changed': 0, 'unchanged': 0, 'resolved': 0}      # đếm theo rủi ro như trước
    g = groups(store)
    assert set(g) == {'w1', 'p1'}                                                 # P03 giữ nhóm riêng
    wi = g['w1']
    assert wi['rules'] == ['P01', 'P02', 'P07'] and wi['severity'] == 'HIGH' and wi['rule'] == 'P01'
    assert [r['evidence']['evidence'] for r in wi['risks']] == [
        {'due_date': '2026-11-30', 'overdue': True}, {'assignee_ids': []},
        {'age_days': 9, 'updated_at': '2026-11-20'}]
    assert wi['fingerprint'] == group_fingerprint({r['rule']: r['fingerprint'] for r in wi['risks']})
    assert len(store.list_alerts('ws', ['p1'], 'm')) == 4                         # detector giữ từng rủi ro
    for risk in wi['risks']:                                                      # mọi id rủi ro → cùng nhóm, một job
        assert store.group_id_of(risk['alert_id']) == wi['alert_id']
        assert [j['job_id'] for j in active_jobs(store, risk['alert_id'])] == \
               [j['job_id'] for j in active_jobs(store, wi['alert_id'])]
    assert len(active_jobs(store, wi['alert_id'])) == 1


def test_restart_queues_new_eligible_groups_without_backfilling_old_groups(tmp_path, monkeypatch):
    from runtime.v3 import build_v3
    from shared.config import load_ui_dotenv

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('TASKMATE_PROACTIVE_ENABLED', '1')
    monkeypatch.setenv('TASKMATE_PROACTIVE_AUTO_ANALYZE', '0')
    path = tmp_path / 'v3_alerts.sqlite3'
    old = [p01(), p02(), p07(), p02('old-waiting')]
    new = [p01('new'), p02('new'), p07('new'), p02('waiting'), p01('upcoming', overdue=False)]
    paused = AlertStore(path, auto_analyze=False)
    try:
        paused.upsert_findings('ws', 'p1', 'g1', old, NOW)
        assert all(not paused.jobs(group['alert_id']) for group in groups(paused).values())
    finally:
        paused.close()

    (tmp_path / '.env').write_text('TASKMATE_PROACTIVE_AUTO_ANALYZE=1\n')
    load_ui_dotenv()
    runtime = build_v3(data_dir=tmp_path, live_plane=None, workspace='ws',
                       project_ids=lambda: ['p1'], interactive_busy=lambda: False)
    try:
        resumed_at = NOW + timedelta(hours=25)
        for generation in ('g2', 'g3'):
            runtime.alerts.upsert_findings('ws', 'p1', generation, old + new, resumed_at)
        view = groups(runtime.alerts)
        assert not runtime.alerts.jobs(view['w1']['alert_id'])
        assert not runtime.alerts.jobs(view['old-waiting']['alert_id'])
        [job] = runtime.alerts.jobs(view['new']['alert_id'])
        assert job['manual'] == 0
        claimed = runtime.alerts.claim_job(resumed_at)
        assert claimed['job_id'] == job['job_id']
        assert runtime.alerts.complete_job(claimed, {'status': 'READY'}, resumed_at)
        assert runtime.alerts.claim_job(resumed_at) is None
        [waiting] = runtime.alerts.jobs(view['waiting']['alert_id'])
        assert datetime.fromisoformat(waiting['next_attempt_at']) == resumed_at + timedelta(seconds=P02_GRACE_S)
        assert not runtime.alerts.jobs(view['upcoming']['alert_id'])
        assert runtime.alerts.request_reanalysis(view['w1']['alert_id'], resumed_at)[:2] == (True, 'QUEUED')
        assert runtime.alerts.claim_job(resumed_at)['manual'] == 1
    finally:
        runtime.close()


def test_single_combined_agent_run_with_p03_as_related_context(store):
    seen: list[dict] = []

    def analyze(alert):
        seen.append(alert)
        claim = {'conclusion': 'INSUFFICIENT_EVIDENCE', 'reason': 'AGENT_ABSTAINED'}
        return {'status': 'READY', 'conclusion': claim['conclusion'], 'claim': claim}
    store.upsert_findings('ws', 'p1', 'g1', [p01(), p02(), p07(), p03()], NOW)
    svc = ProactiveService(store, None, workspace='ws', now=lambda: NOW + timedelta(hours=25), analyzer=analyze)
    svc.run_jobs()
    wi_runs = [a for a in seen if a['subject_id'] == 'w1']
    assert len(wi_runs) == 1 and len(seen) == 2                                   # MỘT lượt cho cả Work Item
    run = wi_runs[0]
    assert run['rules'] == ['P01', 'P02', 'P07']
    assert [r['rule'] for r in run['related']] == ['P03']                         # P03 là ngữ cảnh liên quan
    text = analysis_request(run)
    assert all(rule in text for rule in ('P01', 'P02', 'P07')) and 'TỔNG HỢP' in text and 'MỘT kết luận chung' in text
    for tool in ('get_work_item', 'recommend_assignees', 'search_work_items'):    # không chỉ định công cụ / lời giải
        assert tool not in text
    wi = groups(store)['w1']
    assert wi['analysis_status'] == 'READY' and set(wi['analysis']['risks']) == {'P01', 'P02', 'P07'}
    for risk in wi['risks']:
        assert store.get(risk['alert_id'])['analysis_status'] == 'READY'          # kết quả chung của nhóm


# ------------------------------------------------------------------ P06 theo từng rủi ro, chống trùng job


def _ready(store, at):
    job = store.claim_job(at)
    assert store.complete_job(job, {'status': 'READY', 'answer': 'ok'}, at)
    return job


def test_adaptive_tracks_each_risk_and_never_duplicates_jobs(store):
    t0 = NOW
    store.upsert_findings('ws', 'p1', 'g1', [p01(), p07()], t0)
    gid = groups(store)['w1']['alert_id']
    _ready(store, t0)
    t1 = t0 + timedelta(minutes=5)
    assert store.upsert_findings('ws', 'p1', 'g2', [p01(), p07()], t1)['unchanged'] == 2
    assert [j['state'] for j in store.jobs(gid)] == ['SUCCEEDED']                 # không đổi → không phân tích lại
    # Một rủi ro đổi + một rủi ro mới trong CÙNG snapshot → đúng một job mới cho nhóm
    store.upsert_findings('ws', 'p1', 'g3', [p01(), p07(fp='p07-v2'), p02()], t1)
    g = groups(store)['w1']
    assert g['analysis_status'] == 'STALE' and g['rules'] == ['P01', 'P02', 'P07']
    [job] = active_jobs(store, gid)
    assert job['fingerprint'] == g['fingerprint']
    assert datetime.fromisoformat(job['next_attempt_at']) >= t0 + timedelta(seconds=COOLDOWN_S)   # cooldown
    # Một rủi ro hết (P07) → nhóm vẫn mở với các rủi ro còn lại, job cũ bị thay, vẫn chỉ một job chờ
    store.upsert_findings('ws', 'p1', 'g4', [p01(), p02()], t1)
    g = groups(store)['w1']
    assert g['rules'] == ['P01', 'P02'] and [j['fingerprint'] for j in active_jobs(store, gid)] == [g['fingerprint']]
    assert store.get(g['risks'][0]['alert_id'])['status'] == 'OPEN'
    # Hết mọi rủi ro → nhóm RESOLVED, job chờ bị thay; kết quả muộn không ghi đè
    late = store.claim_job(t0 + timedelta(hours=2))
    store.upsert_findings('ws', 'p1', 'g5', [], t0 + timedelta(hours=2))
    assert groups(store) == {} and store.get_group(gid)['status'] == 'RESOLVED'
    assert store.complete_job(late, {'status': 'READY'}, t0 + timedelta(hours=2)) is False


def test_analysis_eligibility_is_decided_per_risk(store):
    store.upsert_findings('ws', 'p1', 'g1', [p01(overdue=False)], NOW)             # chỉ sắp đến hạn → không cần AI
    g = groups(store)['w1']
    assert g['analysis_status'] == 'SKIPPED' and store.jobs(g['alert_id']) == []
    assert store.request_reanalysis(g['alert_id'], NOW)[1] == 'NOT_APPLICABLE'
    store.upsert_findings('ws', 'p1', 'g2', [p01(overdue=False), p07()], NOW)      # thêm rủi ro cần AI ngay
    assert store.claim_job(NOW)['alert_id'] == g['alert_id']
    store.upsert_findings('ws', 'p1', 'g1', [p02('w2')], NOW)                      # P02 riêng: chờ 24h
    assert store.claim_job(NOW + timedelta(hours=1)) is None
    assert store.claim_job(NOW + timedelta(seconds=P02_GRACE_S + 1)) is not None


def test_p02_with_another_risk_does_not_wait_for_grace(store):
    store.upsert_findings('ws', 'p1', 'g1', [p02(), p07()], NOW)
    job = store.claim_job(NOW)
    assert job is not None and job['alert_id'] == groups(store)['w1']['alert_id']


def test_manual_reanalysis_by_any_risk_id_targets_the_group(store):
    store.upsert_findings('ws', 'p1', 'g1', [p01(), p07()], NOW)
    g = groups(store)['w1']
    _ready(store, NOW)
    later = NOW + timedelta(hours=1)
    ok, code, _ = store.request_reanalysis(g['risks'][1]['alert_id'], later)
    assert ok and code == 'QUEUED'
    assert store.request_reanalysis(g['risks'][0]['alert_id'], later)[1] == 'ALREADY_QUEUED'   # không xếp trùng
    assert len(active_jobs(store, g['alert_id'])) == 1


# ------------------------------------------------------------------ ẩn theo người dùng


def test_hide_is_per_member_and_does_not_close_risks(store):
    store.upsert_findings('ws', 'p1', 'g1', [p02()], NOW)
    gid = groups(store)['w1']['alert_id']
    assert store.set_hidden(gid, 'm1', NOW, hidden=True)
    assert groups(store, 'm1') == {} and set(groups(store, 'm1', visibility='HIDDEN')) == {'w1'}
    assert groups(store, 'm1', visibility='ALL')['w1']['hidden'] is True
    assert groups(store, 'm2')['w1']['hidden'] is False                           # người khác vẫn thấy
    g = store.get_group(gid)
    assert g['status'] == 'OPEN' and g['analysis_status'] == 'PENDING' and active_jobs(store, gid)
    store.upsert_findings('ws', 'p1', 'g2', [p02()], NOW + timedelta(minutes=1))   # dữ liệu không đổi → vẫn ẩn
    assert groups(store, 'm1') == {}
    store.set_hidden(gid, 'm1', NOW, hidden=False)
    assert set(groups(store, 'm1')) == {'w1'}
    with pytest.raises(ValueError):
        store.list_groups('ws', ['p1'], 'm1', visibility='khac')


def test_hidden_group_reappears_on_new_or_more_severe_risk_only(store):
    t = NOW

    def hide():
        store.set_hidden(groups(store, 'm1', visibility='ALL')['w1']['alert_id'], 'm1', t, hidden=True)
        assert groups(store, 'm1') == {}

    store.upsert_findings('ws', 'p1', 'g1', [p02()], t)
    hide()
    store.upsert_findings('ws', 'p1', 'g2', [p02(), p01(overdue=False)], t)        # rủi ro MỚI → hiện lại
    assert set(groups(store, 'm1')) == {'w1'}
    hide()
    store.upsert_findings('ws', 'p1', 'g3', [p02(), p01(overdue=True)], t)         # nghiêm trọng hơn → hiện lại
    assert groups(store, 'm1')['w1']['severity'] == 'HIGH'
    hide()
    store.upsert_findings('ws', 'p1', 'g4', [p02(fp='p02-v2'), p01(overdue=True)], t)   # đổi nhưng không nặng hơn
    assert groups(store, 'm1') == {}
    store.upsert_findings('ws', 'p1', 'g5', [p02(fp='p02-v2'), p01(overdue=False)], t)  # nhẹ đi → vẫn ẩn
    assert groups(store, 'm1') == {}
    t += timedelta(hours=1)
    store.upsert_findings('ws', 'p1', 'g6', [p01(overdue=False)], t)                # P02 hết...
    assert groups(store, 'm1') == {}
    t += timedelta(hours=1)
    store.upsert_findings('ws', 'p1', 'g7', [p01(overdue=False), p02(fp='p02-v2')], t)   # ...rồi phát sinh lại → mới
    assert set(groups(store, 'm1')) == {'w1'}


def test_mark_read_is_per_group(store):
    store.upsert_findings('ws', 'p1', 'g1', [p01(), p07()], NOW)
    g = groups(store)['w1']
    store.mark(g['risks'][1]['alert_id'], 'm1', NOW)
    assert groups(store, 'm1')['w1']['read_at'] and groups(store, 'm2')['w1']['read_at'] is None


# ------------------------------------------------------------------ dữ liệu phiên bản trước (theo cảnh báo)

_LEGACY_SCHEMA = """
CREATE TABLE alerts (
    alert_id TEXT PRIMARY KEY, workspace TEXT NOT NULL, project_id TEXT NOT NULL, rule TEXT NOT NULL,
    subject_id TEXT NOT NULL, severity TEXT NOT NULL, title TEXT NOT NULL, fingerprint TEXT NOT NULL,
    snapshot_id TEXT NOT NULL, evidence_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('OPEN','RESOLVED')),
    analysis_status TEXT NOT NULL CHECK (analysis_status IN ('PENDING','READY','FAILED','STALE','SKIPPED')),
    analysis_json TEXT, analysis_fingerprint TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    resolved_at TEXT, UNIQUE (workspace, project_id, rule, subject_id));
CREATE TABLE analysis_jobs (
    job_id TEXT PRIMARY KEY, alert_id TEXT NOT NULL, fingerprint TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('QUEUED','RUNNING','SUCCEEDED','RETRY_WAIT','FAILED','SUPERSEDED')),
    attempts INTEGER NOT NULL DEFAULT 0, next_attempt_at TEXT NOT NULL, lease_until TEXT, fencing_token INTEGER
    NOT NULL DEFAULT 0, safe_error_code TEXT, created_at TEXT NOT NULL, last_analysis_started_at TEXT,
    manual INTEGER NOT NULL DEFAULT 0, last_failure_json TEXT, UNIQUE (alert_id, fingerprint));
CREATE TABLE alert_user_state (
    alert_id TEXT NOT NULL, member_id TEXT NOT NULL, read_at TEXT, dismissed_at TEXT,
    PRIMARY KEY (alert_id, member_id));
CREATE TABLE analysis_dependencies (
    alert_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, digests_json TEXT NOT NULL,
    unknown INTEGER NOT NULL DEFAULT 0, generation_id TEXT, updated_at TEXT NOT NULL);
"""


def _legacy_db(path):
    t = (NOW - timedelta(days=1)).isoformat()
    ev = json.dumps({'evidence': {'overdue': True}, 'refs': []})
    ready = json.dumps({'status': 'READY', 'answer': 'cũ'})
    conn = sqlite3.connect(path)
    conn.executescript(_LEGACY_SCHEMA)
    rows = [  # w1: một rủi ro, đã phân tích READY. w2: hai rủi ro, mỗi cái một kết quả / job riêng.
        ('a-w1', 'P07', 'w1', 'LOW', 'fp-a', 'READY', ready, 'fp-a'),
        ('a-w2-p01', 'P01', 'w2', 'HIGH', 'fp-b', 'READY', ready, 'fp-b'),
        ('a-w2-p07', 'P07', 'w2', 'LOW', 'fp-c', 'PENDING', None, None),
    ]
    for aid, rule, wid, sev, fp, status, analysis, afp in rows:
        conn.execute('INSERT INTO alerts VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                     (aid, 'ws', 'p1', rule, wid, sev, f'{rule}: {wid}', fp, 'g0', ev, 'OPEN', status, analysis, afp,
                      t, t, None))
    conn.execute("INSERT INTO analysis_jobs (job_id, alert_id, fingerprint, state, next_attempt_at, created_at, "
                 "last_analysis_started_at) VALUES ('j1','a-w1','fp-a','SUCCEEDED',?,?,?)", (t, t, t))
    conn.execute("INSERT INTO analysis_jobs (job_id, alert_id, fingerprint, state, next_attempt_at, created_at, "
                 "last_analysis_started_at) VALUES ('j2','a-w2-p01','fp-b','SUCCEEDED',?,?,?)", (t, t, t))
    conn.execute("INSERT INTO analysis_jobs (job_id, alert_id, fingerprint, state, next_attempt_at, created_at) "
                 "VALUES ('j3','a-w2-p07','fp-c','QUEUED',?,?)", (t, t))
    conn.execute("INSERT INTO analysis_dependencies VALUES ('a-w1','fp-a','{\"WI:w1\":\"x\"}',0,'g0',?)", (t,))
    conn.execute("INSERT INTO alert_user_state VALUES ('a-w1','m1',?,?)", (t, t))           # m1 đã ẩn w1
    conn.execute("INSERT INTO alert_user_state VALUES ('a-w2-p01','m1',NULL,?)", (t,))      # m1 chỉ ẩn P01 của w2
    conn.execute("INSERT INTO alert_user_state VALUES ('a-w2-p01','m2',NULL,?)", (t,))      # m2 ẩn cả hai
    conn.execute("INSERT INTO alert_user_state VALUES ('a-w2-p07','m2',NULL,?)", (t,))
    conn.commit()
    conn.close()


@pytest.mark.parametrize('auto', [False, True])
def test_migration_keeps_pending_manual_request(tmp_path, auto):
    path = tmp_path / 'legacy.sqlite3'
    _legacy_db(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE analysis_jobs SET manual=1 WHERE job_id='j3'")
        conn.commit()
    finally:
        conn.close()
    store = AlertStore(path, auto_analyze=auto)
    try:
        [job] = active_jobs(store, 'a-w2-p01')
        assert job['manual'] == 1
        assert job['fingerprint'] == store.get_group('a-w2-p01')['fingerprint']
        store.auto_analyze = False
        due = datetime.fromisoformat(job['next_attempt_at'])
        assert store.claim_job(due)['job_id'] == job['job_id']
    finally:
        store.close()


def test_sync_skips_previously_resolved_groups(store):
    from unittest.mock import patch
    store.upsert_findings('ws', 'p1', 'g1', [p07(str(i)) for i in range(20)], NOW)
    store.upsert_findings('ws', 'p1', 'g2', [], NOW)
    with patch.object(store, '_refresh_group', wraps=store._refresh_group) as refresh:
        store.upsert_findings('ws', 'p1', 'g3', [], NOW)
        refresh.assert_not_called()
        store.upsert_findings('ws', 'p1', 'g4', [p07('1')], NOW)
        assert refresh.call_count == 1
    assert set(groups(store)) == {'1'}


def test_legacy_per_alert_data_is_migrated_without_loss(tmp_path):
    path = tmp_path / 'legacy.sqlite3'
    _legacy_db(path)
    store = AlertStore(path)
    try:
        g = {x['subject_id']: x for x in store.list_groups('ws', ['p1'], 'u')}
        assert g['w1']['alert_id'] == 'a-w1' and g['w1']['analysis_status'] == 'READY'      # một rủi ro: còn hiệu lực
        assert g['w1']['analysis'] == {'status': 'READY', 'answer': 'cũ'}
        assert store.dependencies('a-w1')['digests'] == {'WI:w1': 'x'}
        assert [j['job_id'] for j in store.jobs('a-w1')] == ['j1']
        w2 = g['w2']
        assert w2['alert_id'] == 'a-w2-p01' and w2['rules'] == ['P01', 'P07']
        assert w2['analysis_status'] == 'STALE' and w2['analysis']['answer'] == 'cũ'          # chỉ phủ một rủi ro
        states = {j['job_id']: j['state'] for j in store.jobs('a-w2-p01')}
        assert states['j2'] == 'SUCCEEDED' and len(active_jobs(store, 'a-w2-p01')) == 1      # một lượt tổng hợp
        conn = sqlite3.connect(path)
        assert conn.execute("SELECT state FROM analysis_jobs WHERE job_id='j3'").fetchone()[0] == 'SUPERSEDED'
        assert conn.execute("SELECT analysis_json FROM alerts WHERE alert_id='a-w2-p01'").fetchone()[0]   # giữ dữ liệu
        assert conn.execute('SELECT COUNT(*) FROM alert_user_state').fetchone()[0] == 4
        conn.close()
        m1 = {x['subject_id']: x['hidden'] for x in store.list_groups('ws', ['p1'], 'm1', visibility='ALL')}
        m2 = {x['subject_id']: x['hidden'] for x in store.list_groups('ws', ['p1'], 'm2', visibility='ALL')}
        assert m1 == {'w1': True, 'w2': False}           # w2 còn rủi ro P07 m1 chưa ẩn → hiện
        assert m2 == {'w1': False, 'w2': True}
    finally:
        store.close()
    reopened = AlertStore(path)                          # mở lại: không chuyển đổi lần hai, không job trùng
    try:
        assert len(active_jobs(reopened, 'a-w2-p01')) == 1
        assert len(reopened.list_groups('ws', ['p1'], 'u')) == 2
    finally:
        reopened.close()


# ------------------------------------------------------------------ kiểm chứng theo các rule của nhóm


def test_grounding_uses_every_rule_of_the_group():
    """Nhóm P01+P07 (rủi ro chính P01): REVIEW_PROGRESS kiểm chứng được nhờ rủi ro P07 của nhóm (số ngày lấy từ
    evidence riêng của P07); NO_ACTION_NEEDED chỉ khi MỌI rủi ro của nhóm đã hết."""
    from proactive.grounding import alert_rules, risk_evidence
    from tests.test_v3_wi031_grounding import _p07, _progress_policy, _run_with_groups, alert
    p07_risk = {'rule': 'P07', 'evidence': _p07()['evidence']}
    group = {**alert('wi-102', 'P01'), 'evidence': {'evidence': {'overdue': True}},
             'risks': [{'rule': 'P01', 'evidence': {'evidence': {'overdue': True}}}, p07_risk]}
    assert alert_rules(group) == ['P01', 'P07'] and risk_evidence(group, 'P07')['age_days'] == 18
    assert alert_rules({'rule': 'P02'}) == ['P02'] and risk_evidence({'rule': 'P02'}, 'P07') == {}
    res = _run_with_groups(_progress_policy(), {'wi-102': 'started'}, group)
    assert res['status'] == 'READY' and res['claim']['age_days'] == 18
    only_p01 = {**group, 'risks': group['risks'][:1]}
    res = _run_with_groups(_progress_policy(), {'wi-102': 'started'}, only_p01)
    assert res['status'] == 'FAILED' and 'PROGRESS_NOT_VERIFIED' in res['grounding_errors']
