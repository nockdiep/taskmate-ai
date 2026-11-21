"""Registry rule F07 + cách tạo ContractError chuẩn.

Mã rule: shared.errors.PolicyRuleId (F07-*, File 02 §13). ErrorCode: RULE_ERROR_CODE.
retryable: default_retryable(code). safe_message tiếng Việt, KHÔNG chứa ID/giá trị nội bộ —
chi tiết chỉ ghi đường dẫn trường (vd "payload.assignee_ids[0]") trong details.
"""
from __future__ import annotations

from typing import Any

from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.models import ContractError

POLICY_VERSION = 'f07-2026.11-schema-id-scope-r3'  # r2: parse lại object dựng sẵn; kiểm evidence/duplicate IDs
#                                                   r3: snapshot mâu thuẫn → READ-001 (fail-closed)

# Mô tả để đối chiếu/trace; trạng thái cài đặt ở cột "implemented".
RULES: dict[PolicyRuleId, dict[str, Any]] = {
    PolicyRuleId.SCHEMA_001: {'implemented': True,
                              'condition': 'Không parse được ProposedAction (field lạ, sai kiểu, operation lệch, '
                                           'hash sai định dạng) hoặc payload_hash ≠ expected_payload_hash()'},
    PolicyRuleId.UPDATE_001: {'implemented': True,
                              'condition': 'UPDATE_WORK_ITEM chứa assignee_ids hoặc cycle_id (kể cả dict thô)'},
    PolicyRuleId.SCOPE_001: {'implemented': True,
                             'condition': 'Actor không phải member active của project; project khác project của '
                                          'actor; member/cycle/label/state/work item/'
                                          'evidence không thuộc project; member không eligible/active; evidence '
                                          'PLANE_WORK_ITEM hoặc duplicate_candidates trỏ tới work item không có '
                                          'trong project'},
    PolicyRuleId.READ_001: {'implemented': True,
                            'condition': 'Snapshot cần dùng chưa đọc đủ (complete=False / UNKNOWN) hoặc mâu thuẫn '
                                         '(cùng ID nhưng khác project/status/eligible; lookup trả item khác ID), '
                                         'hoặc CREATE với read_complete=False'},
    # TODO(Nhánh 5, bước sau): các rule dưới chưa cài trong validate_proposal.
    PolicyRuleId.ROLE_001: {'implemented': False, 'condition': 'TODO: TaskMate policy ∩ quyền Plane (§6.2)'},
    PolicyRuleId.APPROVAL_001: {'implemented': False, 'condition': 'TODO: revalidate_approved_action — hash/revision/'
                                                                   'actor/expiry/consumed'},
    PolicyRuleId.STALE_001: {'implemented': False, 'condition': 'TODO: before_state_fingerprint không khớp (TOCTOU)'},
    PolicyRuleId.F03_001: {'implemented': False, 'condition': 'TODO: verify_recommendation theo §5.7'},
    PolicyRuleId.LIMIT_001: {'implemented': False, 'condition': 'TODO: 3 lần reject/run → BLOCKED (phối hợp Agent '
                                                                'qua ToolBudget.record_validator_reject)'},
}

# safe_message cố định theo loại vấn đề — không nội suy dữ liệu người dùng/Plane vào message.
MESSAGES: dict[str, str] = {
    'schema_invalid': 'Đề xuất không đúng cấu trúc dữ liệu cho phép.',
    'hash_mismatch': 'Mã băm của đề xuất không khớp nội dung; cần tạo lại đề xuất.',
    'update_forbidden_field': 'Thao tác cập nhật không được đổi người phụ trách hoặc Cycle; hãy dùng thao tác '
                              'giao việc hoặc gắn Cycle riêng.',
    'project_mismatch': 'Đề xuất thuộc dự án khác với dự án bạn đang làm việc.',
    'trace_project_mismatch': 'Ngữ cảnh truy vết thuộc dự án khác với dự án bạn đang làm việc.',
    'actor_no_access': 'Bạn không có quyền truy cập dự án này.',
    'member_not_in_project': 'Người được giao không thuộc dự án.',
    'member_not_eligible': 'Người được giao hiện không đủ điều kiện nhận việc trong dự án.',
    'ref_not_in_project': 'Cycle, nhãn hoặc trạng thái được chọn không thuộc dự án.',
    'work_item_not_in_project': 'Work item được tham chiếu không thuộc dự án.',
    'evidence_other_project': 'Bằng chứng đính kèm thuộc dự án khác.',
    'evidence_not_in_project': 'Bằng chứng đính kèm trỏ tới work item không có trong dự án.',
    'read_incomplete': 'Chưa đọc đủ dữ liệu dự án để kiểm tra; vui lòng thử lại.',
    'read_inconsistent': 'Dữ liệu dự án đọc được không nhất quán nên chưa thể kiểm tra; vui lòng đọc lại.',
    'create_read_incomplete': 'Chưa đọc đủ danh sách work item nên chưa thể kết luận không trùng lặp.',
}


def make_error(rule: PolicyRuleId, message_key: str, details: dict[str, Any] | None = None) -> ContractError:
    code = RULE_ERROR_CODE[rule]
    return ContractError(code=code, safe_message=MESSAGES[message_key], policy_rule_id=rule.value,
                         retryable=default_retryable(code), details=details or None)
