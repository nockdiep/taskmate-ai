"""Tests cho observability/ (đặc tả v7.2 Mục 10.2, D08, D24)."""
import json
import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

from shared.hashing import compute_source_hash
from shared.models import EventType
from observability import (
    EVENT_FIELDS,
    TraceContext,
    TraceSchemaError,
    TraceStore,
    emit,
    get_action_events,
    get_audit,
    get_run,
    get_trace,
    make_audit_event,
    pseudonymize,
    purge_expired_traces,
    record_audit,
    redact,
    redact_text,
    register_secret,
    set_default_store,
    span,
    text_fingerprint,
    use_trace,
)
from observability.emitter import JsonLineFormatter

H64 = 'a' * 64
T0 = datetime(2026, 11, 18, 2, 0, tzinfo=timezone.utc)

VALID = {
    EventType.AGENT_RUN_STARTED: {'intent': 'CHAT_TO_WORK', 'model_version': 'claude-sonnet-5-5',
                                  'prompt_version': 'd0-v1'},
    EventType.AGENT_RUN_FINISHED: {'intent': 'CHAT_TO_WORK', 'model_version': 'claude-sonnet-5-5',
                                   'prompt_version': 'd0-v1', 'stop_reason': 'COMPLETED', 'duration_ms': 1200},
    EventType.AGENT_STEP: {'step_index': 1, 'selected_tool': 'list_members',
                           'decision_summary': 'Cần resolve assignee', 'duration_ms': 5},
    EventType.AGENT_TOOL_CALLED: {'tool_contract': 'list_members', 'arguments': {'project_id': 'p1'}},
    EventType.AGENT_TOOL_RESULT: {'tool_contract': 'list_members', 'arguments': {'project_id': 'p1'},
                                  'source_ids': ['m1', 'm2'], 'page_count': 1, 'complete': True,
                                  'latency_ms': 30, 'status': 'SUCCESS'},
    EventType.AGENT_LLM_USAGE: {'model': 'claude-sonnet-5-5', 'input_tokens': 1000, 'output_tokens': 200,
                                'cost_estimate': 0.004, 'latency_ms': 900},
    EventType.F03_RECOMMENDATION: {'eligible_count': 6, 'evaluated_count': 6, 'candidate_ids': ['m1'],
                                   'evidence_ids': ['wi1'], 'skill_refs': ['sk1'], 'gaps': [],
                                   'data_complete': True, 'limitations': [], 'model_version': 'claude-sonnet-5-5'},
    EventType.F07_VALIDATION: {'action_id': 'act1', 'revision': 1, 'passed': False,
                               'policy_rule_ids': ['F07-SCOPE-001'], 'safe_error_code': 'SCOPE_VIOLATION',
                               'permission_result': 'DENIED'},
    EventType.F06_REVIEW: {'review_request_id': 'rr1', 'batch_id': 'b1', 'action_id': 'act1',
                           'reviewer_id': 'user-owner', 'decision': 'APPROVE', 'payload_hash': H64,
                           'waiting_duration': 60000, 'escalation': False},
    EventType.F08_EXECUTION: {'action_id': 'act1', 'attempt_id': 'att1', 'operation': 'CREATE_WORK_ITEM',
                              'result': 'SUCCESS', 'plane_work_item_id': 'wi9', 'readback_status': 'CONFIRMED',
                              'reconciliation_status': None},
}


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'test-salt')
    monkeypatch.delenv('APP_ENV', raising=False)
    s = TraceStore(tmp_path / 'trace.sqlite3')
    old = set_default_store(s)
    yield s
    set_default_store(old)
    s.close()


@pytest.fixture()
def ctx():
    return TraceContext.new(thread_id='th1', project_id='p1', actor_ref='user-1')


def test_table_covers_every_event_type():
    assert set(EVENT_FIELDS) == set(EventType)
    assert set(VALID) == set(EventType)


@pytest.mark.parametrize('et', list(EventType), ids=lambda e: e.value)
def test_each_valid_event_is_written_and_read_back(store, ctx, et):
    with use_trace(ctx), span('s'):
        env = emit(et, VALID[et])
    [back] = get_trace(ctx.trace_id)
    assert back.event_id == env.event_id and back.event_type == et
    assert set(back.payload) == set(EVENT_FIELDS[et])  # mọi key chuẩn đều có mặt
    assert back.trace_id == ctx.trace_id and back.run_id == ctx.run_id and back.project_id == 'p1'
    assert back.model_dump(mode='json')['occurred_at'].endswith('Z')


@pytest.mark.parametrize('et', list(EventType), ids=lambda e: e.value)
def test_missing_required_field_raises_and_writes_nothing(store, ctx, et):
    required = [n for n, f in EVENT_FIELDS[et].items() if f.required
                and n not in ('trace_id', 'run_id', 'span_id', 'duration_ms', 'latency_ms')]
    if not required:
        pytest.skip('mọi trường bắt buộc đều tự điền từ ngữ cảnh')
    bad = dict(VALID[et])
    bad.pop(required[0], None)
    with use_trace(ctx), span():
        with pytest.raises(TraceSchemaError, match=required[0]):
            emit(et, bad)
    assert store.count('trace_events') == 0


def test_unknown_field_wrong_type_and_enum_are_rejected(store, ctx):
    with use_trace(ctx):
        with pytest.raises(TraceSchemaError, match='trường lạ'):
            emit(EventType.F07_VALIDATION, {**VALID[EventType.F07_VALIDATION], 'note': 'x'})
        with pytest.raises(TraceSchemaError, match='revision'):
            emit(EventType.F07_VALIDATION, {**VALID[EventType.F07_VALIDATION], 'revision': '1'})
        with pytest.raises(TraceSchemaError, match='decision'):
            emit(EventType.F06_REVIEW, {**VALID[EventType.F06_REVIEW], 'decision': 'OK'})
        with pytest.raises(TraceSchemaError, match='passed'):
            emit(EventType.F07_VALIDATION, {**VALID[EventType.F07_VALIDATION], 'passed': 1})


def test_run_finished_needs_exactly_one_of_stop_reason_or_wait_state(store, ctx):
    base = {'model_version': 'm', 'prompt_version': 'p', 'duration_ms': 1}
    with use_trace(ctx):
        with pytest.raises(TraceSchemaError):
            emit(EventType.AGENT_RUN_FINISHED, base)
        with pytest.raises(TraceSchemaError):
            emit(EventType.AGENT_RUN_FINISHED, {**base, 'stop_reason': 'COMPLETED', 'wait_state': 'PENDING_REVIEW'})
        env = emit(EventType.AGENT_RUN_FINISHED, {**base, 'wait_state': 'PENDING_REVIEW'})
    assert env.payload['stop_reason'] is None and env.payload['wait_state'] == 'PENDING_REVIEW'


def test_emit_without_context_fails():
    with pytest.raises(RuntimeError):
        emit(EventType.AGENT_STEP, VALID[EventType.AGENT_STEP])


def test_payload_conflicting_with_context_is_rejected(store, ctx):
    with use_trace(ctx), pytest.raises(TraceSchemaError, match='trace_id'):
        emit(EventType.AGENT_RUN_STARTED, {**VALID[EventType.AGENT_RUN_STARTED], 'trace_id': 'other'})


def test_duplicate_event_id_is_not_duplicated(store, ctx, caplog):
    caplog.set_level(logging.INFO, logger='taskmate.trace')
    with use_trace(ctx), span():
        first = emit(EventType.AGENT_STEP, VALID[EventType.AGENT_STEP])
        emit(EventType.AGENT_STEP, VALID[EventType.AGENT_STEP], event_id=first.event_id)
    assert store.count('trace_events') == 1
    assert len([r for r in caplog.records if r.name == 'taskmate.trace']) == 1


def test_retry_returns_stored_event_not_the_unsaved_copy(store, ctx):
    first = emit(EventType.F07_VALIDATION, VALID[EventType.F07_VALIDATION], ctx=ctx, occurred_at=T0)
    again = emit(EventType.F07_VALIDATION, {**VALID[EventType.F07_VALIDATION], 'permission_result': 'RETRY'},
                 ctx=ctx, event_id=first.event_id, occurred_at=T0 + timedelta(seconds=5))
    assert again == first and again.payload['permission_result'] == 'DENIED'  # thứ thật sự nằm trong DB
    assert store.count('trace_events') == 1


def test_event_id_reused_by_another_logical_event_is_an_error_not_silent_loss(store, ctx, caplog):
    from observability import TraceConflictError
    caplog.set_level(logging.INFO, logger='taskmate.trace')
    review = emit(EventType.F06_REVIEW, VALID[EventType.F06_REVIEW], ctx=ctx)
    with pytest.raises(TraceConflictError):  # khác event_type
        emit(EventType.F07_VALIDATION, VALID[EventType.F07_VALIDATION], ctx=ctx, event_id=review.event_id)
    with pytest.raises(TraceConflictError):  # cùng loại nhưng khác trace
        emit(EventType.F06_REVIEW, VALID[EventType.F06_REVIEW], ctx=TraceContext.new(), event_id=review.event_id)
    with pytest.raises(TraceConflictError):  # cùng loại, cùng trace nhưng khác action
        emit(EventType.F06_REVIEW, {**VALID[EventType.F06_REVIEW], 'action_id': 'act2'}, ctx=ctx,
             event_id=review.event_id)
    assert [e.event_type for e in get_trace(ctx.trace_id)] == [EventType.F06_REVIEW]
    assert len([r for r in caplog.records if r.name == 'taskmate.trace']) == 1


def test_audit_cannot_be_overwritten_by_insert_or_replace_from_another_connection(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'test-salt')
    path = tmp_path / 'audit.sqlite3'
    s = TraceStore(path)
    saved = record_audit(make_audit_event(actor_ref='u1', event_type='f08.execution', result='SUCCESS',
                                          action_id='act1', audit_id='aud-1'), store=s)
    sql = ("INSERT OR REPLACE INTO audit_events (audit_id, event_id, actor_ref, event_type, result, occurred_at, "
           "recorded_at) VALUES ('aud-1', 'e', 'x', 'f08.execution', 'FAILED', '2026-01-01T00:00:00.000000Z', "
           "'2026-01-01T00:00:00.000000Z')")
    other = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError, match='chỉ được ghi thêm'):
        other.execute(sql)
    with pytest.raises(sqlite3.IntegrityError):
        other.execute(sql.replace('INSERT OR REPLACE', 'REPLACE'))
    other.close()
    assert s.audit_by_id('aud-1') == saved and s.count('audit_events') == 1
    assert record_audit(saved, store=s) == saved and s.count('audit_events') == 1  # retry vẫn idempotent
    s.close()


def test_store_opened_on_db_without_replace_trigger_installs_it(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'test-salt')
    path = tmp_path / 'old.sqlite3'
    TraceStore(path).close()
    raw = sqlite3.connect(path)
    raw.execute('DROP TRIGGER trg_audit_events_no_replace')  # mô phỏng DB tạo bởi bản trước
    raw.commit()
    raw.close()
    s = TraceStore(path)
    record_audit(make_audit_event(actor_ref='u1', event_type='x', result='SUCCESS', audit_id='aud-1'), store=s)
    raw = sqlite3.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        raw.execute("INSERT OR REPLACE INTO audit_events (audit_id, event_id, actor_ref, event_type, result, "
                    "occurred_at, recorded_at) VALUES ('aud-1','e','x','x','FAILED','t','t')")
    raw.close()
    s.close()


def test_emit_writes_one_json_log_line(store, ctx, caplog):
    caplog.set_level(logging.INFO, logger='taskmate.trace')
    with use_trace(ctx), span():
        env = emit(EventType.F07_VALIDATION, VALID[EventType.F07_VALIDATION])
    [rec] = [r for r in caplog.records if r.name == 'taskmate.trace']
    line = JsonLineFormatter().format(rec)
    assert '\n' not in line
    doc = json.loads(line)
    assert doc['event_id'] == env.event_id and doc['event_type'] == 'f07.validation'
    assert doc['occurred_at'].endswith('Z')


def test_redaction_of_keys_and_text(store, ctx):
    args = {'project_id': 'p1', 'api_key': 'sk-123', 'Authorization': 'Bearer abc.def',
            'nested': {'PLANE_WRITE_TOKEN': 'plane-secret-xyz', 'password': 'pw', 'client_secret': 's'},
            'note': 'header Bearer zzz111 và PLANE_WRITE_TOKEN=tok999'}
    with use_trace(ctx), span():
        emit(EventType.AGENT_TOOL_CALLED, {'tool_contract': 'search_work_items', 'arguments': args})
    raw = json.dumps(get_trace(ctx.trace_id)[0].payload)
    for secret in ('sk-123', 'abc.def', 'plane-secret-xyz', '"pw"', 'zzz111', 'tok999'):
        assert secret not in raw
    a = get_trace(ctx.trace_id)[0].payload['arguments']
    assert a['api_key'] == a['Authorization'] == a['nested']['PLANE_WRITE_TOKEN'] == '***'
    assert a['project_id'] == 'p1'


def test_token_counts_are_not_redacted():
    assert redact({'input_tokens': 5, 'output_tokens': 6, 'access_token': 'x'}) == \
        {'input_tokens': 5, 'output_tokens': 6, 'access_token': '***'}


def test_registered_secret_is_scrubbed_everywhere():
    register_secret('very-secret-write-token-123')
    assert 'very-secret' not in redact_text('lỗi khi gọi với very-secret-write-token-123')
    assert 'very-secret' not in json.dumps(redact({'error': 'x very-secret-write-token-123'}))


def test_long_text_and_meeting_text_are_not_logged_in_full(store, ctx):
    meeting = 'Biên bản họp. ' * 500
    with use_trace(ctx), span():
        emit(EventType.AGENT_TOOL_CALLED, {'tool_contract': 'f02_extract',
                                           'arguments': {'meeting_text': meeting, 'note': 'x' * 5000}})
    a = get_trace(ctx.trace_id)[0].payload['arguments']
    assert a['meeting_text'] == text_fingerprint(meeting)
    assert a['meeting_text']['source_hash'] == compute_source_hash(meeting)
    assert len(a['note']) < 400 and 'cắt 4700 ký tự' in a['note']


def test_reviewer_and_actor_are_pseudonymized_and_stable(store, ctx):
    with use_trace(ctx), span():
        e1 = emit(EventType.F06_REVIEW, VALID[EventType.F06_REVIEW])
        e2 = emit(EventType.F06_REVIEW, {**VALID[EventType.F06_REVIEW], 'decision': 'REJECT'})
    rid = e1.payload['reviewer_id']
    assert rid != 'user-owner' and rid.startswith('psn_') and rid == e2.payload['reviewer_id']
    assert rid == pseudonymize('user-owner') == pseudonymize(rid)  # không băm hai lần
    assert e1.actor_ref == pseudonymize('user-1')
    stored = get_trace(ctx.trace_id)
    assert all('user-owner' not in json.dumps(e.model_dump(mode='json')) for e in stored)


def test_pseudonym_depends_on_salt_and_production_requires_salt(monkeypatch):
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'a')
    a = pseudonymize('u1')
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'b')
    assert pseudonymize('u1') != a
    monkeypatch.delenv('TASKMATE_PSEUDONYM_SALT')
    monkeypatch.setenv('APP_ENV', 'development')
    assert pseudonymize('u1').startswith('psn_')
    monkeypatch.setenv('APP_ENV', 'production')
    with pytest.raises(Exception, match='TASKMATE_PSEUDONYM_SALT'):
        pseudonymize('u1')


def test_nested_spans_have_correct_parent_and_auto_timing(store, ctx):
    with use_trace(ctx) as root:
        with span('step') as outer:
            emit(EventType.AGENT_STEP, {k: v for k, v in VALID[EventType.AGENT_STEP].items() if k != 'duration_ms'})
            with span('tool') as inner:
                emit(EventType.AGENT_TOOL_CALLED, VALID[EventType.AGENT_TOOL_CALLED])
                emit(EventType.AGENT_TOOL_RESULT, {k: v for k, v in VALID[EventType.AGENT_TOOL_RESULT].items()
                                                   if k != 'latency_ms'})
    assert outer.parent_span_id == root.span_id and inner.parent_span_id == outer.span_id
    step, called, result = get_trace(ctx.trace_id)
    assert step.span_id == outer.span_id and step.payload['duration_ms'] >= 0
    assert called.payload['span_id'] == inner.span_id and called.payload['parent_span_id'] == outer.span_id
    assert called.payload['latency_ms'] is None  # OPT: không tự điền
    assert isinstance(result.payload['latency_ms'], int)
    assert store.span_parents(ctx.trace_id) == {outer.span_id: root.span_id, inner.span_id: outer.span_id}


def test_span_outside_trace_fails():
    with pytest.raises(RuntimeError):
        with span():
            pass


def test_explicit_ctx_of_other_trace_does_not_inherit_active_span(store, ctx):
    """emit(ctx=B) bên trong use_trace(A): event của B không được mang span_id/parent/timing của A."""
    other = TraceContext.new(project_id='p1')
    step = {k: v for k, v in VALID[EventType.AGENT_STEP].items() if k != 'duration_ms'}
    with use_trace(ctx) as root:
        with span('tool') as sp:
            same = emit(EventType.AGENT_TOOL_CALLED, VALID[EventType.AGENT_TOOL_CALLED], ctx=ctx)
            foreign = emit(EventType.AGENT_TOOL_CALLED, {**VALID[EventType.AGENT_TOOL_CALLED], 'span_id': 'spn_b'},
                           ctx=other)
            with pytest.raises(TraceSchemaError):  # duration_ms bắt buộc: không mượn timing span của trace A
                emit(EventType.AGENT_STEP, {**step, 'span_id': 'spn_b'}, ctx=other)
    assert same.span_id == sp.span_id and same.payload['parent_span_id'] == root.span_id  # cùng ctx: như cũ
    assert foreign.trace_id == other.trace_id and foreign.span_id == 'spn_b'
    assert foreign.payload['parent_span_id'] is None
    assert store.span_parents(other.trace_id) == {'spn_b': None}


def test_read_back_by_trace_run_action_in_time_order(store, ctx):
    times = [T0 + timedelta(seconds=s) for s in (3, 1, 2)]
    with use_trace(ctx), span():
        for i, t in enumerate(times):
            emit(EventType.AGENT_STEP, {**VALID[EventType.AGENT_STEP], 'step_index': i}, occurred_at=t)
        emit(EventType.F07_VALIDATION, VALID[EventType.F07_VALIDATION], occurred_at=T0 + timedelta(seconds=4))
    cont = ctx.continuation()
    assert cont.trace_id == ctx.trace_id and cont.run_id != ctx.run_id and cont.thread_id == ctx.thread_id
    with use_trace(cont), span():
        emit(EventType.F06_REVIEW, VALID[EventType.F06_REVIEW], occurred_at=T0 + timedelta(seconds=5))
    trace = get_trace(ctx.trace_id)
    assert [e.occurred_at for e in trace] == sorted(e.occurred_at for e in trace)
    assert [e.payload.get('step_index') for e in trace[:3]] == [1, 2, 0]
    assert len(get_run(ctx.run_id)) == 4 and len(get_run(cont.run_id)) == 1
    assert [e.event_type for e in get_action_events('act1')] == [EventType.F07_VALIDATION, EventType.F06_REVIEW]


def test_audit_written_pseudonymized_idempotent_and_append_only(store):
    ev = make_audit_event(actor_ref='user-owner', event_type='f06.review.decision', result='APPROVE->APPROVED',
                          action_id='act1', revision=1, occurred_at=T0)
    saved = record_audit(ev)
    record_audit(ev)
    [back] = get_audit(action_id='act1')
    assert store.count('audit_events') == 1
    assert back.actor_ref == saved.actor_ref == pseudonymize('user-owner')
    assert back.occurred_at == T0
    with pytest.raises(Exception, match='chỉ được ghi thêm'):
        store._conn.execute("UPDATE audit_events SET result='x'")
    with pytest.raises(Exception, match='không được xóa'):
        store._conn.execute('DELETE FROM audit_events')


def test_purge_removes_only_traces_older_than_30_days(store, ctx):
    with use_trace(ctx), span():
        emit(EventType.AGENT_STEP, VALID[EventType.AGENT_STEP], occurred_at=T0 - timedelta(days=31))
        emit(EventType.AGENT_STEP, VALID[EventType.AGENT_STEP], occurred_at=T0 - timedelta(days=29))
    record_audit(make_audit_event(actor_ref='u', event_type='x', result='OK', occurred_at=T0 - timedelta(days=400)))
    assert purge_expired_traces(T0) == 1
    assert [e.occurred_at for e in get_trace(ctx.trace_id)] == [T0 - timedelta(days=29)]
    assert store.count('audit_events') == 1
    with pytest.raises(ValueError):
        purge_expired_traces(datetime(2026, 1, 1))  # không múi giờ


def test_concurrent_writes_from_many_threads(store):
    errors = []

    def worker(n):
        try:
            c = TraceContext.new(thread_id=f'th{n}', project_id='p1')
            with use_trace(c):
                for i in range(25):
                    with span():
                        emit(EventType.AGENT_STEP, {**VALID[EventType.AGENT_STEP], 'step_index': i})
                record_audit(make_audit_event(actor_ref=f'u{n}', event_type='x', result='OK'))
        except Exception as e:  # pragma: no cover
            errors.append(e)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert store.count('trace_events') == 200 and store.count('audit_events') == 8


def test_default_store_uses_settings_path(tmp_path, monkeypatch):
    from observability import get_store
    db = tmp_path / 'sub' / 'taskmate.sqlite3'
    monkeypatch.setenv('SQLITE_DB_PATH', str(db))
    old = set_default_store(None)
    try:
        s = get_store()
        assert s.path == str(db) and db.exists()
        s.close()
    finally:
        set_default_store(old)


# ---------------------------------------------------------------------- R3: audit không bị bỏ im lặng

def test_many_audits_can_link_to_the_same_trace_event(store):
    from observability import AuditConflictError
    a1 = make_audit_event(actor_ref='u', event_type='f06.review.decision', result='APPROVED', event_id='evt_X',
                          occurred_at=T0)
    a2 = make_audit_event(actor_ref='u', event_type='f08.execution', result='SUCCESS', event_id='evt_X',
                          occurred_at=T0)
    record_audit(a1)
    record_audit(a2)
    record_audit(a1)  # retry cùng object → không nhân đôi
    assert [a.event_type for a in get_audit(event_id='evt_X')] == ['f06.review.decision', 'f08.execution']
    assert store.count('audit_events') == 2
    with pytest.raises(AuditConflictError):
        record_audit(a1.model_copy(update={'result': 'REJECTED'}))  # cùng audit_id, nội dung khác
    assert store.count('audit_events') == 2


def test_old_schema_with_unique_audit_event_id_is_refused(tmp_path):
    import sqlite3
    db = tmp_path / 'old.sqlite3'
    con = sqlite3.connect(db)
    con.execute('CREATE TABLE audit_events (seq INTEGER PRIMARY KEY AUTOINCREMENT, audit_id TEXT NOT NULL UNIQUE, '
                'event_id TEXT NOT NULL UNIQUE, action_id TEXT, revision INTEGER, actor_ref TEXT NOT NULL, '
                'event_type TEXT NOT NULL, before_fingerprint TEXT, after_fingerprint TEXT, result TEXT NOT NULL, '
                'occurred_at TEXT NOT NULL, recorded_at TEXT NOT NULL)')
    con.commit()
    con.close()
    with pytest.raises(RuntimeError, match='phiên bản cũ'):
        TraceStore(db)


# ---------------------------------------------------------------------- R4: salt ngoài development/test

@pytest.mark.parametrize('env', ['staging', 'demo', 'production'])
def test_non_dev_env_requires_strong_secret_salt(monkeypatch, env):
    from observability import PseudonymizationError
    from observability.privacy import DEV_PSEUDONYM_SALT
    monkeypatch.setenv('APP_ENV', env)
    for bad in ('', 'short', DEV_PSEUDONYM_SALT):
        if bad:
            monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', bad)
        else:
            monkeypatch.delenv('TASKMATE_PSEUDONYM_SALT', raising=False)
        with pytest.raises(PseudonymizationError):
            pseudonymize('u1')
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'a-real-secret-salt-123456')
    assert pseudonymize('u1').startswith('psn_')


@pytest.mark.parametrize('env', [None, 'development', 'test'])
def test_dev_envs_may_use_dev_salt(monkeypatch, env):
    monkeypatch.delenv('TASKMATE_PSEUDONYM_SALT', raising=False)
    if env is None:
        monkeypatch.delenv('APP_ENV', raising=False)
    else:
        monkeypatch.setenv('APP_ENV', env)
    assert pseudonymize('u1').startswith('psn_')


# ---------------------------------------------------------------------- redact: các chỗ lọt khi review

def test_redact_header_style_and_segment_keys():
    out = redact({'X-API-Key': 'sk-1', 'x-auth-token': 't1', 'pwd': 'p1', 'auth': 'a1', 'Access-Key': 'k1',
                  'author': 'Hưng', 'input_tokens': 7, 'pin_code': '1234'})
    assert out == {'X-API-Key': '***', 'x-auth-token': '***', 'pwd': '***', 'auth': '***', 'Access-Key': '***',
                   'author': 'Hưng', 'input_tokens': 7, 'pin_code': '***'}


@pytest.mark.parametrize('text,leak', [
    ('resp {"api_key": "sk-live-2"}', 'sk-live-2'),
    ("cfg {'client_secret': 'cs-9'}", 'cs-9'),
    ('GET /x?access_token=abc999&page=2', 'abc999'),
    ('Authorization: Token abc123def', 'abc123def'),
    ('Authorization: Basic dXNlcjpwYXNz', 'dXNlcjpwYXNz'),
    ('PLANE_API_TOKEN: "quoted value"', 'quoted value'),
    ('x-api-key=k-77', 'k-77'),
])
def test_redact_text_catches_embedded_secrets(text, leak):
    out = redact_text(text)
    assert leak not in out and '***' in out


def test_user_text_keys_are_fingerprinted_and_long_text_capped():
    chat = 'Tạo giúp anh task mã giảm giá, gấp lắm. ' * 30
    out = redact({'natural_language_request': chat, 'User-Request': chat, 'input': chat, 'content': chat,
                  'decision_summary': 'y' * 1000})
    for k in ('natural_language_request', 'User-Request', 'input', 'content'):
        assert out[k] == text_fingerprint(chat)
    assert len(out['decision_summary']) < 400 and 'cắt 700 ký tự' in out['decision_summary']
