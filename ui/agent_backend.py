"""Backend facade cho UI Streamlit chạy trên Agent runtime THẬT (runtime.build_runtime → AgentRunner LangGraph).

Cùng API (duck-typed) với ui.demo_backend.DemoBackend mà ui/views đang gọi, nhưng mọi xử lý đi qua:
    Agent LangGraph → Plane READ → F07 validate_proposal → F06 SQLiteReviewService (interrupt PENDING_REVIEW)
    → POST quyết định (runner.submit_review) → [F07 revalidate → F08 nếu được tiêm] → trace/audit observability.

Ranh giới (SPEC §6.1, §7; Contracts §5–§7, §12; D05; G07):
- KHÔNG import executor/ và KHÔNG dùng ui/services/mock_* thay cho Agent: process UI/backend không giữ Plane WRITE
  credential. F08 chạy ở process riêng; kênh gọi backend ↔ F08 chưa có hợp đồng → mặc định NOT WIRED: approval hợp lệ
  dừng ở APPROVED (đã duyệt, chưa thực thi), không ghi Plane.
- Actor chỉ lấy từ server session (token opaque → ActorContext); body quyết định parse bằng ReviewDecisionInput
  (extra=forbid → client chèn actor_id bị từ chối). ReviewerContext dựng phía server (Runtime.reviewer: vai trò
  TaskMate từ danh bạ phiên ∩ vai trò Plane đọc lại).
- Không có LLM_API_KEY → LLM "không khả dụng" thật: graph dừng LLM_UNAVAILABLE (không có Agent giả trả lời thay).
- Đăng nhập vẫn là GIẢ LẬP (chọn actor trong danh bạ cấu hình) — chưa có hợp đồng xác thực/IdP.

Điểm chưa có hợp đồng UI ↔ backend (ánh xạ tối thiểu, xem MAPPING_NOTES): lịch sử chat, câu hỏi làm rõ dạng lựa
chọn, nhóm trạng thái Done của Plane, reset sandbox, danh sách thread theo project (in-memory).
"""
from __future__ import annotations

import json
import os
import threading
import uuid
from collections import Counter
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from agent.hitl import reviewer_allowed
from agent.ports import LLMUnavailableError, UserReply
from agent.runner import ThreadBusyError
from agent.state import AgentGraphState
from runtime import Runtime, StaticSessionDirectory, build_runtime
from runtime.wiring import PlaneReadSnapshotBridge
from shared.models import (
    ActionStatus,
    ApproverRole,
    ErrorCode,
    StopReason,
    EventEnvelope,
    ProjectSummary,
    ReviewDecisionInput,
    ReviewDecisionResponse,
    WaitState,
    is_due_date_in_past,
)
from ui.demo_backend.service import (
    ActionView,
    BackendError,
    ClarificationView,
    EditOptions,
    LoginOption,
    ResetScope,
    ResultView,
    ReviewGroup,
    ReviewView,
    WorkItemsView,
)
from ui.demo_backend.session import ActorContext, SandboxSessionStore
from ui.demo_backend.trace_view import TraceView, build_trace_view
from ui.services.trace_store import TraceSummary, summarize

MAX_CHAT_CHARS = 2000
MAX_MEETING_CHARS = 20000   # giới hạn kỹ thuật của UI (không có trong SPEC); vượt → từ chối, không cắt bằng chứng
MAPPING_NOTES = {
    'chat_history': 'Chưa có contract lưu lịch sử chat: facade giữ transcript theo phiên (in-memory).',
    'clarification': 'Agent hỏi lại bằng văn bản tự do (Clarification.question), không có lựa chọn → UI nhập câu trả lời.',
    'done_states': 'PlaneRef không có nhóm trạng thái → không xác định được trạng thái "đã đóng".',
    'reset': 'Không có contract reset runtime thật → reset sandbox bị tắt ở chế độ Agent.',
    'thread_index': 'Danh sách thread theo project giữ in-memory (checkpoint LangGraph vẫn bền trên SQLite).',
    'f08': 'Kênh backend ↔ process F08 chưa có hợp đồng (G07) → approval dừng ở APPROVED.',
    'f02_sources': 'Văn bản biên bản F02 giữ server-side in-memory cho F07 MEETING_SPAN; restart → gửi lại biên bản.',
    'f01': 'F01 Goal-to-Work chưa có trong Agent (không có route/logic KEEP/PARTIAL/CREATE) → BLOCKED.',
}


class UnavailableLLM:
    """LLMPort khi chưa cấu hình LLM_API_KEY: mọi lời gọi ném LLMUnavailableError → graph dừng LLM_UNAVAILABLE.
    Không sinh quyết định/trích xuất giả."""
    model_version = 'unconfigured'

    def _fail(self, *_: Any, **__: Any):
        raise LLMUnavailableError('LLM_API_KEY chưa được cấu hình')

    route = extract_f05 = extract_f02 = _fail


@dataclass(frozen=True)
class AgentActor:
    """Danh bạ phiên phía server (đăng nhập giả lập): tài khoản TaskMate ↔ Plane member + vai trò TaskMate."""
    actor_id: str
    display_name: str
    project_id: str
    plane_member_id: str
    taskmate_role: ApproverRole


@dataclass
class _Thread:
    thread_id: str
    project_id: str
    session_user_id: str
    session_id: str
    created_at: datetime
    trace_ids: list[str] = field(default_factory=list)


@dataclass
class _Session:
    chat: list[dict] = field(default_factory=list)
    current_thread: str | None = None
    processing_chat: bool = False


class AgentBackend:
    """Facade UI → Agent runtime thật. Một instance cho cả process Streamlit (st.cache_resource)."""
    mode = 'agent'

    def __init__(self, runtime: Runtime, actors: list[AgentActor], *, project_names: dict[str, str] | None = None,
                 llm_configured: bool = True, plane_live: bool = False, exit_stack: ExitStack | None = None):
        if not actors:
            raise ValueError('cần ít nhất một actor trong danh bạ phiên')
        self.runtime = runtime
        self._actors = {a.actor_id: a for a in actors}
        self._project_names = dict(project_names or {})
        self._sessions = SandboxSessionStore()
        self._ui: dict[str, _Session] = {}
        self._threads: dict[str, _Thread] = {}
        self._lock = threading.RLock()
        self._exit = exit_stack
        self.llm_configured = llm_configured
        self.plane_live = plane_live

    # ------------------------------------------------------------------ dựng từ môi trường

    @classmethod
    def from_env(cls) -> 'AgentBackend':
        """TASKMATE_UI_DATA_DIR (mặc định ./data/ui_agent), LLM_API_KEY (thiếu → LLM_UNAVAILABLE thật),
        TASKMATE_PLANE_MODE=mock|live (live cần PLANE_* + TASKMATE_PLANE_PROJECT_IDS — NOT VERIFIED),
        TASKMATE_UI_ACTORS_FILE (JSON danh bạ phiên; thiếu → danh bạ sandbox của Plane mock)."""
        data_dir = Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent')
        llm_configured = bool(os.getenv('LLM_API_KEY'))
        if llm_configured:
            from agent.llm_anthropic import AnthropicLLM
            llm: Any = AnthropicLLM.from_settings()
        else:
            llm = UnavailableLLM()
        stack = ExitStack()
        plane = None
        plane_live = (os.getenv('TASKMATE_PLANE_MODE') or 'mock').lower() == 'live'
        if plane_live:
            from plane.mcp_read_adapter import PlaneMCPReadAdapter
            ids = [p for p in (os.getenv('TASKMATE_PLANE_PROJECT_IDS') or '').split(',') if p.strip()]
            if not ids:
                raise ValueError('TASKMATE_PLANE_MODE=live cần TASKMATE_PLANE_PROJECT_IDS')
            plane = stack.enter_context(PlaneMCPReadAdapter.connect(allowed_project_ids=ids))
        actors, names = _load_actors(os.getenv('TASKMATE_UI_ACTORS_FILE'))
        sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in actors})
        rt = build_runtime(data_dir=data_dir, llm=llm, sessions=sessions, plane=plane)
        return cls(rt, actors, project_names=names, llm_configured=llm_configured, plane_live=plane_live,
                   exit_stack=stack)

    def close(self) -> None:
        self.runtime.close()
        if self._exit is not None:
            self._exit.close()

    def wiring_info(self) -> dict[str, str]:
        info = dict(self.runtime.wiring)
        info['ui_backend'] = 'AgentBackend (runtime thật)'
        info['llm'] = info.get('llm', '?') if self.llm_configured else 'NOT CONFIGURED (LLM_API_KEY) → LLM_UNAVAILABLE'
        info['plane_read'] = ('LIVE (PlaneMCPReadAdapter, NOT VERIFIED)' if self.plane_live
                              else info.get('plane_read', 'MOCK'))
        info['plane_write'] = 'NOT WIRED trong process UI (G07)'
        info['f02'] = 'REAL qua runtime.start_meeting (F07 meeting_sources); UI: chế độ F02 · Meeting-to-Work'
        info['f01'] = 'NOT IMPLEMENTED trong Agent → BLOCKED'
        return info

    # ------------------------------------------------------------------ phiên

    def _ctx(self, token: str | None) -> tuple[ActorContext, Any, _Session]:
        rec = self._sessions.get(token)
        if rec is None:
            raise BackendError(ErrorCode.AUTH_FAILED, 'Phiên không hợp lệ hoặc đã hết hạn. Hãy chọn lại actor.')
        with self._lock:
            ui = self._ui.setdefault(rec.session_id, _Session())
        return rec.actor, rec, ui

    def list_login_options(self) -> list[LoginOption]:
        now = datetime.now(timezone.utc)
        by_project: dict[str, list[tuple[str, str, ApproverRole]]] = {}
        for a in self._actors.values():
            by_project.setdefault(a.project_id, []).append((a.actor_id, a.display_name, a.taskmate_role))
        return [LoginOption(project=ProjectSummary(project_id=pid, name=self._project_name(pid),
                                                   provenance='ui-agent-directory', fetched_at=now), actors=actors)
                for pid, actors in by_project.items()]

    def _project_name(self, project_id: str) -> str:
        return self._project_names.get(project_id) or project_id

    def login_sandbox(self, actor_id: str, project_id: str) -> str:
        """Đăng nhập GIẢ LẬP: điểm duy nhất nhận actor_id từ UI, chỉ để chọn danh tính trong danh bạ phía server."""
        a = self._actors.get(actor_id)
        if a is None or a.project_id != project_id:
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy actor trong project của danh bạ.')
        role = PlaneReadSnapshotBridge(self.runtime.plane, project_id).plane_role_of(a.plane_member_id)
        ctx = ActorContext(actor_id=a.actor_id, display_name=a.display_name, project_id=project_id,
                           project_name=self._project_name(project_id), plane_member_id=a.plane_member_id,
                           taskmate_role=a.taskmate_role, plane_role=role or 'unknown')
        token, _ = self._sessions.create(ctx)
        return token

    def whoami(self, token: str | None) -> ActorContext:
        return self._ctx(token)[0]

    def logout(self, token: str | None) -> None:
        self._sessions.revoke(token)

    def member_name(self, project_id: str, member_id: str) -> str:
        page = PlaneReadSnapshotBridge(self.runtime.plane, project_id).list_members()
        return next((m.display_name for m in page.items if m.member_id == member_id), f'(không rõ: {member_id})')

    # ------------------------------------------------------------------ thread / state

    def _state(self, thread_id: str) -> AgentGraphState | None:
        snap = self.runtime.runner.graph.get_state(self.runtime.runner._config(thread_id))
        return AgentGraphState.model_validate(snap.values) if snap.values else None

    def _project_threads(self, project_id: str) -> list[tuple[_Thread, AgentGraphState]]:
        with self._lock:
            threads = [t for t in self._threads.values() if t.project_id == project_id]
        out = []
        for t in sorted(threads, key=lambda t: t.created_at):
            st = self._state(t.thread_id)
            if st is not None:
                if st.trace_id not in t.trace_ids:
                    t.trace_ids.append(st.trace_id)
                out.append((t, st))
        return out

    # ------------------------------------------------------------------ chat → Agent

    def get_chat(self, token: str | None) -> list[dict]:
        return [dict(m) for m in self._ctx(token)[2].chat]

    def get_pending_clarification(self, token: str | None) -> ClarificationView | None:
        _, _, ui = self._ctx(token)
        st = self._state(ui.current_thread) if ui.current_thread else None
        if st is None or st.wait_state != WaitState.WAIT_USER or st.clarification is None:
            return None
        return ClarificationView(question=st.clarification.question, options=[], kind='AGENT_QUESTION')

    def send_chat(self, token: str | None, text: str) -> str:
        actor, rec, ui = self._ctx(token)
        text = (text or '').strip()[:MAX_CHAT_CHARS]
        if not text:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Tin nhắn trống.')
        self._begin_turn(ui, text)
        try:
            current = self._state(ui.current_thread) if ui.current_thread else None
            if current is not None and current.wait_state == WaitState.WAIT_USER and current.pending_clarification_id:
                res = self.runtime.runner.resume_user_reply(
                    thread_id=current.thread_id, session_user_id=actor.actor_id,
                    reply=UserReply(clarification_id=current.pending_clarification_id, reply_id=str(uuid.uuid4()),
                                    text=text, received_at=datetime.now(timezone.utc)))
                if res.status != 'RESUMED' or res.state is None:
                    raise BackendError(ErrorCode.VALIDATION_FAILED, f'Không tiếp tục được hội thoại ({res.reason}).')
                state = res.state
            else:
                thread_id = f'ui-{uuid.uuid4().hex}'
                with self._lock:
                    self._threads[thread_id] = _Thread(thread_id, actor.project_id, actor.actor_id, rec.session_id,
                                                       datetime.now(timezone.utc))
                ui.current_thread = thread_id
                state = self.runtime.runner.start_turn(
                    thread_id=thread_id, session_user_id=actor.actor_id, user_request=text,
                    project_id=actor.project_id, session_member_id=actor.plane_member_id)
            reply = describe_state(state)
            with self._lock:
                ui.chat.append({'role': 'ASSISTANT', 'content': reply})
            return reply
        except ThreadBusyError as exc:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Hội thoại đang chờ xử lý, thử lại sau.') from exc
        finally:
            with self._lock:
                ui.processing_chat = False

    def _begin_turn(self, ui: '_Session', transcript_text: str) -> None:
        """Streamlit có thể xếp thêm một lượt chạy lại khi lượt trước còn chờ LLM. AgentRunner chỉ tuần tự hóa trong
        MỘT thread, còn mỗi yêu cầu mới tạo thread mới → chặn gửi chồng ở phiên UI (gọi trước try/finally)."""
        with self._lock:
            if ui.processing_chat:
                raise BackendError(ErrorCode.VALIDATION_FAILED,
                                   'Agent đang xử lý tin nhắn trước. Vui lòng chờ kết quả.')
            ui.processing_chat = True
            ui.chat.append({'role': 'USER', 'content': transcript_text})

    def submit_meeting(self, token: str | None, meeting_text: str) -> str:
        """F02 Meeting-to-Work qua runtime thật (Contracts §4: meeting_text, project_id, source_ref).
        project_id / actor từ phiên server; source_ref do backend cấp; văn bản KHÔNG bị cắt (cắt sẽ làm sai span/hash
        bằng chứng) — quá giới hạn thì từ chối. Văn bản gốc được runtime lưu server-side cho F07 MEETING_SPAN."""
        actor, rec, ui = self._ctx(token)
        text = (meeting_text or '').strip()
        if not text:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Biên bản họp trống.')
        if len(text) > MAX_MEETING_CHARS:
            raise BackendError(ErrorCode.VALIDATION_FAILED,
                               f'Biên bản dài {len(text)} ký tự, vượt giới hạn {MAX_MEETING_CHARS}; hãy tách nhỏ.')
        source_ref = f'meeting-{uuid.uuid4().hex[:12]}'
        self._begin_turn(ui, f'[F02] Gửi biên bản họp {source_ref} ({len(text)} ký tự)')
        try:
            thread_id = f'ui-{uuid.uuid4().hex}'
            with self._lock:
                self._threads[thread_id] = _Thread(thread_id, actor.project_id, actor.actor_id, rec.session_id,
                                                   datetime.now(timezone.utc))
            ui.current_thread = thread_id
            state = self.runtime.start_meeting(
                thread_id=thread_id, session_user_id=actor.actor_id, project_id=actor.project_id,
                source_ref=source_ref, meeting_text=text, session_member_id=actor.plane_member_id)
            reply = describe_state(state)
            with self._lock:
                ui.chat.append({'role': 'ASSISTANT', 'content': reply})
            return reply
        except ThreadBusyError as exc:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Hội thoại đang chờ xử lý, thử lại sau.') from exc
        finally:
            with self._lock:
                ui.processing_chat = False

    def answer_clarification(self, token: str | None, value: str) -> str:
        if value == 'cancel':
            _, _, ui = self._ctx(token)
            ui.current_thread = None
            ui.chat.append({'role': 'ASSISTANT', 'content': '[Agent] Đã bỏ câu hỏi đang chờ; chưa có đề xuất nào.'})
            return ui.chat[-1]['content']
        return self.send_chat(token, value)

    def session_proposal_ids(self, token: str | None) -> list[str]:
        """action_id do hội thoại của PHIÊN này tạo (mới nhất trước) — từ draft_actions của các thread của phiên."""
        actor, rec, _ = self._ctx(token)
        ids: list[str] = []
        for t, st in reversed(self._project_threads(actor.project_id)):
            if t.session_id == rec.session_id:
                ids += [a.action_id for a in st.draft_actions if a.action_id not in ids]
        return ids

    # ------------------------------------------------------------------ view models

    def _action_views(self, actor: ActorContext, st: AgentGraphState, now: datetime,
                      reviewer: Any, members: dict[str, str], cycles: dict[str, str]) -> list[ActionView]:
        req = self.runtime.review.get_request(st.review_request_id) if st.review_request_id else None
        approvals = self.runtime.review.approvals(st.review_request_id) if st.review_request_id else []
        execs = {(e.action_id, e.revision): e for e in st.executions}
        views = []
        for a in st.draft_actions:
            required = (req.required_roles_by_action.get(a.action_id) if req else None) or ApproverRole.OWNER
            pending = a.status == ActionStatus.PENDING_REVIEW and req is not None and req.status == 'PENDING'
            ok, why = reviewer_allowed(a, reviewer, now) if reviewer is not None else (False, 'NO_REVIEWER')
            validation = next((v for v in reversed(st.validation_results)
                               if v.action_id == a.action_id and v.revision == a.revision), None)
            p = a.payload
            due = getattr(p, 'due_date', None)
            cycle = getattr(p, 'cycle_id', None)
            views.append(ActionView(
                action=a, required_role=required, role_ok=ok, can_decide=ok and pending,
                permission_note=f'F06 (agent.hitl): {why}',
                assignee_names=[members.get(m, m) for m in (getattr(p, 'assignee_ids', None) or [])],
                due_date_in_past=bool(due and is_due_date_in_past(due, now=now)),
                approvals=[x for x in approvals if x.action_id == a.action_id],
                recommendation=None, validation=validation, execution=execs.get((a.action_id, a.revision)),
                requester_name=members.get(st.session_member_id or '', None),
                cycle_name=cycles.get(cycle, cycle) if cycle else None, trace_id=st.trace_id,
                note=_status_note(a.status)))
        return views

    def _context(self, actor: ActorContext):
        snap = PlaneReadSnapshotBridge(self.runtime.plane, actor.project_id)
        members = {m.member_id: m.display_name for m in snap.list_members().items}
        cycles = {c.id: c.name for c in snap.list_cycles().items}
        try:
            reviewer = self.runtime.reviewer(session_user_id=actor.actor_id, project_id=actor.project_id,
                                             plane_member_id=actor.plane_member_id)
        except PermissionError:
            reviewer = None
        return snap, members, cycles, reviewer

    def get_review_view(self, token: str | None) -> ReviewView:
        actor, _, _ = self._ctx(token)
        now = datetime.now(timezone.utc)
        snap, members, cycles, reviewer = self._context(actor)
        groups = []
        for _, st in self._project_threads(actor.project_id):
            if not st.review_request_id:
                continue
            req = self.runtime.review.get_request(st.review_request_id)
            if req is None:
                continue
            avs = [av for av in self._action_views(actor, st, now, reviewer, members, cycles)
                   if av.action.action_id in req.action_ids]
            groups.append(ReviewGroup(review=req, batch=st.proposal_batch, actions=avs,
                                      decidable_ids=[av.action.action_id for av in avs if av.can_decide]))
        groups.sort(key=lambda g: (g.review.status != 'PENDING', -g.review.issued_at.timestamp()))
        eligible = [(m.member_id, m.display_name) for m in snap.list_members().items if m.eligible]
        return ReviewView(actor=actor, groups=groups, edit_options=EditOptions(members=eligible, cycles=list(cycles.items())))

    def submit_review_decisions(self, token: str | None, body: ReviewDecisionInput | dict) -> ReviewDecisionResponse:
        actor, _, _ = self._ctx(token)
        try:
            decision = body if isinstance(body, ReviewDecisionInput) else ReviewDecisionInput.model_validate(body)
        except ValidationError as exc:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Body quyết định không hợp lệ (không nhận actor_id hay '
                               'trường lạ; danh tính lấy từ phiên).',
                               details={'fields': sorted({'.'.join(map(str, e['loc'])) for e in exc.errors()})}) from exc
        found = next(((t, st) for t, st in self._project_threads(actor.project_id)
                      if st.review_request_id == decision.review_request_id), None)
        if found is None:
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy review trong project của phiên.')
        thread, state = found
        try:
            reviewer = self.runtime.reviewer(session_user_id=actor.actor_id, project_id=actor.project_id,
                                             plane_member_id=actor.plane_member_id)
        except PermissionError as exc:
            raise BackendError(ErrorCode.FORBIDDEN, 'Tài khoản không có vai trò duyệt trong project.') from exc
        # §6.2: MEMBER may approve only work requested by that same Plane member. The
        # durable ReviewRequest carries the required role, while requester identity is
        # server-owned Agent state; neither value comes from the decision body.
        if reviewer.taskmate_role == ApproverRole.MEMBER:
            req = self.runtime.review.get_request(decision.review_request_id)
            own_request = state.session_member_id == reviewer.plane_member_id
            allowed = req is not None and all(
                req.required_roles_by_action.get(item.action_id) == ApproverRole.MEMBER
                for item in decision.decisions)
            if not own_request or not allowed:
                raise BackendError(ErrorCode.FORBIDDEN,
                                   'MEMBER chỉ được duyệt đề xuất do chính mình tạo trong phạm vi MEMBER.')
        res = self.runtime.runner.submit_review(thread_id=thread.thread_id, reviewer=reviewer, decision=decision)
        if res.response is None:
            raise BackendError(ErrorCode.APPROVAL_INVALID, f'Không gửi được quyết định ({res.reason or res.status}).')
        return res.response

    def get_result_view(self, token: str | None) -> ResultView:
        actor, _, _ = self._ctx(token)
        now = datetime.now(timezone.utc)
        _, members, cycles, reviewer = self._context(actor)
        views, events, batches = [], [], []
        for t, st in self._project_threads(actor.project_id):
            avs = self._action_views(actor, st, now, reviewer, members, cycles)
            views += avs
            for tid in t.trace_ids:
                events += self.runtime.trace_store.events_by_trace(tid)
            if st.review_request_id and avs:
                batches.append((st.review_request_id, dict(Counter(av.action.status.value for av in avs))))
        ids = {av.action.action_id for av in views}
        audits = [e for aid in ids for e in self.runtime.trace_store.audits(action_id=aid)]
        events.sort(key=lambda e: e.occurred_at)
        return ResultView(actor=actor, actions=views, status_counts=dict(Counter(v.action.status.value for v in views)),
                          audit_events=sorted(audits, key=lambda e: e.occurred_at), trace_events=_dedupe(events),
                          batch_summaries=batches, plane_writes=[])

    def get_work_items_view(self, token: str | None) -> WorkItemsView:
        actor, _, _ = self._ctx(token)
        snap = PlaneReadSnapshotBridge(self.runtime.plane, actor.project_id)
        items, members, cycles = snap.search_work_items(None), snap.list_members(), snap.list_cycles()
        labels, states = snap.list_labels(), snap.list_states()
        return WorkItemsView(
            actor=actor, items=list(items.items), states=[(s.id, s.name) for s in states.items],
            done_state_ids=frozenset(), done_states_known=False,   # MAPPING_NOTES['done_states']
            members={m.member_id: m.display_name for m in members.items},
            assignable_members=[(m.member_id, m.display_name) for m in members.items
                                if m.status == 'active' and m.eligible],
            cycles=[(c.id, c.name) for c in cycles.items], labels={x.id: x.name for x in labels.items},
            read_complete=all(p.complete for p in (items, members, cycles, labels, states)),
            provenance=items.provenance or self.wiring_info()['plane_read'], fetched_at=items.fetched_at)

    # ------------------------------------------------------------------ trace

    def list_traces(self, token: str | None, limit: int = 50) -> list[TraceSummary]:
        actor, _, _ = self._ctx(token)
        out = []
        for t, _ in self._project_threads(actor.project_id):
            for tid in t.trace_ids:
                ev = self.runtime.trace_store.events_by_trace(tid)
                if ev:
                    out.append(summarize(tid, ev))
        return sorted(out, key=lambda s: s.last_at, reverse=True)[:limit]

    def get_trace_view(self, token: str | None, trace_id: str) -> TraceView:
        actor, _, _ = self._ctx(token)
        trace_id = (trace_id or '').strip()
        owned = any(trace_id in t.trace_ids for t, _ in self._project_threads(actor.project_id))
        events = self.runtime.trace_store.events_by_trace(trace_id) if owned else []
        if not events:
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy trace trong project của phiên hiện tại.')
        _, members, _, _ = self._context(actor)
        return build_trace_view(trace_id, summarize(trace_id, events), events,
                                member_name=lambda m: members.get(m, m) if m else '—', work_item_title=lambda _: None)

    def trace_for_action(self, token: str | None, action_id: str) -> str | None:
        actor, _, _ = self._ctx(token)
        for _, st in self._project_threads(actor.project_id):
            if any(a.action_id == action_id for a in st.draft_actions):
                return st.trace_id
        return None

    # ------------------------------------------------------------------ reset (không có hợp đồng)

    def describe_reset(self, token: str | None) -> ResetScope:
        actor, rec, _ = self._ctx(token)
        return ResetScope(project_id=actor.project_id, allowed=False, reason=MAPPING_NOTES['reset'],
                          other_active_sessions=self._sessions.count_active(actor.project_id,
                                                                             exclude_session_id=rec.session_id),
                          epoch=0)

    def reset_project(self, token: str | None) -> ResetScope:
        self._ctx(token)
        raise BackendError(ErrorCode.FORBIDDEN, MAPPING_NOTES['reset'])


# ============================================================================ hiển thị trạng thái thật


_NOTES = {
    ActionStatus.APPROVED: 'Đã duyệt. F08 chưa được nối trong process UI (G07) — chưa thực thi, chưa ghi Plane.',
}


def _status_note(status: ActionStatus) -> str | None:
    return _NOTES.get(status)


# limit_kind do graph ghi (agent/graph.py _stop); chỉ diễn đạt lại, không suy đoán nguyên nhân sâu hơn.
_LIMIT_NOTES = {
    'agent_time': 'hết ngân sách thời gian của Agent (60s/run, §3.2) — xem trace agent.step để biết bước nào chậm',
    'tool_calls': 'hết ngân sách lời gọi tool READ của run',
    'reasoning_steps': 'hết số bước reasoning cho phép của run',
    'non_progress': 'Agent nhiều lần liên tiếp không tiến triển (quyết định bị guard từ chối)',
    'clarification_rounds': 'đã hỏi lại quá số vòng cho phép của hội thoại',
    'recursion_limit': 'chạm giới hạn an toàn của graph',
}


def describe_state(st: AgentGraphState) -> str:
    """Câu trả lời hiển thị dựng từ trạng thái THẬT của graph (không suy diễn thêm)."""
    if st.wait_state == WaitState.WAIT_USER and st.clarification is not None:
        return f'[Agent] {st.clarification.question}'
    if st.wait_state == WaitState.PENDING_REVIEW:
        pending = [a for a in st.draft_actions if a.status == ActionStatus.PENDING_REVIEW]
        titles = '; '.join(f'"{getattr(a.payload, "title", a.action_id)}"' for a in pending)
        return (f'[Agent] Đã lập {len(pending)} đề xuất (F07 đạt), đang chờ phê duyệt: {titles}. '
                'Chưa có thay đổi nào trên Plane.')
    if st.answer_text:
        return f'[Agent] {st.answer_text}'
    reason = st.stop_reason.value if st.stop_reason else 'NONE'
    if st.stop_reason == StopReason.LIMIT_REACHED and st.limit_kind:
        reason += f' · {st.limit_kind}'
    errs = '; '.join(e.safe_message for e in st.errors[-3:])
    limit = _LIMIT_NOTES.get(st.limit_kind) if st.stop_reason == StopReason.LIMIT_REACHED else None
    detail = '; '.join(x for x in (limit, errs) if x)
    return f'[Agent] Dừng ({reason})' + (f': {detail}' if detail else '.')


def _dedupe(events: list[EventEnvelope]) -> list[EventEnvelope]:
    seen, out = set(), []
    for e in events:
        if e.event_id not in seen:
            seen.add(e.event_id)
            out.append(e)
    return out


# Danh bạ sandbox mặc định khớp fixture Plane MOCK (fixtures/plane_mock_snapshot_v1.json, project "Sandbox").
_SANDBOX_PROJECT = '9157857c-39e9-443f-ac09-e0b3d03ca9b3'
DEFAULT_ACTORS = [
    AgentActor('sbx-owner', 'member_5 (Owner)', _SANDBOX_PROJECT, 'bf4d48e5-667b-4bd1-89c5-c90b3f79f6b3',
               ApproverRole.OWNER),
    AgentActor('sbx-member', 'member_1 (Member)', _SANDBOX_PROJECT, '9fe4ed1e-ca35-4e32-908e-47a17e6aad96',
               ApproverRole.MEMBER),
]


def _load_actors(path: str | None) -> tuple[list[AgentActor], dict[str, str]]:
    if not path:
        return list(DEFAULT_ACTORS), {_SANDBOX_PROJECT: 'Sandbox (Plane MOCK)'}
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    actors = [AgentActor(a['actor_id'], a['display_name'], a['project_id'], a['plane_member_id'],
                         ApproverRole(a['taskmate_role'])) for a in data['actors']]
    return actors, dict(data.get('project_names') or {})


__all__ = ['AgentBackend', 'AgentActor', 'UnavailableLLM', 'DEFAULT_ACTORS', 'MAPPING_NOTES', 'describe_state']
