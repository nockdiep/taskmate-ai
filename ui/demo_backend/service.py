"""Backend demo cho Streamlit (Nhánh 4): phiên sandbox + F06 backend + điều phối luồng P0 với các service MOCK.

Luồng (đặc tả §2, §6, demo P0 (1)):
    Chat (UI) → Agent F05 mock (READ + F03) → ProposedAction DRAFT → F07 validate → VALIDATED → ReviewRequest
    (PENDING_REVIEW) → Review (UI) → POST quyết định từng action → F06 kiểm tra session/role/hash/revision →
    APPROVE: Approval → F07 revalidate → Executor F08 mock (claim, ghi mock, read-back) → SUCCESS/PARTIAL/...
    REJECT: terminal. EDIT: revision+1, hash mới, F07 validate lại, chờ duyệt lại.

Ranh giới tin cậy (File 02 §1, File 01 §2):
- Mọi hàm sau đăng nhập chỉ nhận `session_token`; actor được tra lại từ server session.
- Body quyết định là ReviewDecisionInput (extra=forbid, không có actor_id). Gửi kèm actor_id => VALIDATION_FAILED.
- UI không gọi Plane WRITE: chỉ `MockExecutor` giữ writer, và chỉ được gọi sau Approval + F07 revalidate.

Mọi service (Agent/F03/F07/F08/Plane) ở đây là MOCK trong ui/services — KHÔNG phải xác thực/RBAC production,
không phải F03/F07 chính thức, không chứng minh kết nối Plane. Thay bằng module thật qua ui/services/ports.py.
"""
from __future__ import annotations

import itertools
import os
import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from shared.errors import default_retryable
from shared.hashing import canonical_json, compute_payload_hash, sha256_hex
from shared.models import (
    ActionStatus,
    Approval,
    ApproverRole,
    AssignmentResolution,
    AuditEvent,
    ContractError,
    ErrorCode,
    EventEnvelope,
    EventType,
    Execution,
    Intent,
    MemberSummary,
    PermissionSnapshot,
    ProjectSummary,
    ProposalBatch,
    ProposedAction,
    Recommendation,
    REVIEW_TTL,
    ReviewActionResult,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionItem,
    ReviewDecisionResponse,
    ReviewRequest,
    StopReason,
    ValidationResult,
    WaitState,
    WorkItemSummary,
    is_due_date_in_past,
)

from ui.services.mock_agent import AgentContext, AgentRun, MockF05Agent, PendingClarification, classify
from ui.services.mock_executor import ATTEMPT_TO_ACTION_STATUS, ExecutionBlocked, MockExecutor
from ui.services.mock_f03 import MockRecommender
from ui.services.mock_f07 import POLICY_VERSION as F07_POLICY_VERSION
from ui.services.mock_f07 import MockValidator, stricter
from ui.services.mock_plane import MockPlaneStore
from ui.services.trace_store import SqliteTraceStore, TraceSummary, summarize

from .fixtures import DemoFixture, load_fixture
from .session import ActorContext, SandboxSessionStore, SessionRecord
from .trace_view import TraceView, build_trace_view

POLICY_VERSION = 'ui-sandbox-demo-1'
MAX_CHAT_CHARS = 2000
MAX_TRACE = 500
# Quyền Plane tối thiểu để thao tác (guest không được). Mapping thật xác nhận sau API Gate.
PLANE_ROLES_CAN_WRITE = frozenset({'admin', 'member'})
# §6.2: việc cần Owner thì Owner hoặc role có thẩm quyền đều đạt.
_ELEVATED = frozenset({ApproverRole.OWNER, ApproverRole.AUTHORIZED_ROLE})
FIT_LABEL = {'HIGH': 'Phù hợp cao', 'MEDIUM': 'Phù hợp khá', 'LOW': 'Ít phù hợp',
             'INSUFFICIENT_DATA': 'Cần xác minh (thiếu dữ liệu)'}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _id(prefix: str) -> str:
    return f'{prefix}-{uuid.uuid4().hex}'


class BackendError(Exception):
    """Lỗi an toàn trả về UI: chỉ chứa ContractError (safe_message), không lộ chi tiết nội bộ."""

    def __init__(self, code: ErrorCode, safe_message: str, *, policy_rule_id: str | None = None,
                 details: dict[str, Any] | None = None) -> None:
        self.error = ContractError(code=code, safe_message=safe_message, policy_rule_id=policy_rule_id,
                                   retryable=default_retryable(code), details=details)
        super().__init__(f'{code.value}: {safe_message}')


def _title_from_chat(chat: list[dict], limit: int = 48) -> str:
    """Tiêu đề phiên = tin nhắn đầu tiên của người dùng (rút gọn)."""
    first = next((' '.join(str(m.get('content') or '').split()) for m in chat if m.get('role') == 'USER'), '')
    if not first:
        return 'Phiên làm việc mới'
    return first if len(first) <= limit else first[:limit - 1].rstrip() + '…'


def request_fingerprint(inp: ReviewDecisionInput) -> str:
    """Vân tay NỘI DUNG của một lần gửi quyết định (dùng cho idempotency D25).

    Gồm review_request_id + toàn bộ decisions (action_id, decision, revision, reviewed_payload_hash,
    edited_payload). Loại bỏ submission_id (chính là khóa) và submitted_at (client có thể đóng dấu lại khi
    retry). decisions được sắp theo action_id: cùng tập quyết định gửi khác thứ tự vẫn là cùng một request.
    """
    body = {
        'review_request_id': inp.review_request_id,
        'decisions': sorted((d.model_dump(mode='json') for d in inp.decisions), key=lambda d: d['action_id']),
    }
    return sha256_hex(canonical_json(body))


def pseudonymize(actor_id: str) -> str:
    """§10.2/D24: reviewer_id trong trace phải ẩn danh. Bản demo dùng SHA-256 cắt ngắn (production: HMAC có salt)."""
    return 'pseud-' + sha256_hex(actor_id.encode('utf-8'))[:12]


def can_reset_sandbox(actor: ActorContext) -> bool:
    """Chỉ OWNER/AUTHORIZED_ROLE của project được reset sandbox (reset ảnh hưởng mọi phiên của project)."""
    return actor.taskmate_role in _ELEVATED


def role_satisfies(actor: ActorContext, required: ApproverRole) -> tuple[bool, str]:
    """Kiểm tra thô TaskMate role ∩ Plane role (giữ cho tương thích). Quyết định thật dùng F07.check_approver,
    vốn xét thêm 'Member tự giao/không giao' theo §6.2."""
    if actor.plane_role not in PLANE_ROLES_CAN_WRITE:
        return False, f'Vai trò Plane "{actor.plane_role}" không có quyền ghi.'
    if required == ApproverRole.MEMBER or actor.taskmate_role in _ELEVATED:
        return True, f'Vai trò {actor.taskmate_role.value} đáp ứng yêu cầu {required.value}.'
    return False, f'Action cần {required.value}; bạn đang là {actor.taskmate_role.value}.'


# ----------------------------------------------------------------------------- view models (chỉ đọc)

@dataclass(frozen=True)
class LoginOption:
    project: ProjectSummary
    actors: list[tuple[str, str, ApproverRole]]  # (actor_id, display_name, taskmate_role)


@dataclass(frozen=True)
class RecommendationView:
    recommendation: Recommendation
    verified: bool                      # F07 §5.7 đạt
    verify_errors: list[ContractError]


@dataclass(frozen=True)
class ActionView:
    action: ProposedAction
    required_role: ApproverRole
    role_ok: bool          # actor hiện tại đủ vai trò (F07 check_approver — chỉ để hiển thị)
    can_decide: bool       # role_ok và action còn PENDING_REVIEW
    permission_note: str
    assignee_names: list[str]
    due_date_in_past: bool
    approvals: list[Approval]
    recommendation: RecommendationView | None = None
    validation: ValidationResult | None = None
    execution: Execution | None = None
    requester_name: str | None = None
    role_reasons: tuple[str, ...] = ()
    cycle_name: str | None = None
    note: str | None = None
    trace_id: str | None = None          # trace xuyên suốt của action (mở bằng Trace Viewer)


@dataclass(frozen=True)
class ReviewGroup:
    review: ReviewRequest
    batch: ProposalBatch | None
    actions: list[ActionView]
    decidable_ids: list[str]            # action PENDING mà actor hiện tại đủ quyền ("Duyệt tất cả")


@dataclass(frozen=True)
class EditOptions:
    members: list[tuple[str, str]]      # (member_id, tên) — chỉ thành viên active + eligible
    cycles: list[tuple[str, str]]       # (cycle_id, tên)


@dataclass(frozen=True)
class ReviewView:
    actor: ActorContext
    groups: list[ReviewGroup]
    edit_options: EditOptions

    # Tương thích bản skeleton: review/batch/actions = nhóm đầu tiên (ưu tiên review đang PENDING).
    @property
    def review(self) -> ReviewRequest | None:
        return self.groups[0].review if self.groups else None

    @property
    def batch(self) -> ProposalBatch | None:
        return self.groups[0].batch if self.groups else None

    @property
    def actions(self) -> list[ActionView]:
        return self.groups[0].actions if self.groups else []

    def find(self, action_id: str) -> ActionView | None:
        return next((av for g in self.groups for av in g.actions if av.action.action_id == action_id), None)


@dataclass(frozen=True)
class ClarificationView:
    question: str
    options: list[tuple[str, str]]      # (value, label)
    kind: str


@dataclass(frozen=True)
class WorkspaceSessionSummary:
    """Một phiên AI Workspace (hội thoại) trong phiên đăng nhập — chỉ để hiển thị danh sách."""
    session_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    is_active: bool


@dataclass
class _DemoWorkspace:
    workspace_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    chat: list[dict] = field(default_factory=list)
    pending_clarification: Any = None
    pending_trace_id: str | None = None
    action_ids: list[str] = field(default_factory=list)   # đề xuất tạo trong phiên này (mới nhất trước)


@dataclass
class _DemoWorkspaces:
    items: dict[str, _DemoWorkspace] = field(default_factory=dict)
    current: str | None = None


@dataclass(frozen=True)
class ResetScope:
    """Thông tin hiển thị trước khi reset: ai được reset và reset ảnh hưởng những ai."""
    project_id: str
    allowed: bool
    reason: str
    other_active_sessions: int
    epoch: int


@dataclass(frozen=True)
class ResultView:
    actor: ActorContext
    actions: list[ActionView]
    status_counts: dict[str, int]
    audit_events: list[AuditEvent]
    trace_events: list[EventEnvelope] = field(default_factory=list)
    batch_summaries: list[tuple[str, dict[str, int]]] = field(default_factory=list)
    # Trạng thái ghi: Work Item mà Executor MOCK đã ghi lên Plane MOCK, đọc lại từ adapter READ (action_id, item).
    plane_writes: list[tuple[str, WorkItemSummary]] = field(default_factory=list)

    def find(self, action_id: str) -> ActionView | None:
        return next((av for av in self.actions if av.action.action_id == action_id), None)


@dataclass(frozen=True)
class WorkItemsView:
    """Ảnh chụp READ-only của Plane MOCK cho trang Work Items / Dashboard (đọc qua adapter READ, không ghi).

    `read_complete=False` nghĩa là một tool READ trả thiếu trang: UI không được kết luận "không có" từ dữ liệu này."""
    actor: ActorContext
    items: list[WorkItemSummary]
    states: list[tuple[str, str]]          # (state_id, tên) theo thứ tự Plane
    done_state_ids: frozenset[str]         # trạng thái kết thúc (Done/Cancelled) theo seed Plane MOCK
    members: dict[str, str]                # member_id -> tên hiển thị (mọi member, kể cả guest)
    assignable_members: list[tuple[str, str]]  # (member_id, tên) — active + eligible
    cycles: list[tuple[str, str]]          # (cycle_id, tên)
    labels: dict[str, str]                 # label_id -> tên
    read_complete: bool
    provenance: str
    fetched_at: datetime
    created_by_action: dict[str, str] = field(default_factory=dict)   # work_item_id -> action_id (Executor MOCK)
    done_states_known: bool = True       # False khi READ contract không mang state group; UI không được suy đoán open/closed


# ----------------------------------------------------------------------------- trạng thái sandbox

@dataclass
class ProjectServices:
    """Các service của MỘT project. Agent/F03/F07 chỉ nhận reader; chỉ Executor nhận writer."""
    store: MockPlaneStore
    validator: MockValidator
    recommender: MockRecommender
    agent: MockF05Agent
    executor: MockExecutor


def build_services(fx: DemoFixture, project_id: str) -> ProjectServices:
    seed = fx.plane_seed.get(project_id)
    store = MockPlaneStore(
        project_id, members=[m for m in fx.members if m.project_id == project_id],
        cycles=seed.cycles if seed else [], labels=seed.labels if seed else [], states=seed.states if seed else [],
        done_state_ids=seed.done_state_ids if seed else [], work_items=seed.work_items if seed else [])
    skills = [s for s in fx.skill_profiles if s.project_id == project_id]
    reader = store.reader()
    leaves = [lv for lv in fx.member_leaves if lv.project_id == project_id]
    recommender = MockRecommender(reader, skills, leaves)
    return ProjectServices(store=store, validator=MockValidator(reader, skills), recommender=recommender,
                           agent=MockF05Agent(reader, recommender), executor=MockExecutor(store.writer(), reader))


@dataclass
class _ProjectState:
    """Trạng thái sandbox của MỘT project, DÙNG CHUNG cho mọi phiên đăng nhập vào project đó.

    Đây là thiết kế chủ đích: demo nhiều vai trò cần Member và Owner (hai phiên/tab khác nhau) cùng nhìn
    thấy một proposal — Member thấy PENDING_REVIEW, Owner duyệt, Member thấy kết quả — giống server thật,
    nơi proposal thuộc về project chứ không thuộc về phiên. Dữ liệu theo phiên (chat) nằm ở SessionRecord.
    """
    actions: dict[str, ProposedAction]
    batches: dict[str, ProposalBatch]
    reviews: dict[str, ReviewRequest]
    svc: ProjectServices
    approvals: list[Approval] = field(default_factory=list)
    epoch: int = 0                                         # tăng sau mỗi lần reset
    retired_review_ids: set[str] = field(default_factory=set)
    review_order: dict[str, int] = field(default_factory=dict)
    requesters: dict[str, str | None] = field(default_factory=dict)       # action_id -> member_id người yêu cầu
    sticky_roles: dict[str, ApproverRole] = field(default_factory=dict)  # vai trò không giảm sau khi sửa
    role_reasons: dict[str, list[str]] = field(default_factory=dict)
    recommendations: dict[str, RecommendationView] = field(default_factory=dict)
    validations: dict[str, ValidationResult] = field(default_factory=dict)
    executions: dict[str, Execution] = field(default_factory=dict)
    notes: dict[str, str] = field(default_factory=dict)
    seed_review_ids: set[str] = field(default_factory=set)
    trace_of_action: dict[str, str] = field(default_factory=dict)        # action_id -> trace_id xuyên suốt


@dataclass(frozen=True)
class _Submission:
    actor_id: str
    project_id: str
    fingerprint: str
    response: ReviewDecisionResponse


_ORDER = itertools.count()


class DemoBackend:
    def __init__(self, fixture: DemoFixture, sessions: SandboxSessionStore | None = None) -> None:
        self._fx = fixture
        self._sessions = sessions or SandboxSessionStore()
        self._lock = threading.RLock()
        self._projects = {p.project_id: p for p in fixture.projects}
        self._members: dict[tuple[str, str], MemberSummary] = {(m.project_id, m.member_id): m for m in fixture.members}
        self._actors = {a.actor_id: a for a in fixture.demo_actors}
        # Audit, trace và sổ submission nằm NGOÀI _ProjectState để reset không xóa được:
        # audit là bản ghi bền (D24), sổ submission chặn replay request cũ sau reset.
        self._audit_log: dict[str, list[AuditEvent]] = {pid: [] for pid in self._projects}
        # Bảng trace_events (SQLite). Mặc định in-memory; TASKMATE_UI_TRACE_DB=<file.db> để lưu ra file.
        self._traces = SqliteTraceStore(os.environ.get('TASKMATE_UI_TRACE_DB', ':memory:'))
        self._submissions: dict[str, _Submission] = {}
        self._state: dict[str, _ProjectState] = {pid: self._fresh_state(pid) for pid in self._projects}
        # Phiên AI Workspace theo phiên đăng nhập (SessionRecord.session_id). Chat/câu hỏi chờ của phiên ĐANG MỞ nằm
        # trực tiếp trên SessionRecord (như trước); đổi phiên = cất trạng thái hiện tại và nạp phiên được chọn.
        self._workspaces: dict[str, _DemoWorkspaces] = {}

    @classmethod
    def from_fixture(cls, path=None) -> 'DemoBackend':
        return cls(load_fixture(path) if path else load_fixture())

    # ------------------------------------------------------------------ nội bộ: khởi tạo

    def _fresh_state(self, project_id: str, now: datetime | None = None, epoch: int = 0) -> _ProjectState:
        """Sao chép mock cho project + dựng service mock mới (Plane store từ seed).

        ReviewRequest mẫu được 'phát hành lại' tại thời điểm tạo sandbox để thời hạn 24h (D20) luôn còn hiệu
        lực khi demo; hash/revision giữ nguyên. Từ epoch 1 (sau reset) review_request_id có hậu tố '-e{epoch}'
        để form cũ đang mở ở phiên khác không thể gửi quyết định vào review mới. Proposal mẫu cũng đi qua F07
        như proposal từ chat (vai trò duyệt = chặt hơn giữa fixture và F07)."""
        now = now or _now()
        svc = build_services(self._fx, project_id)
        actions = {a.action_id: a.model_copy(deep=True) for a in self._fx.proposed_actions if a.project_id == project_id}
        batches = {b.batch_id: b.model_copy(deep=True) for b in self._fx.proposal_batches if b.project_id == project_id}
        st = _ProjectState(actions=actions, batches=batches, reviews={}, svc=svc, epoch=epoch)
        for rr in self._fx.review_requests:
            if not (rr.action_ids and all(aid in actions for aid in rr.action_ids)):
                continue
            rid = rr.review_request_id if epoch == 0 else f'{rr.review_request_id}-e{epoch}'
            roles = {}
            for aid in rr.action_ids:
                computed, reasons = svc.validator.required_role(actions[aid], requester_member_id=None, now=now)
                roles[aid] = stricter(rr.required_roles_by_action[aid], computed)
                st.sticky_roles[aid], st.role_reasons[aid], st.requesters[aid] = roles[aid], reasons, None
                st.validations[aid] = svc.validator.validate_proposal(actions[aid], session_project_id=project_id,
                                                                      now=now)
            st.reviews[rid] = rr.model_copy(update={'review_request_id': rid, 'issued_at': now,
                                                    'expires_at': now + REVIEW_TTL, 'required_roles_by_action': roles})
            st.review_order[rid] = next(_ORDER)
            st.seed_review_ids.add(rid)
            # Trace cho đề xuất mẫu: bắt đầu từ F07 (trước review) + HITL đang chờ; quyết định sau này nối tiếp.
            trace_id, run_id = f'trace-seed-{rid}', f'seed-{rid}'
            for aid in rr.action_ids:
                st.trace_of_action[aid] = trace_id
                self._emit_validation(project_id, st.validations[aid], 'pre_review', trace_id=trace_id,
                                      run_id=run_id, actor=None, title=getattr(actions[aid].payload, 'title', None))
                self._emit_review_issued(project_id, st.reviews[rid], actions[aid], roles[aid],
                                         st.role_reasons[aid], trace_id=trace_id, run_id=run_id, actor=None,
                                         source='seed')
        return st

    def _ctx(self, token: str | None) -> tuple[ActorContext, SessionRecord]:
        rec = self._sessions.get(token)
        if rec is None:
            raise BackendError(ErrorCode.AUTH_FAILED, 'Phiên không hợp lệ hoặc đã hết hạn. Hãy chọn lại actor.')
        return rec.actor, rec

    # ------------------------------------------------------------------ nội bộ: audit + trace

    def _audit(self, project_id: str, actor: ActorContext, event_type: str, result: str, *,
               action: ProposedAction | None = None, before: str | None = None, after: str | None = None) -> None:
        self._audit_log[project_id].append(AuditEvent(
            audit_id=_id('aud'), event_id=_id('evt'), action_id=action.action_id if action else None,
            revision=action.revision if action else None, actor_ref=actor.actor_id, event_type=event_type,
            before_fingerprint=before, after_fingerprint=after, result=result, occurred_at=_now()))

    def _emit(self, project_id: str, event_type: EventType, payload: dict, *, trace_id: str, run_id: str,
              actor: ActorContext | None = None, action_id: str | None = None, thread_id: str | None = None) -> None:
        """Ghi EventEnvelope (§10.2) vào bảng trace_events (SQLite) — Trace Viewer đọc lại theo trace_id."""
        safe = {k: (v.value if hasattr(v, 'value') else v) for k, v in payload.items()}
        self._traces.append(EventEnvelope(
            event_id=_id('evt'), event_type=event_type, occurred_at=_now(), trace_id=trace_id, run_id=run_id,
            thread_id=thread_id, action_id=action_id, project_id=project_id,
            actor_ref=actor.actor_id if actor else None, payload=safe))

    def _emit_validation(self, project_id: str, v: ValidationResult, phase: str, *, trace_id: str, run_id: str,
                         actor: ActorContext | None, title: str | None = None) -> None:
        payload = {
            'phase': phase, 'action_id': v.action_id, 'revision': v.revision, 'passed': v.passed,
            'policy_rule_ids': v.policy_rule_ids, 'safe_error_code': v.errors[0].code.value if v.errors else None,
            # safe_message do F07 tự soạn (không chứa dữ liệu người dùng) → an toàn để lưu trace.
            'errors': [{'rule': e.policy_rule_id, 'code': e.code.value, 'message': e.safe_message} for e in v.errors],
            'policy_version': F07_POLICY_VERSION}
        if title:
            payload['title'] = title
        self._emit(project_id, EventType.F07_VALIDATION, payload, trace_id=trace_id, run_id=run_id, actor=actor,
                   action_id=v.action_id)

    def _emit_review_issued(self, project_id: str, rr: ReviewRequest, a: ProposedAction, required: ApproverRole,
                            reasons: list[str], *, trace_id: str, run_id: str, actor: ActorContext | None,
                            source: str) -> None:
        """HITL bắt đầu: action chờ duyệt (interrupt PENDING_REVIEW)."""
        self._emit(project_id, EventType.F06_REVIEW, {
            'review_request_id': rr.review_request_id, 'batch_id': rr.batch_id, 'action_id': a.action_id,
            'title': getattr(a.payload, 'title', None), 'payload_hash': a.payload_hash, 'revision': a.revision,
            'status': 'PENDING_REVIEW', 'required_role': required.value, 'role_reasons': list(reasons),
            'expires_at': rr.expires_at.isoformat(), 'source': source}, trace_id=trace_id, run_id=run_id,
            actor=actor, action_id=a.action_id, thread_id=rr.thread_id)

    # ------------------------------------------------------------------ nội bộ: review

    def _expire_if_needed(self, st: _ProjectState, now: datetime) -> None:
        for rid, rr in list(st.reviews.items()):
            if rr.status == 'PENDING' and now >= rr.expires_at:
                st.reviews[rid] = rr.model_copy(update={'status': 'EXPIRED'})
                for aid in rr.action_ids:
                    a = st.actions[aid]
                    if a.status == ActionStatus.PENDING_REVIEW:
                        st.actions[aid] = a.model_copy(update={'status': ActionStatus.EXPIRED})

    def _required_role(self, st: _ProjectState, action_id: str) -> ApproverRole:
        for rr in st.reviews.values():
            if action_id in rr.required_roles_by_action:
                return rr.required_roles_by_action[action_id]
        return ApproverRole.OWNER  # không rõ => mức chặt nhất

    def _check_approver(self, st: _ProjectState, actor: ActorContext, a: ProposedAction,
                        required: ApproverRole, now: datetime) -> tuple[bool, str]:
        return st.svc.validator.check_approver(a, required=required, actor_member_id=actor.plane_member_id,
                                               actor_role=actor.taskmate_role, actor_plane_role=actor.plane_role,
                                               now=now)

    def _action_view(self, st: _ProjectState, actor: ActorContext, a: ProposedAction, now: datetime) -> ActionView:
        required = self._required_role(st, a.action_id)
        ok, note = self._check_approver(st, actor, a, required, now)
        assignees = getattr(a.payload, 'assignee_ids', None) or []
        names = [self.member_name(a.project_id, m) for m in assignees]
        due = getattr(a.payload, 'due_date', None)
        cycle = getattr(a.payload, 'cycle_id', None)
        cycle_name = next((c.name for c in st.svc.store.cycles if c.id == cycle), cycle) if cycle else None
        requester = st.requesters.get(a.action_id)
        return ActionView(
            action=a.model_copy(deep=True), required_role=required, role_ok=ok,
            can_decide=ok and a.status == ActionStatus.PENDING_REVIEW, permission_note=note,
            assignee_names=names, due_date_in_past=bool(due and is_due_date_in_past(due, now=now)),
            approvals=[x.model_copy(deep=True) for x in st.approvals if x.action_id == a.action_id],
            recommendation=st.recommendations.get(a.action_id), validation=st.validations.get(a.action_id),
            execution=st.executions.get(a.action_id),
            requester_name=self.member_name(a.project_id, requester) if requester else None,
            role_reasons=tuple(st.role_reasons.get(a.action_id, [])), cycle_name=cycle_name,
            note=st.notes.get(a.action_id), trace_id=st.trace_of_action.get(a.action_id))

    def _issue_review(self, st: _ProjectState, actions: list[ProposedAction], *, thread_id: str, summary: str,
                      batch_id: str | None, now: datetime) -> ReviewRequest:
        rid = f'rr-{uuid.uuid4().hex[:12]}'
        rr = ReviewRequest(review_request_id=rid, thread_id=thread_id, batch_id=batch_id,
                           action_ids=[a.action_id for a in actions],
                           payload_hashes={a.action_id: a.payload_hash for a in actions},
                           required_roles_by_action={a.action_id: st.sticky_roles[a.action_id] for a in actions},
                           review_summary=summary, status='PENDING', issued_at=now, expires_at=now + REVIEW_TTL)
        st.reviews[rid] = rr
        st.review_order[rid] = next(_ORDER)
        return rr

    # ------------------------------------------------------------------ trước đăng nhập

    def list_login_options(self) -> list[LoginOption]:
        out = []
        for pid, p in self._projects.items():
            actors = [(a.actor_id, a.display_name, m.taskmate_role)
                      for a in self._actors.values() if (m := a.membership(pid)) is not None]
            out.append(LoginOption(project=p, actors=actors))
        return out

    def login_sandbox(self, actor_id: str, project_id: str) -> str:
        """Mô phỏng đăng nhập: chọn actor + project. Trả về session token opaque.

        Đây là điểm DUY NHẤT nhận actor_id từ UI, và chỉ để chọn danh tính demo; server kiểm tra actor
        có membership trong project rồi tự xây ActorContext. Production thay bằng xác thực thật."""
        actor = self._actors.get(actor_id)
        project = self._projects.get(project_id)
        if actor is None or project is None:
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy actor hoặc project trong danh bạ demo.')
        ms = actor.membership(project_id)
        member = self._members.get((project_id, ms.member_id)) if ms else None
        if ms is None or member is None or member.status != 'active':
            raise BackendError(ErrorCode.FORBIDDEN, 'Actor không thuộc project này.', policy_rule_id='F07-SCOPE-001')
        ctx = ActorContext(actor_id=actor.actor_id, display_name=actor.display_name, project_id=project_id,
                           project_name=project.name, plane_member_id=member.member_id,
                           taskmate_role=ms.taskmate_role, plane_role=member.role)
        token, rec = self._sessions.create(ctx)
        rec.chat = [{'role': m.role, 'content': m.content} for m in self._fx.chat_seed.get(project_id, [])]
        with self._lock:
            self._audit(project_id, ctx, 'session.login', 'SIMULATED_LOGIN')
        return token

    def list_accessible_projects(self, token: str | None) -> list[ProjectSummary]:
        actor, _ = self._ctx(token)
        configured_actor = self._actors.get(actor.actor_id)
        if configured_actor is None:
            return []
        projects = []
        for project_id, project in self._projects.items():
            membership = configured_actor.membership(project_id)
            member = self._members.get((project_id, membership.member_id)) if membership else None
            if membership and member and member.status == 'active':
                projects.append(project)
        return projects

    def switch_project(self, token: str | None, project_id: str) -> str:
        actor, _ = self._ctx(token)
        new_token = self.login_sandbox(actor.actor_id, project_id)
        self.logout(token)
        return new_token

    # ------------------------------------------------------------------ sau đăng nhập: chung

    def whoami(self, token: str | None) -> ActorContext:
        return self._ctx(token)[0]

    def logout(self, token: str | None) -> None:
        rec = self._sessions.get(token)
        if rec is not None:
            with self._lock:
                self._audit(rec.actor.project_id, rec.actor, 'session.logout', 'OK')
        self._sessions.revoke(token)

    def member_name(self, project_id: str, member_id: str) -> str:
        m = self._members.get((project_id, member_id))
        return m.preferred_name if m else f'(không rõ: {member_id})'

    # ------------------------------------------------------------------ Chat → Agent → Proposal

    # ------------------------------------------------------------------ phiên AI Workspace

    def _ws(self, rec: SessionRecord) -> tuple[_DemoWorkspaces, _DemoWorkspace]:
        with self._lock:
            ws = self._workspaces.setdefault(rec.session_id, _DemoWorkspaces())
            if ws.current is None or ws.current not in ws.items:
                now = _now()
                wid = _id('ws')
                ws.items[wid] = _DemoWorkspace(wid, _title_from_chat(rec.chat), now, now)
                ws.current = wid
            return ws, ws.items[ws.current]

    @staticmethod
    def _stash(rec: SessionRecord, cur: _DemoWorkspace) -> None:
        cur.chat = rec.chat
        cur.pending_clarification, cur.pending_trace_id = rec.pending_clarification, rec.pending_trace_id

    @staticmethod
    def _load(rec: SessionRecord, ws: _DemoWorkspaces, target: _DemoWorkspace) -> None:
        rec.chat = target.chat
        rec.pending_clarification, rec.pending_trace_id = target.pending_clarification, target.pending_trace_id
        ws.current = target.workspace_id

    def list_workspace_sessions(self, token: str | None) -> list[WorkspaceSessionSummary]:
        _, rec = self._ctx(token)
        ws, _ = self._ws(rec)
        with self._lock:
            items = sorted(ws.items.values(), key=lambda w: w.updated_at, reverse=True)
            return [WorkspaceSessionSummary(w.workspace_id, w.title, w.created_at, w.updated_at,
                                            w.workspace_id == ws.current) for w in items]

    def create_workspace_session(self, token: str | None) -> str:
        _, rec = self._ctx(token)
        ws, cur = self._ws(rec)
        with self._lock:
            self._stash(rec, cur)
            now = _now()
            new = _DemoWorkspace(_id('ws'), 'Phiên làm việc mới', now, now)
            ws.items[new.workspace_id] = new
            self._load(rec, ws, new)
            return new.workspace_id

    def select_workspace_session(self, token: str | None, session_id: str) -> None:
        _, rec = self._ctx(token)
        ws, cur = self._ws(rec)
        with self._lock:
            target = ws.items.get(session_id)
            if target is None:
                raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy phiên AI Workspace trong phiên đăng nhập này.')
            if target is not cur:
                self._stash(rec, cur)
                self._load(rec, ws, target)

    def session_proposal_ids(self, token: str | None) -> list[str]:
        """action_id do hội thoại của phiên AI Workspace đang mở tạo ra (mới nhất trước)."""
        _, rec = self._ctx(token)
        _, cur = self._ws(rec)
        return list(cur.action_ids)

    def _track(self, token: str | None, fn, *args) -> str:
        actor, rec = self._ctx(token)
        _, cur = self._ws(rec)
        with self._lock:
            before = set(self._state[actor.project_id].actions)
        try:
            return fn(token, *args)
        finally:
            with self._lock:
                st = self._state[actor.project_id]
                new = sorted((a for aid, a in st.actions.items() if aid not in before), key=lambda a: a.created_at)
                for a in new:
                    if a.action_id not in cur.action_ids:
                        cur.action_ids.insert(0, a.action_id)
                cur.updated_at = _now()
                if cur.title == 'Phiên làm việc mới':
                    cur.title = _title_from_chat(rec.chat)

    def send_chat(self, token: str | None, text: str) -> str:
        """Gửi tin nhắn cho Agent F05 mock. Nếu đang chờ trả lời câu hỏi lại, tin nhắn được hiểu là câu trả lời
        (trừ khi đó rõ ràng là một yêu cầu mới). Đề xuất tạo ra được gắn với phiên AI Workspace đang mở."""
        return self._track(token, self._send_chat, text)

    def answer_clarification(self, token: str | None, value: str) -> str:
        """Người dùng bấm một lựa chọn của câu hỏi lại (value lấy từ get_pending_clarification)."""
        return self._track(token, self._answer_clarification, value)

    def pending_review_count(self, token: str | None) -> int:
        """READ-ONLY (badge sidebar): số đề xuất PENDING_REVIEW của project trong phiên. Không đổi trạng thái."""
        actor, _ = self._ctx(token)
        with self._lock:
            return sum(1 for a in self._state[actor.project_id].actions.values()
                       if a.status == ActionStatus.PENDING_REVIEW)

    def get_chat(self, token: str | None) -> list[dict]:
        _, rec = self._ctx(token)
        return [dict(m) for m in rec.chat]

    def get_pending_clarification(self, token: str | None) -> ClarificationView | None:
        _, rec = self._ctx(token)
        p: PendingClarification | None = rec.pending_clarification
        if p is None:
            return None
        return ClarificationView(question=p.question, options=[(o.value, o.label) for o in p.options], kind=p.kind)

    def _send_chat(self, token: str | None, text: str) -> str:
        """Gửi tin nhắn cho Agent F05 mock. Nếu đang chờ trả lời câu hỏi lại, tin nhắn được hiểu là câu trả lời
        (trừ khi đó rõ ràng là một yêu cầu mới)."""
        actor, rec = self._ctx(token)
        text = (text or '').strip()
        if not text:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Tin nhắn trống.')
        if len(text) > MAX_CHAT_CHARS:  # không cắt im lặng (mất nội dung người dùng gửi)
            raise BackendError(ErrorCode.VALIDATION_FAILED,
                               f'Tin nhắn dài {len(text)} ký tự, vượt giới hạn {MAX_CHAT_CHARS} của bản demo; hãy rút gọn.')
        rec.chat.append({'role': 'USER', 'content': text})
        with self._lock:
            if rec.pending_clarification is not None:
                reply = self._answer(actor, rec, text, typed=True)
                if reply is not None:
                    rec.chat.append({'role': 'ASSISTANT', 'content': reply})
                    return reply
            reply = self._run_agent(actor, rec, text, overrides=None)
        rec.chat.append({'role': 'ASSISTANT', 'content': reply})
        return reply

    def _answer_clarification(self, token: str | None, value: str) -> str:
        """Người dùng bấm một lựa chọn của câu hỏi lại (value lấy từ get_pending_clarification)."""
        actor, rec = self._ctx(token)
        p: PendingClarification | None = rec.pending_clarification
        if p is None:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Không có câu hỏi nào đang chờ trả lời.')
        label = next((lbl for v, lbl in ((o.value, o.label) for o in p.options) if v == value), None)
        if label is None and value != 'cancel':
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Lựa chọn không hợp lệ.')
        rec.chat.append({'role': 'USER', 'content': label or 'Hủy'})
        with self._lock:
            reply = self._answer(actor, rec, value, typed=False) or '[Agent mock] Chưa hiểu lựa chọn.'
        rec.chat.append({'role': 'ASSISTANT', 'content': reply})
        return reply

    def _answer(self, actor: ActorContext, rec: SessionRecord, answer: str, *, typed: bool) -> str | None:
        p: PendingClarification = rec.pending_clarification
        st = self._state[actor.project_id]
        ov = st.svc.agent.interpret_answer(p, answer)
        if ov is None:
            rec.pending_clarification, rec.pending_trace_id = None, None
            return '[Agent mock] Đã hủy yêu cầu. Chưa có đề xuất nào được tạo.'
        if not ov:
            if typed and classify(answer) != Intent.OTHER:
                rec.pending_clarification, rec.pending_trace_id = None, None   # người dùng chuyển sang yêu cầu mới
                return None
            opts = ', '.join(o.label for o in p.options)
            return f'[Agent mock] Chưa hiểu câu trả lời. {p.question}' + (f' Lựa chọn: {opts}.' if opts else '')
        trace_id = rec.pending_trace_id
        rec.pending_clarification, rec.pending_trace_id = None, None
        return self._run_agent(actor, rec, p.original_text, overrides=ov, trace_id=trace_id)

    def _run_agent(self, actor: ActorContext, rec: SessionRecord, text: str, *, overrides: dict | None,
                   trace_id: str | None = None) -> str:
        """Một run Agent = một run_id; trace_id giữ nguyên qua câu hỏi lại (WAIT_USER → trả lời → run tiếp)."""
        now = _now()
        st = self._state[actor.project_id]
        self._expire_if_needed(st, now)
        ctx = AgentContext(project_id=actor.project_id, requester_member_id=actor.plane_member_id,
                           thread_id=rec.thread_id, message_id=f'msg-{len(rec.chat)}')
        run = st.svc.agent.run(text, ctx, now=now, overrides=overrides)
        trace_id = trace_id or f'trace-{uuid.uuid4().hex[:12]}'
        for et, payload in run.events:
            self._emit(actor.project_id, et, payload, trace_id=trace_id, run_id=run.run_id, actor=actor,
                       thread_id=rec.thread_id, action_id=run.action.action_id if run.action else None)

        def finish(stop: StopReason | None = None, wait: WaitState = WaitState.NONE) -> None:
            self._emit(actor.project_id, EventType.AGENT_RUN_FINISHED, {
                'intent': run.intent.value, 'stop_reason': stop.value if stop else None, 'wait_state': wait.value,
                'tool_calls': run.budget.used_tool_calls}, trace_id=trace_id, run_id=run.run_id, actor=actor,
                thread_id=rec.thread_id)

        if run.clarification is not None:
            rec.pending_clarification, rec.pending_trace_id = run.clarification, trace_id
            finish(wait=WaitState.WAIT_USER)
            opts = ', '.join(o.label for o in run.clarification.options)
            return f'[Agent mock] {run.reply}' + (f' Lựa chọn: {opts}.' if opts else '')
        if run.intent == Intent.READ_ONLY:
            finish(StopReason.ANSWER_READ_ONLY)
            return self._read_only_reply(st)
        if run.action is None:
            finish(run.stop_reason or StopReason.ANSWER_READ_ONLY)
            prefix = '' if run.stop_reason in (None, StopReason.ANSWER_READ_ONLY) else f'Dừng ({run.stop_reason.value}): '
            return f'[Agent mock] {prefix}{run.reply}'
        return self._accept_proposal(st, actor, rec, run, trace_id, finish, now)

    def _accept_proposal(self, st: _ProjectState, actor: ActorContext, rec: SessionRecord, run: AgentRun,
                         trace_id: str, finish, now: datetime) -> str:
        """DRAFT → F07 validate → VALIDATED → PENDING_REVIEW (interrupt). F07 reject → không có review."""
        a = run.action
        v = st.svc.validator.validate_proposal(a, session_project_id=actor.project_id, now=now)
        self._emit_validation(actor.project_id, v, 'pre_review', trace_id=trace_id, run_id=run.run_id, actor=actor,
                              title=a.payload.title)
        rec_view = None
        if run.recommendation is not None:
            rv = st.svc.validator.verify_recommendation(run.recommendation, action_id=a.action_id, revision=a.revision,
                                                        now=now)
            self._emit_validation(actor.project_id, rv, 'verify_recommendation', trace_id=trace_id,
                                  run_id=run.run_id, actor=actor)
            rec_view = RecommendationView(run.recommendation, rv.passed, list(rv.errors))
        if not v.passed:
            run.budget.record_validator_reject(run.run_id)
            finish(StopReason.BLOCKED)
            self._audit(actor.project_id, actor, 'f07.validation', 'REJECTED:' + ','.join(v.policy_rule_ids), action=a)
            reasons = '; '.join(f'{e.policy_rule_id}: {e.safe_message}' for e in v.errors)
            return (f'[Agent mock] F07 chặn đề xuất "{a.payload.title}" nên KHÔNG tạo review: {reasons} '
                    'Hãy sửa yêu cầu rồi gửi lại.')

        required, reasons = st.svc.validator.required_role(a, requester_member_id=actor.plane_member_id, now=now)
        a = a.model_copy(update={'status': ActionStatus.PENDING_REVIEW})   # DRAFT → VALIDATED → PENDING_REVIEW
        st.actions[a.action_id] = a
        st.validations[a.action_id] = v
        st.requesters[a.action_id] = actor.plane_member_id
        st.sticky_roles[a.action_id], st.role_reasons[a.action_id] = required, reasons
        if rec_view is not None:
            st.recommendations[a.action_id] = rec_view
        summary = f'F05: tạo Work Item "{a.payload.title}" — cần {required.value}' + \
                  (f' ({", ".join(reasons)})' if reasons else ' (Member tự duyệt được)')
        rr = self._issue_review(st, [a], thread_id=rec.thread_id, summary=summary, batch_id=None, now=now)
        st.trace_of_action[a.action_id] = trace_id
        self._emit_review_issued(actor.project_id, rr, a, required, reasons, trace_id=trace_id, run_id=run.run_id,
                                 actor=actor, source='F05')
        finish(wait=WaitState.PENDING_REVIEW)
        self._audit(actor.project_id, actor, 'f05.proposal', f'PENDING_REVIEW:{rr.review_request_id}', action=a)
        return self._proposal_reply(st, a, required, reasons, rec_view)

    def _proposal_reply(self, st: _ProjectState, a: ProposedAction, required: ApproverRole, reasons: list[str],
                        rec_view: RecommendationView | None) -> str:
        p = a.payload
        parts = [f'giao: {", ".join(self.member_name(a.project_id, m) for m in p.assignee_ids)}' if p.assignee_ids
                 else 'chưa giao người']
        parts.append(f'priority: {p.priority.value}' if p.priority else 'priority: (không nêu)')
        parts.append(f'hạn: {p.due_date.strftime("%d/%m/%Y")}' if p.due_date else 'hạn: (không nêu)')
        if p.cycle_id:
            parts.append(f'cycle: {next((c.name for c in st.svc.store.cycles if c.id == p.cycle_id), p.cycle_id)}')
        msg = (f'[Agent mock] Đã lập đề xuất CREATE_WORK_ITEM {a.action_id}: "{p.title}" ({"; ".join(parts)}). '
               f'F07: đạt. Trạng thái PENDING_REVIEW — cần vai trò {required.value}'
               + (f' vì {", ".join(reasons)}' if reasons else '') + '.')
        if a.duplicate_candidates:
            msg += ' Lưu ý Work Item tương tự: ' + ', '.join(f'{d.work_item_id} "{d.title}"'
                                                            for d in a.duplicate_candidates[:3]) + '.'
        if rec_view is not None:
            if rec_view.verified and rec_view.recommendation.candidates:
                msg += ' F03 (mock) gợi ý: ' + '; '.join(
                    f'{c.rank}) {c.display_name} — {FIT_LABEL[c.fit_level.value]}'
                    for c in rec_view.recommendation.candidates) + '. Chọn người ở trang Review (Sửa).'
            elif not rec_view.verified:
                msg += ' Gợi ý F03 bị F07 loại (F07-F03-001) nên không hiển thị ứng viên.'
        return msg + ' Tôi chưa ghi gì lên Plane. Mở trang Review để duyệt / sửa / từ chối.'

    def _read_only_reply(self, st: _ProjectState) -> str:
        pending = [a for a in st.actions.values() if a.status == ActionStatus.PENDING_REVIEW]
        done = [a for a in st.actions.values() if a.status != ActionStatus.PENDING_REVIEW]
        if pending:
            items = '; '.join(f'"{getattr(a.payload, "title", None) or a.action_id}" '
                              f'({a.operation.value}, rev {a.revision})' for a in pending)
            reply = (f'[Agent mock] Có {len(pending)} đề xuất đang chờ duyệt (PENDING_REVIEW): {items}. '
                     'Mở trang Review để xem chi tiết. Tôi chưa ghi gì lên Plane.')
        elif done:
            summary = ', '.join(f'{a.action_id}: {a.status.value}' for a in done)
            reply = f'[Agent mock] Không còn đề xuất chờ duyệt. Trạng thái hiện tại: {summary}. Xem trang Result.'
        else:
            reply = '[Agent mock] Project này không có đề xuất nào. Hãy thử "Tạo task …".'
        return reply

    # ------------------------------------------------------------------ Review (F06)

    def get_review_view(self, token: str | None) -> ReviewView:
        actor, _ = self._ctx(token)
        now = _now()
        with self._lock:
            st = self._state[actor.project_id]
            self._expire_if_needed(st, now)
            # Thứ tự: review PENDING từ chat (mới nhất trước) → review PENDING mẫu (thứ tự fixture) → review đã xong.
            def key(r: ReviewRequest) -> tuple:
                order = st.review_order.get(r.review_request_id, 0)
                if r.status != 'PENDING':
                    return (2, -order)
                return (1, order) if r.review_request_id in st.seed_review_ids else (0, -order)
            ordered = sorted(st.reviews.values(), key=key)
            groups = []
            for rr in ordered:
                avs = [self._action_view(st, actor, st.actions[aid], now) for aid in rr.action_ids]
                batch = st.batches.get(rr.batch_id) if rr.batch_id else None
                groups.append(ReviewGroup(review=rr.model_copy(deep=True),
                                          batch=batch.model_copy(deep=True) if batch else None, actions=avs,
                                          decidable_ids=[av.action.action_id for av in avs if av.can_decide]))
            members = [(m.member_id, m.preferred_name) for m in st.svc.store.members if m.status == 'active' and m.eligible]
            cycles = [(c.id, c.name) for c in st.svc.store.cycles]
            return ReviewView(actor=actor, groups=groups, edit_options=EditOptions(members=members, cycles=cycles))

    def submit_review_decisions(self, token: str | None, body: ReviewDecisionInput | dict) -> ReviewDecisionResponse:
        """Mock POST /reviews/{id}/decisions. Actor lấy từ session; body không được chứa actor_id.

        Mỗi action trong body được xử lý ĐỘC LẬP (§6.3): một action bị từ chối/không đủ quyền không chặn action
        khác; "Duyệt tất cả" chỉ là nhiều quyết định APPROVE trong một submission, mỗi action một Approval."""
        actor, _ = self._ctx(token)
        try:
            # Luôn validate lại (kể cả khi UI đưa model) — không tin dữ liệu từ UI.
            raw = body.model_dump(mode='json') if isinstance(body, ReviewDecisionInput) else body
            inp = ReviewDecisionInput.model_validate(raw)
        except ValidationError as e:
            fields = sorted({'.'.join(str(p) for p in err['loc']) for err in e.errors()})
            raise BackendError(ErrorCode.VALIDATION_FAILED,
                               'Body quyết định không đúng ReviewDecisionInput (không được gửi actor_id hay field lạ).',
                               policy_rule_id='F07-SCHEMA-001', details={'fields': fields}) from None
        fingerprint = request_fingerprint(inp)
        now = _now()
        with self._lock:
            st = self._state[actor.project_id]
            self._expire_if_needed(st, now)

            # D25: cùng submission_id + cùng actor/project + CÙNG nội dung => trả lại kết quả cũ.
            # Cùng submission_id nhưng khác nội dung (hoặc khác actor/project) => CONFLICT, không áp dụng gì.
            prior = self._submissions.get(inp.submission_id)
            if prior is not None:
                if (prior.actor_id, prior.project_id, prior.fingerprint) == (actor.actor_id, actor.project_id,
                                                                              fingerprint):
                    return prior.response.model_copy(update={'status': 'ALREADY_PROCESSED'}, deep=True)
                # Chỉ ghi fingerprint cũ khi request cũ cùng actor + project: audit của project này hiển thị
                # cho mọi phiên trong project, không được chứa dấu vết request của actor/project khác.
                same_owner = (prior.actor_id, prior.project_id) == (actor.actor_id, actor.project_id)
                self._audit(actor.project_id, actor, 'f06.review.conflict',
                            'SUBMISSION_ID_REUSED_WITH_DIFFERENT_REQUEST',
                            before=prior.fingerprint if same_owner else None, after=fingerprint)
                return ReviewDecisionResponse(submission_id=inp.submission_id,
                                              review_request_id=inp.review_request_id, status='CONFLICT',
                                              action_results=[], resume_status='WAITING')

            if inp.review_request_id in st.retired_review_ids:
                raise BackendError(ErrorCode.STALE_STATE,
                                   'Review này đã bị thay thế do sandbox vừa được reset. Hãy tải lại trang Review.',
                                   policy_rule_id='F07-STALE-001')
            rr = st.reviews.get(inp.review_request_id)
            if rr is None:
                # Không phân biệt "không tồn tại" và "thuộc project khác" để tránh dò ID chéo project.
                raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy review trong project của phiên hiện tại.',
                                   policy_rule_id='F07-SCOPE-001')
            if rr.status != 'PENDING':
                raise BackendError(ErrorCode.APPROVAL_INVALID, f'Review không còn chờ duyệt (status={rr.status}).',
                                   policy_rule_id='F07-APPROVAL-001')

            run_id = f'resume-{uuid.uuid4().hex[:12]}'
            results: list[ReviewActionResult] = []
            for d in inp.decisions:
                # Quyết định nối tiếp trace của chính action (chat/seed) → Trace Viewer thấy trọn luồng.
                trace_id = st.trace_of_action.get(d.action_id, f'trace-{rr.review_request_id}')
                results.append(self._apply_decision(st, actor, rr.review_request_id, inp.submission_id, d, now,
                                                    trace_id=trace_id, run_id=run_id))
            rr = st.reviews[rr.review_request_id]
            if all(st.actions[aid].status != ActionStatus.PENDING_REVIEW for aid in rr.action_ids):
                st.reviews[rr.review_request_id] = rr.model_copy(update={'status': 'COMPLETED'})
                resume = 'RESUMED'
            else:
                resume = 'WAITING'

            accepted = [r for r in results if r.safe_error_code is None]
            resp = ReviewDecisionResponse(
                submission_id=inp.submission_id, review_request_id=rr.review_request_id,
                status='ACCEPTED' if accepted else 'REJECTED', action_results=results,
                # Mock: RESUMED = mọi action trong review đã có quyết định và luồng đã chạy tiếp (F07 → F08 mock).
                resume_status=resume)
            self._submissions[inp.submission_id] = _Submission(actor.actor_id, actor.project_id, fingerprint, resp)
            return resp.model_copy(deep=True)

    def _apply_decision(self, st: _ProjectState, actor: ActorContext, rr_id: str, submission_id: str,
                        d: ReviewDecisionItem, now: datetime, *, trace_id: str, run_id: str) -> ReviewActionResult:
        rr = st.reviews[rr_id]

        def fail(code: ErrorCode, rule: str, a: ProposedAction | None = None) -> ReviewActionResult:
            if a is not None:
                self._audit(actor.project_id, actor, 'f06.review.denied', f'{code.value}:{rule}', action=a)
            return ReviewActionResult(action_id=d.action_id,
                                      decision_status=(a.status.value if a else 'UNKNOWN'), safe_error_code=code)

        if d.action_id not in rr.action_ids:
            return fail(ErrorCode.SCOPE_VIOLATION, 'F07-SCOPE-001')
        a = st.actions[d.action_id]
        if a.status != ActionStatus.PENDING_REVIEW:
            return fail(ErrorCode.APPROVAL_INVALID, 'F07-APPROVAL-001', a)
        if d.revision != a.revision or d.reviewed_payload_hash != a.payload_hash \
                or rr.payload_hashes.get(a.action_id) != a.payload_hash:
            return fail(ErrorCode.APPROVAL_INVALID, 'F07-APPROVAL-001', a)
        required = rr.required_roles_by_action[a.action_id]
        allowed, _ = self._check_approver(st, actor, a, required, now)
        if not allowed:
            return fail(ErrorCode.FORBIDDEN, 'F07-ROLE-001', a)
        if d.decision == ReviewDecision.EDIT:
            return self._apply_edit(st, actor, rr, submission_id, a, d, required, now, trace_id=trace_id,
                                    run_id=run_id, fail=fail)

        approve = d.decision == ReviewDecision.APPROVE
        approval = self._record_approval(st, actor, rr, submission_id, a, d.decision, required, now)
        new_status = ActionStatus.APPROVED if approve else ActionStatus.REJECTED
        a = a.model_copy(update={'status': new_status})
        st.actions[a.action_id] = a
        self._audit(actor.project_id, actor, 'f06.review.decision', f'{d.decision.value}->{new_status.value}', action=a,
                    before=a.payload_hash, after=a.payload_hash)
        self._emit(actor.project_id, EventType.F06_REVIEW, {
            'review_request_id': rr.review_request_id, 'batch_id': rr.batch_id, 'action_id': a.action_id,
            'reviewer_id': pseudonymize(actor.actor_id), 'decision': d.decision.value, 'payload_hash': a.payload_hash,
            'revision': a.revision,
            'waiting_duration_s': int((now - rr.issued_at).total_seconds())}, trace_id=trace_id, run_id=run_id,
            actor=actor, action_id=a.action_id, thread_id=rr.thread_id)
        if not approve:
            return ReviewActionResult(action_id=a.action_id, decision_status=new_status.value)
        return self._revalidate_and_execute(st, actor, a, approval, required, now, trace_id=trace_id, run_id=run_id)

    def _record_approval(self, st: _ProjectState, actor: ActorContext, rr: ReviewRequest, submission_id: str,
                         a: ProposedAction, decision: ReviewDecision, required: ApproverRole,
                         now: datetime) -> Approval:
        snapshot = PermissionSnapshot(
            actor_id=actor.actor_id, project_id=actor.project_id, taskmate_role=actor.taskmate_role.value,
            plane_role=actor.plane_role, required_approval_role=required,
            permissions=['sandbox:simulated'], allowed=True, checked_at=now, policy_version=POLICY_VERSION)
        approval = Approval(
            approval_id=_id('apv'), review_request_id=rr.review_request_id, submission_id=submission_id,
            action_id=a.action_id, project_id=a.project_id, operation=a.operation,
            actor_id=actor.actor_id,  # LUÔN từ server session
            decision=decision, revision=a.revision, reviewed_payload_hash=a.payload_hash, decided_at=now,
            expires_at=rr.expires_at if decision == ReviewDecision.APPROVE else None, permission_snapshot=snapshot)
        st.approvals.append(approval)
        return approval

    def _update_approval(self, st: _ProjectState, approval_id: str, **changes) -> Approval:
        for i, x in enumerate(st.approvals):
            if x.approval_id == approval_id:
                st.approvals[i] = x.model_copy(update=changes)
                return st.approvals[i]
        raise KeyError(approval_id)

    def _revalidate_and_execute(self, st: _ProjectState, actor: ActorContext, a: ProposedAction, approval: Approval,
                                required: ApproverRole, now: datetime, *, trace_id: str,
                                run_id: str) -> ReviewActionResult:
        """APPROVED → F07 revalidate → F08 (mock). Lỗi revalidate → INVALIDATED, không ghi."""
        v = st.svc.validator.revalidate(a, approval, session_project_id=actor.project_id,
                                        actor_member_id=actor.plane_member_id, actor_role=actor.taskmate_role,
                                        actor_plane_role=actor.plane_role, required=required, now=now)
        st.validations[a.action_id] = v
        self._emit_validation(actor.project_id, v, 'revalidate', trace_id=trace_id, run_id=run_id, actor=actor)
        if not v.passed:
            return self._invalidate(st, actor, a, approval, now, v.errors[0].code,
                                    'F07 revalidate: ' + '; '.join(f'{e.policy_rule_id} {e.safe_message}' for e in v.errors))
        try:
            ex = st.svc.executor.execute(a, approval, now=now)
        except ExecutionBlocked as e:
            return self._invalidate(st, actor, a, approval, now, e.code, f'Executor chặn: {e}')
        self._update_approval(st, approval.approval_id, consumed_at=now)
        status = ATTEMPT_TO_ACTION_STATUS[ex.status]
        a = a.model_copy(update={'status': status})
        st.actions[a.action_id] = a
        st.executions[a.action_id] = ex
        self._emit(actor.project_id, EventType.F08_EXECUTION, {
            'action_id': a.action_id, 'attempt_id': ex.attempt_id, 'operation': a.operation.value,
            'result': ex.status.value, 'steps': [f'{s.step}:{s.status}' for s in ex.steps],
            'plane_work_item_id': ex.plane_work_item_id,
            'readback_status': (ex.readback.confirmed if ex.readback else None),
            'reconciliation_status': ex.readback.reconciliation_status if ex.readback else None,
            'adapter': 'MOCK'}, trace_id=trace_id, run_id=run_id, actor=actor, action_id=a.action_id)
        self._audit(actor.project_id, actor, 'f08.execution', f'{ex.status.value}:{ex.plane_work_item_id or "-"}',
                    action=a, before=approval.reviewed_payload_hash,
                    after=ex.readback.observed_fingerprint if ex.readback else None)
        return ReviewActionResult(action_id=a.action_id, decision_status=status.value)

    def _invalidate(self, st: _ProjectState, actor: ActorContext, a: ProposedAction, approval: Approval,
                    now: datetime, code: ErrorCode, note: str) -> ReviewActionResult:
        self._update_approval(st, approval.approval_id, invalidated_at=now)
        a = a.model_copy(update={'status': ActionStatus.INVALIDATED})
        st.actions[a.action_id] = a
        st.notes[a.action_id] = note
        self._audit(actor.project_id, actor, 'f07.revalidate', f'INVALIDATED:{code.value}', action=a)
        return ReviewActionResult(action_id=a.action_id, decision_status=ActionStatus.INVALIDATED.value,
                                  safe_error_code=code)

    def _apply_edit(self, st: _ProjectState, actor: ActorContext, rr: ReviewRequest, submission_id: str,
                    a: ProposedAction, d: ReviewDecisionItem, required: ApproverRole, now: datetime, *,
                    trace_id: str, run_id: str, fail) -> ReviewActionResult:
        """EDIT: payload mới → revision+1, hash mới → F07 validate. Không hợp lệ → giữ nguyên bản cũ.
        Hợp lệ → Approval(EDIT) ghi hash TRƯỚC khi sửa, vô hiệu approval cũ của action, chờ duyệt lại.
        Vai trò duyệt không bao giờ giảm sau khi sửa (§6.2: không tự hạ priority/bỏ Cycle để né duyệt)."""
        new_payload = d.edited_payload
        if new_payload.operation != a.operation:
            return fail(ErrorCode.VALIDATION_FAILED, 'F07-SCHEMA-001', a)
        if new_payload.model_dump(mode='json') == a.payload.model_dump(mode='json'):
            return fail(ErrorCode.VALIDATION_FAILED, 'F07-SCHEMA-001', a)
        new_rev = a.revision + 1
        assignees = list(getattr(new_payload, 'assignee_ids', None) or [])
        rec_ids = {c.member_id for c in st.recommendations[a.action_id].recommendation.candidates} \
            if a.action_id in st.recommendations else set()
        if not assignees:
            resolution = AssignmentResolution.UNASSIGNED
        elif assignees != list(getattr(a.payload, 'assignee_ids', None) or []) and assignees[0] in rec_ids:
            resolution = AssignmentResolution.RECOMMENDED
        elif assignees == list(getattr(a.payload, 'assignee_ids', None) or []):
            resolution = a.assignment_resolution
        else:
            resolution = AssignmentResolution.EXPLICIT_RESOLVED
        candidate = a.model_copy(update={
            'payload': new_payload, 'revision': new_rev, 'assignment_resolution': resolution,
            'payload_hash': compute_payload_hash(action_id=a.action_id, project_id=a.project_id, operation=a.operation,
                                                 revision=new_rev, payload=new_payload),
            'status': ActionStatus.DRAFT})
        v = st.svc.validator.validate_proposal(candidate, session_project_id=actor.project_id, now=now)
        self._emit_validation(actor.project_id, v, 'edit', trace_id=trace_id, run_id=run_id, actor=actor)
        if not v.passed:
            st.notes[a.action_id] = 'Bản sửa bị F07 từ chối: ' + '; '.join(
                f'{e.policy_rule_id} {e.safe_message}' for e in v.errors)
            return fail(v.errors[0].code, v.errors[0].policy_rule_id or 'F07', a)

        self._record_approval(st, actor, rr, submission_id, a, ReviewDecision.EDIT, required, now)
        for x in list(st.approvals):
            if x.action_id == a.action_id and x.decision == ReviewDecision.APPROVE and x.consumed_at is None \
                    and x.invalidated_at is None:
                self._update_approval(st, x.approval_id, invalidated_at=now)
        computed, reasons = st.svc.validator.required_role(candidate, requester_member_id=st.requesters.get(a.action_id),
                                                           now=now)
        new_required = stricter(st.sticky_roles.get(a.action_id, required), computed)
        st.sticky_roles[a.action_id] = new_required
        st.role_reasons[a.action_id] = reasons if computed == new_required else \
            [*reasons, 'giữ mức duyệt trước khi sửa (§6.2)']
        edited = candidate.model_copy(update={'status': ActionStatus.PENDING_REVIEW})
        st.actions[a.action_id] = edited
        st.validations[a.action_id] = v
        st.notes.pop(a.action_id, None)
        st.reviews[rr.review_request_id] = rr.model_copy(update={
            'payload_hashes': {**rr.payload_hashes, a.action_id: edited.payload_hash},
            'required_roles_by_action': {**rr.required_roles_by_action, a.action_id: new_required}})
        self._audit(actor.project_id, actor, 'f06.review.edit', f'EDIT:rev{a.revision}->rev{new_rev}', action=edited,
                    before=a.payload_hash, after=edited.payload_hash)
        self._emit(actor.project_id, EventType.F06_REVIEW, {
            'review_request_id': rr.review_request_id, 'action_id': a.action_id, 'reviewer_id': pseudonymize(actor.actor_id),
            'decision': 'EDIT', 'payload_hash': edited.payload_hash, 'revision': new_rev}, trace_id=trace_id,
            run_id=run_id, actor=actor, action_id=a.action_id, thread_id=rr.thread_id)
        return ReviewActionResult(action_id=a.action_id, decision_status=ActionStatus.PENDING_REVIEW.value)

    # ------------------------------------------------------------------ Result

    def get_result_view(self, token: str | None) -> ResultView:
        actor, _ = self._ctx(token)
        now = _now()
        with self._lock:
            st = self._state[actor.project_id]
            self._expire_if_needed(st, now)
            ordered = sorted(st.actions.values(), key=lambda a: (a.created_at, a.action_id))
            views = [self._action_view(st, actor, a, now) for a in ordered]
            counts = Counter(v.action.status.value for v in views)
            batches = []
            for rr in st.reviews.values():
                c = Counter(st.actions[aid].status.value for aid in rr.action_ids)
                batches.append((rr.batch_id or rr.review_request_id, dict(c)))
            audit = [e.model_copy(deep=True) for e in self._audit_log[actor.project_id]]
            trace = self._traces.events_for_project(actor.project_id, MAX_TRACE)
            reader = st.svc.store.reader()
            writes = [(aid, w) for aid, wid in st.svc.store.client_refs.items()
                      if (w := reader.get_work_item(actor.project_id, wid)) is not None]
        return ResultView(actor=actor, actions=views, status_counts=dict(counts), audit_events=audit,
                          trace_events=trace, batch_summaries=batches, plane_writes=writes)

    # ------------------------------------------------------------------ Work Items (READ-only)

    def get_work_items_view(self, token: str | None) -> WorkItemsView:
        """Đọc Work Item / member / cycle / label của project trong phiên qua adapter READ của Plane MOCK.

        Chỉ đọc: không có đường ghi nào ở đây. Mọi thay đổi Work Item phải là ProposedAction đi qua
        F07 → F06 → F07 → F08 (UI không gọi writer)."""
        actor, _ = self._ctx(token)
        return self._work_items_view(actor)

    def _work_items_view(self, actor: ActorContext) -> WorkItemsView:
        pid = actor.project_id
        with self._lock:
            store = self._state[pid].svc.store
            reader = store.reader()
            items = reader.search_work_items(pid)
            members = reader.list_members(pid)
            cycles = reader.list_cycles(pid)
            labels = reader.list_labels(pid)
            states = [(s.id, s.name) for s in store.states]
            done = frozenset(store.done_state_ids)
            created = {wid: aid for aid, wid in store.client_refs.items()}
        pages = (items, members, cycles, labels)
        return WorkItemsView(
            actor=actor, items=list(items.items), states=states, done_state_ids=done,
            members={m.member_id: m.preferred_name for m in members.items},
            assignable_members=[(m.member_id, m.preferred_name) for m in members.items
                                if m.status == 'active' and m.eligible],
            cycles=[(c.id, c.name) for c in cycles.items], labels={x.id: x.name for x in labels.items},
            read_complete=all(p.complete for p in pages), provenance=items.provenance or '—',
            fetched_at=items.fetched_at, created_by_action=created)

    def project_overview_views(self, token: str | None, *,
                               current_view: WorkItemsView | None = None) -> list[WorkItemsView]:
        current_actor, _ = self._ctx(token)
        configured_actor = self._actors.get(current_actor.actor_id)
        if configured_actor is None:
            return []
        views = []
        for project_id in self._projects:
            if project_id == current_actor.project_id and current_view is not None:
                views.append(current_view)
                continue
            membership = configured_actor.membership(project_id)
            member = self._members.get((project_id, membership.member_id)) if membership else None
            if membership is None or member is None or member.status != 'active':
               continue
            project = self._projects[project_id]
            actor = ActorContext(actor_id=configured_actor.actor_id, display_name=configured_actor.display_name,
                                project_id=project_id, project_name=project.name,
                                plane_member_id=member.member_id, taskmate_role=membership.taskmate_role,
                                plane_role=member.role)
            views.append(self._work_items_view(actor))
        return views

    # ------------------------------------------------------------------ Trace Viewer

    def list_traces(self, token: str | None, limit: int = 50) -> list[TraceSummary]:
        """Các trace của project trong phiên (mới nhất trước). Không đọc chéo project."""
        actor, _ = self._ctx(token)
        return self._traces.list_traces(actor.project_id, limit)

    def get_trace_view(self, token: str | None, trace_id: str) -> TraceView:
        """Đọc trace_events theo trace_id → các phần: tool decisions, F03 evidence, F07, HITL, F08."""
        actor, _ = self._ctx(token)
        trace_id = (trace_id or '').strip()
        events = self._traces.get_trace(actor.project_id, trace_id) if trace_id else []
        if not events:
            # Không phân biệt "không tồn tại" và "thuộc project khác".
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy trace trong project của phiên hiện tại.')
        with self._lock:
            reader = self._state[actor.project_id].svc.store.reader()

        def title(wid: str) -> str | None:
            w = reader.get_work_item(actor.project_id, wid)
            return w.title if w else None
        return build_trace_view(trace_id, summarize(trace_id, events), events,
                                member_name=lambda m: self.member_name(actor.project_id, m) if m else '—',
                                work_item_title=title)

    def trace_for_action(self, token: str | None, action_id: str) -> str | None:
        actor, _ = self._ctx(token)
        with self._lock:
            tid = self._state[actor.project_id].trace_of_action.get(action_id)
        if tid:
            return tid
        ids = self._traces.trace_ids_for_action(actor.project_id, action_id)
        return ids[-1] if ids else None

    # ------------------------------------------------------------------ reset

    def describe_reset(self, token: str | None) -> ResetScope:
        actor, rec = self._ctx(token)
        others = self._sessions.count_active(actor.project_id, exclude_session_id=rec.session_id)
        allowed = can_reset_sandbox(actor)
        reason = ('Bạn có quyền reset sandbox của project này.' if allowed else
                  'Chỉ OWNER/AUTHORIZED_ROLE được reset vì reset ảnh hưởng mọi phiên đang mở project này.')
        with self._lock:
            epoch = self._state[actor.project_id].epoch
        return ResetScope(project_id=actor.project_id, allowed=allowed, reason=reason,
                          other_active_sessions=others, epoch=epoch)

    def reset_project(self, token: str | None) -> ResetScope:
        """Đưa sandbox của project HIỆN TẠI về trạng thái mock ban đầu.

        Phạm vi:
        - CÓ reset (chung cho mọi phiên của project): actions (cả đề xuất tạo từ chat), batches, reviews,
          approvals, kết quả F07/F03/F08 và dữ liệu Plane mock (Work Item do Executor mock tạo bị xóa). Review
          mẫu được phát hành lại với review_request_id mới; ID cũ bị đánh dấu retired => form cũ ở phiên khác
          nhận STALE_STATE.
        - KHÔNG reset: phiên đăng nhập và chat của từng phiên, project khác, audit log và trace (append-only,
          ghi thêm sự kiện demo.reset), sổ submission_id (gửi lại request cũ vẫn chỉ nhận ALREADY_PROCESSED,
          không áp dụng lại vào review mới).
        - Quyền: chỉ OWNER/AUTHORIZED_ROLE (FORBIDDEN với MEMBER).
        """
        actor, rec = self._ctx(token)
        if not can_reset_sandbox(actor):
            with self._lock:
                self._audit(actor.project_id, actor, 'demo.reset', 'DENIED:FORBIDDEN')
            raise BackendError(ErrorCode.FORBIDDEN,
                               'Chỉ OWNER/AUTHORIZED_ROLE được reset sandbox (reset ảnh hưởng mọi phiên của project).')
        others = self._sessions.count_active(actor.project_id, exclude_session_id=rec.session_id)
        with self._lock:
            old = self._state[actor.project_id]
            new = self._fresh_state(actor.project_id, epoch=old.epoch + 1)
            new.retired_review_ids = old.retired_review_ids | set(old.reviews)
            self._state[actor.project_id] = new
            self._audit(actor.project_id, actor, 'demo.reset', f'OK:epoch={new.epoch};other_sessions={others}')
        return ResetScope(project_id=actor.project_id, allowed=True, reason='Đã reset.',
                          other_active_sessions=others, epoch=new.epoch)
