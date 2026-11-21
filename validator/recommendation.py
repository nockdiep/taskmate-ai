"""F07 verify_recommendation — kiểm tra Recommendation F03 bằng code (đặc tả §5.7). DETERMINISTIC.

F07 KHÔNG chấm rationale hay độ hợp lý của xếp hạng (thuộc Evals). F07 chỉ reject khi dữ kiện sai:
  - schema / fit_level / rank 1..k duy nhất, k ≤ 3; candidate không trùng;
  - eligible_member_ids là member THẬT, active, eligible của project; khi danh sách member đầy đủ, mọi member
    eligible của project phải có mặt (không loại người khỏi pool);
  - evaluated_member_ids ⊆ eligible; evaluated == eligible, hoặc data_complete=False kèm limitations;
    data_complete=True thì retrieval_coverage.read_complete phải True; candidate phải nằm trong evaluated;
  - evidence_work_item_ids tồn tại trong project và có candidate trong assignee_ids của work item;
  - skill_evidence_refs tồn tại trong kho skill profile, đúng member và project; kho có hai bản ghi cùng
    skill_id khác nội dung → reject (không chọn bản "verified");
  - không trình bày self_reported/seed_demo như verified: candidate dựa trên hồ sơ chưa verified phải có
    limitations (D07/D21 "không coi tự khai là đã xác minh");
  - evidence_snapshot_at không ở tương lai.
Lỗi → F07-F03-001; project khác → F07-SCOPE-001; dữ liệu member/work item chưa đọc đủ → F07-READ-001.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable, Mapping

from pydantic import ValidationError

from shared.errors import PolicyRuleId
from shared.models import ContractError, Recommendation, SkillProfile, SkillProvenance, ValidationResult
from validator.context import PlaneReadSnapshot
from validator.policy import build_result, rule_error

ACTIVE = 'active'
F03 = PolicyRuleId.F03_001
_CONFLICT = object()  # sentinel: ≥2 bản ghi cùng ID nhưng khác dữ kiện → fail-closed


def _require_aware(now: datetime) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('now phải là datetime có múi giờ')


def _parse(rec: Any, errors: list[ContractError]) -> Recommendation | None:
    """Object dựng sẵn được xuất JSON rồi parse lại (không tin model_construct / sửa list tại chỗ)."""
    data = rec
    if isinstance(rec, Recommendation):
        try:
            data = rec.model_dump(mode='json', warnings=False)
        except Exception:
            data = None
    if not isinstance(data, Mapping):
        errors.append(rule_error(F03, 'rec_schema_invalid', fields=['$']))
        return None
    try:
        return Recommendation.model_validate(dict(data))
    except ValidationError as e:
        fields = sorted({'.'.join(str(p) for p in err['loc']) or '$' for err in e.errors()})
        # Lỗi mức model (rank, eligible/evaluated...) có loc rỗng: ghi thông điệp cố định của shared.models
        # (không chứa giá trị dữ liệu) để người xử lý biết bất biến nào bị vi phạm.
        reasons = sorted({err['msg'] for err in e.errors() if not err['loc']})
        errors.append(rule_error(F03, 'rec_schema_invalid', fields=fields, **({'reasons': reasons} if reasons else {})))
        return None


def _skill_index(skill_profiles: Iterable[SkillProfile] | Mapping[str, SkillProfile]) -> dict[str, Any]:
    items = skill_profiles.values() if isinstance(skill_profiles, Mapping) else skill_profiles
    out: dict[str, Any] = {}
    for sp in items:
        sp = SkillProfile.model_validate(sp.model_dump(mode='json') if isinstance(sp, SkillProfile) else sp)
        prev = out.get(sp.skill_id)
        if prev is None:
            out[sp.skill_id] = sp
        elif prev is not _CONFLICT and prev.model_dump(mode='json') != sp.model_dump(mode='json'):
            out[sp.skill_id] = _CONFLICT
    return out


def _check_eligible(rec: Recommendation, snapshot: PlaneReadSnapshot, errors: list[ContractError]) -> None:
    page = snapshot.list_members()
    by_id: dict[str, Any] = {}
    possibly_eligible = set()
    for m in page.items:
        status = m.status.strip().lower()
        facts = (m.project_id, status, m.eligible)
        if m.project_id == snapshot.project_id and status == ACTIVE and m.eligible:
            possibly_eligible.add(m.member_id)
        prev = by_id.get(m.member_id)
        if prev is None:
            by_id[m.member_id] = (m, facts)
        elif prev is not _CONFLICT and prev[1] != facts:
            by_id[m.member_id] = _CONFLICT
    for i, mid in enumerate(rec.eligible_member_ids):
        path = f'eligible_member_ids[{i}]'
        hit = by_id.get(mid)
        if hit is _CONFLICT:
            errors.append(rule_error(PolicyRuleId.READ_001, 'read_inconsistent', field=path, source='members'))
        elif hit is None:
            if page.complete:
                errors.append(rule_error(F03, 'rec_eligible_invalid', field=path, reason='not_member'))
            else:
                errors.append(rule_error(PolicyRuleId.READ_001, 'read_incomplete', field=path, source='members'))
        else:
            m, _ = hit
            if m.project_id != snapshot.project_id or m.status.strip().lower() != ACTIVE or not m.eligible:
                errors.append(rule_error(F03, 'rec_eligible_invalid', field=path, reason='not_eligible'))
    omitted = possibly_eligible.difference(rec.eligible_member_ids)
    if any(by_id[mid] is _CONFLICT for mid in omitted):
        errors.append(rule_error(PolicyRuleId.READ_001, 'read_inconsistent', field='eligible_member_ids',
                                 source='members'))
    if page.complete:
        if any(by_id[mid] is not _CONFLICT for mid in omitted):
            errors.append(rule_error(F03, 'rec_eligible_invalid', field='eligible_member_ids',
                                     reason='eligible_member_missing'))
    elif rec.data_complete:
        errors.append(rule_error(PolicyRuleId.READ_001, 'read_incomplete', field='data_complete', source='members'))


def _check_coverage(rec: Recommendation, errors: list[ContractError]) -> None:
    eligible, evaluated = set(rec.eligible_member_ids), set(rec.evaluated_member_ids)
    if not evaluated <= eligible:
        errors.append(rule_error(F03, 'rec_eligible_invalid', field='evaluated_member_ids',
                                 reason='evaluated_not_eligible'))
    if evaluated != eligible and (rec.data_complete or not rec.limitations):
        errors.append(rule_error(F03, 'rec_evaluation_incomplete', field='evaluated_member_ids'))
    if rec.data_complete and not rec.retrieval_coverage.read_complete:
        errors.append(rule_error(F03, 'rec_evaluation_incomplete', field='retrieval_coverage.read_complete'))


def _check_ranks(rec: Recommendation, errors: list[ContractError]) -> None:
    ranks = [c.rank for c in rec.candidates]
    ids = [c.member_id for c in rec.candidates]
    if len(rec.candidates) > 3 or sorted(ranks) != list(range(1, len(ranks) + 1)) or len(set(ids)) != len(ids):
        errors.append(rule_error(F03, 'rec_rank_invalid', field='candidates'))
    for i, c in enumerate(rec.candidates):
        if c.member_id not in rec.eligible_member_ids or c.member_id not in rec.evaluated_member_ids:
            errors.append(rule_error(F03, 'rec_candidate_invalid', field=f'candidates[{i}].member_id'))


def _check_work_item_evidence(rec: Recommendation, snapshot: PlaneReadSnapshot, errors: list[ContractError]) -> None:
    for i, c in enumerate(rec.candidates):
        for j, wid in enumerate(c.evidence_work_item_ids):
            path = f'candidates[{i}].evidence_work_item_ids[{j}]'
            look = snapshot.get_work_item(wid)
            if look.status == 'UNKNOWN':
                errors.append(rule_error(PolicyRuleId.READ_001, 'read_incomplete', field=path, source='work_items'))
            elif look.item is None or look.item.work_item_id != wid or look.item.project_id != snapshot.project_id:
                errors.append(rule_error(F03, 'rec_evidence_invalid', field=path, reason='not_in_project'))
            elif c.member_id not in look.item.assignee_ids:
                errors.append(rule_error(F03, 'rec_evidence_invalid', field=path, reason='not_assigned'))


def _check_skills(rec: Recommendation, project_id: str, index: dict[str, Any], errors: list[ContractError]) -> None:
    """project_id: project của snapshot (server xác định), không tin rec.project_id."""
    for i, c in enumerate(rec.candidates):
        unverified = False
        for j, sid in enumerate(c.skill_evidence_refs):
            path = f'candidates[{i}].skill_evidence_refs[{j}]'
            sp = index.get(sid)
            if sp is None or sp is _CONFLICT:
                errors.append(rule_error(F03, 'rec_skill_ref_invalid', field=path,
                                         reason='not_found' if sp is None else 'conflicting_records'))
                continue
            if sp.member_id != c.member_id or sp.project_id != project_id:
                errors.append(rule_error(F03, 'rec_skill_ref_invalid', field=path, reason='wrong_member_or_project'))
                continue
            if sp.provenance != SkillProvenance.VERIFIED:
                unverified = True
        if unverified and not c.limitations:
            errors.append(rule_error(F03, 'rec_unverified_skill', field=f'candidates[{i}].limitations'))


def verify_recommendation(rec: Recommendation | Mapping[str, Any], *, action_id: str, revision: int,
                          snapshot: PlaneReadSnapshot,
                          skill_profiles: Iterable[SkillProfile] | Mapping[str, SkillProfile],
                          now: datetime) -> ValidationResult:
    """Kiểm tra Recommendation trước khi gắn vào ProposedAction/hiển thị ở F06. Gom mọi lỗi.

    skill_profiles: kho skill profile phía server (nguồn sự thật về provenance), không lấy từ output F03."""
    _require_aware(now)
    errors: list[ContractError] = []
    parsed = _parse(rec, errors)
    if parsed is not None:
        if parsed.project_id != snapshot.project_id:
            errors.append(rule_error(PolicyRuleId.SCOPE_001, 'rec_project_mismatch', field='project_id'))
        if parsed.evidence_snapshot_at > now:
            errors.append(rule_error(F03, 'rec_snapshot_time_invalid', field='evidence_snapshot_at'))
        _check_eligible(parsed, snapshot, errors)
        _check_coverage(parsed, errors)
        _check_ranks(parsed, errors)
        _check_work_item_evidence(parsed, snapshot, errors)
        _check_skills(parsed, snapshot.project_id, _skill_index(skill_profiles), errors)
    return build_result(action_id=action_id, revision=revision, errors=errors, checked_at=now)


__all__ = ['verify_recommendation']
