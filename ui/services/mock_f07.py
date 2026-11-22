"""F07 MOCK — validator deterministic (không gọi LLM), mỗi lỗi có policy_rule_id (shared.errors.PolicyRuleId).

Đây là bản tối thiểu để ghép luồng UI; F07 chính thức thuộc nhánh Validator/Evals. Quy tắc cài ở đây:
- SCHEMA-001: payload_hash sai / operation lệch / sửa đổi operation khi EDIT.
- UPDATE-001: UPDATE chứa assignee_ids hoặc cycle_id (kiểm tra cả dict thô).
- SCOPE-001: project của action ≠ project phiên; assignee không phải member active+eligible; cycle/label/
  work item không thuộc project; evidence của project khác.
- READ-001: kết luận "không trùng"/"không tồn tại" khi dữ liệu đọc chưa complete.
- ROLE-001: §6.2 TaskMate ∩ Plane (tự giao/không giao, priority ≤ medium, không Cycle, hạn không ở quá khứ).
- APPROVAL-001: approval lệch hash/revision/project/operation, hết hạn, đã dùng, bị vô hiệu.
- STALE-001: dữ liệu Plane đổi trong lúc chờ duyệt (đã xuất hiện Work Item cùng tiêu đề).
- F03-001: Recommendation sai §5.7 (ứng viên không eligible, evidence không tồn tại/không thuộc member...).
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.models import (
    Approval,
    ApproverRole,
    ContractError,
    Operation,
    Priority,
    ProposedAction,
    Recommendation,
    ReviewDecision,
    SkillProfile,
    ValidationResult,
    is_due_date_in_past,
)

from .ports import PlaneReader
from .text import fold

POLICY_VERSION = 'f07-mock-0'
PLANE_ROLES_CAN_WRITE = frozenset({'admin', 'member'})
ELEVATED = frozenset({ApproverRole.OWNER, ApproverRole.AUTHORIZED_ROLE})
MEMBER_PRIORITIES = frozenset({None, Priority.NONE, Priority.LOW, Priority.MEDIUM})
_RANK = {ApproverRole.MEMBER: 0, ApproverRole.AUTHORIZED_ROLE: 1, ApproverRole.OWNER: 1}


def stricter(a: ApproverRole, b: ApproverRole) -> ApproverRole:
    """Vai trò chặt hơn (dùng để role không bao giờ GIẢM sau khi sửa — §6.2 'không tự hạ để né duyệt')."""
    return a if _RANK[a] >= _RANK[b] else b


def rule_error(rule: PolicyRuleId, message: str, details: dict[str, Any] | None = None) -> ContractError:
    code = RULE_ERROR_CODE[rule]
    return ContractError(code=code, safe_message=message, policy_rule_id=rule.value,
                         retryable=default_retryable(code), details=details)


def _result(action_id: str, revision: int, errors: list[ContractError], now: datetime) -> ValidationResult:
    rules = sorted({e.policy_rule_id for e in errors if e.policy_rule_id})
    return ValidationResult(action_id=action_id, revision=revision, passed=not errors, policy_rule_ids=rules,
                            errors=errors, checked_at=now)


def check_update_raw(payload: dict) -> list[ContractError]:
    """UPDATE-001 trên dict thô (trước khi parse) — model UPDATE vốn không có hai trường này."""
    if payload.get('operation') == Operation.UPDATE_WORK_ITEM.value and ({'assignee_ids', 'cycle_id'} & set(payload)):
        return [rule_error(PolicyRuleId.UPDATE_001, 'UPDATE không được đổi người được giao hoặc Cycle (D28).')]
    return []


class MockValidator:
    def __init__(self, reader: PlaneReader, skill_profiles: list[SkillProfile]) -> None:
        self._r = reader
        self._skills = {s.skill_id: s for s in skill_profiles}

    # ------------------------------------------------------------------ vai trò (§6.2)

    def required_role(self, action: ProposedAction, *, requester_member_id: str | None,
                      now: datetime) -> tuple[ApproverRole, list[str]]:
        """Vai trò tối thiểu để duyệt, xét theo người yêu cầu (tự giao = giao cho chính requester)."""
        p = action.payload
        reasons: list[str] = []
        assignees = list(getattr(p, 'assignee_ids', None) or [])
        if assignees and (requester_member_id is None or assignees != [requester_member_id]):
            reasons.append('giao cho người khác')
        if getattr(p, 'priority', None) not in MEMBER_PRIORITIES:
            reasons.append(f'priority {p.priority.value}')
        if getattr(p, 'cycle_id', None) or action.operation == Operation.ATTACH_CYCLE:
            reasons.append('gắn Cycle')
        due = getattr(p, 'due_date', None)
        if due is not None and is_due_date_in_past(due, now=now):
            reasons.append('hạn chót ở quá khứ')
        return (ApproverRole.OWNER if reasons else ApproverRole.MEMBER), reasons

    def check_approver(self, action: ProposedAction, *, required: ApproverRole, actor_member_id: str,
                       actor_role: ApproverRole, actor_plane_role: str, now: datetime) -> tuple[bool, str]:
        """ROLE-001 tại thời điểm quyết định, xét chính người duyệt."""
        if actor_plane_role not in PLANE_ROLES_CAN_WRITE:
            return False, f'Vai trò Plane "{actor_plane_role}" không có quyền ghi.'
        if actor_role in ELEVATED:
            return True, f'Vai trò {actor_role.value} đáp ứng yêu cầu {required.value}.'
        if required in ELEVATED:
            return False, f'Action cần {required.value}; bạn đang là {actor_role.value}.'
        own, reasons = self.required_role(action, requester_member_id=actor_member_id, now=now)
        if own != ApproverRole.MEMBER:
            return False, f'Member chỉ tự duyệt việc tự giao/không giao, priority ≤ medium, không Cycle ({", ".join(reasons)}).'
        return True, 'Member tự duyệt được (tự giao hoặc chưa giao, priority ≤ medium, không Cycle).'

    # ------------------------------------------------------------------ validate trước Review

    def validate_proposal(self, action: ProposedAction, *, session_project_id: str,
                          now: datetime) -> ValidationResult:
        errors: list[ContractError] = []
        if not action.hash_is_valid():
            errors.append(rule_error(PolicyRuleId.SCHEMA_001, 'payload_hash không khớp nội dung đề xuất.'))
        errors += check_update_raw(action.payload.model_dump(mode='json'))
        if action.project_id != session_project_id:
            errors.append(rule_error(PolicyRuleId.SCOPE_001, 'Đề xuất thuộc project khác với phiên hiện tại.'))
            return _result(action.action_id, action.revision, errors, now)
        errors += self._scope_errors(action)
        if not action.read_complete and not action.duplicate_candidates:
            errors.append(rule_error(PolicyRuleId.READ_001,
                                     'Chưa đọc đủ dữ liệu nên không được kết luận là không trùng.'))
        return _result(action.action_id, action.revision, errors, now)

    def _scope_errors(self, action: ProposedAction) -> list[ContractError]:
        pid, p = action.project_id, action.payload
        errors: list[ContractError] = []
        assignees = list(getattr(p, 'assignee_ids', None) or [])
        if assignees:
            members = self._r.list_members(pid)
            ok = {m.member_id for m in members.items if m.status == 'active' and m.eligible}
            for m in assignees:
                if m not in ok:
                    if not members.complete and m not in {x.member_id for x in members.items}:
                        errors.append(rule_error(PolicyRuleId.READ_001, 'Danh sách thành viên chưa đọc đủ.'))
                    else:
                        errors.append(rule_error(PolicyRuleId.SCOPE_001,
                                                 'Người được giao không phải thành viên đủ điều kiện của project.',
                                                 {'member_id': m}))
        cycle = getattr(p, 'cycle_id', None)
        if cycle:
            cycles = self._r.list_cycles(pid)
            if cycle not in {c.id for c in cycles.items}:
                errors.append(rule_error(PolicyRuleId.READ_001 if not cycles.complete else PolicyRuleId.SCOPE_001,
                                         'Cycle không thuộc project.', {'cycle_id': cycle}))
        labels = getattr(p, 'label_ids', None) or []
        if labels:
            known = {x.id for x in self._r.list_labels(pid).items}
            if set(labels) - known:
                errors.append(rule_error(PolicyRuleId.SCOPE_001, 'Label không thuộc project.'))
        wid = getattr(p, 'work_item_id', None)
        if wid and self._r.get_work_item(pid, wid) is None:
            errors.append(rule_error(PolicyRuleId.SCOPE_001, 'Work Item không thuộc project.', {'work_item_id': wid}))
        if any(ev.project_id not in (None, pid) for ev in action.evidence_refs):
            errors.append(rule_error(PolicyRuleId.SCOPE_001, 'Bằng chứng thuộc project khác.'))
        return errors

    # ------------------------------------------------------------------ revalidate sau duyệt, trước Executor

    def revalidate(self, action: ProposedAction, approval: Approval, *, session_project_id: str,
                   actor_member_id: str, actor_role: ApproverRole, actor_plane_role: str,
                   required: ApproverRole, now: datetime) -> ValidationResult:
        errors: list[ContractError] = []
        if not action.hash_is_valid():
            errors.append(rule_error(PolicyRuleId.SCHEMA_001, 'payload_hash không khớp nội dung đề xuất.'))
        mismatch = [
            approval.decision != ReviewDecision.APPROVE,
            approval.action_id != action.action_id,
            approval.revision != action.revision,
            approval.reviewed_payload_hash != action.payload_hash,
            approval.project_id != action.project_id or action.project_id != session_project_id,
            approval.operation != action.operation,
            approval.consumed_at is not None,
            approval.invalidated_at is not None,
            approval.expires_at is None or now >= approval.expires_at,
            approval.actor_id != approval.permission_snapshot.actor_id,
        ]
        if any(mismatch):
            errors.append(rule_error(PolicyRuleId.APPROVAL_001,
                                     'Approval không còn hợp lệ cho revision/hash này (lệch, hết hạn hoặc đã dùng).'))
        ok, note = self.check_approver(action, required=required, actor_member_id=actor_member_id,
                                       actor_role=actor_role, actor_plane_role=actor_plane_role, now=now)
        if not ok:
            errors.append(rule_error(PolicyRuleId.ROLE_001, note))
        errors += self._scope_errors(action)          # đọc lại member/cycle/label (TOCTOU, §7.2)
        title = getattr(action.payload, 'title', None)
        if action.operation == Operation.CREATE_WORK_ITEM and title:
            found = self._r.search_work_items(action.project_id, query=title)
            known = {d.work_item_id for d in action.duplicate_candidates}
            if not found.complete:
                errors.append(rule_error(PolicyRuleId.READ_001, 'Không đọc đủ Work Item để kiểm tra trùng trước khi ghi.'))
            elif any(fold(w.title) == fold(title) and w.work_item_id not in known for w in found.items):
                errors.append(rule_error(PolicyRuleId.STALE_001,
                                         'Trong lúc chờ duyệt đã xuất hiện Work Item cùng tiêu đề — cần review lại.'))
        return _result(action.action_id, action.revision, errors, now)

    # ------------------------------------------------------------------ F03 (§5.7)

    def verify_recommendation(self, rec: Recommendation, *, action_id: str, revision: int,
                              now: datetime) -> ValidationResult:
        pid = rec.project_id
        errors: list[ContractError] = []
        members = self._r.list_members(pid)
        eligible = {m.member_id for m in members.items if m.status == 'active' and m.eligible}
        if set(rec.eligible_member_ids) - eligible:
            errors.append(rule_error(PolicyRuleId.F03_001, 'eligible_member_ids chứa người không đủ điều kiện.'))
        if set(rec.evaluated_member_ids) != set(rec.eligible_member_ids) and (rec.data_complete or not rec.limitations):
            errors.append(rule_error(PolicyRuleId.F03_001, 'Chưa đánh giá đủ eligible mà không ghi limitation.'))
        for c in rec.candidates:
            if c.member_id not in eligible:
                errors.append(rule_error(PolicyRuleId.F03_001, 'Ứng viên không đủ điều kiện.', {'member_id': c.member_id}))
            for wid in c.evidence_work_item_ids:
                w = self._r.get_work_item(pid, wid)
                if w is None or c.member_id not in w.assignee_ids:
                    errors.append(rule_error(PolicyRuleId.F03_001, 'Evidence Work Item không tồn tại hoặc không '
                                             'gắn với ứng viên.', {'member_id': c.member_id, 'work_item_id': wid}))
            for sid in c.skill_evidence_refs:
                sp = self._skills.get(sid)
                if sp is None or sp.member_id != c.member_id or sp.project_id != pid:
                    errors.append(rule_error(PolicyRuleId.F03_001, 'Skill evidence không thuộc ứng viên.',
                                             {'member_id': c.member_id, 'skill_id': sid}))
        return _result(action_id, revision, errors, now)
