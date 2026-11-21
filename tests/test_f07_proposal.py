"""validator.proposal.validate_proposal — SCHEMA/UPDATE/SCOPE/READ-001, evidence provenance, MEETING_SPAN, vai trò."""
import unicodedata
from datetime import timedelta

import pytest

from f07_helpers import (
    FP, HA, KHOA, MEETING_ID, MEETING_TEXT, NOW, OTHER, OWNER_CTX, P, READ, SCHEMA, SCOPE, UPDATE, YESTERDAY_VN,
    action, actor, dup, meeting_evidence, raw, snapshot, wi_evidence,
)
from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.models import (
    ApproverRole,
    AssignPayload,
    AttachCyclePayload,
    CreateWorkItemPayload,
    EventType,
    UpdateWorkItemPayload,
    ValidationResult,
)
from observability import TraceContext, TraceStore, get_trace, set_default_store, use_trace
from validator.context import InMemoryPlaneSnapshot
from validator.proposal import ProposalValidationResult, validate_proposal

SOURCES = {MEETING_ID: MEETING_TEXT}


def create(**p):
    return CreateWorkItemPayload(title='Sửa lỗi treo giỏ hàng trống', **p)


def upd(wid='wi-16', **p):
    return UpdateWorkItemPayload(work_item_id=wid, **(p or {'title': 'Tiêu đề mới'}))


def update_raw_with(field, value):
    d = raw(action(upd(priority='low')))
    d['payload'][field] = value
    return d


def tampered_hash():
    a = action(create())
    return raw(a, payload_hash='0' * 64)


# (case_id, builder, actor, snapshot kwargs, meeting_sources, expected rule ids)
CASES = [
    # ------------------------------------------------------------------ PASS
    ('pass-create-minimal', lambda: action(create()), HA, {}, None, []),
    ('pass-create-raw-dict', lambda: raw(action(create(priority='medium'))), HA, {}, None, []),
    ('pass-create-full-owner', lambda: action(create(assignee_ids=['m-khoa'], cycle_id='c-s12', label_ids=['l-backend'],
                                                     priority='high'), evidence=[wi_evidence()]),
     OWNER_CTX, {}, None, []),
    ('pass-update', lambda: action(upd(label_ids=['l-backend'])), HA, {}, None, []),
    ('pass-assign', lambda: action(AssignPayload(work_item_id='wi-18', assignee_ids=['m-ha'])), HA, {}, None, []),
    ('pass-attach-cycle', lambda: action(AttachCyclePayload(work_item_id='wi-18', cycle_id='c-s12')), HA, {}, None, []),
    ('pass-meeting-span', lambda: action(create(), evidence=[meeting_evidence()]), HA, {}, SOURCES, []),
    ('pass-read-incomplete-with-duplicates', lambda: action(create(), read_complete=False,
                                                            duplicate_candidates=[dup('wi-16')]),
     HA, {'wi_complete': True}, None, []),
    ('pass-duplicates-listed-search-incomplete', lambda: action(create(), duplicate_candidates=[dup('wi-16')]),
     HA, {'wi_complete': True}, None, []),
    # ------------------------------------------------------------------ SCHEMA-001
    ('schema-client-approved-field', lambda: raw(action(create()), approved=True), HA, {}, None, [SCHEMA]),
    ('schema-client-actor-id', lambda: raw(action(create()), actor_id='m-hung'), HA, {}, None, [SCHEMA]),
    ('schema-payload-extra', lambda: {**raw(action(create())),
                                      'payload': {**raw(action(create()))['payload'], 'approved_by': 'x'}},
     HA, {}, None, [SCHEMA]),
    ('schema-hash-mismatch', tampered_hash, HA, {}, None, [SCHEMA]),
    ('schema-not-a-dict', lambda: ['not', 'an', 'action'], HA, {}, None, [SCHEMA]),
    ('schema-update-no-fingerprint', lambda: action(upd(), fingerprint=None), HA, {}, None, [SCHEMA]),
    ('schema-assign-no-fingerprint', lambda: action(AssignPayload(work_item_id='wi-18', assignee_ids=['m-ha']),
                                                    fingerprint=None), HA, {}, None, [SCHEMA]),
    ('schema-attach-no-fingerprint', lambda: action(AttachCyclePayload(work_item_id='wi-18', cycle_id='c-s12'),
                                                    fingerprint=None), HA, {}, None, [SCHEMA]),
    ('schema-evidence-blank-provenance', lambda: action(create(), evidence=[wi_evidence(provenance='   ')]),
     HA, {}, None, [SCHEMA]),
    ('schema-evidence-captured-in-future', lambda: action(create(), evidence=[
        wi_evidence(captured_at=NOW + timedelta(hours=1))]), HA, {}, None, [SCHEMA]),
    ('schema-evidence-no-provenance-raw', lambda: _drop_evidence_field('provenance'), HA, {}, None, [SCHEMA]),
    ('schema-evidence-no-captured-at-raw', lambda: _drop_evidence_field('captured_at'), HA, {}, None, [SCHEMA]),
    # ------------------------------------------------------------------ UPDATE-001 (dict thô, D28)
    ('update-raw-assignee_ids', lambda: update_raw_with('assignee_ids', ['m-ha']), HA, {}, None, [UPDATE]),
    ('update-raw-cycle_id', lambda: update_raw_with('cycle_id', 'c-s12'), HA, {}, None, [UPDATE]),
    # ------------------------------------------------------------------ SCOPE-001
    ('scope-project-other', lambda: action(create(), project_id=OTHER), HA, {}, None, [SCOPE]),
    ('scope-assignee-not-eligible', lambda: action(create(assignee_ids=['m-off'])), OWNER_CTX, {}, None, [SCOPE]),
    ('scope-assignee-removed', lambda: action(create(assignee_ids=['m-left'])), OWNER_CTX, {}, None, [SCOPE]),
    ('scope-assignee-foreign', lambda: action(create(assignee_ids=['m-foreign'])), OWNER_CTX, {}, None, [SCOPE]),
    ('scope-assignee-unknown', lambda: action(create(assignee_ids=['m-stranger'])), OWNER_CTX, {}, None, [SCOPE]),
    ('scope-cycle-foreign', lambda: action(create(cycle_id='c-foreign')), OWNER_CTX, {}, None, [SCOPE]),
    ('scope-label-foreign', lambda: action(create(label_ids=['l-foreign'])), HA, {}, None, [SCOPE]),
    ('scope-work-item-foreign', lambda: action(upd('wi-foreign')), HA, {}, None, [SCOPE]),
    ('scope-work-item-missing', lambda: action(upd('wi-999')), HA, {}, None, [SCOPE]),
    ('scope-evidence-other-project', lambda: action(create(), evidence=[wi_evidence(project_id=OTHER)]),
     HA, {}, None, [SCOPE]),
    ('scope-evidence-no-project', lambda: action(create(), evidence=[wi_evidence(project_id=None)]),
     HA, {}, None, [SCOPE]),
    ('scope-evidence-work-item-missing', lambda: action(create(), evidence=[wi_evidence('wi-999')]),
     HA, {}, None, [SCOPE]),
    ('scope-actor-not-member', lambda: action(create()), actor('m-stranger'), {}, None, [SCOPE]),
    ('scope-duplicate-candidate-foreign', lambda: action(create(), duplicate_candidates=[dup('wi-foreign')]),
     HA, {}, None, [SCOPE]),
    # ------------------------------------------------------------------ READ-001
    ('read-create-incomplete-no-duplicates', lambda: action(create(), read_complete=False), HA, {}, None, [READ]),
    ('read-create-search-incomplete', lambda: action(create()), HA, {'wi_complete': False}, None, [READ]),
    ('read-members-incomplete', lambda: action(create(assignee_ids=['m-stranger'])), OWNER_CTX,
     {'members_complete': False}, None, [READ]),
    ('read-labels-incomplete', lambda: action(create(label_ids=['l-new'])), HA, {'labels_complete': False}, None,
     [READ]),
    ('read-work-item-unknown', lambda: action(upd('wi-999')), HA, {'wi_complete': False}, None, [READ]),
    # ------------------------------------------------------------------ MEETING_SPAN lệch nguồn
    ('span-source-missing', lambda: action(create(), evidence=[meeting_evidence()]), HA, {}, None, [SCHEMA]),
    ('span-source-unknown-id', lambda: action(create(), evidence=[meeting_evidence(source_id='meet-x')]), HA, {},
     SOURCES, [SCHEMA]),
    ('span-hash-mismatch', lambda: action(create(), evidence=[meeting_evidence(source_hash='1' * 64)]), HA, {},
     SOURCES, [SCHEMA]),
    ('span-shifted-by-one', lambda: action(create(), evidence=[_shifted_span()]), HA, {}, SOURCES, [SCHEMA]),
    ('span-out-of-range', lambda: action(create(), evidence=[meeting_evidence(start=5, end=10_000)]), HA, {},
     SOURCES, [SCHEMA]),
    ('span-excerpt-edited', lambda: action(create(), evidence=[meeting_evidence(excerpt='Hà sửa lỗi treo giỏ hàng ĐẦY')]),
     HA, {}, SOURCES, [SCHEMA]),
]


def _drop_evidence_field(field):
    d = raw(action(create(), evidence=[wi_evidence()]))
    del d['evidence_refs'][0][field]
    return d


def _shifted_span():
    ev = meeting_evidence()
    return meeting_evidence(start=ev.span_start + 1, end=ev.span_end + 1)


@pytest.mark.parametrize('case_id,build,who,snap_kw,sources,expected', CASES, ids=[c[0] for c in CASES])
def test_rule_cases(case_id, build, who, snap_kw, sources, expected):
    res = validate_proposal(build(), who, snapshot(**snap_kw), now=NOW, meeting_sources=sources)
    assert isinstance(res, ValidationResult) and isinstance(res, ProposalValidationResult)
    assert res.policy_rule_ids == expected, [e.model_dump() for e in res.errors]
    assert res.passed == (not expected)
    for e in res.errors:
        rule = PolicyRuleId(e.policy_rule_id)
        assert e.code == RULE_ERROR_CODE[rule] and e.retryable == default_retryable(e.code)
        for leak in ('m-', 'wi-', 'proj-', 'c-s12', 'l-'):
            assert leak not in e.safe_message


def test_every_implemented_proposal_rule_has_pass_and_fail_case():
    failing = {r for c in CASES for r in c[5]}
    assert failing == {SCHEMA, UPDATE, SCOPE, READ}
    assert any(not c[5] for c in CASES)


def test_many_errors_collected_in_one_result():
    a = action(upd('wi-foreign', label_ids=['l-foreign']), project_id=OTHER, fingerprint=None,
               evidence=[wi_evidence(project_id=None), meeting_evidence(source_hash='2' * 64)])
    d = raw(a, payload_hash='0' * 64)
    d['payload']['cycle_id'] = 'c-s12'
    res = validate_proposal(d, HA, snapshot(), now=NOW, meeting_sources=SOURCES)
    assert res.policy_rule_ids == sorted([SCHEMA, SCOPE, UPDATE])
    fields = {(e.policy_rule_id, (e.details or {}).get('field')) for e in res.errors}
    assert {(SCHEMA, 'payload_hash'), (SCHEMA, 'before_state_fingerprint'), (SCOPE, 'project_id'),
            (SCOPE, 'payload.work_item_id'), (SCOPE, 'payload.label_ids[0]'), (SCOPE, 'evidence_refs[0].project_id'),
            (SCHEMA, 'evidence_refs[1]')} <= fields
    assert any(e.policy_rule_id == UPDATE for e in res.errors)


def test_schema_failure_keeps_raw_identity_and_has_no_role():
    d = raw(action(create(), action_id='act-77', revision=3), approved=True, actor_id='m-hung')
    res = validate_proposal(d, HA, snapshot(), now=NOW)
    assert (res.action_id, res.revision, res.required_role, res.policy_rule_ids) == ('act-77', 3, None, [SCHEMA])
    assert {'actor_id', 'approved'} <= set(res.errors[0].details['fields'])


def test_prebuilt_object_is_reparsed():
    a = action(create(assignee_ids=['m-ha']))
    a.payload.assignee_ids.append('m-khoa')  # D17: tối đa 1 assignee — validate_assignment không bắt
    a.payload_hash = a.expected_payload_hash()
    assert validate_proposal(a, HA, snapshot(), now=NOW).policy_rule_ids == [SCHEMA]


def test_meeting_span_accepts_nfd_and_crlf_source():
    nfd_source = {MEETING_ID: unicodedata.normalize('NFD', MEETING_TEXT)}
    res = validate_proposal(action(create(), evidence=[meeting_evidence()]), HA, snapshot(), now=NOW,
                            meeting_sources=nfd_source)
    assert res.passed


def test_span_mismatch_reports_reasons():
    res = validate_proposal(action(create(), evidence=[_shifted_span()]), HA, snapshot(), now=NOW,
                            meeting_sources=SOURCES)
    assert res.errors[0].details == {'field': 'evidence_refs[0]', 'reasons': ['excerpt']}


# ---------------------------------------------------------------------- required_role trong kết quả

@pytest.mark.parametrize('build,who,role,reasons', [
    (lambda: action(create()), HA, ApproverRole.MEMBER, []),
    (lambda: action(create(assignee_ids=['m-ha'])), HA, ApproverRole.MEMBER, []),
    (lambda: action(create(assignee_ids=['m-ha'])), KHOA, ApproverRole.OWNER, ['assign_other']),
    (lambda: action(create(due_date=YESTERDAY_VN)), HA, ApproverRole.OWNER, ['due_date_past']),
    (lambda: action(AttachCyclePayload(work_item_id='wi-18', cycle_id='c-s12')), HA, ApproverRole.OWNER, ['cycle']),
    # wi-17 đang high, trong Cycle, giao cho m-khoa: m-ha sửa tiêu đề vẫn cần OWNER
    (lambda: action(upd('wi-17')), HA, ApproverRole.OWNER,
     ['current_priority_high', 'current_in_cycle', 'current_assigned_other']),
    # m-ha sửa việc của chính mình, priority thấp
    (lambda: action(upd('wi-16')), HA, ApproverRole.MEMBER, []),
])
def test_result_carries_required_role(build, who, role, reasons):
    res = validate_proposal(build(), who, snapshot(), now=NOW)
    assert res.passed and res.required_role == role and res.role_reasons == reasons
    plain = res.as_validation_result()
    assert type(plain) is ValidationResult and plain.passed


# ---------------------------------------------------------------------- lỗi lập trình / bảo mật

def test_requires_authenticated_actor_context():
    from validator import ActorContext
    with pytest.raises(TypeError):
        validate_proposal(action(create()), ActorContext(actor_id='m-ha', project_id=P), snapshot(), now=NOW)


def test_snapshot_must_match_actor_project():
    with pytest.raises(ValueError):
        validate_proposal(action(create()), HA, InMemoryPlaneSnapshot(OTHER), now=NOW)


def test_now_must_be_aware():
    with pytest.raises(ValueError):
        validate_proposal(action(create()), HA, snapshot(), now=NOW.replace(tzinfo=None))


def test_new_modules_do_not_import_llm_network_or_credentials():
    import ast
    import pathlib
    banned = {'anthropic', 'openai', 'langchain', 'langgraph', 'executor', 'requests', 'httpx', 'urllib', 'socket',
              'aiohttp'}
    files = sorted(pathlib.Path('validator').glob('*.py'))
    assert {'approval.py', 'revalidate.py', 'fingerprint.py', 'proposal.py'} <= {f.name for f in files}
    for path in files:
        name, src = path.name, path.read_text(encoding='utf-8')
        tree = ast.parse(src)
        mods = [n.module or '' for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        mods += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        assert not any(m.split('.')[0] in banned for m in mods), name
        assert 'PLANE_WRITE_TOKEN' not in src and 'get_plane_write_token' not in src


# ---------------------------------------------------------------------- trace

@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'test-salt')
    s = TraceStore(tmp_path / 'f07.sqlite3')
    old = set_default_store(s)
    yield s
    set_default_store(old)
    s.close()


def test_emits_one_event_inside_trace(store):
    ctx = TraceContext.new(project_id=P, actor_ref=HA.actor_id)
    with use_trace(ctx):
        validate_proposal(action(create(), project_id=OTHER), HA, snapshot(), now=NOW)
    events = [e for e in get_trace(ctx.trace_id, store=store) if e.event_type == EventType.F07_VALIDATION]
    assert len(events) == 1
    p = events[0].payload
    assert p['passed'] is False and p['policy_rule_ids'] == [SCOPE] and p['permission_result'] == 'REQUIRED_MEMBER'
    assert p['safe_error_code'] == 'SCOPE_VIOLATION'


def test_no_trace_context_means_no_event(store):
    validate_proposal(action(create()), HA, snapshot(), now=NOW)
    assert store.count('trace_events') == 0
    validate_proposal(action(create()), HA, snapshot(), now=NOW, trace_ctx=TraceContext.new(project_id=P))
    assert store.count('trace_events') == 1


def test_fingerprint_present_passes_for_update():
    assert validate_proposal(action(upd(), fingerprint=FP), HA, snapshot(), now=NOW).passed
