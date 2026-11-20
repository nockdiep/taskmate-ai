"""Backend demo cho Streamlit: phiên sandbox + đọc proposal/review từ mock + nhận quyết định (mock F06).

Ranh giới tin cậy (File 02 §1, File 01 §2):
- Mọi hàm sau đăng nhập chỉ nhận `session_token`; actor được tra lại từ server session.
- Body quyết định là ReviewDecisionInput (extra=forbid, không có actor_id). Gửi kèm actor_id => VALIDATION_FAILED.
- Không có Plane WRITE, không có F07 thật, không có LangGraph resume: chỉ mô phỏng để demo luồng UI.

Đây KHÔNG phải xác thực/RBAC production. Kiểm tra vai trò ở đây chỉ để demo hiển thị
"ai được duyệt"; quyết định hợp lệ thật thuộc F07 + F06 (Nhánh 4 + 5) ở các nhiệm vụ sau.
"""
from __future__ import annotations

import threading
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError

from shared.errors import default_retryable
from shared.hashing import canonical_json, sha256_hex
from shared.models import (
    ActionStatus,
    Approval,
    ApproverRole,
    AuditEvent,
    ContractError,
    ErrorCode,
    MemberSummary,
    PermissionSnapshot,
    ProjectSummary,
    ProposalBatch,
    ProposedAction,
    ReviewActionResult,
    ReviewDecision,
    ReviewDecisionInput,
    ReviewDecisionResponse,
    ReviewRequest,
    REVIEW_TTL,
    is_due_date_in_past,
)

from .fixtures import DemoFixture, load_fixture
from .session import ActorContext, SandboxSessionStore

POLICY_VERSION = 'ui-sandbox-demo-0'
MAX_CHAT_CHARS = 2000
# Quyền Plane tối thiểu để thao tác (guest không được). Mapping thật xác nhận sau API Gate.
PLANE_ROLES_CAN_WRITE = frozenset({'admin', 'member'})
# §6.2: việc cần Owner thì Owner hoặc role có thẩm quyền đều đạt.
_ELEVATED = frozenset({ApproverRole.OWNER, ApproverRole.AUTHORIZED_ROLE})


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


def can_reset_sandbox(actor: ActorContext) -> bool:
    """Chỉ OWNER/AUTHORIZED_ROLE của project được reset sandbox (reset ảnh hưởng mọi phiên của project)."""
    return actor.taskmate_role in _ELEVATED


def role_satisfies(actor: ActorContext, required: ApproverRole) -> tuple[bool, str]:
    """Demo policy: TaskMate role ∩ Plane role. KHÔNG thay thế F07-ROLE-001."""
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
class ActionView:
    action: ProposedAction
    required_role: ApproverRole
    role_ok: bool          # actor hiện tại đủ vai trò (demo policy)
    can_decide: bool       # role_ok và action còn PENDING_REVIEW
    permission_note: str
    assignee_names: list[str]
    due_date_in_past: bool
    approvals: list[Approval]


@dataclass(frozen=True)
class ReviewView:
    actor: ActorContext
    review: ReviewRequest | None
    batch: ProposalBatch | None
    actions: list[ActionView]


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


# ----------------------------------------------------------------------------- trạng thái sandbox

@dataclass
class _ProjectState:
    """Trạng thái sandbox của MỘT project, DÙNG CHUNG cho mọi phiên đăng nhập vào project đó.

    Đây là thiết kế chủ đích: demo nhiều vai trò cần Member và Owner (hai phiên/tab khác nhau) cùng nhìn
    thấy một proposal — Member thấy PENDING_REVIEW, Owner duyệt, Member thấy APPROVED — giống server thật,
    nơi proposal thuộc về project chứ không thuộc về phiên. Dữ liệu theo phiên (chat) nằm ở SessionRecord.
    """
    actions: dict[str, ProposedAction]
    batches: dict[str, ProposalBatch]
    reviews: dict[str, ReviewRequest]
    approvals: list[Approval] = field(default_factory=list)
    epoch: int = 0                                         # tăng sau mỗi lần reset
    retired_review_ids: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class _Submission:
    actor_id: str
    project_id: str
    fingerprint: str
    response: ReviewDecisionResponse


class DemoBackend:
    def __init__(self, fixture: DemoFixture, sessions: SandboxSessionStore | None = None) -> None:
        self._fx = fixture
        self._sessions = sessions or SandboxSessionStore()
        self._lock = threading.RLock()
        self._projects = {p.project_id: p for p in fixture.projects}
        self._members: dict[tuple[str, str], MemberSummary] = {(m.project_id, m.member_id): m for m in fixture.members}
        self._actors = {a.actor_id: a for a in fixture.demo_actors}
        self._state: dict[str, _ProjectState] = {pid: self._fresh_state(pid) for pid in self._projects}
        # Audit và sổ submission nằm NGOÀI _ProjectState để reset không xóa được:
        # audit là bản ghi bền (D24), sổ submission chặn replay request cũ sau reset.
        self._audit_log: dict[str, list[AuditEvent]] = {pid: [] for pid in self._projects}
        self._submissions: dict[str, _Submission] = {}

    @classmethod
    def from_fixture(cls, path=None) -> 'DemoBackend':
        return cls(load_fixture(path) if path else load_fixture())

    # ------------------------------------------------------------------ nội bộ

    def _fresh_state(self, project_id: str, now: datetime | None = None, epoch: int = 0) -> _ProjectState:
        """Sao chép mock cho project. ReviewRequest được 'phát hành lại' tại thời điểm tạo sandbox để
        thời hạn 24h (D20) luôn còn hiệu lực khi demo; hash/revision giữ nguyên.

        Từ epoch 1 trở đi (sau reset), review_request_id có hậu tố '-e{epoch}' để form cũ đang mở ở phiên
        khác không thể gửi quyết định vào review mới."""
        now = now or _now()
        actions = {a.action_id: a.model_copy(deep=True) for a in self._fx.proposed_actions if a.project_id == project_id}
        batches = {b.batch_id: b.model_copy(deep=True) for b in self._fx.proposal_batches if b.project_id == project_id}
        reviews: dict[str, ReviewRequest] = {}
        for rr in self._fx.review_requests:
            if rr.action_ids and all(aid in actions for aid in rr.action_ids):
                rid = rr.review_request_id if epoch == 0 else f'{rr.review_request_id}-e{epoch}'
                reviews[rid] = rr.model_copy(update={'review_request_id': rid, 'issued_at': now,
                                                     'expires_at': now + REVIEW_TTL})
        return _ProjectState(actions=actions, batches=batches, reviews=reviews, epoch=epoch)

    def _ctx(self, token: str | None) -> tuple[ActorContext, Any]:
        rec = self._sessions.get(token)
        if rec is None:
            raise BackendError(ErrorCode.AUTH_FAILED, 'Phiên không hợp lệ hoặc đã hết hạn. Hãy chọn lại actor.')
        return rec.actor, rec

    def _audit(self, project_id: str, actor: ActorContext, event_type: str, result: str, *,
               action: ProposedAction | None = None, before: str | None = None, after: str | None = None) -> None:
        self._audit_log[project_id].append(AuditEvent(
            audit_id=_id('aud'), event_id=_id('evt'), action_id=action.action_id if action else None,
            revision=action.revision if action else None, actor_ref=actor.actor_id, event_type=event_type,
            before_fingerprint=before, after_fingerprint=after, result=result, occurred_at=_now()))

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

    def _action_view(self, st: _ProjectState, actor: ActorContext, a: ProposedAction, now: datetime) -> ActionView:
        required = self._required_role(st, a.action_id)
        ok, note = role_satisfies(actor, required)
        assignees = getattr(a.payload, 'assignee_ids', None) or []
        names = [self.member_name(a.project_id, m) for m in assignees]
        due = getattr(a.payload, 'due_date', None)
        return ActionView(
            action=a.model_copy(deep=True), required_role=required, role_ok=ok,
            can_decide=ok and a.status == ActionStatus.PENDING_REVIEW, permission_note=note,
            assignee_names=names, due_date_in_past=bool(due and is_due_date_in_past(due, now=now)),
            approvals=[x.model_copy(deep=True) for x in st.approvals if x.action_id == a.action_id])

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

    # ------------------------------------------------------------------ sau đăng nhập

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
        return m.display_name if m else f'(không rõ: {member_id})'

    def get_chat(self, token: str | None) -> list[dict]:
        _, rec = self._ctx(token)
        return [dict(m) for m in rec.chat]

    def send_chat(self, token: str | None, text: str) -> str:
        """Agent giả: không gọi LLM, không tạo proposal mới; chỉ trả lời theo trạng thái sandbox."""
        actor, rec = self._ctx(token)
        text = (text or '').strip()
        if not text:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Tin nhắn trống.')
        text = text[:MAX_CHAT_CHARS]
        with self._lock:
            st = self._state[actor.project_id]
            self._expire_if_needed(st, _now())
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
            reply = '[Agent mock] Project này không có đề xuất nào. (Skeleton chưa nối Agent/LLM nên không tạo đề xuất mới.)'
        rec.chat.append({'role': 'USER', 'content': text})
        rec.chat.append({'role': 'ASSISTANT', 'content': reply})
        return reply

    def get_review_view(self, token: str | None) -> ReviewView:
        actor, _ = self._ctx(token)
        now = _now()
        with self._lock:
            st = self._state[actor.project_id]
            self._expire_if_needed(st, now)
            # Ưu tiên review đang PENDING; nếu không có thì review gần nhất (để xem trạng thái đã xong).
            reviews = sorted(st.reviews.values(), key=lambda r: (r.status != 'PENDING', -r.issued_at.timestamp()))
            rr = reviews[0] if reviews else None
            if rr is None:
                return ReviewView(actor=actor, review=None, batch=None, actions=[])
            actions = [self._action_view(st, actor, st.actions[aid], now) for aid in rr.action_ids]
            batch = st.batches.get(rr.batch_id) if rr.batch_id else None
            return ReviewView(actor=actor, review=rr.model_copy(deep=True),
                              batch=batch.model_copy(deep=True) if batch else None, actions=actions)

    def submit_review_decisions(self, token: str | None, body: ReviewDecisionInput | dict) -> ReviewDecisionResponse:
        """Mock POST /reviews/{id}/decisions. Actor lấy từ session; body không được chứa actor_id."""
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

            results: list[ReviewActionResult] = []
            for d in inp.decisions:
                results.append(self._apply_decision(st, actor, rr, inp.submission_id, d, now))

            if all(st.actions[aid].status != ActionStatus.PENDING_REVIEW for aid in rr.action_ids):
                st.reviews[rr.review_request_id] = rr.model_copy(update={'status': 'COMPLETED'})

            accepted = [r for r in results if r.safe_error_code is None]
            resp = ReviewDecisionResponse(
                submission_id=inp.submission_id, review_request_id=rr.review_request_id,
                status='ACCEPTED' if accepted else 'REJECTED', action_results=results,
                # Skeleton chưa nối LangGraph: không bao giờ báo RESUMED.
                resume_status='WAITING')
            self._submissions[inp.submission_id] = _Submission(actor.actor_id, actor.project_id, fingerprint, resp)
            return resp.model_copy(deep=True)

    def _apply_decision(self, st: _ProjectState, actor: ActorContext, rr: ReviewRequest, submission_id: str,
                        d, now: datetime) -> ReviewActionResult:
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
        if d.decision == ReviewDecision.EDIT:
            # EDIT (tăng revision, vô hiệu approval cũ) làm ở nhiệm vụ F06 tiếp theo.
            return fail(ErrorCode.VALIDATION_FAILED, 'F07-SCHEMA-001', a)
        required = rr.required_roles_by_action[a.action_id]
        allowed, _ = role_satisfies(actor, required)
        if not allowed:
            return fail(ErrorCode.FORBIDDEN, 'F07-ROLE-001', a)

        snapshot = PermissionSnapshot(
            actor_id=actor.actor_id, project_id=actor.project_id, taskmate_role=actor.taskmate_role.value,
            plane_role=actor.plane_role, required_approval_role=required,
            permissions=['sandbox:simulated'], allowed=True, checked_at=now, policy_version=POLICY_VERSION)
        approve = d.decision == ReviewDecision.APPROVE
        st.approvals.append(Approval(
            approval_id=_id('apv'), review_request_id=rr.review_request_id, submission_id=submission_id,
            action_id=a.action_id, project_id=a.project_id, operation=a.operation,
            actor_id=actor.actor_id,  # LUÔN từ server session
            decision=d.decision, revision=a.revision, reviewed_payload_hash=a.payload_hash, decided_at=now,
            expires_at=rr.expires_at if approve else None, permission_snapshot=snapshot))
        new_status = ActionStatus.APPROVED if approve else ActionStatus.REJECTED
        st.actions[a.action_id] = a.model_copy(update={'status': new_status})
        self._audit(actor.project_id, actor, 'f06.review.decision', f'{d.decision.value}->{new_status.value}', action=a,
                    before=a.payload_hash, after=a.payload_hash)
        return ReviewActionResult(action_id=a.action_id, decision_status=new_status.value)

    def get_result_view(self, token: str | None) -> ResultView:
        actor, _ = self._ctx(token)
        now = _now()
        with self._lock:
            st = self._state[actor.project_id]
            self._expire_if_needed(st, now)
            views = [self._action_view(st, actor, a, now) for a in st.actions.values()]
            counts = Counter(v.action.status.value for v in views)
            audit = [e.model_copy(deep=True) for e in self._audit_log[actor.project_id]]
        return ResultView(actor=actor, actions=views, status_counts=dict(counts), audit_events=audit)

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
        - CÓ reset (chung cho mọi phiên của project): actions, batches, reviews, approvals. Review được phát
          hành lại với review_request_id mới; ID cũ bị đánh dấu retired => form cũ ở phiên khác nhận STALE_STATE.
        - KHÔNG reset: phiên đăng nhập và chat của từng phiên, project khác, audit log (append-only, ghi thêm
          sự kiện demo.reset), sổ submission_id (gửi lại request cũ vẫn chỉ nhận ALREADY_PROCESSED, không áp
          dụng lại vào review mới).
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
