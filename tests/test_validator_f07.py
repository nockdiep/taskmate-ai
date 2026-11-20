"""F07 validator — schema / ID / scope / read-complete. Mock snapshot riêng (fixtures/ chưa có dữ liệu Plane)."""
from datetime import date, datetime, timezone

import pytest

from shared.errors import RULE_ERROR_CODE, PolicyRuleId
from shared.hashing import compute_payload_hash
from shared.models import (
    AssignPayload,
    AttachCyclePayload,
    CreateWorkItemPayload,
    DuplicateCandidate,
    ErrorCode,
    EventType,
    EvidenceRef,
    MemberSummary,
    Operation,
    PaginatedResult,
    PlaneRef,
    ProposedAction,
    UpdateWorkItemPayload,
    WorkItemSummary,
)
from observability import TraceContext, TraceStore, get_trace, set_default_store, use_trace
from validator import RULES, ActorContext, InMemoryPlaneSnapshot, WorkItemLookup, validate_proposal

P = 'proj-minishop'
OTHER = 'proj-other'
T = datetime(2026, 11, 18, 2, 0, tzinfo=timezone.utc)
ACTOR = ActorContext(actor_id='m-hung', project_id=P)  # Plane member ID của người dùng (từ server session)

SCHEMA, UPDATE, SCOPE, READ = (PolicyRuleId.SCHEMA_001.value, PolicyRuleId.UPDATE_001.value,
                               PolicyRuleId.SCOPE_001.value, PolicyRuleId.READ_001.value)


# ---------------------------------------------------------------------- mock Plane snapshot

def _member(mid, *, project=P, eligible=True, status='active'):
    return MemberSummary(member_id=mid, project_id=project, display_name=mid, status=status, role='member',
                         eligible=eligible, fetched_at=T)


def _ref(rid, kind, project=P):
    return PlaneRef(id=rid, project_id=project, name=rid, kind=kind)


def _wi(wid, project=P):
    return WorkItemSummary(work_item_id=wid, project_id=project, title=wid, created_at=T, updated_at=T)


def _page(items, complete=True):
    return PaginatedResult(items=items, complete=complete, next_cursor=None if complete else 'cur-2', fetched_at=T)


def snapshot(*, members_complete=True, cycles_complete=True, labels_complete=True, wi_complete=True):
    return InMemoryPlaneSnapshot(
        P,
        members=_page([_member('m-hung', eligible=False), _member('m-ha'), _member('m-khoa'),
                       _member('m-off', eligible=False),
                       _member('m-left', status='removed'), _member('m-foreign', project=OTHER)], members_complete),
        cycles=_page([_ref('c-s12', 'CYCLE'), _ref('c-foreign', 'CYCLE', OTHER)], cycles_complete),
        labels=_page([_ref('l-backend', 'LABEL'), _ref('l-mobile', 'LABEL'), _ref('l-foreign', 'LABEL', OTHER),
                      _ref('c-s12-as-label', 'CYCLE')], labels_complete),
        states=_page([_ref('s-todo', 'STATE')]),
        work_items=_page([_wi('wi-16'), _wi('wi-foreign', OTHER)], wi_complete),
    )


# ---------------------------------------------------------------------- action builders

def action(payload, *, project_id=P, read_complete=True, evidence=(), revision=1, action_id='act-1', **kw):
    h = compute_payload_hash(action_id=action_id, project_id=project_id, operation=payload.operation,
                             revision=revision, payload=payload)
    return ProposedAction(action_id=action_id, project_id=project_id, source_feature='F05',
                          operation=payload.operation, payload=payload, evidence_refs=list(evidence),
                          read_complete=read_complete, assignment_resolution='EXPLICIT_RESOLVED',
                          revision=revision, payload_hash=h, status='DRAFT', created_at=T, **kw)


def create(**p):
    return CreateWorkItemPayload(title='Sửa lỗi treo giỏ hàng trống', **p)


def raw(a: ProposedAction, **changes):
    d = a.model_dump(mode='json')
    for path, v in changes.items():
        tgt = d
        *parents, last = path.split('__')
        for k in parents:
            tgt = tgt[k]
        tgt[last] = v
    return d


def evidence(project_id):
    return EvidenceRef(kind='PLANE_WORK_ITEM', source_id='wi-16', project_id=project_id, provenance='mock',
                       captured_at=T)


def update_raw_with(field, value):
    a = action(UpdateWorkItemPayload(work_item_id='wi-16', priority='high'))
    d = raw(a)
    d['payload'][field] = value
    return d


def wi_evidence(source_id, project_id=None):
    return EvidenceRef(kind='PLANE_WORK_ITEM', source_id=source_id, project_id=project_id, provenance='mock',
                       captured_at=T)


def dup(work_item_id):
    return DuplicateCandidate(work_item_id=work_item_id, title='Ứng viên trùng', match_basis='title', observed_at=T)


def prebuilt_mutated_two_assignees():
    """Object hợp lệ rồi bị sửa list tại chỗ (validate_assignment không bắt) + tính lại hash → vi phạm D17."""
    a = action(create(assignee_ids=['m-ha']))
    a.payload.assignee_ids.append('m-khoa')
    a.payload_hash = a.expected_payload_hash()
    return a


def prebuilt_constructed_operation_mismatch():
    """model_construct bỏ qua validator: operation CREATE nhưng payload ASSIGN (vi phạm D12), hash khớp."""
    good = action(AssignPayload(work_item_id='wi-16', assignee_ids=['m-ha']))
    h = compute_payload_hash(action_id=good.action_id, project_id=P, operation='CREATE_WORK_ITEM', revision=1,
                             payload=good.payload)
    return ProposedAction.model_construct(**{**dict(good), 'operation': Operation.CREATE_WORK_ITEM, 'payload_hash': h})


# ---------------------------------------------------------------------- bảng ca kiểm thử
# (case_id, builder, snapshot kwargs, expected rule ids (thứ tự), expected ErrorCode đầu tiên)
CASES = [
    # ---- PASS
    ('pass-create-full', lambda: action(create(priority='medium', due_date=date(2026, 11, 20), assignee_ids=['m-ha'],
                                               cycle_id='c-s12', label_ids=['l-backend', 'l-mobile']),
                                        evidence=[evidence(P)]), {}, [], None),
    ('pass-create-minimal-raw-dict', lambda: raw(action(create())), {}, [], None),
    ('pass-update-labels', lambda: action(UpdateWorkItemPayload(work_item_id='wi-16', label_ids=['l-backend'])), {}, [], None),
    ('pass-update-raw-dict', lambda: raw(action(UpdateWorkItemPayload(work_item_id='wi-16', due_date=None))), {}, [], None),
    ('pass-assign', lambda: action(AssignPayload(work_item_id='wi-16', assignee_ids=['m-khoa'])), {}, [], None),
    ('pass-unassign', lambda: action(AssignPayload(work_item_id='wi-16', assignee_ids=[])), {}, [], None),
    ('pass-attach-cycle', lambda: action(AttachCyclePayload(work_item_id='wi-16', cycle_id='c-s12')), {}, [], None),
    ('pass-member-found-although-list-incomplete',
     lambda: action(AssignPayload(work_item_id='wi-16', assignee_ids=['m-ha'])), {'members_complete': False}, [], None),
    ('pass-evidence-without-project', lambda: action(create(), evidence=[evidence(None)]), {}, [], None),
    ('pass-duplicate-candidate-exists', lambda: action(create(), duplicate_candidates=[dup('wi-16')]), {}, [], None),
    ('pass-meeting-span-evidence-not-looked-up',  # chưa có nguồn tra MEETING_SPAN trong snapshot (giới hạn đã ghi)
     lambda: action(create(), evidence=[EvidenceRef(kind='MEETING_SPAN', source_id='BB-03', project_id=P,
                                                    source_hash='a' * 64, span_start=0, span_end=10,
                                                    provenance='mock', captured_at=T)]), {}, [], None),

    # ---- F07-SCHEMA-001
    ('schema-unknown-field', lambda: raw(action(create()), actor_id='user-owner'), {}, [SCHEMA], ErrorCode.VALIDATION_FAILED),
    ('schema-wrong-type', lambda: raw(action(create()), revision='một'), {}, [SCHEMA], ErrorCode.VALIDATION_FAILED),
    ('schema-operation-mismatch', lambda: raw(action(create()), operation='ASSIGN'), {}, [SCHEMA], ErrorCode.VALIDATION_FAILED),
    ('schema-hash-bad-format', lambda: raw(action(create()), payload_hash='abc'), {}, [SCHEMA], ErrorCode.VALIDATION_FAILED),
    ('schema-hash-mismatch', lambda: raw(action(create()), payload__title='Tiêu đề đã bị sửa'), {}, [SCHEMA],
     ErrorCode.VALIDATION_FAILED),
    ('schema-not-a-dict', lambda: ['không', 'phải', 'dict'], {}, [SCHEMA], ErrorCode.VALIDATION_FAILED),
    ('schema-prebuilt-object-mutated-two-assignees', prebuilt_mutated_two_assignees, {}, [SCHEMA],
     ErrorCode.VALIDATION_FAILED),
    ('schema-prebuilt-object-constructed-operation-mismatch', prebuilt_constructed_operation_mismatch, {}, [SCHEMA],
     ErrorCode.VALIDATION_FAILED),
    ('schema-broken-stops-other-checks',
     lambda: raw(action(create(assignee_ids=['m-ghost']), project_id=OTHER), extra='x'), {}, [SCHEMA],
     ErrorCode.VALIDATION_FAILED),

    # ---- F07-UPDATE-001 (dict thô; hash tính trên payload không có trường cấm nên chỉ còn UPDATE-001)
    ('update-cycle-id-raw', lambda: update_raw_with('cycle_id', 'c-s12'), {}, [UPDATE], ErrorCode.VALIDATION_FAILED),
    ('update-assignee-ids-raw', lambda: update_raw_with('assignee_ids', ['m-ha']), {}, [UPDATE], ErrorCode.VALIDATION_FAILED),
    ('update-forbidden-plus-other-schema-error',
     lambda: {**update_raw_with('cycle_id', 'c-s12'), 'status': 'NOT_A_STATUS'}, {}, [UPDATE, SCHEMA],
     ErrorCode.VALIDATION_FAILED),

    # ---- F07-SCOPE-001
    ('scope-project-mismatch', lambda: action(create(), project_id=OTHER), {}, [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-member-unknown', lambda: action(create(assignee_ids=['m-ghost'])), {}, [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-member-not-eligible', lambda: action(AssignPayload(work_item_id='wi-16', assignee_ids=['m-off'])), {},
     [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-member-inactive', lambda: action(create(assignee_ids=['m-left'])), {}, [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-member-of-other-project', lambda: action(create(assignee_ids=['m-foreign'])), {}, [SCOPE],
     ErrorCode.SCOPE_VIOLATION),
    ('scope-label-of-other-project', lambda: action(UpdateWorkItemPayload(work_item_id='wi-16', label_ids=['l-foreign'])),
     {}, [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-cycle-of-other-project', lambda: action(AttachCyclePayload(work_item_id='wi-16', cycle_id='c-foreign')), {},
     [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-cycle-id-used-as-label', lambda: action(create(label_ids=['c-s12-as-label'])), {}, [SCOPE],
     ErrorCode.SCOPE_VIOLATION),
    ('scope-work-item-not-found', lambda: action(AssignPayload(work_item_id='wi-ghost', assignee_ids=['m-ha'])), {},
     [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-work-item-of-other-project',
     lambda: action(UpdateWorkItemPayload(work_item_id='wi-foreign', title='Đổi tên')), {}, [SCOPE],
     ErrorCode.SCOPE_VIOLATION),
    ('scope-evidence-other-project', lambda: action(create(), evidence=[evidence(OTHER)]), {}, [SCOPE],
     ErrorCode.SCOPE_VIOLATION),
    ('scope-evidence-work-item-not-found', lambda: action(create(), evidence=[wi_evidence('wi-ghost', P)]), {},
     [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-evidence-work-item-of-other-project-no-project-id',  # project_id bỏ trống không được né kiểm tra
     lambda: action(create(), evidence=[wi_evidence('wi-foreign')]), {}, [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-duplicate-candidate-not-found', lambda: action(create(), duplicate_candidates=[dup('wi-ghost')]), {},
     [SCOPE], ErrorCode.SCOPE_VIOLATION),
    ('scope-duplicate-candidate-of-other-project', lambda: action(create(), duplicate_candidates=[dup('wi-foreign')]),
     {}, [SCOPE], ErrorCode.SCOPE_VIOLATION),

    # ---- F07-READ-001
    ('read-members-incomplete', lambda: action(create(assignee_ids=['m-ghost'])), {'members_complete': False}, [READ],
     ErrorCode.PAGINATION_INCOMPLETE),
    ('read-labels-incomplete', lambda: action(create(label_ids=['l-ghost'])), {'labels_complete': False}, [READ],
     ErrorCode.PAGINATION_INCOMPLETE),
    ('read-cycles-incomplete', lambda: action(AttachCyclePayload(work_item_id='wi-16', cycle_id='c-ghost')),
     {'cycles_complete': False}, [READ], ErrorCode.PAGINATION_INCOMPLETE),
    ('read-work-items-incomplete', lambda: action(AssignPayload(work_item_id='wi-ghost', assignee_ids=['m-ha'])),
     {'wi_complete': False}, [READ], ErrorCode.PAGINATION_INCOMPLETE),
    ('read-create-without-read-complete', lambda: action(create(), read_complete=False), {}, [READ],
     ErrorCode.PAGINATION_INCOMPLETE),
    ('read-evidence-work-items-incomplete', lambda: action(create(), evidence=[wi_evidence('wi-ghost', P)]),
     {'wi_complete': False}, [READ], ErrorCode.PAGINATION_INCOMPLETE),
    ('read-duplicate-candidate-work-items-incomplete', lambda: action(create(), duplicate_candidates=[dup('wi-ghost')]),
     {'wi_complete': False}, [READ], ErrorCode.PAGINATION_INCOMPLETE),

    # ---- nhiều lỗi cùng lúc (không dừng ở lỗi đầu)
    ('multi-errors', lambda: action(create(assignee_ids=['m-off'], cycle_id='c-foreign', label_ids=['l-ghost']),
                                    project_id=OTHER, read_complete=False, evidence=[evidence(OTHER)]),
     {'labels_complete': False}, [SCOPE, READ], ErrorCode.SCOPE_VIOLATION),
]


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv('TASKMATE_PSEUDONYM_SALT', 'test-salt')
    s = TraceStore(tmp_path / 'f07.sqlite3')
    old = set_default_store(s)
    yield s
    set_default_store(old)
    s.close()


@pytest.mark.parametrize('case_id,build,snap_kw,expected_rules,first_code', CASES, ids=[c[0] for c in CASES])
def test_rule_cases(store, case_id, build, snap_kw, expected_rules, first_code):
    res = validate_proposal(build(), ACTOR, snapshot(**snap_kw), now=T)
    assert res.policy_rule_ids == expected_rules
    assert res.passed is (not expected_rules)
    if first_code is not None:
        assert res.errors[0].code == first_code
    for err in res.errors:
        assert err.policy_rule_id is not None
        assert err.code == RULE_ERROR_CODE[PolicyRuleId(err.policy_rule_id)]
        assert err.retryable is (err.code == ErrorCode.PAGINATION_INCOMPLETE)  # chỉ lỗi đọc mới retry


def test_every_implemented_rule_has_pass_and_fail_case():
    prefixes = {SCHEMA: 'schema-', UPDATE: 'update-', SCOPE: 'scope-', READ: 'read-'}
    implemented = {r.value for r, meta in RULES.items() if meta['implemented']}
    assert implemented == set(prefixes)
    ids = [c[0] for c in CASES]
    assert any(i.startswith('pass-') for i in ids)
    for rule, prefix in prefixes.items():
        assert any(i.startswith(prefix) for i in ids), rule


def test_multi_errors_collects_everything(store):
    a = action(create(assignee_ids=['m-off'], cycle_id='c-foreign', label_ids=['l-ghost']), project_id=OTHER,
               read_complete=False, evidence=[evidence(OTHER)])
    res = validate_proposal(a, ACTOR, snapshot(labels_complete=False), now=T)
    fields = [(e.policy_rule_id, (e.details or {}).get('field')) for e in res.errors]
    assert fields == [
        (SCOPE, 'project_id'),
        (SCOPE, 'payload.assignee_ids[0]'),
        (SCOPE, 'payload.cycle_id'),
        (READ, 'payload.label_ids[0]'),
        (SCOPE, 'evidence_refs[0].project_id'),
        (READ, 'read_complete'),
    ]


def test_update_raw_with_cycle_id_reports_update_rule_not_generic_schema(store):
    res = validate_proposal(update_raw_with('cycle_id', 'c-s12'), ACTOR, snapshot(), now=T)
    [err] = res.errors
    assert err.policy_rule_id == UPDATE and err.details == {'fields': ['payload.cycle_id']}


def test_schema_error_keeps_raw_identity_and_reports_field_paths_only(store):
    d = raw(action(create(), action_id='act-raw', revision=2), actor_id='user-owner')
    res = validate_proposal(d, ACTOR, snapshot(), now=T)
    assert (res.action_id, res.revision) == ('act-raw', 2)
    assert res.errors[0].details == {'fields': ['actor_id']}
    bad = validate_proposal({'revision': 0}, ACTOR, snapshot(), now=T)
    assert (bad.action_id, bad.revision) == ('unknown', 1)


def test_safe_messages_do_not_leak_internal_ids(store):
    secrets = ['m-ghost', 'm-off', 'c-foreign', 'l-ghost', OTHER, P, 'wi-', 'm-hung', 'act-1']
    for _, build, kw, _, _ in CASES:
        for err in validate_proposal(build(), ACTOR, snapshot(**kw), now=T).errors:
            assert not any(s in err.safe_message for s in secrets), err.safe_message
            assert any(ch in err.safe_message for ch in 'ăâđêôơưạảấầẩẫậắằẳẵặẹẻẽếềểễệịọỏốồổỗộớờởỡợụủứừửữựỳỵỷỹ')


def test_each_validation_emits_exactly_one_trace_event(store):
    ctx = TraceContext.new(thread_id='th-1', project_id=P, actor_ref=ACTOR.actor_id)
    with use_trace(ctx):
        ok = validate_proposal(action(create()), ACTOR, snapshot(), now=T)
        bad = validate_proposal(action(create(), project_id=OTHER, action_id='act-2'), ACTOR, snapshot(), now=T)
        broken = validate_proposal({'action_id': 'act-3', 'revision': 4}, ACTOR, snapshot(), now=T)
    events = get_trace(ctx.trace_id)
    assert [e.event_type for e in events] == [EventType.F07_VALIDATION] * 3
    p_ok, p_bad, p_broken = (e.payload for e in events)
    assert p_ok == {'action_id': 'act-1', 'revision': 1, 'passed': True, 'policy_rule_ids': [],
                    'safe_error_code': None, 'permission_result': 'SCOPE_OK_ROLE_NOT_EVALUATED'}
    assert p_bad['passed'] is False and p_bad['policy_rule_ids'] == [SCOPE]
    assert p_bad['safe_error_code'] == 'SCOPE_VIOLATION' and p_bad['permission_result'] == 'SCOPE_DENIED'
    assert p_broken['action_id'] == 'act-3' and p_broken['revision'] == 4 and p_broken['permission_result'] == 'NOT_EVALUATED'
    assert [e.action_id for e in events] == ['act-1', 'act-2', 'act-3']
    assert ok.passed and not bad.passed and not broken.passed


def test_validation_without_active_trace_still_emits(store):
    validate_proposal(action(create()), ACTOR, snapshot(), now=T)
    assert store.count('trace_events') == 1


def test_snapshot_must_belong_to_actor_project(store):
    with pytest.raises(ValueError):
        validate_proposal(action(create()), ActorContext(actor_id='u', project_id=OTHER), snapshot())


def test_snapshot_protocol_and_lookup():
    from validator import PlaneReadSnapshot
    assert isinstance(snapshot(), PlaneReadSnapshot)
    assert snapshot().get_work_item('wi-16').status == 'FOUND'
    assert snapshot().get_work_item('nope').status == 'NOT_FOUND'
    assert snapshot(wi_complete=False).get_work_item('nope').status == 'UNKNOWN'
    with pytest.raises(ValueError):
        WorkItemLookup('FOUND')


def test_validator_does_not_import_llm_or_executor():
    import ast
    import pathlib
    for py in pathlib.Path('validator').glob('*.py'):
        tree = ast.parse(py.read_text(encoding='utf-8'))
        mods = [n.module or '' for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)]
        mods += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
        assert not any(m.split('.')[0] in {'anthropic', 'openai', 'langchain', 'langgraph', 'executor'} for m in mods)


# ---------------------------------------------------------------------- R1: actor phải có quyền truy cập project

@pytest.mark.parametrize('actor_id,members_complete,rule,permission', [
    ('m-stranger', True, SCOPE, 'ACTOR_NO_ACCESS'),        # không có trong member list
    ('m-left', True, SCOPE, 'ACTOR_NO_ACCESS'),            # có nhưng status không active
    ('m-foreign', True, SCOPE, 'ACTOR_NO_ACCESS'),         # member của project khác
    ('m-stranger', False, READ, 'ACTOR_ACCESS_UNKNOWN'),   # member list đọc thiếu → không kết luận
])
def test_actor_without_access_is_rejected(store, actor_id, members_complete, rule, permission):
    ctx = TraceContext.new(project_id=P)
    with use_trace(ctx):
        res = validate_proposal(action(create()), ActorContext(actor_id=actor_id, project_id=P),
                                snapshot(members_complete=members_complete), now=T)
    assert res.policy_rule_ids == [rule]
    assert (res.errors[0].details or {}).get('field') == 'actor'
    assert get_trace(ctx.trace_id)[0].payload['permission_result'] == permission


def test_actor_access_does_not_require_eligible(store):
    # m-hung có eligible=False (không nhận việc) nhưng vẫn là member active → được đề xuất
    assert validate_proposal(action(create()), ACTOR, snapshot(), now=T).passed


# ---------------------------------------------------------------------- R2: dữ liệu không cung cấp = chưa đọc

def test_snapshot_data_not_provided_is_treated_as_incomplete(store):
    members = _page([_member('m-hung')])
    a = action(create(label_ids=['l-x'], cycle_id='c-x', assignee_ids=['m-x']))
    res = validate_proposal(a, ACTOR, InMemoryPlaneSnapshot(P, members=members), now=T)
    # members ĐÃ cung cấp đầy đủ → assignee lạ là SCOPE; cycles/labels KHÔNG cung cấp → READ (không kết luận)
    assert [(e.policy_rule_id, e.details['field']) for e in res.errors] == [
        (SCOPE, 'payload.assignee_ids[0]'), (READ, 'payload.cycle_id'), (READ, 'payload.label_ids[0]')]
    upd = action(UpdateWorkItemPayload(work_item_id='wi-1', title='x'))
    assert validate_proposal(upd, ACTOR, InMemoryPlaneSnapshot(P, members=members), now=T).policy_rule_ids == [READ]
    # Muốn khẳng định "không có label nào" phải truyền rõ danh sách rỗng complete=True
    explicit = InMemoryPlaneSnapshot(P, members=members, labels=_page([]))
    assert validate_proposal(action(create(label_ids=['l-x'])), ACTOR, explicit, now=T).policy_rule_ids == [SCOPE]
    # Không truyền members → chính actor cũng chưa xác minh được → READ-001
    assert validate_proposal(action(create()), ACTOR, InMemoryPlaneSnapshot(P), now=T).policy_rule_ids == [READ]


# ---------------------------------------------------------------------- audit fix: object dựng sẵn / evidence / dup IDs

def test_prebuilt_object_is_reparsed_and_reports_field_paths(store):
    res = validate_proposal(prebuilt_mutated_two_assignees(), ACTOR, snapshot(), now=T)
    [err] = res.errors
    assert err.policy_rule_id == SCHEMA and 'payload.CREATE_WORK_ITEM.assignee_ids' in err.details['fields']
    assert (res.action_id, res.revision) == ('act-1', 1)


def test_prebuilt_object_too_broken_to_serialize_is_schema_error(store):
    broken = ProposedAction.model_construct(action_id='act-g', revision=3)  # thiếu gần hết trường bắt buộc
    res = validate_proposal(broken, ACTOR, snapshot(), now=T)
    assert res.policy_rule_ids == [SCHEMA] and not res.passed
    assert (res.action_id, res.revision) == ('act-g', 3)


def test_valid_prebuilt_objects_of_every_operation_still_pass_unchanged(store):
    for a in (action(create(assignee_ids=['m-ha'], cycle_id='c-s12', label_ids=['l-backend'],
                            due_date=date(2026, 11, 20))),
              action(UpdateWorkItemPayload(work_item_id='wi-16', due_date=None)),
              action(AssignPayload(work_item_id='wi-16', assignee_ids=[])),
              action(AttachCyclePayload(work_item_id='wi-16', cycle_id='c-s12'))):
        before = a.model_dump(mode='json')
        assert validate_proposal(a, ACTOR, snapshot(), now=T).passed
        assert a.model_dump(mode='json') == before  # validator không sửa object của người gọi


def test_evidence_and_duplicate_errors_point_to_exact_field(store):
    a = action(create(), evidence=[wi_evidence('wi-16'), wi_evidence('wi-ghost')],
               duplicate_candidates=[dup('wi-16'), dup('wi-foreign')])
    res = validate_proposal(a, ACTOR, snapshot(), now=T)
    assert [(e.policy_rule_id, e.details['field']) for e in res.errors] == [
        (SCOPE, 'evidence_refs[1].source_id'), (SCOPE, 'duplicate_candidates[1].work_item_id')]
    assert res.errors[0].safe_message != res.errors[1].safe_message


# ---------------------------------------------------------------------- gap hunt: snapshot mâu thuẫn

def _snap_with(members=None, cycles=None, wis=None):
    return InMemoryPlaneSnapshot(
        P, members=_page(members or [_member('m-hung'), _member('m-ha')]),
        cycles=_page(cycles or [_ref('c-s12', 'CYCLE')]), labels=_page([]), states=_page([]),
        work_items=_page(wis or [_wi('wi-16')]))


CONFLICTS = [  # (id, action, snapshot, field) — trước bản vá, thứ tự bản ghi quyết định PASS/FAIL
    ('actor-active-then-removed', lambda: action(create()),
     lambda: _snap_with([_member('m-hung'), _member('m-hung', status='removed')]), 'actor'),
    ('actor-removed-then-active', lambda: action(create()),
     lambda: _snap_with([_member('m-hung', status='removed'), _member('m-hung')]), 'actor'),
    ('assignee-foreign-then-in-project', lambda: action(create(assignee_ids=['m-x'])),
     lambda: _snap_with([_member('m-hung'), _member('m-x', project=OTHER), _member('m-x')]), 'payload.assignee_ids[0]'),
    ('assignee-not-eligible-then-eligible', lambda: action(AssignPayload(work_item_id='wi-16', assignee_ids=['m-x'])),
     lambda: _snap_with([_member('m-hung'), _member('m-x', eligible=False), _member('m-x')]), 'payload.assignee_ids[0]'),
    ('cycle-foreign-then-in-project', lambda: action(create(cycle_id='c1')),
     lambda: _snap_with(cycles=[_ref('c1', 'CYCLE', OTHER), _ref('c1', 'CYCLE')]), 'payload.cycle_id'),
    ('work-item-in-project-then-foreign', lambda: action(AssignPayload(work_item_id='wi-x', assignee_ids=['m-ha'])),
     lambda: _snap_with(wis=[_wi('wi-x'), _wi('wi-x', OTHER)]), 'payload.work_item_id'),
    ('evidence-work-item-conflicting', lambda: action(create(), evidence=[wi_evidence('wi-x')]),
     lambda: _snap_with(wis=[_wi('wi-16'), _wi('wi-x', OTHER), _wi('wi-x')]), 'evidence_refs[0].source_id'),
]


@pytest.mark.parametrize('build,snap,field', [c[1:] for c in CONFLICTS], ids=[c[0] for c in CONFLICTS])
def test_contradictory_snapshot_records_fail_closed_with_read_rule(store, build, snap, field):
    res = validate_proposal(build(), ACTOR, snap(), now=T)
    assert not res.passed and res.policy_rule_ids == [READ]
    [err] = res.errors
    assert err.details['field'] == field and err.code == ErrorCode.PAGINATION_INCOMPLETE and err.retryable


def test_identical_duplicate_records_are_not_a_conflict(store):
    # hai trang đọc chồng lấn trả cùng một member/cycle/work item → không phải mâu thuẫn
    snap = _snap_with([_member('m-hung'), _member('m-ha'), _member('m-ha')],
                      cycles=[_ref('c-s12', 'CYCLE'), _ref('c-s12', 'CYCLE')], wis=[_wi('wi-16'), _wi('wi-16')])
    assert validate_proposal(action(create(assignee_ids=['m-ha'], cycle_id='c-s12')), ACTOR, snap, now=T).passed
    assert validate_proposal(action(AssignPayload(work_item_id='wi-16', assignee_ids=['m-ha'])), ACTOR, snap,
                             now=T).passed


def test_lookup_returning_a_different_work_item_is_not_trusted(store):
    class WrongItemSnapshot(InMemoryPlaneSnapshot):
        def get_work_item(self, work_item_id):
            return WorkItemLookup('FOUND', _wi('wi-16'))  # luôn trả wi-16 dù hỏi ID nào

    snap = WrongItemSnapshot(P, members=_page([_member('m-hung'), _member('m-ha')]))
    res = validate_proposal(action(AssignPayload(work_item_id='wi-ghost', assignee_ids=['m-ha'])), ACTOR, snap, now=T)
    assert res.policy_rule_ids == [READ] and res.errors[0].details['field'] == 'payload.work_item_id'
    assert validate_proposal(action(AssignPayload(work_item_id='wi-16', assignee_ids=['m-ha'])), ACTOR, snap,
                             now=T).passed


def test_in_memory_snapshot_conflicting_work_items_are_unknown():
    snap = _snap_with(wis=[_wi('wi-x'), _wi('wi-x', OTHER), _wi('wi-16'), _wi('wi-16')])
    assert snap.get_work_item('wi-x').status == 'UNKNOWN'
    assert snap.get_work_item('wi-16').status == 'FOUND'


def test_explicit_trace_ctx_does_not_borrow_span_of_other_active_trace(store):
    outer = TraceContext.new(project_id=P)
    own = TraceContext.new(project_id=P, actor_ref=ACTOR.actor_id)
    with use_trace(outer):
        validate_proposal(action(create()), ACTOR, snapshot(), now=T, trace_ctx=own)
    [ev] = get_trace(own.trace_id)
    assert ev.span_id is None and get_trace(outer.trace_id) == []
