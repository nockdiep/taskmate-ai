"""Hồi quy cho các lỗi tìm thấy khi review gói D0/D2 (docs/09_REVIEW_FIXES.md)."""
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from shared.contracts import ToolResult
from shared.errors import PolicyRuleId, RULE_ERROR_CODE, default_retryable
from shared.hashing import compute_payload_hash, compute_source_hash
from shared.models import *  # noqa: F403

NOW = datetime(2026, 11, 19, tzinfo=timezone.utc)
H = compute_source_hash('biên bản')


def action(payload, **kw):
    h = compute_payload_hash(action_id='a1', project_id='p1', operation=payload.operation, revision=1, payload=payload)
    d = dict(action_id='a1', project_id='p1', source_feature='F05', operation=payload.operation, payload=payload,
             read_complete=True, assignment_resolution='UNASSIGNED', revision=1, payload_hash=h, status='DRAFT',
             created_at=NOW)
    d.update(kw)
    return ProposedAction(**d)


# ---------------------------------------------------------------- lỗi 1: UPDATE lưu/đọc lại

@pytest.mark.parametrize('fields', [{'title': 'Mới'}, {'title': 'Mới', 'label_ids': ['l1']}, {'due_date': None}])
def test_update_round_trip_keeps_patch_and_hash(fields):
    a = action(UpdateWorkItemPayload(work_item_id='w1', **fields))
    stored = a.model_dump(mode='json')
    assert set(stored['payload']) == {'operation', 'work_item_id', *fields}
    back = ProposedAction.model_validate(stored)
    assert back.payload.patch_dict() == UpdateWorkItemPayload(work_item_id='w1', **fields).patch_dict()
    assert back.hash_is_valid()
    assert ProposedAction.model_validate_json(a.model_dump_json()).hash_is_valid()


def test_update_forbidden_fields_still_blocked():
    for extra in ({'assignee_ids': ['m']}, {'cycle_id': 'c'}):
        with pytest.raises(ValidationError):
            UpdateWorkItemPayload(work_item_id='w1', title='x', **extra)


# ---------------------------------------------------------------- lỗi 2: hash và ID

def test_fake_hash_and_empty_ids_rejected():
    p = CreateWorkItemPayload(title='x')
    with pytest.raises(ValidationError):
        action(p, payload_hash='abc')
    with pytest.raises(ValidationError):
        action(p, action_id='')
    with pytest.raises(ValidationError):
        action(p, project_id='')


def test_hash_is_valid_detects_tampering():
    a = action(CreateWorkItemPayload(title='x'))
    assert a.hash_is_valid()
    a.payload = CreateWorkItemPayload(title='y')
    assert not a.hash_is_valid()


# ---------------------------------------------------------------- thời gian

def test_aware_datetime_converted_to_utc_naive_rejected_everywhere():
    a = action(CreateWorkItemPayload(title='x'), created_at=datetime(2026, 11, 19, 7, tzinfo=timezone(timedelta(hours=7))))
    assert a.created_at == NOW
    assert a.model_dump(mode='json')['created_at'] == '2026-11-19T00:00:00Z'
    with pytest.raises(ValidationError):
        ReviewDecisionInput(review_request_id='r', submission_id='s', submitted_at=datetime(2026, 11, 19),
                            decisions=[dict(action_id='a', decision='APPROVE', revision=1, reviewed_payload_hash=H)])


# ---------------------------------------------------------------- review / approval / execution

def test_decision_input_rules():
    item = dict(action_id='a', decision='APPROVE', revision=1, reviewed_payload_hash=H)
    ReviewDecisionInput(review_request_id='r', submission_id='s', decisions=[item])
    with pytest.raises(ValidationError):
        ReviewDecisionInput(review_request_id='r', submission_id='s', decisions=[])
    with pytest.raises(ValidationError):
        ReviewDecisionInput(review_request_id='r', submission_id='s', decisions=[item, item])
    with pytest.raises(ValidationError):  # tên cũ không còn được nhận
        ReviewDecisionInput(review_request_id='r', submission_id='s',
                            decisions=[dict(action_id='a', decision='APPROVE', revision=1, payload_hash=H)])
    with pytest.raises(ValidationError):  # actor không được nằm trong body
        ReviewDecisionInput(review_request_id='r', submission_id='s', actor_id='boss', decisions=[item])


def _snap(**kw):
    d = dict(actor_id='u', project_id='p', required_approval_role='MEMBER', permissions=[], allowed=True,
             checked_at=NOW, policy_version='1')
    d.update(kw)
    return d


def _approval(**kw):
    d = dict(approval_id='x', review_request_id='r', submission_id='s', action_id='a', project_id='p',
             operation='ASSIGN', actor_id='u', decision='APPROVE', revision=1, reviewed_payload_hash=H,
             decided_at=NOW, permission_snapshot=_snap())
    d.update(kw)
    return d


def test_approval_consistency():
    for dec in ('APPROVE', 'REJECT', 'EDIT'):
        Approval(**_approval(decision=dec))
    with pytest.raises(ValidationError):
        Approval(**_approval(decision='REJECT', consumed_at=NOW))
    with pytest.raises(ValidationError):
        Approval(**_approval(permission_snapshot=_snap(actor_id='nguoi-khac')))
    with pytest.raises(ValidationError):
        Approval(**_approval(permission_snapshot=_snap(project_id='p-khac')))
    with pytest.raises(ValidationError):
        Approval(**_approval(expires_at=NOW - timedelta(minutes=1)))


def test_execution_partial_success_needs_both_steps():
    base = dict(action_id='a', revision=1, approval_id='ap', attempt_id='t', request_fingerprint='f', started_at=NOW)
    with pytest.raises(ValidationError):
        Execution(**base, status='PARTIAL_SUCCESS')
    Execution(**base, status='PARTIAL_SUCCESS', plane_work_item_id='w-new',
              steps=[{'step': 'CREATE', 'status': 'SUCCESS'}, {'step': 'ATTACH_CYCLE', 'status': 'FAILED'}])
    with pytest.raises(ValidationError):
        Execution(**base, status='RECONCILING')


def test_validation_result_consistency():
    err = dict(code='VALIDATION_FAILED', safe_message='x', policy_rule_id=PolicyRuleId.UPDATE_001.value, retryable=False)
    ValidationResult(action_id='a', revision=1, passed=False, errors=[err], checked_at=NOW)
    with pytest.raises(ValidationError):
        ValidationResult(action_id='a', revision=1, passed=False, checked_at=NOW)
    with pytest.raises(ValidationError):
        ValidationResult(action_id='a', revision=1, passed=True, errors=[err], checked_at=NOW)


# ---------------------------------------------------------------- F02 / F01 / F03

def _extract(**kw):
    d = dict(extract_id='e', source_id='s', source_hash=H, category='ACTION', text='t', project_id='p',
             is_finalized=True, source_span=dict(kind='MEETING_SPAN', source_id='s', source_hash=H, span_start=0,
                                                 span_end=2, provenance='meeting', captured_at=NOW))
    d.update(kw)
    return d


def test_meeting_extract_strict():
    MeetingExtract(**_extract())
    with pytest.raises(ValidationError):
        MeetingExtract(**_extract(is_finalized='yes'))
    other = compute_source_hash('nguồn khác')
    with pytest.raises(ValidationError):
        MeetingExtract(**_extract(source_span=dict(kind='MEETING_SPAN', source_id='s', source_hash=other, span_start=0,
                                                   span_end=2, provenance='m', captured_at=NOW)))
    with pytest.raises(ValidationError):
        MeetingExtract(**_extract(source_span=dict(kind='PLANE_WORK_ITEM', source_id='s', source_hash=H, span_start=0,
                                                   span_end=2, provenance='m', captured_at=NOW)))
    assert not MeetingExtract(**_extract(is_finalized=False)).is_action_candidate
    assert not MeetingExtract(**_extract(category='PROPOSAL')).is_action_candidate


def test_f02_batch_needs_finalized_action():
    with pytest.raises(ValidationError):
        F02Result(project_id='p', source_ref='s', source_hash=H, extractions=[_extract(is_finalized=False)], batch_id='b')


def test_f01_no_create_when_read_incomplete():
    item = dict(goal_ref='g', goal_text='x', coverage='CREATE', rationale='chưa thấy')
    with pytest.raises(ValidationError):
        F01Result(project_id='p', goal_text='x', items=[item], read_complete=False)


def _rec(**kw):
    d = dict(recommendation_id='r', project_id='p', requirements=[], candidates=[],
             eligible_member_ids=['m1', 'm2'], evaluated_member_ids=['m1', 'm2'], data_complete=True,
             retrieval_coverage=dict(read_complete=True, members_with_evidence=1, members_attempted=2),
             model_version='x', prompt_version='x', embedding_model='x', evidence_snapshot_at=NOW)
    d.update(kw)
    return d


def test_recommendation_incomplete_needs_limitations():
    with pytest.raises(ValidationError):
        Recommendation(**_rec(evaluated_member_ids=['m1'], data_complete=False))
    Recommendation(**_rec(evaluated_member_ids=['m1'], data_complete=False, limitations=['vượt ngân sách F03']))
    with pytest.raises(ValidationError):
        RetrievalCoverage(read_complete=False, members_with_evidence=5, members_attempted=1)


# ---------------------------------------------------------------- agent / event / tool result

def test_tool_budget_is_per_run():
    b = ToolBudget.for_run('run-1')
    assert [b.record_validator_reject('run-1') for _ in range(3)] == [False, False, True]
    with pytest.raises(ValueError):
        b.record_validator_reject('run-2')
    assert ToolBudget.for_run('run-2').validator_reject_count == 0


def test_agent_state_can_start_without_intent():
    s = AgentState(thread_id='t', session_user_id='u', tool_budget=ToolBudget.for_run('r'))
    assert s.intent is None


def _event(payload, **kw):
    d = dict(event_id='e', event_type='agent.run.finished', occurred_at=NOW, trace_id='tr', run_id='run', payload=payload)
    d.update(kw)
    return d


def test_event_envelope_rules():
    EventEnvelope(**_event({'stop_reason': 'COMPLETED'}))
    EventEnvelope(**_event({'wait_state': 'PENDING_REVIEW'}))
    for bad in ({}, {'stop_reason': 'BLOCKED', 'wait_state': 'WAIT_USER'}, {'stop_reason': 'ASK_CLARIFY'}):
        with pytest.raises(ValidationError):
            EventEnvelope(**_event(bad))
    with pytest.raises(ValidationError):
        EventEnvelope(**_event({}, event_type='bat.ky'))
    with pytest.raises(ValidationError):
        EventEnvelope(event_id='e', event_type='agent.step', occurred_at=NOW)  # thiếu trace_id, run_id


def test_tool_result_cannot_disagree_with_page():
    page = PaginatedResult[str](items=[], next_cursor='c2', complete=False, fetched_at=NOW)
    with pytest.raises(ValidationError):
        ToolResult[PaginatedResult[str]](tool_name='search_work_items', call_id='c', status='SUCCESS', data=page,
                                         read_complete=True, observed_at=NOW)
    ToolResult[PaginatedResult[str]](tool_name='search_work_items', call_id='c', status='INCOMPLETE', data=page,
                                     read_complete=False, observed_at=NOW)
    with pytest.raises(ValidationError):
        PaginatedResult[str](items=[], next_cursor='c2', complete=True, fetched_at=NOW)


# ---------------------------------------------------------------- errors

def test_rule_ids_and_retry_policy():
    assert set(RULE_ERROR_CODE) == set(PolicyRuleId)
    assert default_retryable(ErrorCode.TIMEOUT) is True
    assert default_retryable(ErrorCode.TIMEOUT, is_write=True) is False
    assert default_retryable(ErrorCode.FORBIDDEN) is False
