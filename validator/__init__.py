"""F07 Validator — deterministic, không gọi LLM (đặc tả v7.2 §7.1; File 02 §5, §13).

    from validator import ActorContext, InMemoryPlaneSnapshot, validate_proposal
    result = validate_proposal(raw_or_action, ActorContext(actor_id=session.user_id, project_id=session.project_id),
                               snapshot)
    if not result.passed: ...  # result.errors[i].policy_rule_id / code / safe_message

Đã cài: F07-SCHEMA-001, F07-UPDATE-001, F07-SCOPE-001, F07-READ-001.
TODO: F07-ROLE-001, F07-APPROVAL-001, F07-STALE-001, F07-F03-001, F07-LIMIT-001 (xem validator.rules.RULES).
"""
from validator.rules import MESSAGES, POLICY_VERSION, RULES, make_error
from validator.snapshot import InMemoryPlaneSnapshot, PlaneReadSnapshot, WorkItemLookup
from validator.validate import ActorContext, validate_proposal

__all__ = ['ActorContext', 'validate_proposal', 'PlaneReadSnapshot', 'InMemoryPlaneSnapshot', 'WorkItemLookup',
           'RULES', 'MESSAGES', 'POLICY_VERSION', 'make_error']
