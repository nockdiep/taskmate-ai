from datetime import datetime, timezone, timedelta, date
import pytest
from pydantic import ValidationError
from shared.models import *
from shared.hashing import compute_payload_hash, compute_source_hash

H=compute_source_hash('do it')

NOW=datetime(2026,11,19,tzinfo=timezone.utc)

def action(payload=None, **changes):
    p=payload or CreateWorkItemPayload(title='Design login', assignee_ids=['minh'])
    h=compute_payload_hash(action_id='a1',project_id='p1',operation=p.operation,revision=1,payload=p)
    obj=dict(action_id='a1',project_id='p1',source_feature='F05',operation=p.operation,payload=p,read_complete=True,assignment_resolution='EXPLICIT_RESOLVED',revision=1,payload_hash=h,status='DRAFT',created_at=NOW)
    obj.update(changes)
    return ProposedAction(**obj)

def test_create_and_action_roundtrip():
    a=action()
    assert ProposedAction.model_validate_json(a.model_dump_json()).payload.title=='Design login'

def test_operation_mismatch_rejected():
    with pytest.raises(ValidationError): action(operation='ASSIGN')

def test_max_one_assignee():
    with pytest.raises(ValidationError): CreateWorkItemPayload(title='x',assignee_ids=['a','b'])

def test_read_can_have_multiple_assignees():
    item=WorkItemSummary(work_item_id='w',project_id='p',title='old',assignee_ids=['a','b'],created_at=NOW,updated_at=NOW)
    assert len(item.assignee_ids)==2

def test_update_patch_and_forbidden_fields():
    p=UpdateWorkItemPayload(work_item_id='w',description=None)
    assert p.patch_dict()=={'description':None}
    with pytest.raises(ValidationError): UpdateWorkItemPayload(work_item_id='w',assignee_ids=['a'])
    with pytest.raises(ValidationError): UpdateWorkItemPayload(work_item_id='w')
    with pytest.raises(ValidationError): UpdateWorkItemPayload(work_item_id='w',title=None)

def test_meeting_finalized_is_required():
    base=dict(extract_id='e',source_id='s',source_hash=H,category='ACTION',text='do it',source_span={'kind':'MEETING_SPAN','source_id':'s','source_hash':H,'span_start':0,'span_end':2,'provenance':'meeting','captured_at':NOW},project_id='p')
    with pytest.raises(ValidationError): MeetingExtract(**base)
    assert MeetingExtract(**base,is_finalized=False).is_finalized is False

def test_review_expiry_24h():
    base=dict(review_request_id='r',thread_id='t',action_ids=['a'],payload_hashes={'a':H},required_roles_by_action={'a':'MEMBER'},review_summary='x',status='PENDING',issued_at=NOW)
    assert ReviewRequest(**base,expires_at=NOW+timedelta(hours=24)).status=='PENDING'
    with pytest.raises(ValidationError): ReviewRequest(**base,expires_at=NOW+timedelta(hours=48))

def test_utc_enforced():
    with pytest.raises(ValidationError): action(created_at=datetime(2026,11,19))

def test_f03_rank_and_coverage():
    w=WorkloadSnapshot(open_count=0,overdue_count=0,due_soon_count=0,as_of=NOW)
    c=RecommendationCandidate(member_id='m',display_name='M',rank=1,fit_level='HIGH',rationale='Evidence',workload_snapshot=w)
    r=Recommendation(recommendation_id='r',project_id='p',requirements=[],candidates=[c],eligible_member_ids=['m'],evaluated_member_ids=['m'],data_complete=True,retrieval_coverage=RetrievalCoverage(read_complete=True,members_with_evidence=1,members_attempted=1),model_version='claude-sonnet-5-5',prompt_version='p1',embedding_model='intfloat/multilingual-e5-small',evidence_snapshot_at=NOW)
    assert r.candidates[0].rank==1

def test_f03_observation_preserves_reasoning_and_candidate_evidence_with_limit():
    from agent.tools import build_observation
    from shared.contracts import ToolResult
    w=WorkloadSnapshot(open_count=1,overdue_count=0,due_soon_count=0,as_of=NOW)
    c=RecommendationCandidate(member_id='m',display_name='M',rank=1,fit_level='HIGH',
        rationale='Database schema experience',related_experience=['Daily revenue report'],
        evidence_work_item_ids=['wi-1'],skill_evidence_refs=['skill-1'],gaps=['Confirm warehouse'],
        limitations=['Deadline unknown'],workload_snapshot=w)
    r=Recommendation(recommendation_id='r',project_id='p',requirements=['SQL'],candidates=[c],
        eligible_member_ids=['m'],evaluated_member_ids=['m'],data_complete=True,
        retrieval_coverage=RetrievalCoverage(read_complete=True,members_with_evidence=1,members_attempted=1),
        model_version='model',prompt_version='f03-rank-v8',embedding_model='e5',evidence_snapshot_at=NOW)
    result=ToolResult(tool_name='recommend_assignees',call_id='c',status='SUCCESS',data=r,
        read_complete=True,provenance='F03',observed_at=NOW)
    obs, complete=build_observation(result,max_chars=4000)
    assert complete
    for value in ('Database schema experience','Daily revenue report','wi-1','skill-1','Confirm warehouse','Deadline unknown'):
        assert value in obs.summary
    assert len(obs.summary) <= 4000 and 'member_id' in obs.summary

def test_wait_state():
    with pytest.raises(ValidationError): AgentState(thread_id='t',session_user_id='u',intent='OTHER',tool_budget=ToolBudget.for_run('r1'),wait_state='PENDING_REVIEW')

def test_local_date_policy():
    assert is_due_date_in_past(date(2026,11,19),now=datetime(2026,11,18,18,0,tzinfo=timezone.utc)) is False
    assert is_due_date_in_past(date(2026,11,18),now=datetime(2026,11,18,18,0,tzinfo=timezone.utc)) is True
