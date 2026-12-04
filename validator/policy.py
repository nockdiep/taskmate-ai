"""Registry rule F07 (bản đầy đủ) + cách dựng ContractError / ValidationResult chuẩn.

- Mã rule: shared.errors.PolicyRuleId (F07-*, File 02 §13). ErrorCode: RULE_ERROR_CODE. retryable: default_retryable().
  Không định nghĩa lại các tên này ở đây.
- safe_message tiếng Việt, cố định theo loại vấn đề, KHÔNG nội suy ID/giá trị người dùng hoặc Plane.
  Chi tiết chỉ là đường dẫn trường / mã lý do trong details.
- build_result(): gom lỗi (bỏ lỗi trùng y hệt), policy_rule_ids sắp xếp và không trùng.

validator/rules.py (POLICY_VERSION cũ) vẫn giữ cho validator.validate (bản schema/ID/scope trước đây);
module mới (context/rbac/proposal/recommendation) dùng file này.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Iterable

from shared.errors import RULE_ERROR_CODE, PolicyRuleId, default_retryable
from shared.models import ContractError, ErrorCode, ValidationResult
from validator.rules import MESSAGES as _LEGACY_MESSAGES

POLICY_VERSION = 'f07-v0.1'


@dataclass(frozen=True)
class RuleSpec:
    rule: PolicyRuleId
    description: str
    code: ErrorCode
    retryable: bool
    implemented_in: str | None  # module cài rule; None = chưa cài (thuộc bước sau)


def _spec(rule: PolicyRuleId, description: str, implemented_in: str | None) -> RuleSpec:
    code = RULE_ERROR_CODE[rule]
    return RuleSpec(rule=rule, description=description, code=code, retryable=default_retryable(code),
                    implemented_in=implemented_in)


POLICY_RULES: dict[PolicyRuleId, RuleSpec] = {s.rule: s for s in (
    _spec(PolicyRuleId.SCHEMA_001,
          'ProposedAction không parse được (field lạ như approved/actor_id, sai kiểu, operation lệch); '
          'payload_hash ≠ expected_payload_hash(); UPDATE/ASSIGN/ATTACH_CYCLE thiếu before_state_fingerprint '
          '(D19); evidence thiếu provenance/captured_at hợp lệ hoặc MEETING_SPAN không khớp nguồn (D11)',
          'validator.proposal'),
    _spec(PolicyRuleId.UPDATE_001,
          'UPDATE_WORK_ITEM chứa assignee_ids hoặc cycle_id — kiểm tra trên dict thô (D28)',
          'validator.proposal'),
    _spec(PolicyRuleId.SCOPE_001,
          'project_id khác project của actor (server session); actor không phải member active; assignee/cycle/'
          'label/state/work item/evidence không thuộc project; assignee không active/eligible',
          'validator.proposal'),
    _spec(PolicyRuleId.ROLE_001,
          'Vai trò người duyệt không đạt TaskMate ∩ Plane (§6.2, D23): guest/không rõ vai trò Plane bị chặn; '
          'MEMBER chỉ duyệt việc tự giao/không giao của chính mình, priority none/low/medium, không Cycle, '
          'hạn không ở quá khứ',
          'validator.rbac'),
    _spec(PolicyRuleId.READ_001,
          'Dữ liệu cần để kết luận "không tồn tại / không trùng" chưa đọc đủ (complete=False / UNKNOWN / mâu '
          'thuẫn); CREATE read_complete=False mà không có duplicate_candidates',
          'validator.proposal'),
    _spec(PolicyRuleId.F03_001,
          'Recommendation F03 không hợp lệ theo §5.7: eligible không thật, evaluated ≠ eligible khi '
          'data_complete=True, rank sai, evidence work item không tồn tại / không giao cho candidate, skill ref '
          'sai member/project, trình bày self_reported như verified',
          'validator.recommendation'),
    _spec(PolicyRuleId.APPROVAL_001,
          'Approval không phải APPROVE; lệch action_id/revision/reviewed_payload_hash/project/operation; '
          'không có hạn, đã hết hạn hoặc hạn vượt ReviewRequest (D20); đã consume/invalidate; actor của approval, '
          'permission_snapshot và session khác nhau; action không ở trạng thái APPROVED',
          'validator.revalidate'),
    _spec(PolicyRuleId.STALE_001,
          'UPDATE/ASSIGN/ATTACH_CYCLE: fingerprint Work Item hiện tại ≠ before_state_fingerprint (TOCTOU); '
          'CREATE: xuất hiện Work Item trùng tiêu đề ngoài duplicate_candidates sau khi duyệt',
          'validator.revalidate'),
    _spec(PolicyRuleId.LIMIT_001, 'validator_reject_count ≥ 3 trong một run → BLOCKED', None),
)}

# safe_message cố định. Kế thừa các khóa của validator.rules để lỗi từ phần kiểm tra dùng chung giống hệt.
MESSAGES: dict[str, str] = {
    **_LEGACY_MESSAGES,
    'fingerprint_missing': 'Đề xuất sửa work item có sẵn phải kèm dấu vân tay trạng thái trước khi sửa.',
    'evidence_provenance_missing': 'Bằng chứng đính kèm thiếu nguồn gốc hoặc thời điểm thu thập hợp lệ.',
    'evidence_project_missing': 'Bằng chứng đính kèm không ghi rõ thuộc dự án nào.',
    'evidence_source_unavailable': 'Không tra được nguồn của bằng chứng biên bản họp để kiểm tra.',
    'evidence_span_mismatch': 'Trích dẫn biên bản họp không khớp với nội dung nguồn.',
    'duplicate_check_incomplete': 'Chưa đọc đủ danh sách work item nên chưa thể kết luận không trùng lặp.',
    'role_plane_forbidden': 'Vai trò của bạn trên Plane không cho phép ghi dữ liệu dự án này.',
    'role_insufficient': 'Hành động này cần người có quyền Owner hoặc vai trò được ủy quyền phê duyệt.',
    'role_member_not_own': 'Thành viên chỉ được tự duyệt việc tự giao hoặc chưa giao do chính mình đề xuất.',
    'role_unknown': 'Không xác định được vai trò phê duyệt của bạn trong dự án.',
    'rec_schema_invalid': 'Kết quả gợi ý người phụ trách không đúng cấu trúc dữ liệu cho phép.',
    'rec_project_mismatch': 'Kết quả gợi ý thuộc dự án khác với dự án đang làm việc.',
    'rec_eligible_invalid': 'Danh sách thành viên đủ điều kiện trong gợi ý không khớp dữ liệu dự án.',
    'rec_evaluation_incomplete': 'Gợi ý chưa đánh giá đủ thành viên đủ điều kiện mà không nêu giới hạn dữ liệu.',
    'rec_rank_invalid': 'Thứ hạng các ứng viên trong gợi ý không hợp lệ.',
    'rec_candidate_invalid': 'Ứng viên được gợi ý không nằm trong danh sách đủ điều kiện đã đánh giá.',
    'rec_evidence_invalid': 'Bằng chứng work item trong gợi ý không tồn tại hoặc không gắn với ứng viên.',
    'rec_skill_ref_invalid': 'Tham chiếu hồ sơ kỹ năng trong gợi ý không hợp lệ.',
    'rec_unverified_skill': 'Gợi ý dựa trên kỹ năng tự khai hoặc dữ liệu mẫu nhưng không nêu giới hạn.',
    'rec_snapshot_time_invalid': 'Thời điểm dữ liệu của gợi ý không hợp lệ.',
    'approval_invalid': 'Bản phê duyệt không đúng cấu trúc dữ liệu cho phép.',
    'approval_not_approve': 'Quyết định phê duyệt không phải là đồng ý thực hiện.',
    'approval_mismatch': 'Bản phê duyệt không khớp với đề xuất đang thực hiện; cần duyệt lại.',
    'approval_expired': 'Bản phê duyệt đã hết hạn hoặc không có thời hạn hợp lệ; cần duyệt lại.',
    'approval_used': 'Bản phê duyệt đã được sử dụng hoặc đã bị vô hiệu.',
    'approval_actor_mismatch': 'Người phê duyệt không khớp với phiên đăng nhập hiện tại.',
    'action_not_approved': 'Đề xuất không ở trạng thái đã được phê duyệt.',
    'role_snapshot_weaker': 'Bản phê duyệt được cấp với mức quyền thấp hơn mức hành động yêu cầu.',
    'stale_fingerprint': 'Work item đã thay đổi trong lúc chờ duyệt; cần xem lại và duyệt lại.',
    'decision_body_invalid': 'Nội dung quyết định duyệt không đúng cấu trúc cho phép.',
    'submission_conflict': 'Mã gửi quyết định đã được dùng cho một nội dung khác; hãy tải lại trang và gửi lại.',
    'review_mismatch': 'Quyết định không thuộc yêu cầu duyệt này.',
    'review_not_pending': 'Yêu cầu duyệt không còn ở trạng thái chờ duyệt.',
    'review_expired': 'Yêu cầu duyệt đã hết hạn; cần tạo đề xuất mới.',
    'review_action_unknown': 'Đề xuất được quyết định không nằm trong yêu cầu duyệt này.',
    'action_already_decided': 'Đề xuất này đã có quyết định hoặc không còn chờ duyệt.',
    'edit_operation_mismatch': 'Bản sửa phải giữ nguyên loại thao tác của đề xuất.',
    'edit_target_mismatch': 'Bản sửa phải giữ nguyên work item đích. Hãy tạo đề xuất mới để chọn work item khác.',
    'edit_no_change': 'Bản sửa không thay đổi nội dung đề xuất.',
    'stale_duplicate':'Đã xuất hiện work item trùng tiêu đề trong lúc chờ duyệt; cần xem lại để tránh tạo trùng.',
    'action_status_invalid': 'Đề xuất gửi kiểm tra phải ở trạng thái chưa duyệt; trạng thái do client khai không được chấp nhận.',
}


def rule_error(rule: PolicyRuleId, message_key: str, **details: Any) -> ContractError:
    """ContractError chuẩn: code theo RULE_ERROR_CODE, retryable theo default_retryable, safe_message cố định."""
    spec = POLICY_RULES[rule]
    return ContractError(code=spec.code, safe_message=MESSAGES[message_key], policy_rule_id=rule.value,
                         retryable=spec.retryable, details=details or None)


def dedupe_errors(errors: Iterable[ContractError]) -> list[ContractError]:
    out: list[ContractError] = []
    seen: set[str] = set()
    for e in errors:
        key = e.model_dump_json()
        if key not in seen:
            seen.add(key)
            out.append(e)
    return out


def build_result(*, action_id: str, revision: int, errors: Iterable[ContractError], checked_at: datetime,
                 result_cls: type[ValidationResult] = ValidationResult, **extra: Any) -> ValidationResult:
    """ValidationResult với mọi lỗi đã gom; policy_rule_ids sắp xếp tăng dần, không trùng."""
    errs = dedupe_errors(errors)
    rule_ids = sorted({e.policy_rule_id for e in errs if e.policy_rule_id})
    return result_cls(action_id=action_id, revision=revision, passed=not errs, policy_rule_ids=rule_ids,
                      errors=errs, checked_at=checked_at, **extra)


__all__ = ['POLICY_VERSION', 'POLICY_RULES', 'RuleSpec', 'MESSAGES', 'rule_error', 'dedupe_errors', 'build_result']
