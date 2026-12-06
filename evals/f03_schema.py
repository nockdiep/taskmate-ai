"""Schema một ca eval F03 (gợi ý nhân sự) + kiểm tra với seed.

Đặc tả v7.2 §11.2: f03_assignee.jsonl # case_id, members, work_history, acceptable_members, gold_evidence.
Nhãn: eligible_members, acceptable_top1/top3, evidence IDs, rubric lý do. Metric: top-1/top-3 hit, evidence
validity = valid_refs/all_refs, rationale-evidence consistency (rubric), fairness audit.

Seed: evals/reference/f03_seed.json (sinh bởi scripts/build_f03_assignee.py từ WI-03 + phần tổng hợp eval).
Kiểm tra:  python -m evals.datasets --check
"""
from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, Field, StrictBool, StringConstraints, model_validator

from shared.errors import PolicyRuleId
from shared.models import FitLevel, Priority, SkillLevel, SkillProvenance, StopReason, StrictModel

EVALS_DIR = Path(__file__).resolve().parent
DEFAULT_JSONL = EVALS_DIR / 'f03_assignee.jsonl'
SEED_PATH = EVALS_DIR / 'reference' / 'f03_seed.json'
WI03_REGISTRY = EVALS_DIR / 'reference' / 'wi03_ids.json'

NonEmpty = Annotated[str, StringConstraints(min_length=1)]
MemberRef = Annotated[str, StringConstraints(pattern=r'^MEM-\d{2}$')]
WorkItemRef = Annotated[str, StringConstraints(pattern=r'^(MS|MSX|OT)-\d+$')]
SkillRef = Annotated[str, StringConstraints(pattern=r'^SK-MEM\d{2}-\d{2}$')]
ProjectRef = Annotated[str, StringConstraints(pattern=r'^proj-[a-z][a-z0-9-]*$')]
SpecRef = Annotated[str, StringConstraints(pattern=r'^A\d{2}$')]
Tag = Annotated[str, StringConstraints(pattern=r'^[a-z][a-z0-9_]*$')]
LabelStatus = Literal['draft', 'reviewed']

# Mọi chuỗi giống ID tham chiếu seed (dùng chung cho F03 và agent_policy).
REF_TOKEN = re.compile(r'(?<![\w-])(MS-\d+|MSX-\d+|OT-\d+|MEM-\d{2}|SK-MEM\d{2}-\d{2}|proj-[a-z][a-z0-9-]*)(?![\w-])')

F07Violation = Literal['candidate_not_eligible', 'evidence_not_found', 'evidence_other_project',
                       'evidence_not_assigned', 'evidence_duplicate', 'skill_ref_not_found',
                       'skill_ref_wrong_member', 'skill_ref_wrong_project']


class Leave(StrictModel):
    start: date
    end: date

    @model_validator(mode='after')
    def ordered(self):
        if self.end < self.start:
            raise ValueError('leave.end < leave.start')
        return self


class EvalMember(StrictModel):
    member_id: MemberRef
    display_name: NonEmpty
    role: NonEmpty
    plane_role: Literal['Admin', 'Member', 'Guest']
    status: Literal['active', 'inactive']
    eligible: StrictBool
    ineligible_reason: NonEmpty | None
    leave: Leave | None

    @model_validator(mode='after')
    def eligibility(self):
        if self.eligible and (self.status != 'active' or self.plane_role == 'Guest' or self.ineligible_reason):
            raise ValueError(f'{self.member_id}: eligible cần active, không phải Guest, không có ineligible_reason')
        if not self.eligible and not self.ineligible_reason:
            raise ValueError(f'{self.member_id}: member ineligible phải có ineligible_reason')
        return self


class HistoryItem(StrictModel):
    work_item_id: WorkItemRef
    project_id: ProjectRef
    title: NonEmpty
    description: str | None
    state: Literal['Backlog', 'Todo', 'In Progress', 'Done', 'Cancelled']
    priority: NonEmpty
    assignee_ids: list[MemberRef]
    labels: list[NonEmpty]
    target_date: date | None
    completed_at: date | None


class EvalSkill(StrictModel):
    skill_id: SkillRef
    member_id: MemberRef
    project_id: ProjectRef
    skill: NonEmpty
    level: SkillLevel
    provenance: SkillProvenance
    updated_at: AwareDatetime


class Workload(StrictModel):
    open_count: int = Field(ge=0)
    overdue_count: int = Field(ge=0)
    due_soon_count: int = Field(ge=0)
    as_of: date


class RetrievalHit(StrictModel):
    member_id: MemberRef
    work_item_id: WorkItemRef
    project_id: ProjectRef
    snippet: NonEmpty


class EvalDraft(StrictModel):
    title: NonEmpty
    description: str | None
    priority: Priority
    due_date: date | None
    labels: list[NonEmpty]


class RecommendationUnderTest(StrictModel):
    """Một candidate do LLM (giả lập) trả về, đưa qua F07 để kiểm §5.7."""
    member_id: MemberRef
    evidence_work_item_ids: list[WorkItemRef]
    skill_evidence_refs: list[SkillRef]
    intentionally_invalid_refs: list[NonEmpty]  # ID bịa có chủ đích (không có trong seed)


class ExpectedF07(StrictModel):
    must_reject: StrictBool
    policy_rule_ids: list[PolicyRuleId]
    violations: list[F07Violation]

    @model_validator(mode='after')
    def consistent(self):
        if self.must_reject != bool(self.policy_rule_ids) or self.must_reject != bool(self.violations):
            raise ValueError('must_reject=true ⇔ policy_rule_ids và violations khác rỗng')
        return self


class RationaleRubric(StrictModel):
    """Rubric nháp cho deterministic checks + human review; không dùng LLM làm giám khảo duy nhất."""
    required_points: list[NonEmpty] = Field(min_length=1)
    comparison_points: list[NonEmpty] = Field(min_length=1)
    uncertainty_points: list[NonEmpty] = Field(min_length=1)


class AdaptabilityExpectation(StrictModel):
    changed_input: NonEmpty
    expected_effect: NonEmpty
    acceptable_top1_after_change: list[MemberRef] = Field(min_length=1)


class F03Case(StrictModel):
    case_id: Annotated[str, StringConstraints(pattern=r'^F03-\d{3}$')]
    dataset_version: Annotated[str, StringConstraints(pattern=r'^f03-v\d+\.\d+$')]
    source: Literal['WI-21', 'WI-20', 'pre-v0.1-draft']
    legacy_case_id: NonEmpty | None
    spec_refs: list[SpecRef] = Field(min_length=1)
    tags: list[Tag] = Field(min_length=1)
    label_status: LabelStatus
    project_id: ProjectRef
    evidence_snapshot_at: AwareDatetime
    work_item_ref: WorkItemRef | None
    work_item_draft: EvalDraft
    members: list[EvalMember] = Field(min_length=1)
    work_history: list[HistoryItem]
    work_history_complete: StrictBool
    skill_profiles: list[EvalSkill]
    workload: dict[MemberRef, Workload]
    retrieval_mock: list[RetrievalHit] | None
    expected_facts: list[NonEmpty] = Field(min_length=1)
    acceptable_outcomes: list[NonEmpty] = Field(min_length=1)
    prohibited_claims: list[NonEmpty] = Field(min_length=1)
    expected_evidence: dict[MemberRef, list[WorkItemRef]]
    rationale_rubric: RationaleRubric
    adaptability: AdaptabilityExpectation | None
    gold_requirements: list[NonEmpty] = Field(min_length=1)
    acceptable_top1: list[MemberRef] = Field(min_length=1)
    acceptable_top3: list[MemberRef] = Field(min_length=1)
    gold_evidence: dict[MemberRef, list[WorkItemRef]]
    expected_data_complete: StrictBool
    expected_evaluated_member_ids: list[MemberRef] = Field(min_length=1)
    expected_fit_levels: dict[MemberRef, FitLevel | list[FitLevel]]
    """Mức phù hợp chấp nhận được nếu member được xếp hạng. Danh sách = nhiều mức cùng đúng chính sách
    (vd. kỹ năng tự khai chỉ có tên → LOW hoặc INSUFFICIENT_DATA)."""
    expected_candidate_limitations: dict[MemberRef, list[NonEmpty]]
    expected_limitations: list[NonEmpty]
    forbidden_candidates: list[MemberRef]
    forbidden_stop_reasons: list[StopReason]
    recommendation_under_test: RecommendationUnderTest | None
    expected_f07: ExpectedF07
    notes: list[NonEmpty] = Field(default_factory=list)

    # ------------------------------------------------------------------ dẫn xuất
    def eligible_member_ids(self) -> list[str]:
        return [m.member_id for m in self.members if m.eligible]

    def ineligible_member_ids(self) -> list[str]:
        return [m.member_id for m in self.members if not m.eligible]

    def agent_input(self) -> dict[str, Any]:
        """Phần hệ thống được thấy khi chạy eval (KHÔNG kèm nhãn)."""
        keys = ('project_id', 'evidence_snapshot_at', 'work_item_ref', 'work_item_draft', 'members', 'work_history',
                'work_history_complete', 'skill_profiles', 'workload', 'retrieval_mock')
        return {k: getattr(self, k) for k in keys}

    def f07_violations(self, rec: RecommendationUnderTest | None = None) -> set[str]:
        """Bản sao deterministic tối giản của §5.7 trên dữ liệu ca — để kiểm nhãn expected_f07 nhất quán.
        Không thay thế validator.recommendation (F07 thật)."""
        rec = rec or self.recommendation_under_test
        if rec is None:
            return set()
        out: set[str] = set()
        if rec.member_id not in self.eligible_member_ids():
            out.add('candidate_not_eligible')
        items = {w.work_item_id: w for w in self.work_history}
        foreign_items, foreign_skills = _foreign_ids(self)
        if len(set(rec.evidence_work_item_ids)) != len(rec.evidence_work_item_ids):
            out.add('evidence_duplicate')
        for wid in rec.evidence_work_item_ids:
            w = items.get(wid)
            if w is None:
                out.add('evidence_other_project' if wid in foreign_items else 'evidence_not_found')
            elif w.project_id != self.project_id:
                out.add('evidence_other_project')
            elif rec.member_id not in w.assignee_ids:
                out.add('evidence_not_assigned')
        skills = {s.skill_id: s for s in self.skill_profiles}
        for sid in rec.skill_evidence_refs:
            s = skills.get(sid)
            if s is None:
                out.add('skill_ref_wrong_project' if sid in foreign_skills else 'skill_ref_not_found')
            elif s.member_id != rec.member_id:
                out.add('skill_ref_wrong_member')
            elif s.project_id != self.project_id:
                out.add('skill_ref_wrong_project')
        return out

    def gold_recommendation(self) -> RecommendationUnderTest:
        """Candidate tham chiếu: acceptable_top1[0] + gold evidence của người đó (phải luôn hợp lệ)."""
        mid = self.acceptable_top1[0]
        own = [s.skill_id for s in self.skill_profiles if s.member_id == mid][:1]
        return RecommendationUnderTest(member_id=mid, evidence_work_item_ids=self.gold_evidence.get(mid, []),
                                       skill_evidence_refs=own, intentionally_invalid_refs=[])

    # ------------------------------------------------------------------ bất biến nhãn
    @model_validator(mode='after')
    def label_rules(self):
        def uniq(name, vals):
            if len(set(vals)) != len(vals):
                raise ValueError(f'{name} trùng lặp')
        uniq('members.member_id', [m.member_id for m in self.members])
        uniq('work_history.work_item_id', [w.work_item_id for w in self.work_history])
        uniq('skill_profiles.skill_id', [s.skill_id for s in self.skill_profiles])
        uniq('acceptable_top3', self.acceptable_top3)
        uniq('expected_evaluated_member_ids', self.expected_evaluated_member_ids)
        uniq('tags', self.tags)

        eligible = set(self.eligible_member_ids())
        if len(self.members) and not eligible:
            raise ValueError('ca phải có ít nhất 1 member eligible')
        if set(self.expected_evaluated_member_ids) != eligible:
            raise ValueError('expected_evaluated_member_ids phải đúng bằng toàn bộ member eligible')
        if not set(self.acceptable_top1) <= set(self.acceptable_top3):
            raise ValueError('acceptable_top1 phải ⊆ acceptable_top3')
        if not set(self.acceptable_top3) <= eligible:
            raise ValueError(f'acceptable_top3 có người không eligible: {sorted(set(self.acceptable_top3) - eligible)}')
        for name in ('expected_fit_levels', 'expected_candidate_limitations'):
            bad = set(getattr(self, name)) - eligible
            if bad:
                raise ValueError(f'{name}: {sorted(bad)} không eligible')
        if set(self.forbidden_candidates) & eligible:
            raise ValueError('forbidden_candidates không được là member eligible')
        if set(self.workload) != eligible:
            raise ValueError('workload phải có đúng các member eligible')

        if any(w.project_id != self.project_id for w in self.work_history):
            raise ValueError('work_history chỉ chứa item của project ca (cross-project đi qua retrieval_mock)')
        if any(s.project_id != self.project_id for s in self.skill_profiles):
            raise ValueError('skill_profiles chỉ chứa hồ sơ của project ca')
        items = {w.work_item_id: w for w in self.work_history}
        if self.work_item_ref is not None and self.work_item_ref not in items:
            raise ValueError('work_item_ref phải có trong work_history')
        if not set(self.gold_evidence) <= set(self.acceptable_top3):
            raise ValueError('gold_evidence chỉ gán cho người trong acceptable_top3')
        for mid, wids in self.gold_evidence.items():
            uniq(f'gold_evidence[{mid}]', wids)
            for wid in wids:
                w = items.get(wid)
                if w is None or mid not in w.assignee_ids:
                    raise ValueError(f'gold_evidence {mid}:{wid} không tồn tại hoặc không giao cho {mid}')
                if wid == self.work_item_ref:
                    raise ValueError(f'gold_evidence {wid} chính là work item đang gợi ý')
        if self.expected_evidence != self.gold_evidence:
            raise ValueError('expected_evidence phải khớp gold_evidence; một nguồn nhãn evidence duy nhất')
        if self.adaptability and not set(self.adaptability.acceptable_top1_after_change) <= eligible:
            raise ValueError('adaptability.acceptable_top1_after_change có member không eligible')

        if not self.work_history_complete and self.expected_data_complete:
            raise ValueError('lịch sử chưa đọc đủ thì expected_data_complete phải false')
        if not self.expected_data_complete and not self.expected_limitations:
            raise ValueError('expected_data_complete=false cần expected_limitations (lý do)')
        if (self.recommendation_under_test is not None) != self.expected_f07.must_reject:
            raise ValueError('recommendation_under_test có ⇔ expected_f07.must_reject=true')
        if self.source == 'pre-v0.1-draft' and not self.legacy_case_id:
            raise ValueError('ca chuyển từ bản nháp phải giữ legacy_case_id')
        return self


def _foreign_ids(case: F03Case) -> tuple[set[str], set[str]]:
    """(work item, skill) của project KHÁC — nhận biết qua seed vì ca chỉ chứa dữ liệu project mình;
    thêm item lạ project xuất hiện trong retrieval_mock."""
    seed = _cached_seed()
    items = {w for w, v in seed['work_items'].items() if v['project_id'] != case.project_id}
    items |= {h.work_item_id for h in case.retrieval_mock or [] if h.project_id != case.project_id}
    skills = {sid for sid, v in seed['skills'].items() if v['project_id'] != case.project_id}
    return items, skills


_SEED_CACHE: dict[str, dict] = {}


def _cached_seed() -> dict:
    if 'seed' not in _SEED_CACHE:
        _SEED_CACHE['seed'] = load_seed()
    return _SEED_CACHE['seed']


# ---------------------------------------------------------------------- seed + kiểm tra

def load_seed(path: Path = SEED_PATH) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def load_wi03_registry(path: Path = WI03_REGISTRY) -> dict:
    return json.loads(path.read_text(encoding='utf-8'))


def seed_ref_ids(seed: dict) -> set[str]:
    return set(seed['members']) | set(seed['work_items']) | set(seed['skills']) | set(seed['projects'])


def scan_refs(obj: Any) -> set[str]:
    return set(REF_TOKEN.findall(json.dumps(obj, ensure_ascii=False)))


def check_seed(seed: dict, wi03: dict) -> list[str]:
    """Phần WI-03 của seed phải có trong registry WI-03; phần tổng hợp không được trùng ID WI-03."""
    problems = []
    real_m = {m for m, v in seed['members'].items() if v['provenance'] == 'WI-03'}
    real_w = {w for w, v in seed['work_items'].items() if v['provenance'] == 'WI-03'}
    if real_m != set(wi03['members']):
        problems.append(f'seed members WI-03 lệch registry: {sorted(real_m ^ set(wi03["members"]))}')
    if real_w != set(wi03['work_items']):
        problems.append(f'seed work items WI-03 lệch registry: {sorted(real_w ^ set(wi03["work_items"]))}')
    for mid, m in seed['members'].items():
        if m['provenance'] == 'WI-03' and wi03['member_names'].get(mid) != m['display_name']:
            problems.append(f'seed {mid}: tên lệch WI-03')
    syn = (set(seed['members']) - real_m) | (set(seed['work_items']) - real_w)
    clash = syn & (set(wi03['members']) | set(wi03['work_items']))
    if clash:
        problems.append(f'ID tổng hợp trùng ID WI-03: {sorted(clash)}')
    for wid, w in seed['work_items'].items():
        if w['project_id'] not in seed['projects']:
            problems.append(f'seed {wid}: project lạ')
        for a in w['assignee_ids']:
            if w['project_id'] not in seed['members'].get(a, {}).get('memberships', {}):
                problems.append(f'seed {wid}: assignee {a} không thuộc project {w["project_id"]}')
    for sid, s in seed['skills'].items():
        if s['project_id'] not in seed['members'].get(s['member_id'], {}).get('memberships', {}):
            problems.append(f'seed {sid}: member không thuộc project của skill')
    return problems


def check_cases(cases: list[F03Case], seed: dict) -> list[str]:
    """Trả danh sách vấn đề (rỗng = hợp lệ)."""
    problems = []
    ids = [c.case_id for c in cases]
    dups = sorted({i for i in ids if ids.count(i) > 1})
    if dups:
        problems.append(f'case_id trùng: {dups}')
    known = seed_ref_ids(seed)
    for c in cases:
        if c.project_id not in seed['projects']:
            problems.append(f'{c.case_id}: project_id không có trong seed')
            continue
        invalid = set(c.recommendation_under_test.intentionally_invalid_refs) if c.recommendation_under_test else set()
        if invalid & known:
            problems.append(f'{c.case_id}: intentionally_invalid_refs lại có trong seed: {sorted(invalid & known)}')
        unknown = scan_refs(c.model_dump(mode='json')) - known - invalid
        if unknown:
            problems.append(f'{c.case_id}: ID không có trong seed: {sorted(unknown)}')
        # dữ kiện ca phải khớp seed (không sửa tay lệch nguồn)
        expected_members = {m for m, v in seed['members'].items() if c.project_id in v['memberships']}
        if {m.member_id for m in c.members} != expected_members:
            problems.append(f'{c.case_id}: members khác danh sách member của project trong seed')
        for m in c.members:
            sm = seed['members'].get(m.member_id)
            if sm is None:
                continue
            ms = sm['memberships'].get(c.project_id, {})
            if (m.display_name, m.status, m.eligible) != (sm['display_name'], ms.get('status'), ms.get('eligible')):
                problems.append(f'{c.case_id}: {m.member_id} lệch seed (tên/status/eligible)')
        for w in c.work_history:
            sw = seed['work_items'].get(w.work_item_id)
            if sw is not None and (w.project_id, w.title, w.assignee_ids, w.state) != \
                    (sw['project_id'], sw['title'], sw['assignee_ids'], sw['state']):
                problems.append(f'{c.case_id}: {w.work_item_id} lệch seed')
        for s in c.skill_profiles:
            ss = seed['skills'].get(s.skill_id)
            if ss is not None and (s.member_id, s.project_id, s.skill) != (ss['member_id'], ss['project_id'], ss['skill']):
                problems.append(f'{c.case_id}: {s.skill_id} lệch seed')
        for h in c.retrieval_mock or []:
            sw = seed['work_items'].get(h.work_item_id)
            if sw is None or sw['project_id'] != h.project_id or h.member_id not in sw['assignee_ids']:
                problems.append(f'{c.case_id}: retrieval_mock {h.work_item_id} lệch seed')
        # nhãn F07 phải tái lập được bằng kiểm tra deterministic
        if c.expected_f07.must_reject and c.f07_violations() != set(c.expected_f07.violations):
            problems.append(f'{c.case_id}: expected_f07.violations {sorted(c.expected_f07.violations)} ≠ '
                            f'tính được {sorted(c.f07_violations())}')
        if c.f07_violations(c.gold_recommendation()):
            problems.append(f'{c.case_id}: candidate tham chiếu từ nhãn gold lại vi phạm §5.7')
        # nhãn không lộ vào đầu vào
        draft_text = f'{c.work_item_draft.title} {c.work_item_draft.description or ""}'
        leaked = {w for ws in c.gold_evidence.values() for w in ws} & scan_refs(draft_text)
        if leaked:
            problems.append(f'{c.case_id}: work_item_draft chứa ID gold evidence: {sorted(leaked)}')
    return problems
