"""Backend facade cho UI Streamlit chạy trên Agent runtime THẬT (runtime.build_runtime → AgentRunner LangGraph).

Cùng API (duck-typed) với ui.demo_backend.DemoBackend mà ui/views đang gọi, nhưng mọi xử lý đi qua:
    Agent LangGraph → Plane READ → F07 validate_proposal → F06 SQLiteReviewService (interrupt PENDING_REVIEW)
    → POST quyết định (runner.submit_review) → F08 worker process riêng (nếu đang chạy) → trace/audit observability.

Ranh giới (SPEC §6.1, §7; Contracts §5–§7, §12; D05; G07):
- KHÔNG import executor/ và KHÔNG dùng ui/services/mock_* thay cho Agent: process UI/backend không giữ Plane WRITE
  credential. F08 live chạy trong worker process riêng trên cùng store F06: nếu worker không chạy, approval vẫn ở
  APPROVED; nếu worker đang chạy, nó revalidate rồi thực thi.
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
    SourceFeature,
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
    RecommendationView,
    ResetScope,
    ResultView,
    ReviewGroup,
    ReviewView,
    WorkItemsView,
)
from ui.demo_backend.session import ActorContext, SandboxSessionStore
from ui.demo_backend.trace_view import TraceView, build_trace_view
from ui.services.trace_store import TraceSummary, summarize
from ui.project_reports import (
    ProjectReport,
    ProjectReportDraft,
    ProjectReportStore,
    ReportError,
    ReportStoreError,
    build_project_report_draft,
)

MAX_MEETING_CHARS = 20000   # giới hạn kỹ thuật của UI (không có trong SPEC); vượt → từ chối, không cắt bằng chứng
MAX_CHAT_CHARS = MAX_MEETING_CHARS
"""Ô chat chung nhận cả biên bản họp (Agent có thể chọn F02) → cùng giới hạn với biên bản; vượt → từ chối rõ ràng,
KHÔNG cắt im lặng (cắt sẽ làm mất nội dung và sai span/hash bằng chứng F02)."""
MAPPING_NOTES = {
    'chat_history': 'Chưa có contract lưu lịch sử chat: facade giữ transcript theo phiên (in-memory).',
    'clarification': 'Agent hỏi lại bằng văn bản tự do (Clarification.question), không có lựa chọn → UI nhập câu trả lời.',
    'done_states': 'PlaneRef không có nhóm trạng thái → không xác định được trạng thái "đã đóng".',
    'reset': 'Không có contract reset runtime thật → reset sandbox bị tắt ở chế độ Agent.',
    'thread_index': 'Danh sách thread theo project giữ in-memory (checkpoint LangGraph vẫn bền trên SQLite).',
    'f08': ('Process UI không giữ WRITE (G07). F08 live chạy ở process riêng: khởi động '
            'python -m executor.watch_approved với cùng data dir F06; nếu worker chưa chạy, approval vẫn ở APPROVED. '
            'Offline: python -m executor.mock_ui (Plane MOCK).'),
    'f02_sources': 'Văn bản biên bản F02 giữ server-side in-memory cho F07 MEETING_SPAN; restart → gửi lại biên bản.',
    'f01': ('F01 Goal-to-Work (P1 basic) qua chat; Agent có thể tự gọi F03 cho từng hạng mục CREATE (§4.5) → '
            'RECOMMENDED, người dùng chọn ở F06; không gọi/F03 lỗi → để trống assignee.'),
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
    workspace_id: str
    created_at: datetime
    trace_ids: list[str] = field(default_factory=list)


@dataclass
class _WorkspaceSession:
    workspace_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    chat: list[dict] = field(default_factory=list)
    current_thread: str | None = None
    processing_chat: bool = False


@dataclass
class _Session:
    workspace_sessions: dict[str, _WorkspaceSession] = field(default_factory=dict)
    current_workspace_id: str | None = None


@dataclass(frozen=True)
class WorkspaceSessionSummary:
    session_id: str
    title: str
    created_at: datetime
    updated_at: datetime
    is_active: bool


def f03_factory_from_env():
    """F03 (RecommenderPort) cho runtime: F03RecommenderAdapter đọc members/Work Item qua CÙNG PlaneReadPort của runtime
    (f03.plane_source), hồ sơ kỹ năng từ SQLite TASKMATE_F03_SKILL_DB nếu có. Thiếu LLM_API_KEY → LLM_UNAVAILABLE.
    TASKMATE_F03=off → None (F03_UNAVAILABLE)."""
    if (os.getenv('TASKMATE_F03') or 'on').strip().lower() in ('off', '0', 'false', 'no'):
        return None
    skill_db = os.getenv('TASKMATE_F03_SKILL_DB') or None

    def factory(plane):
        from f03.agent_adapter import F03RecommenderAdapter
        return F03RecommenderAdapter(plane=plane, skill_db_path=Path(skill_db) if skill_db else None)
    return factory


class AgentBackend:
    """Facade UI → Agent runtime thật. Một instance cho cả process Streamlit (st.cache_resource)."""
    mode = 'agent'
    _runtime_hook: Any = None
    """Hook do entry point BÊN NGOÀI ui/ đặt (vd. entry demo offline trong executor/, G07): callable() trả dict
    {'plane': PlaneReadPort, 'executor_factory': ExecutorFactory, 'close': callable, 'write_label': str}. ui/ không
    import F08; chỉ chuyển các giá trị này vào build_runtime. Không có hook → hành vi cũ (F08 NOT WIRED)."""

    @classmethod
    def set_runtime_hook(cls, hook) -> None:
        cls._runtime_hook = hook

    def __init__(self, runtime: Runtime, actors: list[AgentActor], *, project_names: dict[str, str] | None = None,
                 llm_configured: bool = True, plane_live: bool = False, exit_stack: ExitStack | None = None,
                 report_store: ProjectReportStore | None = None):
        if not actors:
            raise ValueError('cần ít nhất một actor trong danh bạ phiên')
        self.runtime = runtime
        self._actors = {(a.actor_id, a.project_id): a for a in actors}
        self._project_names = dict(project_names or {})
        self._sessions = SandboxSessionStore()
        self._ui: dict[str, _Session] = {}
        self._threads: dict[str, _Thread] = {}
        self._lock = threading.RLock()
        self._exit = exit_stack
        self._report_store = report_store
        self.llm_configured = llm_configured
        self.plane_live = plane_live
        self.write_label: str | None = None
        self._execution_audits = None

    # ------------------------------------------------------------------ dựng từ môi trường

    @classmethod
    def from_env(cls) -> 'AgentBackend':
        """TASKMATE_UI_DATA_DIR (mặc định ./data/ui_agent), LLM_API_KEY (thiếu → LLM_UNAVAILABLE thật),
        TASKMATE_PLANE_MODE=mock|live (live cần PLANE_* + TASKMATE_PLANE_PROJECT_IDS — NOT VERIFIED),
        TASKMATE_UI_ACTORS_FILE (bắt buộc với Plane live; JSON danh bạ actor/project/member),
        TASKMATE_F03=off (tắt F03; mặc định bật), TASKMATE_F03_SKILL_DB (SQLite có bảng skill_profiles, tùy chọn)."""
        data_dir = Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent')
        llm_configured = bool(os.getenv('LLM_API_KEY'))
        if llm_configured:
            from agent.llm_anthropic import AnthropicLLM
            llm: Any = AnthropicLLM.from_settings()
        else:
            llm = UnavailableLLM()
        plane = None
        plane_mode = (os.getenv('TASKMATE_PLANE_MODE') or 'mock').strip().lower()
        if plane_mode not in {'mock', 'live'}:
            raise ValueError('TASKMATE_PLANE_MODE phải là mock hoặc live')
        plane_live = plane_mode == 'live'
        raw_mock_plane = (os.getenv('USE_MOCK_PLANE') or 'true').strip().lower()
        if raw_mock_plane in {'1', 'true', 'yes', 'on'}:
            use_mock_plane = True
        elif raw_mock_plane in {'0', 'false', 'no', 'off'}:
            use_mock_plane = False
        else:
            raise ValueError('USE_MOCK_PLANE phải là true/false')
        if plane_live == use_mock_plane:
            raise ValueError('USE_MOCK_PLANE và TASKMATE_PLANE_MODE mâu thuẫn (MOCK/LIVE); đặt cùng chế độ Plane')
        if cls._runtime_hook is not None and plane_live:
            raise ValueError('runtime hook (F08 MOCK offline) chỉ dùng với Plane MOCK — không kết hợp Plane live')
        actor_file = os.getenv('TASKMATE_UI_ACTORS_FILE')
        if plane_live and not actor_file:
            raise ValueError('Plane live cần TASKMATE_UI_ACTORS_FILE để map actor với project và Plane member')
        actors, names = _load_actors(actor_file)
        plane_project_ids: list[str] = []
        if plane_live:
            plane_project_ids = _env_project_ids()
            if not plane_project_ids:
                # Không khai báo allowlist riêng: dùng đúng các project được liệt kê tường minh trong danh bạ actor
                # (danh bạ vẫn là allowlist do người vận hành cấu hình — không tự mở toàn bộ workspace).
                plane_project_ids = list(dict.fromkeys(a.project_id for a in actors))
            if not plane_project_ids:
                raise ValueError('TASKMATE_PLANE_MODE=live cần TASKMATE_PLANE_PROJECT_IDS')
            if len(set(plane_project_ids)) != len(plane_project_ids):
                raise ValueError('TASKMATE_PLANE_PROJECT_IDS chứa project ID bị trùng')
            unscoped_projects = sorted({a.project_id for a in actors} - set(plane_project_ids))
            if unscoped_projects:
                raise ValueError('actor trong TASKMATE_UI_ACTORS_FILE nằm ngoài TASKMATE_PLANE_PROJECT_IDS')
        sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in actors})
        with ExitStack() as stack:
            hook = cls._runtime_hook() if cls._runtime_hook is not None else {}
            if hook.get('close') is not None:
                stack.callback(hook['close'])
            if plane_live:
                from plane.mcp_read_adapter import PlaneMCPReadAdapter
                plane = stack.enter_context(
                    PlaneMCPReadAdapter.connect(allowed_project_ids=plane_project_ids))
            else:
                plane = hook.get('plane')
            rt = build_runtime(data_dir=data_dir, llm=llm, sessions=sessions, plane=plane,
                               recommender_factory=f03_factory_from_env(), executor_factory=hook.get('executor_factory'))
            backend = cls(rt, actors, project_names=names, llm_configured=llm_configured, plane_live=plane_live,
                          report_store=ProjectReportStore(data_dir / 'project_reports.sqlite3'))
            backend._exit = stack.pop_all()
        backend.write_label = hook.get('write_label')
        backend._execution_audits = hook.get('audit_events')
        return backend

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
        info['plane_write'] = (getattr(self, 'write_label', None) or info.get('f08', 'F08')) \
            if self.runtime.executor is not None else 'NOT WIRED trong process UI (G07)'
        info['f02'] = ('REAL qua ô chat chung: Agent chọn REGISTER_MEETING_SOURCE → RUN_F02_EXTRACTION (nguồn lưu '
                       'server-side cho F07 MEETING_SPAN); API submit_meeting vẫn giữ')
        info['f01'] = 'REAL (P1 basic) qua ô chat chung → BUILD_PROPOSAL GOAL_TO_WORK; F03 cho lô chưa nối'
        return info

    # ------------------------------------------------------------------ phiên

    def _ctx(self, token: str | None) -> tuple[ActorContext, Any, _Session]:
        rec = self._sessions.get(token)
        if rec is None:
            raise BackendError(ErrorCode.AUTH_FAILED, 'Phiên không hợp lệ hoặc đã hết hạn. Hãy chọn lại actor.')
        with self._lock:
            ui = self._ui.setdefault(rec.session_id, _Session())
        return rec.actor, rec, ui

    def _active_workspace(self, ui: _Session) -> _WorkspaceSession:
        with self._lock:
            if ui.current_workspace_id is None or ui.current_workspace_id not in ui.workspace_sessions:
                now = datetime.now(timezone.utc)
                workspace_id = str(uuid.uuid4())
                ui.workspace_sessions[workspace_id] = _WorkspaceSession(
                    workspace_id=workspace_id, title='Phiên làm việc mới', created_at=now, updated_at=now)
                ui.current_workspace_id = workspace_id
            return ui.workspace_sessions[ui.current_workspace_id]

    def list_login_options(self) -> list[LoginOption]:
        now = datetime.now(timezone.utc)
        by_project: dict[str, list[tuple[str, str, ApproverRole]]] = {}
        if self.plane_live:
            # Login remains an allowlist, not authentication. Plane only refreshes profile names and
            # proves that an already-authorized actor is still a member of this project.
            for project_id in sorted({a.project_id for a in self._actors.values()}):
                roster = self._complete_member_roster(project_id)
                actors = [a for a in self._actors.values() if a.project_id == project_id]
                by_project[project_id] = [
                    (a.actor_id, roster[a.plane_member_id].preferred_name, a.taskmate_role)
                    for a in actors if a.plane_member_id in roster
                ]
        else:
            for a in self._actors.values():
                by_project.setdefault(a.project_id, []).append((a.actor_id, a.display_name, a.taskmate_role))
        return [LoginOption(project=ProjectSummary(project_id=pid, name=self._project_name(pid),
                                                   provenance='ui-agent-directory', fetched_at=now), actors=actors)
                for pid, actors in by_project.items()]

    def _project_name(self, project_id: str) -> str:
        return self._project_names.get(project_id) or project_id

    def login_sandbox(self, actor_id: str, project_id: str) -> str:
        """Đăng nhập GIẢ LẬP: điểm duy nhất nhận actor_id từ UI, chỉ để chọn danh tính trong danh bạ phía server."""
        a = self._actors.get((actor_id, project_id))
        if a is None:
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy actor trong project của danh bạ.')
        ctx = self._actor_context(a)
        token, _ = self._sessions.create(ctx)
        return token

    def _actor_context(self, a: AgentActor) -> ActorContext:
        project_id = a.project_id
        if self.plane_live:
            # Re-read when entering/switching project so a stale option cannot create a session after membership removal.
            member = self._complete_member_roster(project_id).get(a.plane_member_id)
            if member is None:
                raise BackendError(ErrorCode.FORBIDDEN,
                                   'Actor được cấu hình không còn là thành viên của project trên Plane.')
            display_name, role = member.preferred_name, member.role
        else:
            display_name = a.display_name
            role = PlaneReadSnapshotBridge(self.runtime.plane, project_id).plane_role_of(a.plane_member_id)
        return ActorContext(actor_id=a.actor_id, display_name=display_name, project_id=project_id,
                            project_name=self._project_name(project_id), plane_member_id=a.plane_member_id,
                            taskmate_role=a.taskmate_role, plane_role=role or 'unknown')

    def list_accessible_projects(self, token: str | None) -> list[ProjectSummary]:
        actor, _, _ = self._ctx(token)
        now = datetime.now(timezone.utc)
        return [
            ProjectSummary(project_id=project_id, name=self._project_name(project_id),
                           provenance='actor-project-allowlist', fetched_at=now)
            for actor_id, project_id in sorted(self._actors)
            if actor_id == actor.actor_id
        ]

    def switch_project(self, token: str | None, project_id: str) -> str:
        actor, _, _ = self._ctx(token)
        new_token = self.login_sandbox(actor.actor_id, project_id)
        self.logout(token)
        return new_token

    def project_overview_views(self, token: str | None, *,
                               current_view: WorkItemsView | None = None) -> list[WorkItemsView]:
        actor, _, _ = self._ctx(token)
        views = []
        project_ids = [project_id for actor_id, project_id in sorted(self._actors)
                       if actor_id == actor.actor_id]
        for project_id in project_ids:
            if project_id == actor.project_id and current_view is not None:
                views.append(current_view)
                continue
            configured_actor = self._actors[(actor.actor_id, project_id)]
            try:
                project_actor = self._actor_context(configured_actor)
            except BackendError as exc:
                if exc.error.code == ErrorCode.FORBIDDEN:
                    continue   # actor không còn là thành viên project này trên Plane: không hiển thị
                raise
            snapshot = self._snapshot(project_actor)
            items, states = snapshot.search_work_items(), snapshot.list_states()
            views.append(WorkItemsView(
                actor=project_actor, items=list(items.items), states=[(state.id, state.name) for state in states.items],
                done_state_ids=frozenset(), done_states_known=False, members={}, assignable_members=[], cycles=[],
                labels={}, read_complete=items.complete and states.complete,
                provenance=items.provenance or self.wiring_info()['plane_read'], fetched_at=items.fetched_at,
            ))
        return views

    def _complete_member_roster(self, project_id: str):
        """Fresh, authoritative project roster for live login; never falls back to configured/mock names."""
        page = PlaneReadSnapshotBridge(self.runtime.plane, project_id).list_members()
        if not page.complete:
            raise BackendError(ErrorCode.PAGINATION_INCOMPLETE,
                               'Không thể xác minh đầy đủ danh sách thành viên Plane; đăng nhập tạm thời bị khóa.')
        return {m.member_id: m for m in page.items if m.project_id == project_id}

    def whoami(self, token: str | None) -> ActorContext:
        return self._ctx(token)[0]

    def logout(self, token: str | None) -> None:
        self._sessions.revoke(token)

    def member_name(self, project_id: str, member_id: str) -> str:
        page = PlaneReadSnapshotBridge(self.runtime.plane, project_id).list_members()
        return next((m.preferred_name for m in page.items if m.member_id == member_id), f'(không rõ: {member_id})')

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

    def list_workspace_sessions(self, token: str | None) -> list[WorkspaceSessionSummary]:
        _, _, ui = self._ctx(token)
        self._active_workspace(ui)
        with self._lock:
            sessions = sorted(ui.workspace_sessions.values(), key=lambda s: s.updated_at, reverse=True)
            return [WorkspaceSessionSummary(
                session_id=session.workspace_id,
                title=session.title,
                created_at=session.created_at,
                updated_at=session.updated_at,
                is_active=session.workspace_id == ui.current_workspace_id,
            ) for session in sessions]

    def create_workspace_session(self, token: str | None) -> str:
        _, _, ui = self._ctx(token)
        now = datetime.now(timezone.utc)
        session_id = str(uuid.uuid4())
        with self._lock:
            ui.workspace_sessions[session_id] = _WorkspaceSession(
                workspace_id=session_id, title='Phiên làm việc mới', created_at=now, updated_at=now)
            ui.current_workspace_id = session_id
        return session_id

    def select_workspace_session(self, token: str | None, session_id: str) -> None:
        _, _, ui = self._ctx(token)
        with self._lock:
            if session_id not in ui.workspace_sessions:
                raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy phiên AI Workspace trong phiên đăng nhập này.')
            ui.current_workspace_id = session_id

    def get_chat(self, token: str | None) -> list[dict]:
        ui = self._ctx(token)[2]
        return [dict(m) for m in self._active_workspace(ui).chat]

    def get_pending_clarification(self, token: str | None) -> ClarificationView | None:
        _, _, ui = self._ctx(token)
        workspace = self._active_workspace(ui)
        st = self._state(workspace.current_thread) if workspace.current_thread else None
        if st is None or st.wait_state != WaitState.WAIT_USER or st.clarification is None:
            return None
        return ClarificationView(question=st.clarification.question, options=[], kind='AGENT_QUESTION')

    def send_chat(self, token: str | None, text: str) -> str:
        actor, rec, ui = self._ctx(token)
        workspace = self._active_workspace(ui)
        text = (text or '').strip()
        if not text:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Tin nhắn trống.')
        if len(text) > MAX_CHAT_CHARS:
            raise BackendError(ErrorCode.VALIDATION_FAILED,
                               f'Tin nhắn dài {len(text)} ký tự, vượt giới hạn {MAX_CHAT_CHARS}; hãy tách nhỏ '
                               '(không cắt bớt để tránh mất nội dung).')
        self._begin_turn(workspace, text)
        try:
            current = self._state(workspace.current_thread) if workspace.current_thread else None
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
                                                       workspace.workspace_id, datetime.now(timezone.utc))
                workspace.current_thread = thread_id
                state = self.runtime.runner.start_turn(
                    thread_id=thread_id, session_user_id=actor.actor_id, user_request=text,
                    project_id=actor.project_id, session_member_id=actor.plane_member_id)
            reply = describe_state(state)
            with self._lock:
                workspace.chat.append({'role': 'ASSISTANT', 'content': reply})
                workspace.updated_at = datetime.now(timezone.utc)
            return reply
        except ThreadBusyError as exc:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Hội thoại đang chờ xử lý, thử lại sau.') from exc
        finally:
            with self._lock:
                workspace.processing_chat = False

    def _begin_turn(self, workspace: _WorkspaceSession, transcript_text: str) -> None:
        """Streamlit có thể xếp thêm một lượt chạy lại khi lượt trước còn chờ LLM. AgentRunner chỉ tuần tự hóa trong
        MỘT thread, còn mỗi yêu cầu mới tạo thread mới → chặn gửi chồng ở phiên UI (gọi trước try/finally)."""
        with self._lock:
            if workspace.processing_chat:
                raise BackendError(ErrorCode.VALIDATION_FAILED,
                                   'Agent đang xử lý tin nhắn trước. Vui lòng chờ kết quả.')
            workspace.processing_chat = True
            if not workspace.chat and workspace.title == 'Phiên làm việc mới':
                workspace.title = transcript_text[:60] + ('…' if len(transcript_text) > 60 else '')
            workspace.chat.append({'role': 'USER', 'content': transcript_text})
            workspace.updated_at = datetime.now(timezone.utc)

    def submit_meeting(self, token: str | None, meeting_text: str) -> str:
        """F02 Meeting-to-Work qua runtime thật (Contracts §4: meeting_text, project_id, source_ref).
        project_id / actor từ phiên server; source_ref do backend cấp; văn bản KHÔNG bị cắt (cắt sẽ làm sai span/hash
        bằng chứng) — quá giới hạn thì từ chối. Văn bản gốc được runtime lưu server-side cho F07 MEETING_SPAN."""
        actor, rec, ui = self._ctx(token)
        workspace = self._active_workspace(ui)
        text = (meeting_text or '').strip()
        if not text:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Biên bản họp trống.')
        if len(text) > MAX_MEETING_CHARS:
            raise BackendError(ErrorCode.VALIDATION_FAILED,
                               f'Biên bản dài {len(text)} ký tự, vượt giới hạn {MAX_MEETING_CHARS}; hãy tách nhỏ.')
        source_ref = f'meeting-{uuid.uuid4().hex[:12]}'
        self._begin_turn(workspace, f'[F02] Gửi biên bản họp {source_ref} ({len(text)} ký tự)')
        try:
            thread_id = f'ui-{uuid.uuid4().hex}'
            with self._lock:
                self._threads[thread_id] = _Thread(thread_id, actor.project_id, actor.actor_id, rec.session_id,
                                                   workspace.workspace_id, datetime.now(timezone.utc))
            workspace.current_thread = thread_id
            state = self.runtime.start_meeting(
                thread_id=thread_id, session_user_id=actor.actor_id, project_id=actor.project_id,
                source_ref=source_ref, meeting_text=text, session_member_id=actor.plane_member_id)
            reply = describe_state(state)
            with self._lock:
                workspace.chat.append({'role': 'ASSISTANT', 'content': reply})
                workspace.updated_at = datetime.now(timezone.utc)
            return reply
        except ThreadBusyError as exc:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Hội thoại đang chờ xử lý, thử lại sau.') from exc
        finally:
            with self._lock:
                workspace.processing_chat = False

    def answer_clarification(self, token: str | None, value: str) -> str:
        if value == 'cancel':
            _, _, ui = self._ctx(token)
            workspace = self._active_workspace(ui)
            workspace.current_thread = None
            workspace.chat.append({'role': 'ASSISTANT', 'content': '[Agent] Đã bỏ câu hỏi đang chờ; chưa có đề xuất nào.'})
            workspace.updated_at = datetime.now(timezone.utc)
            return workspace.chat[-1]['content']
        return self.send_chat(token, value)

    def pending_review_count(self, token: str | None) -> int:
        """READ-ONLY (badge sidebar): số action PENDING_REVIEW trong các review đang mở của project — không đọc Plane."""
        actor, _, _ = self._ctx(token)
        n = 0
        for _, st in self._project_threads(actor.project_id):
            req = self.runtime.review.get_request(st.review_request_id) if st.review_request_id else None
            if req is None or req.status != 'PENDING':
                continue
            n += sum(1 for a in st.draft_actions
                     if a.action_id in req.action_ids and a.status == ActionStatus.PENDING_REVIEW)
        return n

    def session_proposal_ids(self, token: str | None) -> list[str]:
        """action_id do hội thoại Workspace hiện tại tạo (mới nhất trước) — lấy từ draft_actions."""
        actor, rec, ui = self._ctx(token)
        workspace = self._active_workspace(ui)
        ids: list[str] = []
        for t, st in reversed(self._project_threads(actor.project_id)):
            if t.session_id == rec.session_id and t.workspace_id == workspace.workspace_id:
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
            if a.status == ActionStatus.APPROVED and (a.action_id, a.revision) not in execs:
                # F08 live chạy ở worker process riêng trên CÙNG store F06; Execution bền gắn đúng
                # (action_id, revision, approval) là nguồn đúng; graph state của UI vẫn ghi APPROVED.
                ex = self._durable_execution(a, approvals)
                if ex is not None:
                    execs[(a.action_id, a.revision)] = ex
                    a = a.model_copy(update={'status': ActionStatus(ex.status.value)})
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
                recommendation=_recommendation_view(st, a), validation=validation,
                execution=execs.get((a.action_id, a.revision)),
                requester_name=members.get(st.session_member_id or '', None),
                cycle_name=cycles.get(cycle, cycle) if cycle else None, trace_id=st.trace_id,
                note=_status_note(a.status)))
        return views

    def _durable_execution(self, a: Any, approvals: list[Any]) -> Any:
        get = getattr(self.runtime.review, 'get_execution', None)
        if get is None:
            return None
        try:
            ex = get(a.action_id, a.revision)
        except Exception:  # noqa: BLE001 — bản ghi không khớp claim: không hiển thị như kết quả
            return None
        ok = ex is not None and any(
            p.approval_id == ex.approval_id and p.action_id == a.action_id and p.revision == a.revision
            and p.reviewed_payload_hash == a.payload_hash for p in approvals)
        return ex if ok else None

    def _refresh_review_store(self) -> None:
        reload = getattr(self.runtime.review, 'reload', None)
        if callable(reload):
            reload()   # thấy approval/Execution do process F08 riêng ghi vào cùng SQLite

    def _snapshot(self, actor: ActorContext) -> PlaneReadSnapshotBridge:
        """Bản đọc Plane cho MỘT lần dựng trang (bridge tự cache theo instance, không sống qua lần dựng sau)."""
        return PlaneReadSnapshotBridge(self.runtime.plane, actor.project_id)

    def _context(self, actor: ActorContext, snap: PlaneReadSnapshotBridge | None = None):
        """Dữ liệu HIỂN THỊ của một lần dựng trang. Reviewer ở đây chỉ để vẽ nút duyệt: tái dùng `snap` thay vì đọc lại
        roster; quyết định thật (submit_review_decisions) vẫn dựng reviewer bằng bản đọc Plane mới."""
        snap = snap or self._snapshot(actor)
        members = {m.member_id: m.preferred_name for m in snap.list_members().items}
        cycles = {c.id: c.name for c in snap.list_cycles().items}
        try:
            reviewer = self.runtime.reviewer(session_user_id=actor.actor_id, project_id=actor.project_id,
                                             plane_member_id=actor.plane_member_id, snapshot=snap)
        except PermissionError:
            reviewer = None
        return snap, members, cycles, reviewer

    def dashboard_views(self, token: str | None) -> tuple[WorkItemsView, ResultView, ReviewView]:
        """Dashboard: ba view model dựng trên CÙNG một bản đọc Plane của lần dựng trang này (trước đây mỗi view tự đọc
        lại members/cycles). Không cache qua lần dựng sau; đường quyết định không dùng bản đọc này."""
        actor, _, _ = self._ctx(token)
        snap = self._snapshot(actor)
        self._refresh_review_store()
        return (self._work_items_view(actor, snap), self._result_view(actor, snap, refresh=False),
                self._review_view(actor, snap, refresh=False))

    def session_proposal_views(self, token: str | None) -> list[ActionView]:
        """Thẻ tóm tắt đề xuất của Workspace hiện tại (mới nhất trước), KHÔNG đọc Plane: thẻ chỉ dùng action
        (tiêu đề, thao tác, trạng thái). Trạng thái vẫn đọc lại F06/Execution bền như get_result_view. View trả về chỉ
        để hiển thị: không có reviewer → can_decide=False; quyền duyệt kiểm tra ở trang Phê duyệt / submit."""
        actor, rec, ui = self._ctx(token)
        workspace = self._active_workspace(ui)
        self._refresh_review_store()
        now = datetime.now(timezone.utc)
        views: dict[str, ActionView] = {}       # thứ tự = session_proposal_ids (thread mới nhất trước)
        for t, st in reversed(self._project_threads(actor.project_id)):
            if t.session_id == rec.session_id and t.workspace_id == workspace.workspace_id:
                for av in self._action_views(actor, st, now, None, {}, {}):
                    views.setdefault(av.action.action_id, av)
        return list(views.values())

    def get_review_view(self, token: str | None) -> ReviewView:
        actor, _, _ = self._ctx(token)
        return self._review_view(actor, self._snapshot(actor))

    def _review_view(self, actor: ActorContext, snap: PlaneReadSnapshotBridge, *, refresh: bool = True) -> ReviewView:
        if refresh:
            self._refresh_review_store()
        now = datetime.now(timezone.utc)
        snap, members, cycles, reviewer = self._context(actor, snap)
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
        eligible = [(m.member_id, m.preferred_name) for m in snap.list_members().items if m.eligible]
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
        return self._result_view(actor, self._snapshot(actor))

    def _result_view(self, actor: ActorContext, snap: PlaneReadSnapshotBridge, *, refresh: bool = True) -> ResultView:
        if refresh:
            self._refresh_review_store()
        now = datetime.now(timezone.utc)
        snap, members, cycles, reviewer = self._context(actor, snap)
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
        if self._execution_audits is not None:
            audits.extend(e for aid in ids for e in self._execution_audits(aid))
        writes = []
        for av in views:
            ex = av.execution
            if (ex is None or not ex.plane_work_item_id or ex.readback is None or ex.readback.confirmed is not True
                    or ex.readback.plane_work_item_id != ex.plane_work_item_id):
                continue
            item = snap.get_work_item(ex.plane_work_item_id).item
            if item and item.work_item_id == ex.plane_work_item_id and item.project_id == actor.project_id:
                writes.append((av.action.action_id, item))
        events.sort(key=lambda e: e.occurred_at)
        return ResultView(actor=actor, actions=views, status_counts=dict(Counter(v.action.status.value for v in views)),
                          audit_events=sorted(audits, key=lambda e: e.occurred_at), trace_events=_dedupe(events),
                          batch_summaries=batches, plane_writes=writes)

    def get_work_items_view(self, token: str | None) -> WorkItemsView:
        actor, _, _ = self._ctx(token)
        return self._work_items_view(actor, self._snapshot(actor))

    def create_project_report_draft(self, token: str | None, report_kind: str) -> ProjectReportDraft:
        actor, _, _ = self._ctx(token)
        if not self.plane_live:
            raise BackendError(ErrorCode.FORBIDDEN, 'Báo cáo tiến độ thật chỉ khả dụng khi Plane READ đang ở chế độ LIVE.')
        view = self._work_items_view(actor, self._snapshot(actor))
        return build_project_report_draft(view, report_kind=report_kind, author_id=actor.actor_id,
                                          author_name=actor.display_name)

    def save_project_report(self, token: str | None, draft: ProjectReportDraft, *, title: str, body: str,
                            confirmed: bool) -> ProjectReport:
        actor, _, _ = self._ctx(token)
        if self._report_store is None:
            raise BackendError(ErrorCode.UPSTREAM_ERROR, 'Kho lưu báo cáo chưa được cấu hình.')
        if draft.project_id != actor.project_id or draft.author_id != actor.actor_id:
            raise BackendError(ErrorCode.FORBIDDEN, 'Bản nháp không thuộc project hoặc người dùng hiện tại.')
        try:
            return self._report_store.save(draft, title=title, body=body, confirmed=confirmed)
        except ReportError as exc:
            raise BackendError(ErrorCode.VALIDATION_FAILED, str(exc)) from exc
        except ReportStoreError as exc:
            raise BackendError(ErrorCode.UPSTREAM_ERROR, str(exc)) from exc

    def list_project_reports(self, token: str | None) -> list[ProjectReport]:
        actor, _, _ = self._ctx(token)
        if self._report_store is None:
            raise BackendError(ErrorCode.UPSTREAM_ERROR, 'Kho lưu báo cáo chưa được cấu hình.')
        try:
            return self._report_store.list_for_project(actor.project_id)
        except ReportStoreError as exc:
            raise BackendError(ErrorCode.UPSTREAM_ERROR, str(exc)) from exc

    def get_project_report(self, token: str | None, report_id: str) -> ProjectReport:
        actor, _, _ = self._ctx(token)
        if self._report_store is None:
            raise BackendError(ErrorCode.UPSTREAM_ERROR, 'Kho lưu báo cáo chưa được cấu hình.')
        try:
            report = self._report_store.get_for_project(report_id, actor.project_id)
        except ReportStoreError as exc:
            raise BackendError(ErrorCode.UPSTREAM_ERROR, str(exc)) from exc
        if report is None:
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy báo cáo trong project hiện tại.')
        return report

    def submit_saved_report_to_f02(self, token: str | None, report_id: str) -> str:
        report = self.get_project_report(token, report_id)
        if report.report_kind != 'MEETING_MINUTES':
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Chỉ biên bản rà soát mới được gửi qua F02.')
        return self.submit_meeting(token, report.body)

    def _work_items_view(self, actor: ActorContext, snap: PlaneReadSnapshotBridge) -> WorkItemsView:
        items, members, cycles =snap.search_work_items(None), snap.list_members(), snap.list_cycles()
        labels, states = snap.list_labels(), snap.list_states()
        return WorkItemsView(
            actor=actor, items=list(items.items), states=[(s.id, s.name) for s in states.items],
            done_state_ids=frozenset(), done_states_known=False,   # MAPPING_NOTES['done_states']
            members={m.member_id: m.preferred_name for m in members.items},
            assignable_members=[(m.member_id, m.preferred_name) for m in members.items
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
    ActionStatus.APPROVED: ('Đã duyệt. Nếu F08 worker chưa chạy thì task chưa được ghi lên Plane; '
                            'khởi động worker riêng bằng python -m executor.watch_approved.'),
}


def _status_note(status: ActionStatus) -> str | None:
    return _NOTES.get(status)


def _recommendation_view(st: AgentGraphState, action: Any) -> RecommendationView | None:
    """Gợi ý F03 mà CHÍNH action này tham chiếu (assignment_resolution=RECOMMENDED: người dùng chọn ở F06).

    Chỉ gắn khi khớp đủ: action.recommendation_id == state.recommendation.recommendation_id, cùng project, và
    f03_outcome=RECOMMENDED trỏ đúng recommendation đó. Không khớp → None (không gắn gợi ý của action/draft khác).

    verified=True: F03 production (f03.recommend.recommend_assignees) chạy F07 validator.recommendation.
    verify_recommendation TRƯỚC khi trả; F07 từ chối → tool ERROR VALIDATION_FAILED → graph BLOCKED, Recommendation
    không bao giờ vào state/f03_outcome RECOMMENDED. Không tự chọn assignee: payload giữ nguyên (assignee_ids trống);
    lựa chọn đi qua EDIT → F07 validate + F06 approval + F07 revalidate như mọi thay đổi khác."""
    rec, outcome = st.recommendation, st.f03_outcome
    rec_id = getattr(action, 'recommendation_id', None)
    if rec_id is not None and action.source_feature == SourceFeature.F01:
        # §4.5: F03 cho TỪNG hạng mục F01 (state.item_recommendations; guard F01 đã đối chiếu id + title + project).
        item_rec = st.item_recommendations.get(rec_id)
        if item_rec is None or item_rec.recommendation_id != rec_id or item_rec.project_id != action.project_id:
            return None
        return RecommendationView(recommendation=item_rec, verified=True, verify_errors=[])
    if (rec is None or outcome is None or rec_id is None or rec_id != rec.recommendation_id
            or outcome.status != 'RECOMMENDED' or outcome.recommendation_id != rec.recommendation_id
            or rec.project_id != action.project_id):
        return None
    return RecommendationView(recommendation=rec, verified=True, verify_errors=[])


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


def _env_project_ids() -> list[str]:
    """Allowlist project từ TASKMATE_PLANE_PROJECT_IDS (giữ thứ tự, bỏ khoảng trắng)."""
    return [p.strip() for p in (os.getenv('TASKMATE_PLANE_PROJECT_IDS') or '').split(',') if p.strip()]


def _actor_project_entries(raw: dict) -> list[tuple[str, str]]:
    """(project_id, taskmate_role) của MỘT actor trong danh bạ.

    Hỗ trợ hai định dạng (tương thích ngược):
    - v1: {"project_id": "...", "taskmate_role": "OWNER"} — một dòng cho mỗi cặp actor/project;
    - v2: {"projects": ["<id>", {"project_id": "<id>", "taskmate_role": "MEMBER"}], "taskmate_role": "OWNER"}
      hoặc {"projects": "*"} = mọi project trong TASKMATE_PLANE_PROJECT_IDS. Vai trò riêng của project ghi đè vai trò
      mặc định của actor. Membership Plane vẫn được xác minh lại khi đăng nhập/đổi project (fail-closed)."""
    default_role = raw.get('taskmate_role')
    if 'project_id' in raw:
        if 'projects' in raw:
            raise ValueError('actor trong TASKMATE_UI_ACTORS_FILE không được khai báo cả project_id và projects')
        return [(raw['project_id'], default_role)]
    projects = raw.get('projects')
    if projects == '*':
        projects = _env_project_ids()
        if not projects:
            raise ValueError('"projects": "*" trong TASKMATE_UI_ACTORS_FILE cần TASKMATE_PLANE_PROJECT_IDS')
    if not isinstance(projects, list) or not projects:
        raise ValueError('actor trong TASKMATE_UI_ACTORS_FILE cần project_id hoặc danh sách projects')
    out: list[tuple[str, str]] = []
    for entry in projects:
        if isinstance(entry, str):
            out.append((entry, default_role))
        elif isinstance(entry, dict) and isinstance(entry.get('project_id'), str):
            out.append((entry['project_id'], entry.get('taskmate_role') or default_role))
        else:
            raise ValueError('mục projects trong TASKMATE_UI_ACTORS_FILE phải là project ID hoặc {project_id, ...}')
    return out


def _load_actors(path: str | None) -> tuple[list[AgentActor], dict[str, str]]:
    if not path:
        return list(DEFAULT_ACTORS), {_SANDBOX_PROJECT: 'Sandbox (Plane MOCK)'}
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    actors = []
    for raw in data['actors']:
        for project_id, role in _actor_project_entries(raw):
            if not role:
                raise ValueError('actor trong TASKMATE_UI_ACTORS_FILE thiếu taskmate_role')
            actors.append(AgentActor(raw['actor_id'], raw['display_name'], project_id.strip(),
                                     raw['plane_member_id'], ApproverRole(role)))
    actor_projects = [(actor.actor_id, actor.project_id) for actor in actors]
    if len(set(actor_projects)) != len(actor_projects):
        raise ValueError('TASKMATE_UI_ACTORS_FILE chứa actor/project mapping bị trùng')
    return actors, dict(data.get('project_names') or {})


__all__ = ['AgentBackend', 'AgentActor', 'UnavailableLLM', 'DEFAULT_ACTORS', 'MAPPING_NOTES', 'describe_state']
