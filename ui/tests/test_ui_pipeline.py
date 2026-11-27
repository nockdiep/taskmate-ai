"""Luồng P0 (1) trên service MOCK: Chat → Agent F05 → ProposedAction → F07 → Review (F06) → F07 revalidate →
Executor F08 mock → read-back. Kèm F03 top 3, duyệt theo lô (§6.3), EDIT, và các ca chặn. Không cần Streamlit."""
from __future__ import annotations

import inspect
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from shared.models import (
    ActionStatus,
    ApproverRole,
    AssignmentResolution,
    ErrorCode,
    EventType,
    Priority,
    ReviewDecisionInput,
    ReviewDecisionItem,
    SourceFeature,
)
from ui.demo_backend import DemoBackend
from ui.services import mock_agent, mock_f03, mock_f07
from ui.services.mock_executor import ExecutionBlocked
from ui.services.mock_f07 import check_update_raw
from ui.services.mock_plane import MockPlaneWriter

P = 'proj-taskmate-demo'
OWNER, MEMBER, CHI = 'demo-user-an', 'demo-user-binh', 'demo-user-chi'
BINH, CHI_M, AN_M = 'plane-mem-binh', 'plane-mem-chi', 'plane-mem-an'


@pytest.fixture
def backend():
    return DemoBackend.from_fixture()


def store(backend):
    return backend._state[P].svc.store


def new_actions(backend, before: set[str]):
    return [a for aid, a in backend._state[P].actions.items() if aid not in before]


def chat_create(backend, token, text):
    before = set(backend._state[P].actions)
    reply = backend.send_chat(token, text)
    created = new_actions(backend, before)
    return reply, (created[0] if created else None)


def submit(backend, token, items, *, action_id=None):
    view = backend.get_review_view(token)
    aid = action_id or items[0].action_id
    rr = next(g.review for g in view.groups if any(av.action.action_id == aid for av in g.actions))
    return backend.submit_review_decisions(token, ReviewDecisionInput(
        review_request_id=rr.review_request_id, submission_id=str(uuid.uuid4()), decisions=items))


def item(backend, token, action_id, decision='APPROVE', **kw):
    a = backend.get_review_view(token).find(action_id).action
    return ReviewDecisionItem(action_id=a.action_id, decision=decision, revision=a.revision,
                              reviewed_payload_hash=a.payload_hash, **kw)


SEED_BATCH = ['act-demo-0002', 'act-demo-0003', 'act-demo-0004']   # rr-demo-0002


def approve_completing_batch(backend, token, action_id):
    """F06: nhóm chỉ hoàn tất (và chỉ khi đó mới thực thi) khi MỌI action có APPROVE/REJECT. Duyệt action_id và
    từ chối các action còn lại của lô seed trong CÙNG submission (REJECT không ghi) để kiểm F07/F08 của action_id."""
    items = [item(backend, token, i, 'APPROVE' if i == action_id else 'REJECT') for i in SEED_BATCH]
    resp = submit(backend, token, items, action_id=action_id)
    assert resp.resume_status == 'RESUMED'
    return resp, next(r for r in resp.action_results if r.action_id == action_id)


# ------------------------------------------------------------------ luồng F05 đầy đủ

def test_chat_creates_validated_proposal_waiting_for_review(backend):
    t = backend.login_sandbox(MEMBER, P)
    reply, a = chat_create(backend, t, 'Tạo task kiểm thử màn hình Result, giao cho tôi')
    assert a is not None and 'PENDING_REVIEW' in reply
    assert a.source_feature == SourceFeature.F05 and a.status == ActionStatus.PENDING_REVIEW
    assert a.hash_is_valid() and a.revision == 1 and a.read_complete
    assert a.payload.assignee_ids == [BINH] and a.assignment_resolution == AssignmentResolution.EXPLICIT_RESOLVED
    assert a.evidence_refs[0].kind == 'OTHER' and 'chat' in a.evidence_refs[0].provenance
    av = backend.get_review_view(t).find(a.action_id)
    assert av.validation.passed and av.required_role == ApproverRole.MEMBER and av.can_decide
    assert store(backend).write_calls == []                                   # chưa ghi gì trước khi duyệt
    types = [e.event_type for e in backend.get_result_view(t).trace_events]
    for et in (EventType.AGENT_RUN_STARTED, EventType.AGENT_TOOL_CALLED, EventType.AGENT_TOOL_RESULT,
               EventType.F07_VALIDATION, EventType.F06_REVIEW, EventType.AGENT_RUN_FINISHED):
        assert et in types
    finished = [e for e in backend.get_result_view(t).trace_events if e.event_type == EventType.AGENT_RUN_FINISHED]
    assert finished[-1].payload['wait_state'] == 'PENDING_REVIEW'


def test_member_self_assigned_end_to_end_executes_with_readback(backend):
    t = backend.login_sandbox(MEMBER, P)
    _, a = chat_create(backend, t, 'Tạo task kiểm thử màn hình Result, giao cho tôi')
    resp = submit(backend, t, [item(backend, t, a.action_id)])
    assert resp.status == 'ACCEPTED' and resp.resume_status == 'RESUMED'
    av = backend.get_result_view(t).find(a.action_id)
    assert av.action.status == ActionStatus.SUCCESS
    ex = av.execution
    assert [s.step for s in ex.steps] == ['CREATE', 'READBACK'] and ex.readback.confirmed
    item_ = store(backend).work_items[ex.plane_work_item_id]
    assert item_.title == a.payload.title and item_.assignee_ids == [BINH]
    apv = av.approvals[0]
    assert apv.actor_id == MEMBER and apv.consumed_at is not None
    phases = [e.payload.get('phase') for e in backend.get_result_view(t).trace_events
              if e.event_type == EventType.F07_VALIDATION]
    assert 'pre_review' in phases and 'revalidate' in phases
    assert any(e.event_type == EventType.F08_EXECUTION for e in backend.get_result_view(t).trace_events)


def test_member_cannot_approve_someone_elses_self_assigned_item(backend):
    """§6.2: Member chỉ tự duyệt việc TỰ giao/không giao — Chi không duyệt được việc Bình tự giao."""
    binh = backend.login_sandbox(MEMBER, P)
    _, a = chat_create(backend, binh, 'Tạo task kiểm thử màn hình Result, giao cho tôi')
    chi = backend.login_sandbox(CHI, P)
    assert backend.get_review_view(chi).find(a.action_id).can_decide is False
    resp = submit(backend, chi, [item(backend, chi, a.action_id)])
    assert resp.action_results[0].safe_error_code == ErrorCode.FORBIDDEN
    assert store(backend).write_calls == []


def test_no_priority_deadline_or_cycle_inferred(backend):
    t = backend.login_sandbox(MEMBER, P)
    _, a = chat_create(backend, t, 'Tạo task viết hướng dẫn cài đặt môi trường')
    assert a.payload.priority is None and a.payload.due_date is None and a.payload.cycle_id is None


def test_explicit_fields_are_extracted(backend):
    t = backend.login_sandbox(OWNER, P)
    _, a = chat_create(backend, t, 'Tạo task chuẩn bị slide demo, giao cho Chi, ưu tiên cao, hạn 28/12/2026, vào Sprint 2')
    p = a.payload
    assert p.title == 'Chuẩn bị slide demo' and p.assignee_ids == [CHI_M] and p.priority == Priority.HIGH
    assert p.due_date.isoformat() == '2026-12-28' and p.cycle_id == 'cyc-s2'
    av = backend.get_review_view(t).find(a.action_id)
    assert av.required_role == ApproverRole.OWNER and av.recommendation is None   # assignee rõ → không gọi F03


# ------------------------------------------------------------------ F03 top 3

def test_unassigned_request_gets_verified_f03_top3(backend):
    t = backend.login_sandbox(MEMBER, P)
    reply, a = chat_create(backend, t, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    assert a.payload.assignee_ids is None and a.assignment_resolution == AssignmentResolution.UNASSIGNED
    rv = backend.get_review_view(t).find(a.action_id).recommendation
    rec = rv.recommendation
    assert rv.verified and a.recommendation_id == rec.recommendation_id
    assert 1 <= len(rec.candidates) <= 3 and [c.rank for c in rec.candidates] == list(range(1, len(rec.candidates) + 1))
    assert set(rec.evaluated_member_ids) == set(rec.eligible_member_ids)          # xét TOÀN BỘ eligible
    assert 'plane-mem-thu' not in rec.eligible_member_ids                         # guest không eligible
    assert rec.data_complete is False and rec.limitations                          # seed demo → limitation
    assert rec.candidates[0].member_id == BINH and rec.candidates[0].fit_level.value == 'HIGH'
    for c in rec.candidates:
        for wid in c.evidence_work_item_ids:
            assert c.member_id in store(backend).work_items[wid].assignee_ids
    assert 'F03 (mock) gợi ý' in reply


def test_f07_rejects_forged_recommendation_evidence(backend):
    t = backend.login_sandbox(MEMBER, P)
    _, a = chat_create(backend, t, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    rec = backend.get_review_view(t).find(a.action_id).recommendation.recommendation
    forged_c = rec.candidates[0].model_copy(update={'evidence_work_item_ids': ['TM-104']})   # việc của Chi
    forged = rec.model_copy(update={'candidates': [forged_c, *rec.candidates[1:]]})
    v = backend._state[P].svc.validator.verify_recommendation(forged, action_id=a.action_id, revision=1,
                                                               now=datetime.now(timezone.utc))
    assert not v.passed and v.policy_rule_ids == ['F07-F03-001']


def test_choosing_f03_candidate_via_edit_marks_recommended(backend):
    t = backend.login_sandbox(OWNER, P)
    _, a = chat_create(backend, t, 'Tạo task viết API xuất báo cáo eval, ưu tiên thấp')
    edited = a.payload.model_copy(update={'assignee_ids': [BINH]})
    resp = submit(backend, t, [item(backend, t, a.action_id, 'EDIT', edited_payload=edited)])
    assert resp.action_results[0].decision_status == 'PENDING_REVIEW'
    a2 = backend.get_review_view(t).find(a.action_id).action
    assert a2.revision == 2 and a2.assignment_resolution == AssignmentResolution.RECOMMENDED


# ------------------------------------------------------------------ hỏi lại (§3.1, §4.4)

def test_ambiguous_name_asks_then_resolves_by_button(backend):
    t = backend.login_sandbox(OWNER, P)
    reply, a = chat_create(backend, t, 'Giao cho Minh làm test API đăng nhập')
    assert a is None and 'Có 2 thành viên' in reply
    pending = backend.get_pending_clarification(t)
    assert pending.kind == 'ASSIGNEE_AMBIGUOUS' and {v for v, _ in pending.options} == {'plane-mem-minh-h', 'plane-mem-minh-v'}
    before = set(backend._state[P].actions)
    backend.answer_clarification(t, 'plane-mem-minh-v')
    [created] = new_actions(backend, before)
    assert created.payload.assignee_ids == ['plane-mem-minh-v'] and created.payload.title == 'Test API đăng nhập'
    assert backend.get_pending_clarification(t) is None


def test_missing_title_asks_and_typed_answer_becomes_title(backend):
    t = backend.login_sandbox(MEMBER, P)
    reply, a = chat_create(backend, t, 'tạo task')
    assert a is None and 'tiêu đề' in reply
    _, a = chat_create(backend, t, 'Rà soát log lỗi tuần này')
    assert a is not None and a.payload.title == 'Rà soát log lỗi tuần này'


def test_exact_duplicate_asks_and_cancel_creates_nothing(backend):
    t = backend.login_sandbox(MEMBER, P)
    reply, a = chat_create(backend, t, 'Tạo task Màn hình Chat Streamlit')
    assert a is None and 'TM-105' in reply
    assert 'Đã hủy' in backend.answer_clarification(t, 'cancel')
    assert backend.get_pending_clarification(t) is None


def test_exact_duplicate_confirmed_keeps_duplicate_candidate(backend):
    t = backend.login_sandbox(MEMBER, P)
    chat_create(backend, t, 'Tạo task Màn hình Chat Streamlit')
    before = set(backend._state[P].actions)
    backend.answer_clarification(t, 'create')
    [a] = new_actions(backend, before)
    basis = {d.work_item_id: d.match_basis for d in a.duplicate_candidates}
    assert basis['TM-105'] == 'trùng tiêu đề'                    # vẫn hiển thị để người duyệt quyết định


def test_new_request_while_waiting_drops_old_question(backend):
    t = backend.login_sandbox(OWNER, P)
    chat_create(backend, t, 'Giao cho Minh làm test API đăng nhập')
    reply, a = chat_create(backend, t, 'Tạo task viết hướng dẫn cài đặt môi trường')
    assert a is not None and backend.get_pending_clarification(t) is None


# ------------------------------------------------------------------ F07 chặn trước Review

def test_f07_blocks_non_eligible_assignee_before_review(backend):
    t = backend.login_sandbox(OWNER, P)
    reviews = set(backend._state[P].reviews)
    reply, a = chat_create(backend, t, 'Tạo task hạn chế quyền khách, giao cho Thu')
    assert a is None and 'F07-SCOPE-001' in reply and set(backend._state[P].reviews) == reviews
    finished = [e for e in backend.get_result_view(t).trace_events if e.event_type == EventType.AGENT_RUN_FINISHED]
    assert finished[-1].payload['stop_reason'] == 'BLOCKED'


def test_incomplete_read_does_not_conclude_no_duplicate(backend):
    store(backend).incomplete_reads.add('search_work_items')
    t = backend.login_sandbox(OWNER, P)
    reply, a = chat_create(backend, t, 'Tạo task viết hướng dẫn cài đặt môi trường')
    assert a is None and 'READ_FAILED' in reply


def test_f07_read_rule_on_incomplete_action():
    """READ-001 là chốt chặn cuối nếu một Agent khác lập đề xuất với read_complete=false."""
    b = DemoBackend.from_fixture()
    a = b._state[P].actions['act-demo-0002'].model_copy(update={'read_complete': False})
    v = b._state[P].svc.validator.validate_proposal(a, session_project_id=P, now=datetime.now(timezone.utc))
    assert not v.passed and 'F07-READ-001' in v.policy_rule_ids


def test_f07_scope_and_update_rules():
    b = DemoBackend.from_fixture()
    val = b._state[P].svc.validator
    now = datetime.now(timezone.utc)
    a = b._state[P].actions['act-demo-0002']
    assert 'F07-SCOPE-001' in val.validate_proposal(a, session_project_id='proj-marketing-demo', now=now).policy_rule_ids
    bad_cycle = a.payload.model_copy(update={'cycle_id': 'cyc-mk-12'})
    a2 = a.model_copy(update={'payload': bad_cycle, 'payload_hash': a.payload_hash})
    rules = val.validate_proposal(a2, session_project_id=P, now=now).policy_rule_ids
    assert 'F07-SCOPE-001' in rules and 'F07-SCHEMA-001' in rules          # cycle project khác + hash sai
    assert check_update_raw({'operation': 'UPDATE_WORK_ITEM', 'work_item_id': 'TM-1', 'cycle_id': 'x'})[0].policy_rule_id \
        == 'F07-UPDATE-001'


def test_past_due_date_requires_owner():
    b = DemoBackend.from_fixture()
    val = b._state[P].svc.validator
    a = b._state[P].actions['act-demo-0002']
    past = a.model_copy(update={'payload': a.payload.model_copy(update={'due_date': datetime(2020, 1, 1).date()})})
    role, reasons = val.required_role(past, requester_member_id=None, now=datetime.now(timezone.utc))
    assert role == ApproverRole.OWNER and 'hạn chót ở quá khứ' in reasons


# ------------------------------------------------------------------ duyệt theo lô (§6.3)

def test_batch_member_approves_only_allowed_actions_owner_finishes(backend):
    member = backend.login_sandbox(MEMBER, P)
    ids = ['act-demo-0002', 'act-demo-0003', 'act-demo-0004']
    group = next(g for g in backend.get_review_view(member).groups if g.review.review_request_id == 'rr-demo-0002')
    assert group.decidable_ids == ['act-demo-0002']
    resp = submit(backend, member, [item(backend, member, i) for i in ids], action_id=ids[0])
    codes = {r.action_id: (r.decision_status, r.safe_error_code) for r in resp.action_results}
    # Cổng nhóm: Member duyệt được 0002 nhưng nhóm chưa hoàn tất → APPROVED, chưa thực thi (trước đây: SUCCESS ngay).
    assert codes['act-demo-0002'] == ('APPROVED', None)
    assert codes['act-demo-0003'][1] == codes['act-demo-0004'][1] == ErrorCode.FORBIDDEN
    assert resp.status == 'ACCEPTED' and resp.resume_status == 'WAITING'
    assert store(backend).write_calls == []

    owner = backend.login_sandbox(OWNER, P)
    resp = submit(backend, owner, [item(backend, owner, i) for i in ids[1:]], action_id=ids[1])
    assert resp.resume_status == 'RESUMED'
    res = backend.get_result_view(owner)
    approvals = [x for i in ids for x in res.find(i).approvals]
    assert len(approvals) == 3 and len({x.reviewed_payload_hash for x in approvals}) == 3   # mỗi action một hash
    assert dict(res.batch_summaries)['batch-demo-0002'] == {'SUCCESS': 3}
    assert res.find('act-demo-0004').execution.steps[1].step == 'ATTACH_CYCLE'


def test_reject_in_batch_does_not_block_others(backend):
    owner = backend.login_sandbox(OWNER, P)
    resp = submit(backend, owner, [item(backend, owner, 'act-demo-0003', 'REJECT'),
                                   item(backend, owner, 'act-demo-0004')], action_id='act-demo-0003')
    st = {r.action_id: r.decision_status for r in resp.action_results}
    # Cổng nhóm: 0002 chưa có quyết định → chưa thực thi gì (trước đây 0004 SUCCESS ngay).
    assert st == {'act-demo-0003': 'REJECTED', 'act-demo-0004': 'APPROVED'} and resp.resume_status == 'WAITING'
    assert store(backend).write_calls == []
    resp = submit(backend, owner, [item(backend, owner, 'act-demo-0002')])
    assert resp.resume_status == 'RESUMED'
    res = backend.get_result_view(owner)
    # Một REJECT không chặn các action được duyệt; REJECT không bao giờ được ghi.
    assert {i: res.find(i).action.status for i in SEED_BATCH} == {
        'act-demo-0002': ActionStatus.SUCCESS, 'act-demo-0003': ActionStatus.REJECTED,
        'act-demo-0004': ActionStatus.SUCCESS}
    assert res.find('act-demo-0003').execution is None and len(store(backend).write_calls) == 3   # 2 CREATE + CYCLE


# ------------------------------------------------------------------ EDIT

def test_edit_creates_new_revision_and_old_hash_is_rejected(backend):
    t = backend.login_sandbox(OWNER, P)
    old = backend.get_review_view(t).find('act-demo-0001').action
    edited = old.payload.model_copy(update={'priority': Priority.LOW, 'title': 'Màn hình Review theo lô (bản sửa)'})
    resp = submit(backend, t, [item(backend, t, 'act-demo-0001', 'EDIT', edited_payload=edited)])
    assert resp.action_results[0].decision_status == 'PENDING_REVIEW' and resp.resume_status == 'WAITING'
    av = backend.get_review_view(t).find('act-demo-0001')
    assert av.action.revision == 2 and av.action.hash_is_valid() and av.action.payload_hash != old.payload_hash
    # EDIT không tạo Approval; lịch sử chỉnh sửa riêng ghi người sửa + revision/hash trước → sau.
    assert av.approvals == []
    [edit] = av.edits
    assert (edit.actor_id, edit.from_revision, edit.to_revision, edit.from_payload_hash, edit.to_payload_hash) == (
        OWNER, 1, 2, old.payload_hash, av.action.payload_hash)
    assert av.required_role == ApproverRole.OWNER                      # không giảm sau khi hạ priority (§6.2)
    stale = ReviewDecisionItem(action_id=old.action_id, decision='APPROVE', revision=1,
                               reviewed_payload_hash=old.payload_hash)
    assert submit(backend, t, [stale]).action_results[0].safe_error_code == ErrorCode.APPROVAL_INVALID
    assert submit(backend, t, [item(backend, t, 'act-demo-0001')]).action_results[0].decision_status == 'SUCCESS'
    assert store(backend).work_items[backend.get_result_view(t).find('act-demo-0001').execution.plane_work_item_id].title \
        == 'Màn hình Review theo lô (bản sửa)'


def test_edit_cannot_lower_required_role_for_member(backend):
    """Member không thể bỏ Cycle để biến action cần Owner thành tự duyệt được."""
    owner = backend.login_sandbox(OWNER, P)
    a = backend.get_review_view(owner).find('act-demo-0004').action
    submit(backend, owner, [item(backend, owner, a.action_id, 'EDIT',
                                 edited_payload=a.payload.model_copy(update={'cycle_id': None}))])
    member = backend.login_sandbox(MEMBER, P)
    av = backend.get_review_view(member).find(a.action_id)
    assert av.action.revision == 2 and av.required_role == ApproverRole.OWNER and not av.can_decide


def test_invalid_edit_rejected_by_f07_keeps_old_revision(backend):
    t = backend.login_sandbox(OWNER, P)
    a = backend.get_review_view(t).find('act-demo-0002').action
    bad = a.payload.model_copy(update={'assignee_ids': ['plane-mem-thu']})        # guest, không eligible
    resp = submit(backend, t, [item(backend, t, a.action_id, 'EDIT', edited_payload=bad)])
    assert resp.action_results[0].safe_error_code == ErrorCode.SCOPE_VIOLATION
    av = backend.get_review_view(t).find(a.action_id)
    assert av.action.revision == 1 and av.action.status == ActionStatus.PENDING_REVIEW and 'F07' in av.note


# ------------------------------------------------------------------ F07 revalidate + Executor

def test_revalidate_invalidates_when_member_removed_while_waiting(backend):
    t = backend.login_sandbox(OWNER, P)
    s = store(backend)
    s.members = [m.model_copy(update={'eligible': False}) if m.member_id == CHI_M else m for m in s.members]
    resp = submit(backend, t, [item(backend, t, 'act-demo-0001')])                # giao cho Chi
    assert resp.action_results[0].decision_status == 'INVALIDATED'
    assert resp.action_results[0].safe_error_code == ErrorCode.SCOPE_VIOLATION
    av = backend.get_result_view(t).find('act-demo-0001')
    assert av.execution is None and av.approvals[0].invalidated_at is not None and s.write_calls == []


def test_revalidate_detects_duplicate_created_while_waiting(backend):
    t = backend.login_sandbox(OWNER, P)
    _, a1 = chat_create(backend, t, 'Tạo task viết hướng dẫn cài đặt môi trường')
    backend.answer_clarification(t, 'create') if backend.get_pending_clarification(t) else None
    _, a2 = chat_create(backend, t, 'Tạo task chuẩn bị dữ liệu demo')
    # Trong lúc a2 chờ duyệt, có người tạo Work Item cùng tiêu đề trên Plane (giả lập).
    w = next(iter(store(backend).work_items.values()))
    store(backend).work_items['TM-999'] = w.model_copy(update={'work_item_id': 'TM-999', 'title': a2.payload.title})
    resp = submit(backend, t, [item(backend, t, a2.action_id)])
    assert resp.action_results[0].safe_error_code == ErrorCode.STALE_STATE


def test_partial_success_when_attach_cycle_fails(backend):
    t = backend.login_sandbox(OWNER, P)
    store(backend).fail_next_writes.append('ATTACH_CYCLE')
    _, res0004 = approve_completing_batch(backend, t, 'act-demo-0004')
    assert res0004.decision_status == 'PARTIAL_SUCCESS'
    ex = backend.get_result_view(t).find('act-demo-0004').execution
    assert ex.plane_work_item_id and [s.status for s in ex.steps][:2] == ['SUCCESS', 'FAILED']
    assert [c for c, _ in store(backend).write_calls] == ['CREATE']             # không tạo lại


def test_create_timeout_reconciles_without_blind_retry(backend):
    t = backend.login_sandbox(OWNER, P)
    store(backend).fail_next_writes.append('CREATE_TIMEOUT')
    _, res0002 = approve_completing_batch(backend, t, 'act-demo-0002')
    assert res0002.decision_status == 'SUCCESS'
    assert [c for c, _ in store(backend).write_calls] == ['CREATE']             # một lần duy nhất
    assert backend.get_result_view(t).find('act-demo-0002').execution.readback.reconciliation_status == 'SUCCESS'


def test_executor_refuses_without_valid_approval(backend):
    st_ = backend._state[P]
    a = st_.actions['act-demo-0002'].model_copy(update={'status': ActionStatus.APPROVED})
    t = backend.login_sandbox(OWNER, P)
    submit(backend, t, [item(backend, t, 'act-demo-0003', 'REJECT')])             # có một Approval REJECT
    reject = backend.get_result_view(t).find('act-demo-0003').approvals[0]
    with pytest.raises(ExecutionBlocked):
        st_.svc.executor.execute(a, reject, now=datetime.now(timezone.utc))
    assert st_.svc.store.write_calls == []


def test_executor_claim_is_idempotent(backend):
    t = backend.login_sandbox(OWNER, P)
    approve_completing_batch(backend, t, 'act-demo-0002')
    st_ = backend._state[P]
    ex = st_.executions['act-demo-0002']
    assert st_.svc.executor.execution_for('act-demo-0002', 1) is ex
    assert len(st_.svc.store.write_calls) == 1


# ------------------------------------------------------------------ ranh giới quyền ghi

def test_only_executor_holds_plane_writer(backend):
    svc = backend._state[P].svc
    for obj in (svc.agent, svc.recommender, svc.validator):
        assert not any(isinstance(v, MockPlaneWriter) for v in vars(obj).values())
    assert any(isinstance(v, MockPlaneWriter) for v in vars(svc.executor).values())
    for mod in (mock_agent, mock_f03, mock_f07):
        src = inspect.getsource(mod)
        assert 'create_work_item(' not in src and 'attach_cycle(' not in src and '.writer(' not in src


def test_views_never_call_plane_or_executor_directly():
    import pathlib
    views = pathlib.Path(__file__).resolve().parents[1] / 'views'
    for f in views.glob('*.py'):
        src = f.read_text(encoding='utf-8')
        for bad in ('create_work_item', 'attach_cycle', '.writer(', 'executor', 'PLANE_WRITE_TOKEN', '()._state'):
            assert bad not in src, f'{f.name} chứa {bad}'


def test_agent_tool_budget_is_per_run(backend):
    t = backend.login_sandbox(OWNER, P)
    st_ = backend._state[P]
    run = st_.svc.agent.run('Tạo task viết API xuất báo cáo eval', mock_agent.AgentContext(P, AN_M, 'thread-x', 'm1'),
                            now=datetime.now(timezone.utc))
    assert 0 < run.budget.used_tool_calls <= run.budget.max_tool_calls and run.budget.run_id == run.run_id


def test_expired_review_cannot_be_executed(backend):
    t = backend.login_sandbox(OWNER, P)
    st_ = backend._state[P]
    rid = 'rr-demo-0002'
    past = datetime.now(timezone.utc) - timedelta(hours=25)
    st_.reviews[rid] = st_.reviews[rid].model_copy(update={'issued_at': past, 'expires_at': past + timedelta(hours=24)})
    with pytest.raises(Exception):
        submit(backend, t, [item(backend, t, 'act-demo-0002')])
    assert st_.svc.store.write_calls == []


def test_trace_pseudonymizes_reviewer(backend):
    t = backend.login_sandbox(OWNER, P)
    submit(backend, t, [item(backend, t, 'act-demo-0002')])
    reviews = [e for e in backend.get_result_view(t).trace_events if e.event_type == EventType.F06_REVIEW
               and e.payload.get('decision') == 'APPROVE']
    assert reviews and all(e.payload['reviewer_id'].startswith('pseud-') and OWNER not in e.payload['reviewer_id']
                           for e in reviews)


# ------------------------------------------------------------------ regression P2-2 (Codex ce41033): acceptance_criteria

def test_create_writes_acceptance_criteria_from_proposal(backend):
    """P2-2: mock Plane trước đây chỉ lưu description → AC của proposal bị mất mà Executor vẫn báo SUCCESS."""
    t = backend.login_sandbox(OWNER, P)
    ac = backend.get_review_view(t).find('act-demo-0001').action.payload.acceptance_criteria
    assert ac                                                                    # seed có AC
    submit(backend, t, [item(backend, t, 'act-demo-0001')])
    av = backend.get_result_view(t).find('act-demo-0001')
    wid = av.execution.plane_work_item_id
    assert av.action.status == ActionStatus.SUCCESS and av.execution.readback.confirmed is True
    assert store(backend).reader().get_acceptance_criteria(P, wid) == ac


def test_edit_added_acceptance_criteria_is_written(backend):
    t = backend.login_sandbox(MEMBER, P)
    _, a = chat_create(backend, t, 'Tạo task kiểm thử màn hình Result, giao cho tôi')
    assert a.payload.acceptance_criteria is None
    edited = a.payload.model_copy(update={'acceptance_criteria': ['Hiển thị read-back', 'Có audit']})
    resp = submit(backend, t, [item(backend, t, a.action_id, decision='EDIT', edited_payload=edited)])
    assert resp.action_results[0].decision_status == 'PENDING_REVIEW'
    submit(backend, t, [item(backend, t, a.action_id)])                        # duyệt rev 2 (bản đã sửa)
    av = backend.get_result_view(t).find(a.action_id)
    assert av.action.revision == 2 and av.action.status == ActionStatus.SUCCESS
    assert store(backend).reader().get_acceptance_criteria(P, av.execution.plane_work_item_id) == \
        ['Hiển thị read-back', 'Có audit']


def test_readback_does_not_report_success_when_acceptance_criteria_lost(backend, monkeypatch):
    """Nếu adapter ghi làm mất AC (hành vi cũ), read-back phải phát hiện: không SUCCESS, cần đối soát."""
    original = MockPlaneWriter.create_work_item

    def lossy(self, project_id, payload, *, client_ref):
        wid = original(self, project_id, payload, client_ref=client_ref)
        self._s.acceptance_criteria.pop(wid, None)
        return wid

    monkeypatch.setattr(MockPlaneWriter, 'create_work_item', lossy)
    t = backend.login_sandbox(OWNER, P)
    submit(backend, t, [item(backend, t, 'act-demo-0001')])
    av = backend.get_result_view(t).find('act-demo-0001')
    assert av.action.status == ActionStatus.UNKNOWN_RESULT
    assert av.execution.readback.confirmed is False
    assert av.execution.readback.reconciliation_status == 'NEEDS_MANUAL_CHECK'


# ------------------------------------------------------------------ regression P2-3 (Codex ce41033): deadline parser

TODAY = datetime(2026, 11, 21).date()


def _parse(text):
    return mock_agent.parse_request(text, today=TODAY)


def test_date_in_title_is_not_deadline_codex_example():
    f = _parse('Tạo task hỗ trợ tỷ lệ khung hình 16/9, hạn 28/11')
    assert f['title'] == 'Hỗ trợ tỷ lệ khung hình 16/9'
    assert f['due_date'].isoformat() == '2026-11-28' and f['due_error'] is None   # trước đây: 2026-09-16


def test_date_like_text_without_deadline_context_is_ignored():
    for text in ('Tạo task hỗ trợ tỷ lệ khung hình 16/9', 'Tạo task báo cáo quý 3/2026'):
        f = _parse(text)
        assert f['due_date'] is None and f['due_error'] is None, text


@pytest.mark.parametrize('text, expected', [
    ('Tạo task viết tài liệu, hạn 28/12/2026', '2026-12-28'),
    ('Tạo task viết tài liệu, hạn chót ngày 05/12', '2026-12-05'),
    ('Tạo task viết tài liệu, deadline: 30/11', '2026-11-30'),
    ('Tạo task viết tài liệu trước ngày 05/12', '2026-12-05'),
])
def test_explicit_deadline_is_extracted(text, expected):
    assert _parse(text)['due_date'].isoformat() == expected


def test_no_deadline_gives_none():
    f = _parse('Tạo task viết hướng dẫn cài đặt môi trường')
    assert f['due_date'] is None and f['due_error'] is None


def test_invalid_deadline_is_reported_and_blocks_proposal(backend):
    f = _parse('Tạo task viết tài liệu, hạn 31/02')
    assert f['due_date'] is None and f['due_error'] == '31/02'
    # Chuỗi dạng ngày không hợp lệ nhưng KHÔNG phải deadline thì bỏ qua (không chặn).
    g = _parse('Tạo task hỗ trợ tỷ lệ 32/13')
    assert g['due_date'] is None and g['due_error'] is None
    t = backend.login_sandbox(MEMBER, P)
    reply, a = chat_create(backend, t, 'Tạo task viết tài liệu, hạn 31/02')
    assert a is None and '31/02' in reply


def test_multiple_date_like_strings_only_deadline_is_used():
    f = _parse('Tạo task hỗ trợ tỷ lệ 16/9 và 4/3, deadline 30/11')
    assert f['title'] == 'Hỗ trợ tỷ lệ 16/9 và 4/3' and f['due_date'].isoformat() == '2026-11-30'


def test_codex_example_end_to_end_due_date(backend):
    t = backend.login_sandbox(MEMBER, P)
    _, a = chat_create(backend, t, 'Tạo task hỗ trợ tỷ lệ khung hình 16/9, hạn 28/11')
    assert a is not None and (a.payload.due_date.month, a.payload.due_date.day) == (11, 28)


@pytest.mark.parametrize('phrase', ['deadline 16/9', 'hạn ngày mai'])
def test_deadline_phrase_in_quoted_title_is_literal(phrase):
    text = f'Tạo task "Minh họa {phrase}"'
    assert _parse(text)['due_date'] is None
    assert _parse(text + ', hạn: ngày mai')['due_date'] == TODAY + timedelta(days=1)


@pytest.mark.parametrize('title', ['phan ngày mai', 'deadline16/9', '9han 16/9'])
def test_deadline_marker_must_be_a_word(title):
    assert _parse('Tạo task ' + title)['due_date'] is None


@pytest.mark.parametrize('clear', [None, []])
def test_mock_update_preserves_replaces_and_clears_criteria(backend, clear):
    from shared.models import CreateWorkItemPayload, UpdateWorkItemPayload

    plane = store(backend)
    writer, reader = plane.writer(), plane.reader()
    wid = writer.create_work_item(P, CreateWorkItemPayload(title='Task', acceptance_criteria=['original']),
                                  client_ref='new-item')
    writer.update_work_item(P, UpdateWorkItemPayload(work_item_id=wid, description='edited'))
    updated, criteria = reader.read_back(P, wid)
    assert updated.description == 'edited' and criteria == ['original']
    writer.update_work_item(P, UpdateWorkItemPayload(work_item_id=wid, acceptance_criteria=['replacement']))
    assert reader.read_back(P, wid)[1] == ['replacement']
    writer.update_work_item(P, UpdateWorkItemPayload(work_item_id=wid, acceptance_criteria=clear))
    updated, criteria = reader.read_back(P, wid)
    assert updated.description == 'edited' and criteria == []
