"""Mã lỗi, mã rule F07 và retryable mặc định — một nơi import duy nhất.

Mã rule theo File 02 v1.4 §13 (F07-*). Phụ lục D03 còn nhắc "POL-* ở File 02 §6" nhưng File 02 v1.4
không có §6 đó — dùng F07-* cho tới khi nhóm chốt D03 khác.
"""
from enum import Enum

from shared.models import ContractError, ErrorCode


class PolicyRuleId(str, Enum):
    SCHEMA_001 = 'F07-SCHEMA-001'      # field lạ / payload sai / operation lệch
    UPDATE_001 = 'F07-UPDATE-001'      # UPDATE chứa assignee_ids hoặc cycle_id
    SCOPE_001 = 'F07-SCOPE-001'        # ID sai project hoặc actor không có quyền
    APPROVAL_001 = 'F07-APPROVAL-001'  # hash/revision/project/operation/approval lệch; hết hạn/đã dùng
    ROLE_001 = 'F07-ROLE-001'          # vai trò không đạt TaskMate ∩ Plane
    STALE_001 = 'F07-STALE-001'        # before_state_fingerprint không khớp
    READ_001 = 'F07-READ-001'          # kết luận không trùng khi chưa read_complete
    F03_001 = 'F07-F03-001'            # candidate/evidence refs không hợp lệ
    LIMIT_001 = 'F07-LIMIT-001'        # 3 lần reject trong một run → BLOCKED


RULE_ERROR_CODE: dict[PolicyRuleId, ErrorCode] = {
    PolicyRuleId.SCHEMA_001: ErrorCode.VALIDATION_FAILED,
    PolicyRuleId.UPDATE_001: ErrorCode.VALIDATION_FAILED,
    PolicyRuleId.SCOPE_001: ErrorCode.SCOPE_VIOLATION,
    PolicyRuleId.APPROVAL_001: ErrorCode.APPROVAL_INVALID,
    PolicyRuleId.ROLE_001: ErrorCode.FORBIDDEN,
    PolicyRuleId.STALE_001: ErrorCode.STALE_STATE,
    PolicyRuleId.READ_001: ErrorCode.PAGINATION_INCOMPLETE,
    PolicyRuleId.F03_001: ErrorCode.VALIDATION_FAILED,
    PolicyRuleId.LIMIT_001: ErrorCode.VALIDATION_FAILED,
}

_RETRYABLE_READ = {ErrorCode.RATE_LIMITED, ErrorCode.TIMEOUT, ErrorCode.UPSTREAM_ERROR, ErrorCode.PAGINATION_INCOMPLETE}


def default_retryable(code: ErrorCode, *, is_write: bool = False) -> bool:
    """File 02 §9. WRITE không bao giờ retry mù: timeout/unknown → UNKNOWN_RESULT → đối soát."""
    if is_write:
        return False
    return code in _RETRYABLE_READ


__all__ = ['ErrorCode', 'ContractError', 'PolicyRuleId', 'RULE_ERROR_CODE', 'default_retryable']
