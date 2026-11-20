"""F07 Validator — deterministic, không gọi LLM, không mạng, không Plane WRITE (đặc tả v7.2 §7.1; File 02 §5, §13).

API đầy đủ (WI-15):
    from validator.context import AuthenticatedActorContext, InMemoryPlaneSnapshot
    from validator.proposal import validate_proposal          # SCHEMA/UPDATE/SCOPE/READ + evidence + required_role
    from validator.rbac import required_role, check_approver, stricter, build_permission_snapshot   # ROLE-001
    from validator.recommendation import verify_recommendation  # F03-001

API cũ (giữ tương thích, chỉ schema/ID/scope): validator.validate_proposal + validator.ActorContext.
Chưa cài: F07-APPROVAL-001, F07-STALE-001, F07-LIMIT-001 (xem validator.policy.POLICY_RULES).
"""
from validator.context import AuthenticatedActorContext, normalize_plane_role
from validator.policy import POLICY_RULES, build_result, rule_error
from validator.rbac import build_permission_snapshot, check_approver, required_role, stricter
from validator.recommendation import verify_recommendation
from validator.rules import MESSAGES, POLICY_VERSION, RULES, make_error
from validator.snapshot import InMemoryPlaneSnapshot, PlaneReadSnapshot, WorkItemLookup
from validator.validate import ActorContext, validate_proposal

__all__ = ['ActorContext', 'validate_proposal', 'PlaneReadSnapshot', 'InMemoryPlaneSnapshot', 'WorkItemLookup',
           'RULES', 'MESSAGES', 'POLICY_VERSION', 'make_error',
           'AuthenticatedActorContext', 'normalize_plane_role', 'POLICY_RULES', 'rule_error', 'build_result',
           'required_role', 'check_approver', 'stricter', 'build_permission_snapshot', 'verify_recommendation']
