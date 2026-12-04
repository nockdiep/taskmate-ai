"""TaskMate AI shared DTOs — Pydantic v2, theo schema/contract v1.4 (schema_version 1.2.0).

Không gọi Plane, không lưu trữ. Kiểm tra cần đọc dữ liệu thật (ID tồn tại, quyền, TOCTOU,
approval đã dùng chưa) thuộc F07/F08. Model ở đây chặn mọi dữ liệu sai CẤU TRÚC.

Bản vá sau review (xem docs/09_REVIEW_FIXES.md). Tên trường giữ nguyên, trừ
ReviewDecisionItem.payload_hash → reviewed_payload_hash (theo Phụ lục D25).
"""
from __future__ import annotations

import unicodedata
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Annotated, Any, Generic, Literal, TypeVar
from zoneinfo import ZoneInfo

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    PlainSerializer,
    SerializerFunctionWrapHandler,
    StrictBool,
    StringConstraints,
    field_validator,
    model_serializer,
    model_validator,
)

SCHEMA_VERSION = '1.2.0'
BUSINESS_TIMEZONE = ZoneInfo('Asia/Ho_Chi_Minh')

# ----------------------------------------------------------------------------- kiểu cơ bản

NonEmptyStr = Annotated[str, StringConstraints(min_length=1)]
PlaneProjectID = NonEmptyStr
PlaneMemberID = NonEmptyStr
PlaneWorkItemID = NonEmptyStr
PlaneCycleID = NonEmptyStr
PlaneLabelID = NonEmptyStr
PlaneStateID = NonEmptyStr
InternalID = NonEmptyStr
Sha256Hex = Annotated[str, StringConstraints(pattern=r'^[0-9a-f]{64}$')]


def _to_utc(v: datetime) -> datetime:
    if v.tzinfo is None or v.utcoffset() is None:
        raise ValueError('datetime phải có múi giờ (ISO 8601 UTC, hậu tố Z) — D08')
    return v.astimezone(timezone.utc)


UtcDatetime = Annotated[
    datetime,
    AfterValidator(_to_utc),
    PlainSerializer(lambda v: v.isoformat().replace('+00:00', 'Z'), return_type=str, when_used='json'),
]
"""Nhận datetime có múi giờ bất kỳ, quy về UTC; từ chối datetime không múi giờ; JSON xuất hậu tố Z."""


def _nfc_deep(v: Any) -> Any:
    if isinstance(v, str):
        return unicodedata.normalize('NFC', v)
    if isinstance(v, dict):
        return {_nfc_deep(k): _nfc_deep(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_nfc_deep(x) for x in v]
    return v


class StrictModel(BaseModel):
    """extra=forbid; chuỗi được chuẩn hóa NFC để tiếng Việt NFC/NFD cho cùng hash."""

    model_config = ConfigDict(extra='forbid', validate_assignment=True)

    @model_validator(mode='before')
    @classmethod
    def _normalize_unicode(cls, data: Any) -> Any:
        return _nfc_deep(data)


class UtcModel(StrictModel):
    """Giữ tên cũ để không vỡ import. Kiểm tra UTC nay nằm ở kiểu UtcDatetime cho mọi model."""


# ----------------------------------------------------------------------------- enum

class SourceFeature(str, Enum):
    F01='F01'; F02='F02'; F05='F05'
    PROACTIVE='PROACTIVE'   # đề xuất lập từ khuyến nghị Proactive đã kiểm chứng (vẫn F07 → F06 → F08)
class Operation(str, Enum):
    CREATE_WORK_ITEM='CREATE_WORK_ITEM'; UPDATE_WORK_ITEM='UPDATE_WORK_ITEM'; ASSIGN='ASSIGN'; ATTACH_CYCLE='ATTACH_CYCLE'
class ActionStatus(str, Enum):
    DRAFT='DRAFT'; VALIDATED='VALIDATED'; PENDING_REVIEW='PENDING_REVIEW'; APPROVED='APPROVED'; REJECTED='REJECTED'; EXPIRED='EXPIRED'; INVALIDATED='INVALIDATED'; EXECUTING='EXECUTING'; SUCCESS='SUCCESS'; PARTIAL_SUCCESS='PARTIAL_SUCCESS'; UNKNOWN_RESULT='UNKNOWN_RESULT'; RECONCILING='RECONCILING'; RETRY_ALLOWED='RETRY_ALLOWED'; NEEDS_MANUAL_CHECK='NEEDS_MANUAL_CHECK'; FAILED='FAILED'
class ExecutionAttemptStatus(str, Enum):
    EXECUTING='EXECUTING'; SUCCESS='SUCCESS'; PARTIAL_SUCCESS='PARTIAL_SUCCESS'; UNKNOWN_RESULT='UNKNOWN_RESULT'; FAILED='FAILED'
class ReviewDecision(str, Enum):
    APPROVE='APPROVE'; REJECT='REJECT'; EDIT='EDIT'
class FitLevel(str, Enum):
    HIGH='HIGH'; MEDIUM='MEDIUM'; LOW='LOW'; INSUFFICIENT_DATA='INSUFFICIENT_DATA'
class Priority(str, Enum):
    NONE='none'; LOW='low'; MEDIUM='medium'; HIGH='high'; URGENT='urgent'
class AssignmentResolution(str, Enum):
    EXPLICIT_RESOLVED='EXPLICIT_RESOLVED'; EXPLICIT_AMBIGUOUS='EXPLICIT_AMBIGUOUS'; EXPLICIT_NOT_FOUND='EXPLICIT_NOT_FOUND'; RECOMMENDED='RECOMMENDED'; UNASSIGNED='UNASSIGNED'; EXPLICIT_COMPARED='EXPLICIT_COMPARED'
class Intent(str, Enum):
    GOAL_TO_WORK='GOAL_TO_WORK'; MEETING_TO_WORK='MEETING_TO_WORK'; CHAT_TO_WORK='CHAT_TO_WORK'; READ_ONLY='READ_ONLY'; OTHER='OTHER'
class StopReason(str, Enum):
    ANSWER_READ_ONLY='ANSWER_READ_ONLY'; BLOCKED='BLOCKED'; READ_FAILED='READ_FAILED'; LIMIT_REACHED='LIMIT_REACHED'; LLM_UNAVAILABLE='LLM_UNAVAILABLE'; COMPLETED='COMPLETED'
class WaitState(str, Enum):
    NONE='NONE'; WAIT_USER='WAIT_USER'; PENDING_REVIEW='PENDING_REVIEW'
class ErrorCode(str, Enum):
    AUTH_FAILED='AUTH_FAILED'; FORBIDDEN='FORBIDDEN'; NOT_FOUND='NOT_FOUND'; RATE_LIMITED='RATE_LIMITED'; TIMEOUT='TIMEOUT'; UPSTREAM_ERROR='UPSTREAM_ERROR'; PAGINATION_INCOMPLETE='PAGINATION_INCOMPLETE'; VALIDATION_FAILED='VALIDATION_FAILED'; SCOPE_VIOLATION='SCOPE_VIOLATION'; APPROVAL_INVALID='APPROVAL_INVALID'; STALE_STATE='STALE_STATE'; LLM_UNAVAILABLE='LLM_UNAVAILABLE'; UNKNOWN_WRITE_RESULT='UNKNOWN_WRITE_RESULT'
class ApproverRole(str, Enum):
    MEMBER='MEMBER'; OWNER='OWNER'; AUTHORIZED_ROLE='AUTHORIZED_ROLE'
class SkillLevel(str, Enum):
    BEGINNER='BEGINNER'; INTERMEDIATE='INTERMEDIATE'; ADVANCED='ADVANCED'; EXPERT='EXPERT'; UNSPECIFIED='UNSPECIFIED'
class SkillProvenance(str, Enum):
    SEED_DEMO='seed_demo'; SELF_REPORTED='self_reported'; VERIFIED='verified'
class EventType(str, Enum):
    """[GỐC] đặc tả §10.2."""
    AGENT_RUN_STARTED='agent.run.started'; AGENT_RUN_FINISHED='agent.run.finished'; AGENT_STEP='agent.step'
    AGENT_TOOL_CALLED='agent.tool.called'; AGENT_TOOL_RESULT='agent.tool.result'; AGENT_LLM_USAGE='agent.llm.usage'
    F03_RECOMMENDATION='f03.recommendation'; F07_VALIDATION='f07.validation'; F06_REVIEW='f06.review'; F08_EXECUTION='f08.execution'


# ----------------------------------------------------------------------------- payload (D10, D12, D17, D28)

class CreateWorkItemPayload(StrictModel):
    operation: Literal[Operation.CREATE_WORK_ITEM] = Operation.CREATE_WORK_ITEM
    title: str = Field(min_length=1)
    description: str | None = None
    acceptance_criteria: list[str] | None = None
    priority: Priority | None = None
    due_date: date | None = None
    assignee_ids: list[PlaneMemberID] | None = None
    cycle_id: PlaneCycleID | None = None
    label_ids: list[PlaneLabelID] | None = None
    @field_validator('assignee_ids')
    @classmethod
    def one_assignee(cls, v):
        if v is not None and len(v)>1: raise ValueError('D17: at most one new assignee')
        return v


UPDATE_PATCH_FIELDS = frozenset({'title', 'description', 'acceptance_criteria', 'priority', 'due_date', 'label_ids'})


class UpdateWorkItemPayload(StrictModel):
    """Trường bỏ trống = giữ nguyên; null = xóa (trừ title, label_ids). Không có assignee_ids/cycle_id (D28)."""
    operation: Literal[Operation.UPDATE_WORK_ITEM] = Operation.UPDATE_WORK_ITEM
    work_item_id: PlaneWorkItemID
    title: str | None = None
    description: str | None = None
    acceptance_criteria: list[str] | None = None
    priority: Priority | None = None
    due_date: date | None = None
    label_ids: list[PlaneLabelID] | None = None
    @model_validator(mode='after')
    def check_patch(self):
        patch = self.model_fields_set & UPDATE_PATCH_FIELDS
        if not patch: raise ValueError('UPDATE must contain at least one patch field')
        if 'title' in patch and (self.title is None or not self.title.strip()): raise ValueError('title cannot be cleared')
        if 'label_ids' in patch and self.label_ids is None: raise ValueError('label_ids cannot be null; use [] to clear')
        return self
    @model_serializer(mode='wrap')
    def _only_sent_fields(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Chỉ xuất trường được gửi. Nhờ vậy lưu DB rồi đọc lại KHÔNG biến 'giữ nguyên' thành 'xóa'."""
        data = handler(self)
        keep = (self.model_fields_set & UPDATE_PATCH_FIELDS) | {'operation', 'work_item_id'}
        return {k: v for k, v in data.items() if k in keep}
    def patch_dict(self) -> dict[str, Any]:
        return {k: v for k, v in self.model_dump(mode='json').items() if k not in ('operation', 'work_item_id')}


class AssignPayload(StrictModel):
    operation: Literal[Operation.ASSIGN] = Operation.ASSIGN
    work_item_id: PlaneWorkItemID
    assignee_ids: list[PlaneMemberID] = Field(max_length=1)

class AttachCyclePayload(StrictModel):
    operation: Literal[Operation.ATTACH_CYCLE] = Operation.ATTACH_CYCLE
    work_item_id: PlaneWorkItemID
    cycle_id: PlaneCycleID

OperationPayload = Annotated[CreateWorkItemPayload | UpdateWorkItemPayload | AssignPayload | AttachCyclePayload, Field(discriminator='operation')]


def payload_for_hash(payload: CreateWorkItemPayload | UpdateWorkItemPayload | AssignPayload | AttachCyclePayload) -> dict[str, Any]:
    """CREATE/ASSIGN/ATTACH: đủ trường (bỏ trống = null cho cùng hash). UPDATE: chỉ trường được gửi."""
    return payload.model_dump(mode='json')


# ----------------------------------------------------------------------------- action

class EvidenceRef(UtcModel):
    kind: Literal['MEETING_SPAN','PLANE_WORK_ITEM','GOAL_REFERENCE','SKILL_PROFILE','OTHER']
    source_id: NonEmptyStr
    project_id: PlaneProjectID | None = None
    source_hash: Sha256Hex | None = None
    span_start: int | None = Field(default=None, ge=0)
    span_end: int | None = Field(default=None, ge=0)
    excerpt: str | None = None
    provenance: NonEmptyStr
    captured_at: UtcDatetime
    @model_validator(mode='after')
    def valid_span(self):
        if (self.span_start is None) != (self.span_end is None): raise ValueError('span endpoints must occur together')
        if self.span_start is not None and (self.span_end <= self.span_start or not self.source_hash): raise ValueError('span requires hash and end > start')
        if self.kind == 'MEETING_SPAN' and self.span_start is None: raise ValueError('MEETING_SPAN requires span_start/span_end')
        return self

class DuplicateCandidate(UtcModel):
    work_item_id: PlaneWorkItemID
    title: NonEmptyStr
    match_basis: NonEmptyStr
    observed_at: UtcDatetime

class ProposedAction(UtcModel):
    schema_version: NonEmptyStr = SCHEMA_VERSION
    action_id: InternalID
    project_id: PlaneProjectID
    batch_id: InternalID | None = None
    source_feature: SourceFeature
    operation: Operation
    payload: OperationPayload
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    read_complete: bool
    duplicate_candidates: list[DuplicateCandidate] = Field(default_factory=list)
    assignment_resolution: AssignmentResolution
    recommendation_id: InternalID | None = None
    based_on_snapshot_at: UtcDatetime | None = None
    before_state_fingerprint: Sha256Hex | None = None
    revision: int = Field(ge=1)
    payload_hash: Sha256Hex
    status: ActionStatus
    created_at: UtcDatetime
    @model_validator(mode='after')
    def operation_matches(self):
        if self.operation != self.payload.operation: raise ValueError('D12: action.operation != payload.operation')
        return self
    def expected_payload_hash(self) -> str:
        from shared.hashing import compute_payload_hash
        return compute_payload_hash(action_id=self.action_id, project_id=self.project_id,
                                    operation=self.operation, revision=self.revision, payload=self.payload)
    def hash_is_valid(self) -> bool:
        return self.payload_hash == self.expected_payload_hash()

class ProposalBatch(UtcModel):
    batch_id: InternalID
    project_id: PlaneProjectID
    source_feature: SourceFeature
    source_ref: str | None = None
    action_ids: list[InternalID] = Field(min_length=1)
    created_at: UtcDatetime
    @field_validator('action_ids')
    @classmethod
    def unique_ids(cls,v):
        if len(v)!=len(set(v)): raise ValueError('duplicate action IDs')
        return v

class PermissionSnapshot(UtcModel):
    actor_id: NonEmptyStr
    project_id: PlaneProjectID
    taskmate_role: str | None = None
    plane_role: str | None = None
    required_approval_role: ApproverRole
    permissions: list[str]
    allowed: bool
    checked_at: UtcDatetime
    policy_version: NonEmptyStr

class Approval(UtcModel):
    """Quyết định xét duyệt cuối cho MỘT action: reviewed_payload_hash = hash của revision được duyệt (APPROVE) hoặc
    bị từ chối (REJECT). Chỉ APPROVE được consume (F08).

    EDIT không phải quyết định và KHÔNG tạo Approval: F06 áp bản sửa ngay trong review (revision+1, hash mới, F07 kiểm
    tra), ghi lịch sử chỉnh sửa riêng; action vẫn chờ duyệt đúng revision mới. Sửa sau duyệt đặt invalidated_at cho
    APPROVE của revision cũ (§6.1, §6.3). Giá trị decision=EDIT chỉ còn trong dữ liệu ghi theo ngữ nghĩa cũ."""
    approval_id: InternalID
    review_request_id: InternalID
    submission_id: NonEmptyStr
    action_id: InternalID
    project_id: PlaneProjectID
    operation: Operation
    actor_id: NonEmptyStr
    decision: ReviewDecision
    revision: int = Field(ge=1)
    reviewed_payload_hash: Sha256Hex
    decided_at: UtcDatetime
    expires_at: UtcDatetime | None = None
    consumed_at: UtcDatetime | None = None
    invalidated_at: UtcDatetime | None = None
    permission_snapshot: PermissionSnapshot
    @model_validator(mode='after')
    def consistent(self):
        if self.consumed_at is not None and self.decision != ReviewDecision.APPROVE: raise ValueError('only APPROVE can be consumed')
        if self.expires_at is not None and self.expires_at <= self.decided_at: raise ValueError('expires_at must be after decided_at')
        if self.permission_snapshot.actor_id != self.actor_id: raise ValueError('permission_snapshot.actor_id must equal actor_id')
        if self.permission_snapshot.project_id != self.project_id: raise ValueError('permission_snapshot.project_id must equal project_id')
        return self

class ReadbackResult(UtcModel):
    confirmed: bool | None
    plane_work_item_id: PlaneWorkItemID | None = None
    observed_fingerprint: str | None = None
    checked_at: UtcDatetime
    reconciliation_status: Literal['SUCCESS','RETRY_ALLOWED','NEEDS_MANUAL_CHECK'] | None = None

class ExecutionStep(StrictModel):
    step: Literal['CREATE','ATTACH_CYCLE','UPDATE','ASSIGN','READBACK']
    status: Literal['SUCCESS','FAILED','UNKNOWN','SKIPPED']
    error_code: ErrorCode | None = None

class Execution(UtcModel):
    action_id: InternalID
    revision: int = Field(ge=1)
    approval_id: InternalID
    attempt_id: InternalID
    status: ExecutionAttemptStatus
    request_fingerprint: NonEmptyStr
    adapter: Literal['plane-rest-v1', 'mock-write', 'ui-mock'] | None = None
    steps: list[ExecutionStep] = Field(default_factory=list)
    plane_work_item_id: PlaneWorkItemID | None = None
    readback: ReadbackResult | None = None
    error_code: ErrorCode | None = None
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None

    @property
    def execution_mode(self) -> str:
        return execution_mode_for_adapter(self.adapter)

    @model_validator(mode='after')
    def consistent(self):
        st = {s.status for s in self.steps}
        if self.status == ExecutionAttemptStatus.PARTIAL_SUCCESS and not {'SUCCESS', 'FAILED'} <= st:
            raise ValueError('PARTIAL_SUCCESS needs at least one SUCCESS and one FAILED step')
        if self.finished_at is not None and self.finished_at < self.started_at: raise ValueError('finished_at before started_at')
        if self.status == ExecutionAttemptStatus.EXECUTING and self.finished_at is not None: raise ValueError('EXECUTING attempt cannot have finished_at')
        return self


def execution_mode_for_adapter(adapter: object) -> str:
    if adapter == 'plane-rest-v1':
        return 'LIVE'
    if adapter in ('mock-write', 'ui-mock', 'MOCK'):
        return 'MOCK'
    return 'UNKNOWN'


# ----------------------------------------------------------------------------- F03

class WorkloadSnapshot(UtcModel):
    open_count: int = Field(ge=0)
    overdue_count: int = Field(ge=0)
    due_soon_count: int = Field(ge=0)
    as_of: UtcDatetime

class SkillProfile(UtcModel):
    skill_id: InternalID
    member_id: PlaneMemberID
    project_id: PlaneProjectID
    skill: NonEmptyStr
    level: SkillLevel
    evidence: list[EvidenceRef] = Field(default_factory=list)
    updated_at: UtcDatetime
    provenance: SkillProvenance

class WorkItemDraft(StrictModel):
    title: str = Field(min_length=1)
    description: str | None = None
    acceptance_criteria: list[str] | None = None
    priority: Priority | None = None
    due_date: date | None = None
    required_skills: list[str] = Field(default_factory=list)

class RecommendAssigneesInput(StrictModel):
    action_id: InternalID
    project_id: PlaneProjectID
    work_item_draft: WorkItemDraft
    explicit_assignee: PlaneMemberID | None = None
    request_id: InternalID

class RetrievalCoverage(StrictModel):
    read_complete: bool
    members_with_evidence: int = Field(ge=0)
    members_attempted: int = Field(ge=0)
    source_counts: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    limitations: list[str] = Field(default_factory=list)
    @model_validator(mode='after')
    def counts(self):
        if self.members_with_evidence > self.members_attempted: raise ValueError('members_with_evidence > members_attempted')
        return self

class RecommendationCandidate(StrictModel):
    member_id: PlaneMemberID
    display_name: NonEmptyStr
    rank: int = Field(ge=1,le=3)
    fit_level: FitLevel
    rationale: NonEmptyStr
    skill_evidence_refs: list[InternalID] = Field(default_factory=list)
    evidence_work_item_ids: list[PlaneWorkItemID] = Field(default_factory=list)
    related_experience: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
    workload_snapshot: WorkloadSnapshot
    @model_validator(mode='after')
    def no_duplicate_refs(self):
        if len(set(self.evidence_work_item_ids)) != len(self.evidence_work_item_ids): raise ValueError('duplicate evidence_work_item_ids')
        if len(set(self.skill_evidence_refs)) != len(self.skill_evidence_refs): raise ValueError('duplicate skill_evidence_refs')
        return self

class Recommendation(UtcModel):
    schema_version: NonEmptyStr = SCHEMA_VERSION
    recommendation_id: InternalID
    project_id: PlaneProjectID
    work_item_ref: str | None = None
    requirements: list[str]
    candidates: list[RecommendationCandidate] = Field(max_length=3)
    eligible_member_ids: list[PlaneMemberID]
    evaluated_member_ids: list[PlaneMemberID]
    data_complete: bool
    retrieval_coverage: RetrievalCoverage
    limitations: list[str] = Field(default_factory=list)
    model_version: NonEmptyStr
    prompt_version: NonEmptyStr
    embedding_model: NonEmptyStr
    evidence_snapshot_at: UtcDatetime
    @model_validator(mode='after')
    def validate_ranking(self):
        ranks=[c.rank for c in self.candidates]
        ids=[c.member_id for c in self.candidates]
        if sorted(ranks)!=list(range(1,len(ranks)+1)): raise ValueError('ranks must be consecutive 1..N')
        if len(set(ids))!=len(ids): raise ValueError('duplicate candidate')
        if len(set(self.eligible_member_ids)) != len(self.eligible_member_ids): raise ValueError('duplicate eligible_member_ids')
        if any(x not in self.eligible_member_ids for x in ids): raise ValueError('candidate not eligible')
        if any(x not in self.eligible_member_ids for x in self.evaluated_member_ids): raise ValueError('evaluated member not eligible')
        if self.data_complete and set(self.eligible_member_ids)!=set(self.evaluated_member_ids): raise ValueError('complete data requires all eligible members evaluated')
        if not self.data_complete and not self.limitations: raise ValueError('data_complete=false requires limitations (spec §5.7)')
        return self


# ----------------------------------------------------------------------------- F01 / F02 / F05

class GoalCoverageItem(StrictModel):
    goal_ref: NonEmptyStr
    goal_text: NonEmptyStr
    coverage: Literal['KEEP','PARTIAL','CREATE','CLARIFY']
    work_item_refs: list[PlaneWorkItemID] = Field(default_factory=list)
    rationale: NonEmptyStr
    evidence_refs: list[EvidenceRef] = Field(default_factory=list)
    proposed_action_id: InternalID | None = None
    @model_validator(mode='after')
    def action_only_for_create(self):
        if self.proposed_action_id is not None and self.coverage != 'CREATE': raise ValueError('proposed_action_id only for coverage=CREATE')
        return self

class F01Result(StrictModel):
    project_id: PlaneProjectID
    goal_text: NonEmptyStr
    items: list[GoalCoverageItem]
    read_complete: bool
    batch_id: InternalID | None = None
    @model_validator(mode='after')
    def no_create_on_incomplete_read(self):
        if not self.read_complete and any(i.coverage == 'CREATE' for i in self.items):
            raise ValueError('spec §4.1: read_complete=false cannot conclude CREATE')
        return self

class MeetingExtract(StrictModel):
    """is_finalized=true chỉ nghĩa biên bản đã chốt nội dung; KHÔNG cấp quyền WRITE.
    decision_owner_text / assignee_text là văn bản, không phải Plane member ID."""
    extract_id: InternalID
    source_id: NonEmptyStr
    source_hash: Sha256Hex
    category: Literal['ACTION','DECISION','STATUS','ISSUE','PROPOSAL','REJECTED']
    text: NonEmptyStr
    source_span: EvidenceRef
    is_finalized: StrictBool
    decision_owner_text: str | None = None
    assignee_text: str | None = None
    due_date: date | None = None
    confidence_note: str | None = None
    project_id: PlaneProjectID
    @model_validator(mode='after')
    def span_points_to_source(self):
        s = self.source_span
        if s.kind != 'MEETING_SPAN': raise ValueError('source_span must be MEETING_SPAN')
        if s.source_id != self.source_id or s.source_hash != self.source_hash: raise ValueError('source_span must point to this source_id/source_hash')
        return self
    @property
    def is_action_candidate(self) -> bool:
        return self.is_finalized and self.category in ('ACTION', 'DECISION')

class F02Result(StrictModel):
    project_id: PlaneProjectID
    source_ref: NonEmptyStr
    source_hash: Sha256Hex
    extractions: list[MeetingExtract]
    batch_id: InternalID | None = None
    limitations: list[str] = Field(default_factory=list)
    @model_validator(mode='after')
    def same_source(self):
        for e in self.extractions:
            if e.source_hash != self.source_hash or e.project_id != self.project_id:
                raise ValueError(f'extract {e.extract_id} has different source_hash/project_id')
        if self.batch_id is not None and not any(e.is_action_candidate for e in self.extractions):
            raise ValueError('batch_id requires at least one finalized ACTION/DECISION')
        return self

class Clarification(UtcModel):
    question: NonEmptyStr
    missing_fields: list[str]
    context_action_ids: list[InternalID] = Field(default_factory=list)
    created_at: UtcDatetime

class F05Result(StrictModel):
    project_id: PlaneProjectID
    natural_language_request: NonEmptyStr
    extracted_draft: WorkItemDraft
    duplicate_candidates: list[DuplicateCandidate] = Field(default_factory=list)
    read_complete: bool
    clarification: Clarification | None = None
    proposed_action_id: InternalID | None = None
    @model_validator(mode='after')
    def no_action_while_clarifying(self):
        if self.clarification is not None and self.proposed_action_id is not None:
            raise ValueError('cannot create proposed_action_id while waiting for clarification')
        return self


# ----------------------------------------------------------------------------- F06 review

REVIEW_TTL = timedelta(hours=24)

class ReviewRequest(UtcModel):
    review_request_id: InternalID
    thread_id: InternalID
    batch_id: InternalID | None = None
    action_ids: list[InternalID] = Field(min_length=1)
    payload_hashes: dict[str, Sha256Hex]
    required_roles_by_action: dict[str,ApproverRole]
    review_summary: str
    status: Literal['PENDING','COMPLETED','EXPIRED','CANCELLED']
    issued_at: UtcDatetime
    expires_at: UtcDatetime
    @model_validator(mode='after')
    def expiry_policy(self):
        if len(set(self.action_ids)) != len(self.action_ids): raise ValueError('duplicate action_ids')
        if self.expires_at != self.issued_at + REVIEW_TTL: raise ValueError('D20: review expiry must be issued_at + 24h')
        if set(self.action_ids)!=set(self.payload_hashes) or set(self.action_ids)!=set(self.required_roles_by_action): raise ValueError('review action maps must match action_ids')
        return self

class ReviewDecisionItem(StrictModel):
    """Đổi payload_hash → reviewed_payload_hash theo Phụ lục D25, trùng tên với Approval."""
    action_id: InternalID
    decision: ReviewDecision
    revision: int = Field(ge=1)
    reviewed_payload_hash: Sha256Hex
    edited_payload: OperationPayload | None = None
    @model_validator(mode='after')
    def edit_requires_payload(self):
        if (self.decision == ReviewDecision.EDIT)!=(self.edited_payload is not None): raise ValueError('EDIT requires edited_payload; other decisions forbid it')
        return self

class ReviewDecisionInput(StrictModel):
    """Body POST /reviews/{id}/decisions. Không có actor_id; submission_id là khóa idempotency."""
    review_request_id: InternalID
    submission_id: NonEmptyStr
    decisions: list[ReviewDecisionItem] = Field(min_length=1)
    submitted_at: UtcDatetime | None = None
    @model_validator(mode='after')
    def one_decision_per_action(self):
        ids = [d.action_id for d in self.decisions]
        if len(set(ids)) != len(ids): raise ValueError('one decision per action per submission')
        return self

class ReviewActionResult(StrictModel):
    action_id: InternalID
    decision_status: NonEmptyStr
    safe_error_code: ErrorCode | None = None

class ReviewDecisionResponse(StrictModel):
    submission_id: NonEmptyStr
    review_request_id: InternalID
    status: Literal['ACCEPTED','ALREADY_PROCESSED','REJECTED','CONFLICT']
    action_results: list[ReviewActionResult]
    resume_status: Literal['RESUMED','WAITING','BLOCKED']


# ----------------------------------------------------------------------------- lỗi, validation, read DTO

class ContractError(StrictModel):
    code: ErrorCode
    safe_message: NonEmptyStr
    policy_rule_id: str | None = None
    retryable: bool
    details: dict[str,Any] | None = None

class ValidationResult(UtcModel):
    action_id: InternalID
    revision: int = Field(ge=1)
    passed: bool
    policy_rule_ids: list[str] = Field(default_factory=list)
    errors: list[ContractError] = Field(default_factory=list)
    checked_at: UtcDatetime
    @model_validator(mode='after')
    def consistent(self):
        if self.passed and self.errors: raise ValueError('passed=true cannot have errors')
        if not self.passed and not self.errors: raise ValueError('passed=false needs at least one ContractError')
        return self

T=TypeVar('T')
class PaginatedResult(UtcModel, Generic[T]):
    items: list[T]
    next_cursor: str | None = None
    complete: bool
    fetched_at: UtcDatetime
    provenance: str | None = None
    @model_validator(mode='after')
    def cursor_consistent(self):
        if self.complete and self.next_cursor: raise ValueError('complete=true cannot have next_cursor')
        return self
    def can_conclude_absence(self) -> bool:
        return self.complete

class ProjectSummary(UtcModel):
    project_id: PlaneProjectID
    name: NonEmptyStr
    provenance: NonEmptyStr
    fetched_at: UtcDatetime

class MemberSummary(UtcModel):
    member_id: PlaneMemberID
    project_id: PlaneProjectID
    display_name: NonEmptyStr
    full_name: NonEmptyStr | None = None
    """Plane profile full name. None means the READ source did not provide first/last name."""
    status: NonEmptyStr
    role: NonEmptyStr
    eligible: bool
    fetched_at: UtcDatetime

    @property
    def preferred_name(self) -> str:
        """Human-facing name; assignment identity remains member_id."""
        return self.full_name or self.display_name

StateGroup = Literal['backlog', 'unstarted', 'started', 'completed', 'cancelled']
"""Nhóm trạng thái Plane (Gate G03/G04 live: list_states trả đủ 5 nhóm; Work Item detail có `state_group`)."""


class WorkItemSummary(UtcModel):
    external_source: str | None = None
    external_id: str | None = None
    work_item_id: PlaneWorkItemID
    project_id: PlaneProjectID
    title: NonEmptyStr
    description: str | None = None
    assignee_ids: list[PlaneMemberID] = Field(default_factory=list)
    state_id: PlaneStateID | None = None
    cycle_id: PlaneCycleID | None = None
    label_ids: list[PlaneLabelID] = Field(default_factory=list)
    priority: Priority | None = None
    due_date: date | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime
    state_group: StateGroup | None = None
    """[Bổ sung, đã duyệt] tùy chọn, tương thích ngược: None = nguồn không cung cấp. Phục vụ F03 (§5.2/§5.3: phân biệt
    việc mở/đã xong cho workload & lịch sử). KHÔNG thuộc before_state_fingerprint (danh sách include tường minh)."""
    assignees_known: bool = True
    """V3 WI-01: False = nguồn KHÔNG trả `assignees` (thiếu/null) → assignee_ids=[] chỉ là giá trị rỗng tương thích,
    không phải "đã xác nhận chưa gán". Detector không phát P02 khi False. KHÔNG thuộc before_state_fingerprint."""

class WorkItemDetail(WorkItemSummary):
    provenance: NonEmptyStr

class PlaneRef(StrictModel):
    id: NonEmptyStr
    project_id: PlaneProjectID
    name: NonEmptyStr
    kind: Literal['CYCLE','LABEL','STATE']


# ----------------------------------------------------------------------------- agent

class ToolBudget(StrictModel):
    """Một ToolBudget cho MỘT run (D16). Bắt đầu run mới → ToolBudget.for_run(run_id), kể cả cùng thread.
    Chỉ đếm validate_proposal fail; không đếm user REJECT, lỗi mạng/READ, hay fail ở revalidate sau duyệt."""
    run_id: InternalID
    max_tool_calls: int = Field(default=15, ge=1)
    max_run_seconds: int = Field(default=120, ge=1)  # P6 (duyệt 2026-11-25): 60 → 120; F03 vẫn ngoài ngân sách này
    used_tool_calls: int = Field(default=0, ge=0)
    max_validator_rejects: int = Field(default=3, ge=1)
    validator_reject_count: int = Field(default=0, ge=0)
    @classmethod
    def for_run(cls, run_id: str) -> 'ToolBudget':
        return cls(run_id=run_id)
    def tool_calls_exhausted(self) -> bool:
        return self.used_tool_calls >= self.max_tool_calls
    def record_tool_call(self) -> None:
        self.used_tool_calls += 1
    def record_validator_reject(self, run_id: str) -> bool:
        """True khi chạm ngưỡng → stop_reason BLOCKED (F07-LIMIT-001)."""
        if run_id != self.run_id: raise ValueError('reject counter belongs to another run — use ToolBudget.for_run()')
        self.validator_reject_count += 1
        return self.validator_reject_count >= self.max_validator_rejects

class ToolObservation(UtcModel):
    tool_contract: NonEmptyStr
    call_id: InternalID
    status: Literal['SUCCESS','ERROR','INCOMPLETE']
    observed_at: UtcDatetime
    source_ids: list[str] = Field(default_factory=list)
    complete: bool | None = None
    safe_error_code: ErrorCode | None = None
    summary: str
    @model_validator(mode='after')
    def consistent(self):
        if self.status == 'ERROR' and self.safe_error_code is None: raise ValueError('ERROR requires safe_error_code')
        if self.status == 'INCOMPLETE' and self.complete is True: raise ValueError('INCOMPLETE cannot be complete=true')
        return self

class MessageRef(UtcModel):
    message_id: InternalID
    role: Literal['USER','ASSISTANT','TOOL','SYSTEM']
    content_ref: NonEmptyStr
    created_at: UtcDatetime

class AgentState(StrictModel):
    thread_id: InternalID
    session_user_id: NonEmptyStr
    messages: list[MessageRef] = Field(default_factory=list)
    project_id: PlaneProjectID | None = None
    intent: Intent | None = None
    observations: list[ToolObservation] = Field(default_factory=list)
    tool_budget: ToolBudget
    draft_actions: list[ProposedAction] = Field(default_factory=list)
    clarification: Clarification | None = None
    errors: list[ContractError] = Field(default_factory=list)
    wait_state: WaitState = WaitState.NONE
    review_request_id: InternalID | None = None
    stop_reason: StopReason | None = None
    @model_validator(mode='after')
    def wait_constraints(self):
        if self.wait_state == WaitState.PENDING_REVIEW and not self.review_request_id: raise ValueError('PENDING_REVIEW requires review_request_id')
        if self.wait_state == WaitState.WAIT_USER and self.clarification is None: raise ValueError('WAIT_USER requires clarification')
        if self.wait_state != WaitState.NONE and self.stop_reason is not None: raise ValueError('wait_state and stop_reason are mutually exclusive')
        return self


# ----------------------------------------------------------------------------- trace / audit

class EventEnvelope(UtcModel):
    """event_id duy nhất cho một sự kiện logic; retry cùng sự kiện giữ event_id; DB đặt UNIQUE(event_id)."""
    event_id: InternalID
    schema_version: NonEmptyStr = SCHEMA_VERSION
    event_type: EventType
    occurred_at: UtcDatetime
    trace_id: InternalID
    run_id: InternalID
    span_id: str | None = None
    thread_id: str | None = None
    action_id: str | None = None
    project_id: PlaneProjectID | None = None
    actor_ref: str | None = None
    payload: dict[str,Any] = Field(default_factory=dict)
    @model_validator(mode='after')
    def run_finished_shape(self):
        if self.event_type == EventType.AGENT_RUN_FINISHED:
            stop = self.payload.get('stop_reason')
            wait = self.payload.get('wait_state', WaitState.NONE.value)
            if stop is not None: StopReason(stop)
            WaitState(wait)
            if (stop is None) == (wait == WaitState.NONE.value):
                raise ValueError('agent.run.finished needs exactly one of stop_reason or wait_state != NONE')
        return self

class AuditEvent(UtcModel):
    audit_id: InternalID
    event_id: InternalID
    action_id: str | None = None
    revision: int | None = None
    actor_ref: NonEmptyStr
    event_type: NonEmptyStr
    before_fingerprint: str | None = None
    after_fingerprint: str | None = None
    result: NonEmptyStr
    occurred_at: UtcDatetime


def is_due_date_in_past(value: date, *, now: datetime | None = None) -> bool:
    """D27 business-date check. Call from F07, not automatically on read DTOs."""
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None: raise ValueError('now must be timezone-aware')
    return value < current.astimezone(BUSINESS_TIMEZONE).date()


__all__ = [n for n in dir() if not n.startswith('_') and n not in {
    'annotations', 'unicodedata', 'date', 'datetime', 'timedelta', 'timezone', 'Enum', 'Annotated', 'Any',
    'Generic', 'Literal', 'TypeVar', 'ZoneInfo', 'AfterValidator', 'BaseModel', 'ConfigDict', 'Field',
    'PlainSerializer', 'SerializerFunctionWrapHandler', 'StrictBool', 'StringConstraints', 'field_validator',
    'model_serializer', 'model_validator', 'T'}]
