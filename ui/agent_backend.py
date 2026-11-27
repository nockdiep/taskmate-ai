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

from agent.hitl import review_due, reviewer_allowed
from agent.ports import LLMUnavailableError, UserReply
from agent.runner import ThreadBusyError
from agent.routing import read_only_recommendation
from agent.state import AgentGraphState
from runtime import Runtime, StaticSessionDirectory, build_runtime
from runtime.wiring import PlaneReadSnapshotBridge
from shared.models import (
    ActionStatus,
    ApproverRole,
    ErrorCode,
    SourceFeature,
    StopReason,
    ToolBudget,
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
    EditView,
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
from agent.f01 import f01_answer
from shared.models import SourceFeature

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
    'f08': ('Process UI không giữ WRITE (G07). F08 live chạy ở process riêng: python -m executor.run_approved '
            '(cùng data dir F06); offline: python -m executor.mock_ui (Plane MOCK).'),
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
    created_at: datetime
    trace_ids: list[str] = field(default_factory=list)


@dataclass
class _Session:
    chat: list[dict] = field(default_factory=list)
    current_thread: str | None = None
    processing_chat: bool = False
    conversation_id: str | None = None      # hội thoại AI Workspace đang mở (ui.conversations, lớp ứng dụng)


WORKSPACE_MODE_ENV = 'TASKMATE_WORKSPACE_MODE'


def workspace_mode_from_env() -> bool:
    """TASKMATE_WORKSPACE_MODE=1: đăng nhập theo member, chọn project trên UI (không cần --project-id)."""
    return (os.getenv(WORKSPACE_MODE_ENV) or '').strip().lower() in ('1', 'true', 'yes', 'on')


ROLE_SOURCE_ENV = 'TASKMATE_ROLE_SOURCE'


def role_source_from_env(plane_live: bool) -> str:
    """Nguồn vai trò TaskMate ở workspace mode: 'plane' (project role đã xác minh, mặc định khi Plane live) hoặc
    'directory' (danh bạ phiên — tương thích, mặc định khi Plane mock). Giá trị lạ → ValueError (không đoán)."""
    value = (os.getenv(ROLE_SOURCE_ENV) or ('plane' if plane_live else 'directory')).strip().lower()
    if value not in ('plane', 'directory'):
        raise ValueError(f'{ROLE_SOURCE_ENV} phải là plane hoặc directory')
    return value


def f03_factory_from_env():
    """F03 (RecommenderPort) cho runtime: F03RecommenderAdapter đọc members/Work Item qua CÙNG PlaneReadPort của runtime
    (f03.plane_source), hồ sơ kỹ năng từ SQLite TASKMATE_F03_SKILL_DB nếu có. Thiếu LLM_API_KEY → LLM_UNAVAILABLE.
    TASKMATE_F03=off → None (F03_UNAVAILABLE)."""
    if (os.getenv('TASKMATE_F03') or 'on').strip().lower() in ('off', '0', 'false', 'no'):
        return None
    skill_db = os.getenv('TASKMATE_F03_SKILL_DB') or None
    off = ('off', '0', 'false', 'no')
    index_on = (os.getenv('TASKMATE_F03_INDEX') or 'on').strip().lower() not in off
    semantic_on = (os.getenv('TASKMATE_F03_SEMANTIC') or 'on').strip().lower() not in off
    index_dir = (os.getenv('TASKMATE_F03_INDEX_DIR')
                 or str(Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent') / 'f03'))

    def factory(plane):
        from f03.agent_adapter import F03RecommenderAdapter
        live_index = None
        if index_on:
            # B2: index Live (SQLite FTS + Chroma) dong bo tu Plane READ; cung file SQLite chua ho so ky nang
            # (f03.skill_import) tru khi TASKMATE_F03_SKILL_DB chi dinh rieng. Model embedding chi tai o worker nen.
            from f03.index_sync import LiveIndex
            live_index = LiveIndex(index_dir, semantic=semantic_on)
            live_index.warm_up()
        skills = Path(skill_db) if skill_db else (live_index.db_path if live_index is not None else None)
        return F03RecommenderAdapter(plane=plane, skill_db_path=skills, live_index=live_index)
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
                 directory: ActorDirectory | None = None):
        if not actors and directory is None:
            raise ValueError('cần ít nhất một actor trong danh bạ phiên')
        self.runtime = runtime
        self._actors = {a.actor_id: a for a in actors}
        self._project_names = dict(project_names or {})
        self._sessions = SandboxSessionStore()
        # Workspace mode: đăng nhập theo member, chọn project sau; danh bạ đọc lại được (ActorDirectory).
        self._directory = directory
        self.workspace_mode = directory is not None
        self._members = _WorkspaceSessions(self._sessions)
        # Hội thoại AI Workspace: SQLite riêng của lớp ứng dụng cạnh trace.sqlite3 (không đụng store lõi).
        from ui.conversations import ConversationStore
        trace_path = str(getattr(runtime.trace_store, 'path', ':memory:'))
        self._conversations = ConversationStore(
            ':memory:' if trace_path == ':memory:' else Path(trace_path).parent / 'ui_conversations.sqlite3')
        self._ui: dict[str, _Session] = {}
        self._threads: dict[str, _Thread] = {}
        self._lock = threading.RLock()
        self._exit = exit_stack
        self.llm_configured = llm_configured
        self.plane_live = plane_live
        self.write_label: str | None = None
        self._execution_audits = None

    # ------------------------------------------------------------------ dựng từ môi trường

    @classmethod
    def from_env(cls) -> 'AgentBackend':
        """TASKMATE_UI_DATA_DIR (mặc định ./data/ui_agent), LLM_API_KEY (thiếu → LLM_UNAVAILABLE thật),
        TASKMATE_PLANE_MODE=mock|live (live cần PLANE_* + TASKMATE_PLANE_PROJECT_IDS — NOT VERIFIED),
        TASKMATE_UI_ACTORS_FILE (JSON danh bạ phiên; thiếu → danh bạ sandbox của Plane mock),
        TASKMATE_F03=off (tắt F03; mặc định bật), TASKMATE_F03_SKILL_DB (SQLite có bảng skill_profiles, tùy chọn)."""
        data_dir = Path(os.getenv('TASKMATE_UI_DATA_DIR') or 'data/ui_agent')
        llm_configured = bool(os.getenv('LLM_API_KEY'))
        if llm_configured:
            from agent.llm_anthropic import AnthropicLLM
            llm: Any = AnthropicLLM.from_settings()
        else:
            llm = UnavailableLLM()
        plane = None
        plane_live = (os.getenv('TASKMATE_PLANE_MODE') or 'mock').strip().lower() == 'live'
        if cls._runtime_hook is not None and plane_live:
            raise ValueError('runtime hook (F08 MOCK offline) chỉ dùng với Plane MOCK — không kết hợp Plane live')
        directory: Any = None
        role_source = role_source_from_env(plane_live) if workspace_mode_from_env() else 'directory'
        if workspace_mode_from_env() and role_source == 'plane':
            # Workspace + nguồn vai trò Plane: phạm vi = discovery REST v2, vai trò = project role (không khai báo tay).
            if not plane_live:
                raise ValueError('TASKMATE_ROLE_SOURCE=plane cần TASKMATE_PLANE_MODE=live (discovery Plane Cloud)')
            from plane.mcp_read_adapter import resolve_live_config
            from plane.workspace_discovery import CloudWorkspaceProjects
            cfg = resolve_live_config()
            directory = PlaneRoleDirectory(CloudWorkspaceProjects(workspace_slug=cfg['slug'], api_key=cfg['key']))
            actors, names, sessions = [], {}, directory
        elif workspace_mode_from_env():
            # Workspace: phạm vi project = danh bạ phiên (đọc lại khi file đổi), không cần project_id lúc khởi động.
            directory = ActorDirectory(os.getenv('TASKMATE_UI_ACTORS_FILE'))
            actors, names = directory.actors(), directory.project_names()
            sessions = directory
        else:
            actors, names = _load_actors(os.getenv('TASKMATE_UI_ACTORS_FILE'))
            sessions = StaticSessionDirectory({(a.actor_id, a.project_id): a.taskmate_role for a in actors})
        with ExitStack() as stack:
            hook = cls._runtime_hook() if cls._runtime_hook is not None else {}
            if hook.get('close') is not None:
                stack.callback(hook['close'])
            if plane_live:
                from plane.mcp_read_adapter import PlaneMCPReadAdapter
                if directory is not None:
                    plane = stack.enter_context(PlaneMCPReadAdapter.connect(
                        allowed_project_ids=directory.project_ids, actor_projects=directory.projects_of_member))
                else:
                    ids = [p for p in (os.getenv('TASKMATE_PLANE_PROJECT_IDS') or '').split(',') if p.strip()]
                    if not ids:
                        raise ValueError('TASKMATE_PLANE_MODE=live cần TASKMATE_PLANE_PROJECT_IDS')
                    plane = stack.enter_context(PlaneMCPReadAdapter.connect(allowed_project_ids=ids))
            else:
                plane = hook.get('plane')
            if isinstance(directory, PlaneRoleDirectory):
                directory.bind(plane)
            rt = build_runtime(data_dir=data_dir, llm=llm, sessions=sessions, plane=plane,
                               recommender_factory=f03_factory_from_env(), executor_factory=hook.get('executor_factory'))
            backend = cls(rt, actors, project_names=names, llm_configured=llm_configured, plane_live=plane_live,
                          directory=directory)
            backend._exit = stack.pop_all()
        backend.write_label = hook.get('write_label')
        backend._execution_audits = hook.get('audit_events')
        return backend

    def close(self) -> None:
        self._conversations.close()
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
        if self._directory is not None:
            return self._directory.project_names().get(project_id) or self._project_names.get(project_id) or project_id
        return self._project_names.get(project_id) or project_id

    # ------------------------------------------------------------------ workspace mode: member → dự án của tôi

    def _require_workspace(self) -> Any:
        if self._directory is None:
            raise BackendError(ErrorCode.FORBIDDEN, 'Chức năng chỉ có ở chế độ workspace.')
        return self._directory

    def _roster_or_none(self, project_id: str, snap: PlaneReadSnapshotBridge | None = None):
        """Roster Plane ĐẦY ĐỦ của project, hoặc None nếu chưa đọc đủ (không bao giờ coi đọc thiếu là danh sách đủ)."""
        page = (snap or PlaneReadSnapshotBridge(self.runtime.plane, project_id)).list_members()
        if not page.complete:
            return None
        return {m.member_id: m for m in page.items if m.project_id == project_id}

    def _plane_project_names(self, member_id: str) -> tuple[dict[str, str], bool]:
        """Tên project từ Plane READ list_projects (lọc theo actor_projects của member). Chỉ dùng để HIỂN THỊ tên —
        quyền truy cập luôn xác minh riêng từng project (danh bạ ∩ roster)."""
        discovered = getattr(self._directory, 'discovered_names', None)
        if callable(discovered):
            return discovered()          # nguồn Plane: tên từ discovery REST v2 đầy đủ
        try:
            res = self.runtime.plane.list_projects(actor_scope=member_id, timeout_s=10.0)
        except Exception:  # noqa: BLE001 — chưa đọc được tên: dùng tên trong danh bạ
            return {}, False
        page = getattr(res, 'data', None)
        if getattr(res, 'status', None) == 'ERROR' or page is None:
            return {}, False
        return {p.project_id: p.name for p in page.items}, bool(page.complete)

    def list_login_members(self) -> MemberLoginView:
        """Màn hình đăng nhập workspace (danh tính sandbox, chưa có IdP). Nguồn danh tính theo directory:
        danh bạ phiên (ActorDirectory) hoặc roster dự án Plane đã đọc ĐỦ có vai trò admin/contributor
        (PlaneRoleDirectory). Full name từ roster Plane; roster chưa đọc đủ → báo rõ, không coi là đầy đủ."""
        directory = self._require_workspace()
        rosters = {pid: self._roster_or_none(pid) for pid in sorted(directory.project_ids())}
        names: dict[str, str] = {}
        for roster in rosters.values():
            for mid, m in (roster or {}).items():
                names.setdefault(mid, m.full_name or m.preferred_name)
        verified = all(r is not None for r in rosters.values())
        options = []
        for mid, fallback in directory.login_members(rosters).items():
            if mid not in names:
                verified = False
            options.append(MemberOption(mid, names.get(mid) or fallback))
        return MemberLoginView(members=sorted(options, key=lambda m: m.full_name.casefold()),
                               names_verified=verified and directory.error is None,
                               source='plane' if isinstance(directory, PlaneRoleDirectory) else 'directory',
                               error=directory.error)

    def login_member(self, member_id: str) -> str:
        directory = self._require_workspace()

        if not member_id:
            raise BackendError(
                ErrorCode.NOT_FOUND,
                'Chưa chọn thành viên.'
            )

        if isinstance(directory, PlaneRoleDirectory):
            project_ids = directory.project_ids()
            incomplete = directory.error is not None

            for pid in sorted(project_ids):
                roster = self._roster_or_none(pid)

                if roster is None:
                    incomplete = True
                    continue

                member = roster.get(member_id)

                if taskmate_role_from_plane(member) is not None:
                    return self._members.create(
                        member_id,
                        member.full_name or member.preferred_name
                    )

            if incomplete:
                raise BackendError(
                    ErrorCode.PAGINATION_INCOMPLETE,
                    'Chưa xác minh được danh tính từ Plane. Vui lòng thử lại.'
                )

            raise BackendError(
                ErrorCode.NOT_FOUND,
                'Không tìm thấy thành viên trong danh tính được phép.'
            )

        option = next(
            (m for m in self.list_login_members().members
             if m.member_id == member_id),
            None
        )

        if option is None:
            raise BackendError(
                ErrorCode.NOT_FOUND,
                'Không tìm thấy thành viên trong danh tính được phép.'
            )

        return self._members.create(member_id, option.full_name)

    def _access(self, member_id: str, project_id: str,
                snap: PlaneReadSnapshotBridge | None = None) -> tuple[str, AgentActor | None, Any]:
        """('OK', entry, member) | ('UNVERIFIED', None, None) | ('DENIED', None, None) — đọc roster Plane MỚI."""
        roster = self._roster_or_none(project_id, snap)
        if roster is None:
            return 'UNVERIFIED', None, None
        member = roster.get(member_id)
        if member is None or member.status != 'active':
            return 'DENIED', None, None
        entry = self._directory.entry(member_id, project_id, member=member)
        return ('OK', entry, member) if entry is not None else ('DENIED', None, None)

    def _member(self, member_token: str | None) -> _MemberSession:
        rec = self._members.get(member_token)
        if rec is None:
            raise BackendError(ErrorCode.AUTH_FAILED, 'Phiên đăng nhập không hợp lệ hoặc đã hết hạn. Hãy đăng nhập lại.')
        return rec

    def whoami_member(self, member_token: str | None) -> MemberOption:
        rec = self._member(member_token)
        return MemberOption(rec.member_id, rec.full_name)

    def logout_member(self, member_token: str | None) -> None:
        """Thu hồi phiên member VÀ mọi phiên project của nó. Approval đã gửi vẫn nằm trong F06 store (F08 xử lý tiếp)."""
        self._members.revoke(member_token)

    def list_my_projects(self, member_token: str | None) -> MyProjectsView:
        """Dự án của tôi: chỉ project member có vai trò TaskMate theo directory VÀ có trong roster Plane ĐẦY ĐỦ, active.
        Roster đọc thiếu/lỗi → project vào `unverified` (không mở được — fail closed)."""
        directory = self._require_workspace()
        rec = self._member(member_token)
        refresh = getattr(directory, 'refresh', None)
        if callable(refresh):
            refresh()
        plane_names, names_complete = self._plane_project_names(rec.member_id)
        ok, unverified = [], []
        for pid in sorted(directory.candidate_projects(rec.member_id)):
            name = plane_names.get(pid) or self._project_name(pid)
            snap = PlaneReadSnapshotBridge(self.runtime.plane, pid)
            status, entry, member = self._access(rec.member_id, pid, snap)
            if status == 'UNVERIFIED':
                known = directory.entry(rec.member_id, pid) if isinstance(directory, ActorDirectory) else None
                unverified.append(MyProject(pid, name, known.taskmate_role if known else ApproverRole.MEMBER,
                                            note='Chưa đọc đủ danh sách thành viên trên Plane.'))
            elif status == 'OK':
                ok.append(MyProject(pid, name, entry.taskmate_role, plane_role=member.role))
        return MyProjectsView(member=MemberOption(rec.member_id, rec.full_name),
                              projects=sorted(ok, key=lambda p: p.name.casefold()), unverified=unverified,
                              names_complete=names_complete, directory_error=directory.error)

    def select_project(self, member_token: str | None, project_id: str) -> str:
        """Xác lập project context PHÍA SERVER sau khi kiểm tra quyền (đọc lại roster Plane ngay lúc này).
        Trả session token của project; quay lại project đã mở → dùng lại đúng phiên cũ (giữ chat/thread/đề xuất);
        vai trò đổi trên Plane → cập nhật vai trò hiển thị của phiên, F07/F08 luôn tự đọc lại vai trò hiện hành."""
        directory = self._require_workspace()
        rec = self._member(member_token)
        candidates = directory.candidate_projects(rec.member_id)

        if directory.error is not None:
            raise BackendError(
                ErrorCode.PAGINATION_INCOMPLETE,
                'Tạm thời chưa xác minh được danh sách dự án từ Plane. Vui lòng thử lại.'
            )

        if not project_id or project_id not in candidates:
            raise BackendError(
                ErrorCode.FORBIDDEN,
                'Bạn không có quyền truy cập dự án này.',
                policy_rule_id='F07-SCOPE-001'
            )
        status, entry, member = self._access(rec.member_id, project_id)
        if status == 'UNVERIFIED':
            raise BackendError(ErrorCode.PAGINATION_INCOMPLETE,
                               'Không thể xác minh đầy đủ danh sách thành viên Plane của dự án; tạm thời chưa mở được.')
        if status != 'OK':
            raise BackendError(ErrorCode.FORBIDDEN, 'Bạn không (còn) là thành viên có quyền của dự án này trên Plane.',
                               policy_rule_id='F07-SCOPE-001')
        plane_names, _ = self._plane_project_names(rec.member_id)
        ctx = ActorContext(actor_id=entry.actor_id, display_name=rec.full_name, project_id=project_id,
                           project_name=plane_names.get(project_id) or self._project_name(project_id),
                           plane_member_id=rec.member_id, taskmate_role=entry.taskmate_role,
                           plane_role=member.role or 'unknown')
        with self._lock:
            old = rec.project_tokens.get(project_id)
        current = self._sessions.get(old) if old else None
        if (current is not None and current.actor.actor_id == entry.actor_id
                and current.actor.project_id == project_id and current.actor.plane_member_id == rec.member_id):
            current.actor = ctx                          # cùng phiên (chat/thread giữ nguyên), vai trò hiện hành
            return old
        if old:
            self._sessions.revoke(old)
        token, _ = self._sessions.create(ctx)
        with self._lock:
            rec.project_tokens[project_id] = token
        return token

    # ------------------------------------------------------------------ UI redesign: helper CHỈ ĐỌC

    def pending_review_count(self, token: str | None) -> int:
        """READ-ONLY (badge sidebar): số action đang chờ quyết định trong các review PENDING của project của phiên.
        Đọc F06 store + checkpoint (không đọc Plane, không ghi gì). Action đã có APPROVE/REJECT còn hiệu lực cho đúng
        revision/hash hiện tại (kể cả khi nhóm chưa hoàn tất) không tính là đang chờ."""
        actor, _, _ = self._ctx(token)
        self._refresh_review_store()
        return self._pending_count_for_project(actor.project_id)

    def _pending_count_for_project(self, project_id: str) -> int:
        now = datetime.now(timezone.utc)
        n = 0
        for _, st in self._project_threads(project_id):
            req = self._effective_review(st, now) if st.review_request_id else None
            if req is None or req.status != 'PENDING':
                continue
            approvals = self.runtime.review.approvals(st.review_request_id)
            doc, _, _ = self._review_documents(st.review_request_id)
            for a in st.draft_actions:
                if a.action_id not in req.action_ids or a.status != ActionStatus.PENDING_REVIEW:
                    continue
                cur = doc.get(a.action_id)
                cur = cur if cur is not None and cur.revision > a.revision else a
                decided = any(p.action_id == cur.action_id and p.revision == cur.revision
                              and p.reviewed_payload_hash == cur.payload_hash and p.invalidated_at is None
                              and p.decision.value in ('APPROVE', 'REJECT') for p in approvals)
                n += not decided
        return n

    def workspace_overview_views(self, member_token: str | None) -> 'WorkspaceOverview':
        """READ-ONLY (Dashboard tổng hợp, workspace mode): ảnh đọc Work Item của MỌI dự án member được phép truy cập.

        Quyền từng dự án kiểm tra ĐÚNG như select_project (directory ∩ roster Plane đọc lại ngay — `_access`); dự án
        chưa xác minh được → `unverified`, không đọc Work Item. KHÔNG tạo phiên project, KHÔNG đổi project đang hoạt
        động, KHÔNG chạy Agent/F03/RAG, KHÔNG ghi. Kết quả chỉ để hiển thị — không dùng để cấp quyền."""
        directory = self._require_workspace()
        rec = self._member(member_token)
        self._refresh_review_store()
        plane_names, names_complete = self._plane_project_names(rec.member_id)
        entries, unverified = [], []
        for pid in sorted(directory.candidate_projects(rec.member_id)):
            name = plane_names.get(pid) or self._project_name(pid)
            snap = PlaneReadSnapshotBridge(self.runtime.plane, pid)   # roster + view share one read snapshot
            status, entry, member = self._access(rec.member_id, pid, snap)
            if status == 'UNVERIFIED':
                unverified.append(MyProject(pid, name, ApproverRole.MEMBER,
                                            note='Chưa đọc đủ danh sách thành viên trên Plane.'))
                continue
            if status != 'OK':
                continue
            ctx = ActorContext(actor_id=entry.actor_id, display_name=rec.full_name, project_id=pid, project_name=name,
                               plane_member_id=rec.member_id, taskmate_role=entry.taskmate_role,
                               plane_role=member.role or 'unknown')
            entries.append(ProjectOverviewEntry(
                project=MyProject(pid, name, entry.taskmate_role, plane_role=member.role),
                view=self._work_items_view(ctx, snap), pending_reviews=self._pending_count_for_project(pid)))
        return WorkspaceOverview(member=MemberOption(rec.member_id, rec.full_name), entries=entries,
                                 unverified=unverified, names_complete=names_complete,
                                 directory_error=directory.error, fetched_at=datetime.now(timezone.utc))

    def login_sandbox(self, actor_id: str, project_id: str) -> str:
        """Đăng nhập GIẢ LẬP: điểm duy nhất nhận actor_id từ UI, chỉ để chọn danh tính trong danh bạ phía server."""
        if self._directory is not None:
            raise BackendError(ErrorCode.FORBIDDEN, 'Chế độ workspace: đăng nhập bằng thành viên rồi chọn dự án.')
        a = self._actors.get(actor_id)
        if a is None or a.project_id != project_id:
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy actor trong project của danh bạ.')
        if self.plane_live:
            # Re-read at login so a stale rendered option cannot create a session after membership removal.
            member = self._complete_member_roster(project_id).get(a.plane_member_id)
            if member is None:
                raise BackendError(ErrorCode.FORBIDDEN,
                                   'Actor được cấu hình không còn là thành viên của project trên Plane.')
            display_name, role = member.preferred_name, member.role
        else:
            display_name = a.display_name
            role = PlaneReadSnapshotBridge(self.runtime.plane, project_id).plane_role_of(a.plane_member_id)
        ctx = ActorContext(actor_id=a.actor_id, display_name=display_name, project_id=project_id,
                           project_name=self._project_name(project_id), plane_member_id=a.plane_member_id,
                           taskmate_role=a.taskmate_role, plane_role=role or 'unknown')
        token, _ = self._sessions.create(ctx)
        return token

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

        known = {t.thread_id for t in threads}
        restored_states = {}

        durable_ids = getattr(self.runtime.review, 'review_thread_ids', None)

        if durable_ids:
            for thread_id in sorted(durable_ids(project_id) - known):
                st = self._state(thread_id)

                if st is not None and st.project_id == project_id and st.draft_actions:
                    restored_states[thread_id] = st

                    threads.append(_Thread(
                        thread_id,
                        project_id,
                        st.session_user_id,
                        '',
                        min(action.created_at for action in st.draft_actions)
                    ))

        out = []

        for t in sorted(threads, key=lambda t: t.created_at):
            st = restored_states.get(t.thread_id)

            if st is None:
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
        text = (text or '').strip()
        if not text:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Tin nhắn trống.')
        if len(text) > MAX_CHAT_CHARS:
            raise BackendError(ErrorCode.VALIDATION_FAILED,
                               f'Tin nhắn dài {len(text)} ký tự, vượt giới hạn {MAX_CHAT_CHARS}; hãy tách nhỏ '
                               '(không cắt bớt để tránh mất nội dung).')
        if self.plane_live:
            self._snapshot(actor)
        self._ensure_conversation(actor, ui)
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
                    project_id=actor.project_id, session_member_id=actor.plane_member_id,
                    previous_exchange=[{'role': msg['role'], 'content': msg['content']} for msg in ui.chat[-3:-1]
                                       if msg.get('role') in ('USER', 'ASSISTANT') and msg.get('content')])
            reply = describe_state(state)
            with self._lock:
                message = {'role': 'ASSISTANT', 'content': reply}
                thread = self._threads.get(ui.current_thread)
                recommendation = None
                if (thread and thread.session_id == rec.session_id and thread.thread_id == state.thread_id
                        and thread.session_user_id == state.session_user_id == actor.actor_id
                        and thread.project_id == actor.project_id):
                    recommendation = _read_only_recommendation_view(state, actor.project_id)
                if recommendation is not None:
                    message['recommendation'] = {
                        'recommendation': recommendation.recommendation.model_dump(mode='json'),
                        'verified': recommendation.verified,
                        'verify_errors': [],
                    }
                ui.chat.append(message)
            return reply
        except ThreadBusyError as exc:
            raise BackendError(ErrorCode.VALIDATION_FAILED, 'Hội thoại đang chờ xử lý, thử lại sau.') from exc
        finally:
            with self._lock:
                ui.processing_chat = False
            self._persist_conversation(ui)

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
        if self.plane_live:
            self._snapshot(actor)
        self._ensure_conversation(actor, ui)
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
            self._persist_conversation(ui)

    def answer_clarification(self, token: str | None, value: str) -> str:
        if value == 'cancel':
            _, _, ui = self._ctx(token)
            ui.current_thread = None
            ui.chat.append({'role': 'ASSISTANT', 'content': '[Agent] Đã bỏ câu hỏi đang chờ; chưa có đề xuất nào.'})
            self._persist_conversation(ui)
            return ui.chat[-1]['content']
        return self.send_chat(token, value)

    def session_proposal_ids(self, token: str | None) -> list[str]:
        """action_id do hội thoại của PHIÊN này tạo (mới nhất trước) — từ draft_actions của các thread của phiên."""
        actor, rec, ui = self._ctx(token)
        ids: list[str] = []
        for t, st in reversed(self._project_threads(actor.project_id)):
            if self._in_conversation(t, rec, ui):
                ids += [a.action_id for a in st.draft_actions if a.action_id not in ids]
        return ids

    # ------------------------------------------------------------------ hội thoại AI Workspace (lớp ứng dụng)

    def _in_conversation(self, thread: '_Thread', rec: Any, ui: '_Session') -> bool:
        """Thread thuộc hội thoại đang mở (liên kết bền trong ui.conversations); chưa có hội thoại → theo phiên."""
        if ui.conversation_id:
            return thread.thread_id in set(self._conversations.threads(ui.conversation_id))
        return thread.session_id == rec.session_id

    def _ensure_conversation(self, actor: ActorContext, ui: '_Session') -> None:
        if not self._conversations.owns(ui.conversation_id, actor.plane_member_id, actor.project_id):
            ui.conversation_id = self._conversations.create(actor.plane_member_id, actor.project_id)

    def _persist_conversation(self, ui: '_Session') -> None:
        cid = ui.conversation_id
        if not cid:
            return
        if ui.current_thread:
            self._conversations.link_thread(cid, ui.current_thread)
        self._conversations.sync_messages(cid, list(ui.chat))

    def list_conversations(self, token: str | None) -> list:
        """Hội thoại của CHÍNH member trong dự án của phiên (mới cập nhật nhất trước). Chỉ đọc."""
        from dataclasses import replace
        actor, _, ui = self._ctx(token)
        return [replace(c, is_active=c.conversation_id == ui.conversation_id)
                for c in self._conversations.list(actor.plane_member_id, actor.project_id)]

    def create_conversation(self, token: str | None) -> str:
        """Cuộc trò chuyện mới: chỉ đổi hội thoại đang mở của phiên. KHÔNG xóa / sao chép đề xuất, approval,
        execution nào — chúng vẫn nằm trong F06/F08 store và trang Phê duyệt."""
        actor, _, ui = self._ctx(token)
        with self._lock:
            if ui.processing_chat:
                raise BackendError(ErrorCode.VALIDATION_FAILED, 'Agent đang xử lý tin nhắn trước. Vui lòng chờ kết quả.')
            ui.conversation_id = self._conversations.create(actor.plane_member_id, actor.project_id)
            ui.chat, ui.current_thread = [], None
        return ui.conversation_id

    def select_conversation(self, token: str | None, conversation_id: str) -> None:
        """Mở lại hội thoại cũ (cùng member + dự án): nạp transcript đã lưu; tin nhắn tiếp theo nối vào thread cuối
        (vd. trả lời câu hỏi Agent đang chờ). Chỉ đọc lại — không chạy lại Agent, không tái thực thi."""
        actor, _, ui = self._ctx(token)
        if not self._conversations.owns(conversation_id, actor.plane_member_id, actor.project_id):
            raise BackendError(ErrorCode.NOT_FOUND, 'Không tìm thấy cuộc trò chuyện trong dự án của bạn.')
        with self._lock:
            if ui.processing_chat:
                raise BackendError(ErrorCode.VALIDATION_FAILED, 'Agent đang xử lý tin nhắn trước. Vui lòng chờ kết quả.')
            threads = self._conversations.threads(conversation_id)
            ui.conversation_id = conversation_id
            ui.chat = self._conversations.messages(conversation_id)
            ui.current_thread = threads[-1] if threads else None

    def current_conversation_title(self, token: str | None) -> str | None:
        _, _, ui = self._ctx(token)
        return self._conversations.title(ui.conversation_id) if ui.conversation_id else None

    @property
    def conversations_persistent(self) -> bool:
        return self._conversations.persistent

    # ------------------------------------------------------------------ view models

    def _effective_review(self, st: AgentGraphState, now: datetime):
        req = self.runtime.review.get_request(st.review_request_id) if st.review_request_id else None
        return req.model_copy(update={'status': 'EXPIRED'}) if req and review_due(req, now) else req

    def _action_views(self, actor: ActorContext, st: AgentGraphState, now: datetime,
                      reviewer: Any, members: dict[str, str], cycles: dict[str, str]) -> list[ActionView]:
        req = self._effective_review(st, now)
        approvals = self.runtime.review.approvals(st.review_request_id) if st.review_request_id else []
        execs = {(e.action_id, e.revision): e for e in st.executions}
        doc, edits, rejections = self._review_documents(st.review_request_id)
        views = []
        for a in st.draft_actions:
            # EDIT áp tại chỗ trong F06 khi review còn mở: checkpoint giữ revision cũ tới khi nhóm hoàn tất. Bản hiện tại
            # (revision/hash mới, đã qua F07) là thứ người dùng phải xem và duyệt.
            cur = doc.get(a.action_id)
            edit_validation = None
            if (cur is not None and a.status == ActionStatus.PENDING_REVIEW and cur.revision > a.revision
                    and cur.action_id == a.action_id and cur.project_id == a.project_id):
                a = cur
                edit_validation = next((e.validation for e in reversed(edits)
                                        if e.action_id == a.action_id and e.to_revision == a.revision), None)
            decision = next((p for p in approvals if p.action_id == a.action_id and p.revision == a.revision
                             and p.reviewed_payload_hash == a.payload_hash and p.invalidated_at is None), None)
            if a.status == ActionStatus.PENDING_REVIEW and req:
                if decision and decision.decision.value in ('APPROVE', 'REJECT'):
                    a = a.model_copy(update={'status': ActionStatus.APPROVED if decision.decision.value == 'APPROVE'
                                             else ActionStatus.REJECTED})
                elif req.status == 'EXPIRED':
                    a = a.model_copy(update={'status': ActionStatus.EXPIRED})
            if a.status == ActionStatus.APPROVED and (a.action_id, a.revision) not in execs:
                # F08 live chạy ở process riêng (executor.run_approved) trên CÙNG store F06: Execution bền gắn đúng
                # (action_id, revision, approval) là nguồn đúng; graph state của UI vẫn ghi APPROVED.
                ex = self._durable_execution(a, approvals)
                if ex is not None:
                    execs[(a.action_id, a.revision)] = ex
                    a = a.model_copy(update={'status': ActionStatus(ex.status.value)})
                elif (decision and decision.decision.value == 'APPROVE' and decision.consumed_at is None
                      and decision.expires_at is not None and now >= decision.expires_at
                      and not self.runtime.review.is_claimed(a.action_id, a.revision)):
                    a = a.model_copy(update={'status': ActionStatus.EXPIRED})
            required = (req.required_roles_by_action.get(a.action_id) if req else None) or ApproverRole.OWNER
            pending = (a.status == ActionStatus.PENDING_REVIEW and req is not None and req.status == 'PENDING'
                       and a.action_id in req.action_ids and req.payload_hashes.get(a.action_id) == a.payload_hash
                       and decision is None)
            ok, why = reviewer_allowed(a, reviewer, now) if reviewer is not None else (False, 'NO_REVIEWER')
            if (reviewer and reviewer.taskmate_role == ApproverRole.MEMBER
                    and (required != ApproverRole.MEMBER or st.session_member_id != reviewer.plane_member_id)):
                ok, why = False, 'MEMBER_SCOPE'
            validation = edit_validation or next((v for v in reversed(st.validation_results)
                                                  if v.action_id == a.action_id and v.revision == a.revision), None)
            p = a.payload
            due = getattr(p, 'due_date', None)
            cycle = getattr(p, 'cycle_id', None)
            # Sửa action ĐÃ duyệt: nhóm còn chờ, approval của đúng bản đang xem còn sống, F08 chưa claim, đủ quyền.
            can_edit = bool(ok and req is not None and req.status == 'PENDING' and a.status == ActionStatus.APPROVED
                            and decision is not None and decision.decision.value == 'APPROVE'
                            and decision.consumed_at is None and req.payload_hashes.get(a.action_id) == a.payload_hash
                            and not getattr(self.runtime.review, 'is_claimed', lambda *_: True)(a.action_id, a.revision))
            
            rejected = rejections.get(a.action_id)
            note = _status_note(a.status)
            if rejected is not None and rejected.base_revision == a.revision and rejected.base_payload_hash == a.payload_hash:
                note = ('Bản sửa gần nhất không được lưu vì chưa đạt kiểm tra an toàn: '
                        + '; '.join(e.safe_message for e in rejected.errors) + ' Bản trước đó được giữ nguyên.')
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
                note=note, can_edit=can_edit,
                edits=tuple(EditView(actor_id=e.actor_id, edited_at=e.edited_at, from_revision=e.from_revision,
                                     to_revision=e.to_revision, from_payload_hash=e.from_payload_hash,
                                     to_payload_hash=e.to_payload_hash,
                                     invalidated_approval=e.invalidated_approval_id is not None)
                            for e in edits if e.action_id == a.action_id)))
        return views

    def _review_documents(self, review_request_id: str | None) -> tuple[dict, list, dict]:
        """(action hiện tại, lịch sử EDIT, lý do EDIT bị F07 từ chối) của review trong F06 — rỗng nếu không có."""
        review = self.runtime.review
        if not review_request_id or not hasattr(review, 'current_actions'):
            return {}, [], {}
        return (review.current_actions(review_request_id), review.edit_history(review_request_id),
                review.edit_rejections(review_request_id))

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
        snapshot = PlaneReadSnapshotBridge(self.runtime.plane, actor.project_id)
        if self.plane_live:
            roster = self._roster_or_none(actor.project_id, snapshot)
            if roster is None:
                raise BackendError(ErrorCode.PAGINATION_INCOMPLETE, 'Chưa xác minh được quyền đọc dự án.')
            member = roster.get(actor.plane_member_id)
            if not member or member.status != 'active':
                raise BackendError(ErrorCode.FORBIDDEN, 'Thành viên không còn quyền đọc dự án.')
            if self._directory is not None:
                entry = self._directory.entry(actor.plane_member_id, actor.project_id, member=member)
                if entry is None or entry.actor_id != actor.actor_id:
                    raise BackendError(ErrorCode.FORBIDDEN, 'Phiên không còn quyền đọc dự án.')
        return snapshot

    def _context(self, actor: ActorContext, snap: PlaneReadSnapshotBridge | None = None):
        """Dữ liệu HIỂN THỊ của một lần dựng trang. Reviewer ở đây chỉ để vẽ nút duyệt: tái dùng `snap` thay vì đọc lại
        roster; quyết định thật (submit_review_decisions) vẫn dựng reviewer bằng bản đọc Plane mới."""
        snap = snap or self._snapshot(actor)
        members = {m.member_id: m.preferred_name for m in snap.list_members().items}
        cycles = {c.id: c.name for c in snap.list_cycles().items}
        try:
            reviewer = self.runtime.reviewer(session_user_id=actor.actor_id, project_id=actor.project_id,
                                             plane_member_id=actor.plane_member_id, snapshot=snap)
        except PermissionError as exc:
            print("[REVIEW PERMISSION]", type(exc).__name__, flush=True)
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
        """Thẻ tóm tắt đề xuất của hội thoại trong PHIÊN này (mới nhất trước), KHÔNG đọc Plane: thẻ chỉ dùng action
        (tiêu đề, thao tác, trạng thái). Trạng thái vẫn đọc lại F06/Execution bền như get_result_view. View trả về chỉ
        để hiển thị: không có reviewer → can_decide=False; quyền duyệt kiểm tra ở trang Phê duyệt / submit."""
        actor, rec, ui = self._ctx(token)
        self._refresh_review_store()
        now = datetime.now(timezone.utc)
        views: dict[str, ActionView] = {}       # thứ tự = session_proposal_ids (thread mới nhất trước)
        for t, st in reversed(self._project_threads(actor.project_id)):
            if self._in_conversation(t, rec, ui):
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
            req = self._effective_review(st, now)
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

    def _work_items_view(self, actor: ActorContext, snap: PlaneReadSnapshotBridge) -> WorkItemsView:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=3, thread_name_prefix='dashboard-read') as pool:
            reads = [pool.submit(read) for read in (snap.search_work_items, snap.list_members, snap.list_cycles,
                                                    snap.list_labels, snap.list_states)]
            items, members, cycles, labels, states = (read.result() for read in reads)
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

        snap = self._snapshot(actor)
        members = {
            m.member_id: m.preferred_name
            for m in snap.list_members().items
        }

        return build_trace_view(
            trace_id, summarize(trace_id, events), events,
            member_name=lambda m: members.get(m, m) if m else '—',
            work_item_title=lambda _: None
        )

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
    ActionStatus.APPROVED: ('Đã duyệt. F08 chưa được nối trong process UI (G07) — chưa thực thi, chưa ghi Plane; '
                            'F08 live: python -m executor.run_approved (process riêng).'),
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


def _read_only_recommendation_view(st: AgentGraphState, project_id: str) -> RecommendationView | None:
    """Recommendation cua dung run read-only hien tai; khong tai su dung ket qua cu/khac project/loi."""
    if (st.stop_reason != StopReason.ANSWER_READ_ONLY or st.project_id != project_id
            or st.answer_basis not in ('F03_VERIFIED_RECOMMENDATION', 'LLM_VERIFIED_READ', 'LLM_NO_READ')):
        return None
    rec = read_only_recommendation(st, st.answer_recommendation_id or st.answer_text)
    if rec is None:
        return None
    return RecommendationView(recommendation=rec, verified=True, verify_errors=[])


# limit_kind do graph ghi (agent/graph.py _stop); chỉ diễn đạt lại, không suy đoán nguyên nhân sâu hơn.
_LIMIT_NOTES = {
    'agent_time': (f'hết ngân sách thời gian của Agent ({ToolBudget.model_fields["max_run_seconds"].default}s/run, '
                   '§3.2) — xem trace agent.step để biết bước nào chậm'),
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

        summary = (
            f'Đã lập {len(pending)} đề xuất (F07 đạt), '
            f'đang chờ phê duyệt: {titles}. '
            'Chưa có thay đổi nào trên Plane.'
        )

        if (
            st.f01_result is not None
            and st.proposal_batch is not None
            and st.proposal_batch.source_feature == SourceFeature.F01
            and st.f01_result.batch_id == st.proposal_batch.batch_id
            and st.f01_result.project_id == st.project_id
            and st.f01_result.read_complete
        ):
            work_item_titles = {
                r.source_id: r.name
                for r in st.observed_records.values()
                if r.kind == 'WORK_ITEM' and r.name
            }

            report = f01_answer(
                st.f01_result,
                work_item_titles
            )

            return f'[Agent] {report}\n\n{summary}'

        return f'[Agent] {summary}'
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


# ============================================================================ workspace mode


class ActorDirectory:
    """Danh bạ phiên (allowlist sandbox, CÙNG định dạng file --actors-file) cho workspace mode.

    Là nguồn DUY NHẤT của vai trò TaskMate (SessionDirectory cho F07 / F08): (actor_id, project_id) → ApproverRole.
    Khác StaticSessionDirectory ở chỗ file được đọc lại khi thay đổi (mtime/size) → thêm project/actor vào danh bạ có
    hiệu lực khi làm mới, không cần sửa code hay khởi động lại. Vai trò KHÔNG BAO GIỜ suy ra từ Plane hay token.

    Fail closed: file thiếu / sai định dạng / trùng (actor_id, project_id) hoặc (plane_member_id, project_id) →
    danh bạ RỖNG (không ai có vai trò) cho tới khi file hợp lệ trở lại; không giữ bản cũ (thu hồi quyền phải có hiệu
    lực ngay cả khi lần sửa file làm hỏng định dạng)."""

    def __init__(self, path: str | Path | None):
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._stamp: Any = object()
        self._actors: tuple[AgentActor, ...] = ()
        self._names: dict[str, str] = {}
        self.error: str | None = None
        self._refresh()

    def _refresh(self) -> None:
        if self._path is None:
            stamp: Any = 'default'
        else:
            try:
                st = self._path.stat()
                stamp = (st.st_mtime_ns, st.st_size)
            except OSError:
                stamp = None
        with self._lock:
            if stamp is not None and stamp == self._stamp:
                return
        try:
            actors, names = _load_actors(str(self._path) if self._path else None)
            seen: dict[tuple[str, str], AgentActor] = {}
            members: set[tuple[str, str]] = set()
            for a in actors:
                if not (a.actor_id and a.project_id and a.plane_member_id):
                    raise ValueError('actor thiếu trường bắt buộc')
                if (a.actor_id, a.project_id) in seen or (a.plane_member_id, a.project_id) in members:
                    raise ValueError('danh bạ trùng actor hoặc member trong cùng project')
                seen[(a.actor_id, a.project_id)] = a
                members.add((a.plane_member_id, a.project_id))
            error = None
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            actors, names, error = [], {}, 'Không đọc được danh bạ phiên hoặc danh bạ sai định dạng.'
        with self._lock:
            self._actors, self._names, self.error = tuple(actors), dict(names), error
            self._stamp = stamp

    def actors(self) -> list[AgentActor]:
        self._refresh()
        with self._lock:
            return list(self._actors)

    def project_names(self) -> dict[str, str]:
        self._refresh()
        with self._lock:
            return dict(self._names)

    def project_ids(self) -> frozenset[str]:
        """Phạm vi project của deployment = mọi project có actor trong danh bạ (đọc lại mỗi lần gọi)."""
        return frozenset(a.project_id for a in self.actors())

    def projects_of_member(self, member_id: str) -> frozenset[str]:
        """actor_projects cho Plane list_projects: actor_scope = plane_member_id."""
        return frozenset(a.project_id for a in self.actors() if a.plane_member_id == member_id)

    def entry(self, member_id: str, project_id: str, member: Any = None) -> AgentActor | None:
        return next((a for a in self.actors() if a.plane_member_id == member_id and a.project_id == project_id),
                    None)

    def candidate_projects(self, member_id: str) -> frozenset[str]:
        """Project có thể mở cho member (trước khi kiểm tra roster Plane)."""
        return self.projects_of_member(member_id)

    def login_members(self, rosters: dict[str, Any]) -> dict[str, str]:
        """Danh tính đăng nhập sandbox: member_id → tên dự phòng (allowlist = danh bạ)."""
        out: dict[str, str] = {}
        for a in self.actors():
            out.setdefault(a.plane_member_id, a.display_name)
        return out

    def taskmate_role(self, *, session_user_id: str, project_id: str) -> ApproverRole | None:
        return next((a.taskmate_role for a in self.actors()
                     if a.actor_id == session_user_id and a.project_id == project_id), None)


# Vai trò dự án Plane (REST v2 `role`, đã xác minh Live 2026-11-26: chỉ thấy 'admin' ↔ v1 20, 'contributor' ↔ v1 15)
# → vai trò TaskMate theo quyết định chính sách (A có kiểm soát). Giá trị khác (guest/commenter/viewer/không rõ) →
# KHÔNG có vai trò TaskMate (fail closed). KHÔNG BAO GIỜ dùng vai trò workspace hay quyền của service token.
PLANE_PROJECT_ROLE_TO_TASKMATE: dict[str, ApproverRole] = {
    'project:admin': ApproverRole.OWNER,
    'project:contributor': ApproverRole.MEMBER,
}
PLANE_ACTOR_PREFIX = 'plane:'


def plane_actor_id(member_id: str) -> str:
    """actor_id sandbox của member trong workspace mode (cùng giá trị ở mọi project; vai trò tra theo project)."""
    return f'{PLANE_ACTOR_PREFIX}{member_id}'


def taskmate_role_from_plane(member: Any) -> ApproverRole | None:
    """Vai trò TaskMate của MỘT dòng roster dự án đã đọc ĐỦ: member active, không phải bot (eligible), role dự án đã
    xác minh. Mọi trường hợp khác → None."""
    if member is None or getattr(member, 'status', None) != 'active' or getattr(member, 'eligible', False) is not True:
        return None
    return PLANE_PROJECT_ROLE_TO_TASKMATE.get(getattr(member, 'role', None))


class PlaneRoleDirectory:
    """Workspace mode, nguồn vai trò = Plane (không cần khai báo member/project thủ công).

    - Phạm vi project: discovery REST v2 đầy đủ (CloudWorkspaceProjects), cache SCOPE_TTL_S; đọc lỗi/thiếu → phạm vi
      RỖNG (fail closed), thử lại sau RETRY_S.
    - Vai trò TaskMate: đọc LẠI roster dự án (PlaneReadPort.list_members, phải complete) mỗi lần F07/F08/backend hỏi;
      chỉ project role admin/contributor (PLANE_PROJECT_ROLE_TO_TASKMATE). Không cache vai trò → loại khỏi dự án / hạ
      quyền có hiệu lực ở lần kiểm tra kế tiếp.
    - actor_id = "plane:<member_id>"; actor_id kiểu cũ (danh bạ) → None (approval cũ không được cấp lại quyền)."""

    SCOPE_TTL_S = 60.0
    RETRY_S = 10.0

    def __init__(self, discovery, plane: Any = None, *, clock=None):
        import time as _time
        self._discovery = discovery
        self._plane = plane
        self._clock = clock or _time.monotonic
        self._lock = threading.Lock()
        self._scope: dict[str, str] = {}
        self._scope_until = float('-inf')
        self.error: str | None = None

    def bind(self, plane: Any) -> None:
        self._plane = plane

    def refresh(self) -> None:
        """Buộc đọc lại discovery ở lần hỏi kế tiếp (nút "Làm mới danh sách")."""
        with self._lock:
            self._scope_until = float('-inf')

    def _projects(self) -> dict[str, str]:
        with self._lock:
            now = self._clock()

            if now < self._scope_until:
                return dict(self._scope)

            try:
                found = self._discovery()
            except Exception:
                found = None

            now = self._clock()

            if found is None:
                self._scope = {}
                self._scope_until = now + self.RETRY_S
                self.error = (
                    'Chưa đọc được đầy đủ danh sách dự án từ Plane; '
                    'tạm thời không mở được dự án nào.'
                )
            else:
                self._scope = {
                    p.project_id: p.name for p in found
                }
                self._scope_until = now + self.SCOPE_TTL_S
                self.error = None

            return dict(self._scope)
    def project_ids(self) -> frozenset[str]:
        return frozenset(self._projects())

    def project_names(self) -> dict[str, str]:
        return self._projects()

    def discovered_names(self) -> tuple[dict[str, str], bool]:
        names = self._projects()
        return names, self.error is None

    def projects_of_member(self, member_id: str) -> frozenset[str]:
        """actor_projects cho adapter list_projects: chỉ là phạm vi hiển thị; quyền luôn kiểm tra qua roster."""
        return self.project_ids()

    def candidate_projects(self, member_id: str) -> frozenset[str]:
        return self.project_ids()

    def _roster(self, project_id: str) -> dict[str, Any] | None:
        if self._plane is None or project_id not in self.project_ids():
            return None
        page = PlaneReadSnapshotBridge(self._plane, project_id).list_members()
        if not page.complete:
            return None
        return {m.member_id: m for m in page.items if m.project_id == project_id}

    def entry(self, member_id: str, project_id: str, member: Any = None) -> AgentActor | None:
        if member is None:
            roster = self._roster(project_id)
            member = roster.get(member_id) if roster is not None else None
        if member is None or member.member_id != member_id or member.project_id != project_id:
            return None
        role = taskmate_role_from_plane(member)
        if role is None:
            return None
        return AgentActor(plane_actor_id(member_id), member.full_name or member.preferred_name, project_id, member_id,
                          role)

    def login_members(self, rosters: dict[str, Any]) -> dict[str, str]:
        out: dict[str, str] = {}
        for roster in rosters.values():
            for mid, m in (roster or {}).items():
                if taskmate_role_from_plane(m) is not None:
                    out.setdefault(mid, m.full_name or m.preferred_name)
        return out

    def taskmate_role(
        self, *, session_user_id: str, project_id: str
    ) -> ApproverRole | None:
        return self.taskmate_role_from_snapshot(
            session_user_id=session_user_id,
            project_id=project_id,
        )

    def taskmate_role_from_snapshot(
        self, *, session_user_id: str, project_id: str,
        snapshot: PlaneReadSnapshotBridge | None = None,
    ) -> ApproverRole | None:
        if not isinstance(session_user_id, str) or not session_user_id.startswith(PLANE_ACTOR_PREFIX):
            return None

        member_id = session_user_id[len(PLANE_ACTOR_PREFIX):]
        try:
            member_id = str(uuid.UUID(member_id))
        except ValueError:
            return None

        if snapshot is None:
            roster = self._roster(project_id)
        else:
            if snapshot.project_id != project_id:
                return None
            if project_id not in self.project_ids():
                return None

            page = snapshot.list_members()
            if not page.complete:
                return None

            roster = {
                m.member_id: m
                for m in page.items
                if m.project_id == project_id
            }

        return taskmate_role_from_plane(
            roster.get(member_id)
        ) if roster is not None else None
@dataclass(frozen=True)
class MemberOption:
    member_id: str
    full_name: str


@dataclass(frozen=True)
class MemberLoginView:
    members: list[MemberOption]
    names_verified: bool                 # False: ít nhất một tên chưa đọc được từ Plane (dùng tên trong danh bạ)
    source: str = 'directory'            # 'plane' (PlaneRoleDirectory) | 'directory' (danh bạ phiên) — để UI báo đúng nguồn
    error: str | None = None             # lỗi đọc nguồn danh tính (vd. discovery Plane thất bại), nguyên văn an toàn


@dataclass(frozen=True)
class MyProject:
    project_id: str
    name: str
    taskmate_role: ApproverRole
    plane_role: str | None = None
    note: str | None = None


@dataclass(frozen=True)
class MyProjectsView:
    member: MemberOption
    projects: list[MyProject]            # đã xác minh: có vai trò TaskMate VÀ có trong roster Plane đầy đủ
    unverified: list[MyProject]          # có vai trò TaskMate nhưng chưa xác minh được membership Plane (fail closed)
    names_complete: bool                 # danh sách project Plane (tên) đã đọc đủ chưa
    directory_error: str | None = None


@dataclass(frozen=True)
class ProjectOverviewEntry:
    project: MyProject
    view: WorkItemsView                   # ảnh đọc Plane READ của đúng project (read_complete giữ nguyên)
    pending_reviews: int = 0              # action đang chờ quyết định (F06 store của project; không đọc Plane)


@dataclass(frozen=True)
class WorkspaceOverview:
    member: MemberOption
    entries: list[ProjectOverviewEntry]   # chỉ dự án đã xác minh quyền ở lần đọc này
    unverified: list[MyProject]           # không xác minh được quyền → không đọc, không hiển thị số liệu
    names_complete: bool
    directory_error: str | None
    fetched_at: datetime


@dataclass
class _MemberSession:
    session_id: str
    member_id: str
    full_name: str
    expires_at: datetime
    project_tokens: dict[str, str] = field(default_factory=dict)


def _member_digest(token: str) -> str:
    import hashlib
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


class _WorkspaceSessions:
    """Phiên đăng nhập theo MEMBER (workspace mode), in-memory. Mỗi project đã mở có một phiên project riêng
    (SandboxSessionStore, ActorContext gắn MỘT project như cũ); quay lại project cũ dùng lại đúng phiên đó → giữ chat,
    thread, đề xuất của phiên. Không có trạng thái project dùng chung giữa các phiên trình duyệt."""

    def __init__(self, project_sessions: SandboxSessionStore, ttl=None):
        from ui.demo_backend.session import SESSION_TTL
        self._ttl = ttl or SESSION_TTL
        self._projects = project_sessions
        self._lock = threading.RLock()
        self._by_digest: dict[str, _MemberSession] = {}

    def create(self, member_id: str, full_name: str) -> str:
        import secrets
        token = secrets.token_urlsafe(32)
        rec = _MemberSession(secrets.token_hex(8), member_id, full_name, datetime.now(timezone.utc) + self._ttl)
        with self._lock:
            self._by_digest[_member_digest(token)] = rec
        return token

    def get(self, token: str | None) -> _MemberSession | None:
        if not token or not isinstance(token, str):
            return None
        with self._lock:
            rec = self._by_digest.get(_member_digest(token))
            if rec is None:
                return None
            if datetime.now(timezone.utc) >= rec.expires_at:
                del self._by_digest[_member_digest(token)]
                for tok in rec.project_tokens.values():
                    self._projects.revoke(tok)
                return None
            return rec

    def revoke(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            rec = self._by_digest.pop(_member_digest(token), None)
        if rec is not None:
            for tok in rec.project_tokens.values():
                self._projects.revoke(tok)


__all__ = ['AgentBackend', 'AgentActor', 'ActorDirectory', 'PlaneRoleDirectory', 'taskmate_role_from_plane', 'UnavailableLLM', 'DEFAULT_ACTORS', 'MAPPING_NOTES',
           'describe_state', 'MemberOption', 'MemberLoginView', 'MyProject', 'MyProjectsView']
