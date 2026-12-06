"""F07 Validator — deterministic, không gọi LLM, không mạng, không Plane WRITE (đặc tả v7.2 §7.1; File 02 §5, §13).

API đầy đủ (WI-15):
    from validator.context import AuthenticatedActorContext, InMemoryPlaneSnapshot
    from validator.proposal import validate_proposal          # SCHEMA/UPDATE/SCOPE/READ + evidence + required_role
    from validator.rbac import required_role, check_approver, stricter, build_permission_snapshot   # ROLE-001
    from validator.recommendation import verify_recommendation  # F03-001
    from validator.revalidate import revalidate_approved_action  # APPROVAL/STALE-001 + kiểm lại trước F08
    from validator.fingerprint import compute_work_item_fingerprint  # before_state_fingerprint (D19)
    from validator.approval import process_review_decisions  # POST /reviews/{id}/decisions (D25)

API cũ (giữ tương thích, chỉ schema/ID/scope): validator.validate_proposal + validator.ActorContext.
Chưa cài: F07-LIMIT-001 (Agent đếm qua ToolBudget.record_validator_reject).
"""
from validator.approval import InMemorySubmissionStore, ResumePayload, process_review_decisions
from validator.context import AuthenticatedActorContext, normalize_plane_role
from validator.fingerprint import compute_work_item_fingerprint
from validator.policy import POLICY_RULES, build_result, rule_error
from validator.rbac import build_permission_snapshot, check_approver, required_role, stricter
from validator.recommendation import verify_recommendation
from validator.revalidate import revalidate_approved_action
from validator.rules import MESSAGES, POLICY_VERSION, RULES, make_error
from validator.snapshot import InMemoryPlaneSnapshot, PlaneReadSnapshot, WorkItemLookup
from validator.validate import ActorContext, validate_proposal

__all__ = ['ActorContext', 'validate_proposal', 'PlaneReadSnapshot', 'InMemoryPlaneSnapshot', 'WorkItemLookup',
           'RULES', 'MESSAGES', 'POLICY_VERSION', 'make_error',
           'AuthenticatedActorContext', 'normalize_plane_role', 'POLICY_RULES', 'rule_error', 'build_result',
           'required_role', 'check_approver', 'stricter', 'build_permission_snapshot', 'verify_recommendation',
           'revalidate_approved_action', 'compute_work_item_fingerprint',
           'process_review_decisions', 'ResumePayload', 'InMemorySubmissionStore']
